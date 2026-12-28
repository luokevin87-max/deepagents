"""Unit tests for RemoteAgent background workflow lifecycle and cost bridge."""

from __future__ import annotations

import asyncio
import inspect
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping

    from deepagents_code.mcp_tools import MCPServerInfo
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from langgraph_sdk.errors import NotFoundError

from deepagents_code.client.remote_client import RemoteAgent
from deepagents_code.client.session_cost import SessionCostTracker

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

SCRIPT = """\
const meta = { name: 'audit', phases: ['scan', 'report'] };
phase('scan');
phase('report');
return { ok: true };
"""

ENVELOPE = {
    "result": {"ok": True},
    "phases": ["scan", "report"],
    "cost": None,
    "error": None,
    "outcome": "success",
    "task_count": 1,
    "duration_ms": 12,
    "workflow_name": "audit",
    "result_truncated": False,
    "stdout": "",
}


class _StubRemoteAgent(RemoteAgent):
    """RemoteAgent overriding thread/workspace RPCs at class level."""

    async def aensure_thread(self, config: dict[str, Any]) -> None:
        pass

    async def _request_workspace(
        self,
        config: Mapping[str, Any],
        cwd: str,
        *,
        validate_only: bool = False,
    ) -> tuple[dict[str, Any], list[MCPServerInfo] | None]:
        del config, cwd, validate_only
        return {"cwd": "/tmp/proj", "workspace_id": "ws-1"}, None


def _make_remote() -> tuple[RemoteAgent, SimpleNamespace, MagicMock]:
    remote = _StubRemoteAgent("http://localhost:2024", local_ownership=False)
    remote.set_workspace("/tmp/proj")
    graph = MagicMock()
    graph.client.http.get = AsyncMock(return_value={"cost": None})
    threads = SimpleNamespace(
        create=AsyncMock(return_value={"thread_id": "new"}),
        get_state=AsyncMock(return_value={"values": {}}),
    )
    runs = SimpleNamespace(
        stream=MagicMock(),
        get=AsyncMock(return_value={"status": "success"}),
        list=AsyncMock(return_value=[]),
        cancel=AsyncMock(return_value=None),
        join_stream=MagicMock(),
    )
    client = SimpleNamespace(threads=threads, runs=runs)
    graph._validate_client.return_value = client
    remote._graph = graph
    return remote, client, graph


def _install_stream(
    client: SimpleNamespace,
    *,
    parts_for: Callable[[int, str], list[tuple[str, Any]]],
    sync_error: Exception | None = None,
    body_error_for: Callable[[int, str], Exception | None] | None = None,
    run_id_for: Callable[[int], str] | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    """Install a fake `client.runs.stream` and return captured call args."""
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_stream(
        thread_id: str, assistant_id: str, **kwargs: Any
    ) -> AsyncIterator[tuple[str, Any]]:
        del assistant_id
        if sync_error is not None:
            raise sync_error
        index = len(calls) + 1
        calls.append((thread_id, kwargs))
        rid = run_id_for(index) if run_id_for else "run-1"

        async def _body() -> AsyncIterator[tuple[str, Any]]:
            await asyncio.sleep(0)
            cb = kwargs.get("on_run_created")
            if cb is not None:
                cb({"run_id": rid, "thread_id": thread_id})
            yield ("metadata", {"run_id": rid, "thread_id": thread_id})
            for part in parts_for(index, thread_id):
                yield part
            err = body_error_for(index, thread_id) if body_error_for else None
            if err is not None:
                raise err
            yield ("end", {"run_id": rid, "status": "success"})

        return _body()

    client.runs.stream.side_effect = fake_stream
    return calls


async def test_astart_workflow_starts_stream_and_meets_p95_latency() -> None:
    remote, client, _ = _make_remote()

    def noop_parts(_index: int, _tid: str) -> list[tuple[str, Any]]:
        return [("end", {"status": "success"})]

    calls = _install_stream(
        client,
        parts_for=noop_parts,
        run_id_for=lambda n: f"run-{n}",
    )
    latencies = []
    handles = []
    for _ in range(20):
        start = time.perf_counter()
        handle = await remote.astart_workflow(
            SCRIPT,
            workflow_name="audit",
            config={"configurable": {"thread_id": "main-t"}},
        )
        latencies.append(time.perf_counter() - start)
        handles.append(handle)
    ordered = sorted(latencies)
    p95 = ordered[int(len(ordered) * 0.95) - 1]
    assert p95 < 1.0
    assert len({h["thread_id"] for h in handles}) == 20
    assert len({h["run_id"] for h in handles}) == 20
    assert len(calls) == 20
    tid, kwargs = calls[0]
    assert tid == handles[0]["thread_id"]
    assert kwargs["input"]["script"] == SCRIPT
    assert kwargs["input"]["workflow_name"] == "audit"
    assert kwargs["on_disconnect"] == "continue"
    assert kwargs["context"] == {
        "workspace": {"cwd": "/tmp/proj", "workspace_id": "ws-1"}
    }
    thread_meta = client.threads.create.await_args_list[0].kwargs["metadata"]
    assert thread_meta["parent_thread_id"] == "main-t"
    assert thread_meta["workflow_name"] == "audit"


async def test_astart_workflow_not_found_reports_missing_runner() -> None:
    remote, client, _ = _make_remote()
    response = httpx.Response(
        404, request=httpx.Request("POST", "http://localhost/runs/stream")
    )
    err = NotFoundError("assistant not found", response=response, body={})
    _install_stream(client, parts_for=lambda _i, _t: [], sync_error=err)
    with pytest.raises(RuntimeError, match="workflow_runner"):
        await remote.astart_workflow(
            SCRIPT,
            workflow_name="audit",
            config={"configurable": {"thread_id": "main-t"}},
        )
    assert remote.get_workflow_runs() == []


async def test_awatch_never_loses_events_emitted_before_watch_starts() -> None:
    """Regression: early phase/subagent events are buffered, not dropped."""
    remote, client, _ = _make_remote()
    sub_start = {"type": "subagent", "phase": "start", "id": "s1", "eval_id": "e1"}
    sub_done = {"type": "subagent", "phase": "complete", "id": "s1", "eval_id": "e1"}
    early_parts = [
        ("custom", {"type": "workflow_phase", "phase": "scan", "index": 0}),
        ("custom", sub_start),
        ("custom", sub_done),
    ]
    _install_stream(client, parts_for=lambda _i, _t: list(early_parts))
    client.runs.get.return_value = {"status": "success"}
    client.threads.get_state.return_value = {
        "values": {"workflow_result": ENVELOPE, "_session_cost_usd": 0.0}
    }
    handle = await remote.astart_workflow(
        SCRIPT,
        workflow_name="audit",
        config={"configurable": {"thread_id": "main-t"}},
    )
    # Delay watching so the pump finishes and queues everything first.
    await asyncio.sleep(0.05)
    sub_seen: list[dict[str, Any]] = []
    phase_seen: list[dict[str, Any]] = []
    outcome = await remote.awatch_workflow(
        handle["run_id"],
        on_subagent_event=sub_seen.append,
        on_phase_event=phase_seen.append,
    )

    assert sub_seen == [sub_start, sub_done]
    assert len(phase_seen) == 1
    assert phase_seen[0]["phase"] == "scan"
    assert outcome["outcome"] == "success"


async def test_awatch_bridges_events_and_costs_exactly_once() -> None:
    remote, client, _ = _make_remote()
    sub_start = {"type": "subagent", "phase": "start", "id": "sub-1", "eval_id": "ev-1"}
    sub_done = {
        "type": "subagent",
        "phase": "complete",
        "id": "sub-1",
        "eval_id": "ev-1",
    }
    breakdown = {
        "version": 1,
        "total_cost_usd": 0.4,
        "request_count": 1,
    }
    cost_event = {
        "type": "session_cost",
        "total": 0.4,
        "thread_id": "will-be-set",
        "breakdown": breakdown,
    }
    captured_tids: list[str] = []

    def parts_for(_index: int, tid: str) -> list[tuple[str, Any]]:
        captured_tids.append(tid)
        ev = {**cost_event, "thread_id": tid}
        return [
            ("custom", sub_start),
            ("custom", ev),
            ("custom", dict(ev)),
            ("custom", sub_done),
        ]

    _install_stream(client, parts_for=parts_for)
    remote._cost_tracker("main-t").update_graph(1.0, None)
    client.runs.get.return_value = {"status": "success"}

    handle = await remote.astart_workflow(
        SCRIPT,
        workflow_name="audit",
        config={"configurable": {"thread_id": "main-t"}},
    )
    client.threads.get_state.return_value = {
        "values": {"workflow_result": ENVELOPE, "_session_cost_usd": 0.4}
    }

    sub_seen: list[dict[str, Any]] = []
    outcome = await remote.awatch_workflow(
        handle["run_id"], on_subagent_event=sub_seen.append
    )

    assert outcome["outcome"] == "success"
    assert outcome["cost"] == pytest.approx(0.4)
    assert sub_seen == [sub_start, sub_done]
    assert captured_tids
    assert captured_tids[0] == handle["thread_id"]

    config = {"configurable": {"thread_id": "main-t"}}
    cached = remote.get_cached_session_cost(config)
    assert cached is not None
    assert cached["total"] == pytest.approx(1.4)

    # Reconciling main + side spend later must not erase or re-add workflow spend.
    snapshot = await remote.aget_session_cost(
        config, checkpoint={"_session_cost_usd": 1.25}
    )
    assert snapshot is not None
    assert snapshot["total"] == pytest.approx(1.65)
    assert snapshot["breakdown"] is not None
    assert snapshot["breakdown"]["total_cost_usd"] == pytest.approx(0.4)


async def test_awatch_reconciles_completed_run_with_empty_feed() -> None:
    remote, client, _ = _make_remote()
    _install_stream(client, parts_for=lambda _i, _t: [])
    client.runs.get.return_value = {"status": "success"}

    handle = await remote.astart_workflow(
        SCRIPT,
        workflow_name="audit",
        config={"configurable": {"thread_id": "main-t"}},
    )
    client.threads.get_state.return_value = {
        "values": {"workflow_result": ENVELOPE, "_session_cost_usd": 0.25}
    }

    outcome = await remote.awatch_workflow(handle["run_id"], wait_timeout=2.0)

    assert outcome["outcome"] == "success"
    assert outcome["cost"] == pytest.approx(0.25)
    cached = remote.get_cached_session_cost({"configurable": {"thread_id": "main-t"}})
    assert cached is not None
    assert cached["total"] == pytest.approx(0.25)


async def test_awatch_interrupted_run_preserves_streamed_cost_and_releases_watch() -> (
    None
):
    remote, client, _ = _make_remote()

    def parts_for(_index: int, tid: str) -> list[tuple[str, Any]]:
        return [("custom", {"type": "session_cost", "total": 0.1, "thread_id": tid})]

    _install_stream(
        client,
        parts_for=parts_for,
        body_error_for=lambda _i, _t: RuntimeError("stream cut"),
    )
    client.runs.get.return_value = {"status": "interrupted"}

    handle = await remote.astart_workflow(
        SCRIPT,
        workflow_name="audit",
        config={"configurable": {"thread_id": "main-t"}},
    )
    client.threads.get_state.return_value = {"values": {}}

    outcome = await remote.awatch_workflow(handle["run_id"], wait_timeout=2.0)

    assert outcome["outcome"] == "error"
    assert outcome["error"]["type"] == "WorkflowCancelled"
    assert outcome["cost"] == pytest.approx(0.1)
    cached = remote.get_cached_session_cost({"configurable": {"thread_id": "main-t"}})
    assert cached is not None
    assert cached["total"] == pytest.approx(0.1)


async def test_acancel_workflow_bounds_wait_and_uses_interrupt() -> None:
    remote, client, _ = _make_remote()
    _install_stream(client, parts_for=lambda _i, _t: [])
    handle = await remote.astart_workflow(
        SCRIPT,
        workflow_name="audit",
        config={"configurable": {"thread_id": "main-t"}},
    )
    run_id = handle["run_id"]
    default_wait = (
        inspect.signature(RemoteAgent.acancel_workflow)
        .parameters["wait_timeout"]
        .default
    )
    assert default_wait == pytest.approx(10.0)

    result = await remote.acancel_workflow(run_id)
    assert result["cancelled"] is True
    call = client.runs.cancel.await_args
    assert call.args == (handle["thread_id"], run_id)
    assert call.kwargs["wait"] is True
    assert call.kwargs["action"] == "interrupt"

    async def hanging_cancel(*_args: Any, **_kwargs: Any) -> None:
        await asyncio.sleep(60)

    client.runs.cancel.side_effect = hanging_cancel
    start = time.monotonic()
    timed_out = await asyncio.wait_for(
        remote.acancel_workflow(run_id, wait_timeout=0.05), timeout=1.0
    )
    assert timed_out["cancelled"] is False
    assert time.monotonic() - start < 0.5


def test_session_cost_tracker_workflow_ledger_is_idempotent_and_additive() -> None:
    tracker = SessionCostTracker()
    assert tracker.record_workflow_cost("bad", True) is False
    assert tracker.record_workflow_cost("bad", float("nan")) is False
    assert tracker.record_workflow_cost("bad", -1) is False
    assert tracker.snapshot() is None

    tracker.update_graph(2.0, None)
    assert tracker.record_workflow_cost("run-a", 0.5) is True
    assert tracker.record_workflow_cost("run-b", 0.25) is True
    snap_one = tracker.snapshot()
    assert snap_one is not None
    assert snap_one["total"] == pytest.approx(2.75)

    # Provisional update for the same run replaces its earlier value.
    assert tracker.record_workflow_cost("run-a", 0.75) is True
    snap_two = tracker.snapshot()
    assert snap_two is not None
    assert snap_two["total"] == pytest.approx(3.0)
