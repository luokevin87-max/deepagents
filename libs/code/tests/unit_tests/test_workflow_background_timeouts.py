"""Edge-case tests for workflow background timeouts, cleanup, and watch guards."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from langgraph_sdk.errors import NotFoundError

from deepagents_code.client.remote_client import RemoteAgent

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


if TYPE_CHECKING:
    from collections.abc import Mapping

    from deepagents_code.mcp_tools import MCPServerInfo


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
    parts_for: Callable[[int, str], list[tuple[str, Any]]] | None = None,
) -> None:
    def fake_stream(_tid: str, **kwargs: Any) -> AsyncIterator[tuple[str, Any]]:
        async def _body() -> AsyncIterator[tuple[str, Any]]:
            await asyncio.sleep(0)
            cb = kwargs.get("on_run_created")
            if cb is not None:
                cb({"run_id": "run-1", "thread_id": _tid})
            yield ("metadata", {"run_id": "run-1"})
            if parts_for is not None:
                for part in parts_for(1, _tid):
                    yield part
            yield ("end", {"run_id": "run-1"})

        return _body()

    client.runs.stream.side_effect = fake_stream


async def test_awatch_falls_back_to_join_stream_for_external_runs() -> None:
    remote, client, _ = _make_remote()

    async def external_join(
        thread_id: str, run_id: str, **kwargs: Any
    ) -> AsyncIterator[tuple[str, Any]]:
        del thread_id, run_id, kwargs
        await asyncio.sleep(0)
        yield ("custom", {"type": "subagent", "phase": "start", "id": "x"})

    client.runs.join_stream.side_effect = external_join
    client.runs.get.return_value = {"status": "success"}
    client.threads.get_state.return_value = {
        "values": {"workflow_result": ENVELOPE, "_session_cost_usd": 0.0}
    }

    outcome = await remote.awatch_workflow("ext-run", thread_id="ext-thread")
    assert outcome["outcome"] == "success"
    client.runs.join_stream.assert_called_once()


async def test_double_watch_rejected_and_local_cancel_reaps_pump_feed() -> None:
    remote, client, _ = _make_remote()
    gate = asyncio.Event()

    def fake_stream(_tid: str, **kwargs: Any) -> AsyncIterator[tuple[str, Any]]:
        async def _body() -> AsyncIterator[tuple[str, Any]]:
            cb = kwargs.get("on_run_created")
            if cb is not None:
                cb({"run_id": "run-live", "thread_id": _tid})
            await gate.wait()
            yield ("end", {"status": "success"})

        return _body()

    client.runs.stream.side_effect = fake_stream
    handle = await remote.astart_workflow(
        SCRIPT,
        workflow_name="audit",
        config={"configurable": {"thread_id": "main-t"}},
    )
    run_id = handle["run_id"]

    watch1 = asyncio.create_task(remote.awatch_workflow(run_id))
    await asyncio.sleep(0.05)
    assert not watch1.done()

    with pytest.raises(RuntimeError, match="already being watched"):
        await remote.awatch_workflow(run_id)

    bridge = remote._workflow_bridge
    feed = bridge._feeds[run_id]
    pump_task = feed["task"]
    watch1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await watch1
    await asyncio.sleep(0)

    assert pump_task.cancelled() or pump_task.cancelling()
    assert run_id not in bridge._feeds
    gate.set()


async def test_awatch_timeout_reaps_pump_and_keeps_run_cancellable() -> None:
    remote, client, _ = _make_remote()
    gate = asyncio.Event()

    async def raw_stream(_tid: str, **kwargs: Any) -> AsyncIterator[tuple[str, Any]]:
        cb = kwargs.get("on_run_created")
        if cb is not None:
            cb({"run_id": "run-slow", "thread_id": _tid})
        yield ("metadata", {"run_id": "run-slow"})
        await gate.wait()
        yield ("end", {"status": "success"})

    client.runs.stream.side_effect = lambda tid, **kw: raw_stream(tid, **kw)
    client.runs.get.return_value = {"status": "running"}
    client.runs.cancel.return_value = None

    handle = await remote.astart_workflow(
        SCRIPT,
        workflow_name="audit",
        config={"configurable": {"thread_id": "main-t"}},
    )
    run_id = handle["run_id"]
    bridge = remote._workflow_bridge
    pump = bridge._feeds[run_id]["task"]

    with pytest.raises(TimeoutError, match=run_id) as exc_info:
        await remote.awatch_workflow(run_id, wait_timeout=0.1)

    assert "cancel" in str(exc_info.value)
    assert run_id not in bridge._feeds
    assert pump.done()
    assert not bridge._watching

    # Run record and lease metadata are retained so cancel still works.
    assert remote.get_workflow_runs()[0]["run_id"] == run_id
    client.runs.get.return_value = {"status": "interrupted"}
    res = await remote.acancel_workflow(run_id)
    assert res["cancelled"] is True
    assert client.runs.cancel.await_count == 1


async def test_startup_timeout_cancels_thread_runs_and_reaps_pump(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from deepagents_code.client import workflow_stream

    monkeypatch.setattr(workflow_stream, "_START_TIMEOUT_SECONDS", 0.05)
    remote, client, _ = _make_remote()

    async def never_headers(_tid: str, **kwargs: Any) -> AsyncIterator[tuple[str, Any]]:
        del kwargs
        await asyncio.sleep(60)
        yield ("metadata", {})

    client.runs.stream.side_effect = lambda tid, **kw: never_headers(tid, **kw)
    client.runs.list = AsyncMock(
        side_effect=[
            [{"run_id": "orphan-run", "status": "running"}],
            [],
        ]
    )

    with pytest.raises(RuntimeError, match="Timed out"):
        await remote.astart_workflow(
            SCRIPT,
            workflow_name="audit",
            config={"configurable": {"thread_id": "main-t"}},
        )

    assert remote.get_workflow_runs() == []
    assert client.runs.cancel.await_count >= 1
    cancel_call = client.runs.cancel.await_args_list[0]
    assert cancel_call.args[1] == "orphan-run"
    assert cancel_call.kwargs["wait"] is False


async def test_repeat_watch_after_terminal_returns_cached_result() -> None:
    remote, client, _ = _make_remote()
    _install_stream(client, parts_for=lambda _i, _t: [])
    client.threads.get_state.return_value = {
        "values": {"workflow_result": ENVELOPE, "_session_cost_usd": 0.1}
    }

    handle = await remote.astart_workflow(
        SCRIPT,
        workflow_name="audit",
        config={"configurable": {"thread_id": "main-t"}},
    )
    run_id = handle["run_id"]
    first = await remote.awatch_workflow(run_id)

    stream_calls_before = client.runs.stream.call_count
    get_calls_before = client.runs.get.await_count
    second = await remote.awatch_workflow(run_id)

    assert second == first
    assert client.runs.stream.call_count == stream_calls_before
    assert client.runs.get.await_count == get_calls_before
