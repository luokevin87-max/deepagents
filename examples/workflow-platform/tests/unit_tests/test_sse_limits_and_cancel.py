"""Offline tests for A7 SSE replay/heartbeat, limits guardrails, and run cancel."""

from __future__ import annotations

import asyncio
import copy
import json
import threading
import time
from contextlib import aclosing
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import MemorySaver

from workflow_platform.executor.runner import WorkflowRunManager
from workflow_platform.ir.template_data import INVOICE_APPROVAL_TEMPLATE_IR, INVOICE_TEMPLATE_IR, PARALLEL_INVOICE_TEMPLATE_IR
from workflow_platform.ir.validate import validate_workflow
from workflow_platform.registry import ToolDefinition, ToolRegistry, default_agent_registry, default_tool_registry
from workflow_platform.server import create_app
from workflow_platform.storage import InMemoryStorage

_SEED_INPUT = {"invoice_no": "INV-T15-1", "amount": 88000, "seller": "测试供应商"}


def _sse_envs_from_iter(lines: Iterable[str]) -> list[dict[str, Any]]:
    return [json.loads(line[len("data: ") :]) for line in lines if isinstance(line, str) and line.startswith("data: ")]


def _read_sse_events(client: TestClient, run_id: str, last_event_id: int | None = None, *, query_param: bool = False) -> list[dict[str, Any]]:
    headers: dict[str, str] = {}
    params: dict[str, str] = {}
    if last_event_id is not None:
        if query_param:
            params["last_event_id"] = str(last_event_id)
        else:
            headers["Last-Event-ID"] = str(last_event_id)
    with client.stream("GET", f"/api/v1/runs/{run_id}/stream", headers=headers, params=params) as resp:
        assert resp.status_code == 200
        return _sse_envs_from_iter(resp.iter_lines())


def _wait_status(client: TestClient, run_id: str, wanted: tuple[str, ...], timeout: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    detail: dict[str, Any] = {}
    while time.monotonic() < deadline:
        detail = client.get(f"/api/v1/runs/{run_id}").json()
        if detail.get("status") in wanted:
            return detail
        time.sleep(0.01)
    return detail


def _slow_gated_tool_registry(name: str, gate: threading.Event, started: threading.Event, delay: float = 0.05) -> tuple[ToolRegistry, list[str]]:
    completed: list[str] = []

    async def runner(inputs: dict[str, Any]) -> dict[str, Any]:
        node_tag = str(inputs.get("tag") or "work")
        if delay > 0:
            await asyncio.sleep(delay)
        if node_tag == "gate":
            started.set()
            await asyncio.to_thread(gate.wait, 5.0)
        completed.append(node_tag)
        return {"tag": node_tag, "echo": inputs.get("invoice_no")}

    tools = ToolRegistry(
        [
            ToolDefinition(
                tool_id=name,
                title="可控制慢工具",
                input_schema={
                    "type": "object",
                    "properties": {"invoice_no": {"type": "string"}, "tag": {"type": "string"}},
                    "required": ["invoice_no"],
                },
                output_schema={"type": "object", "properties": {"tag": {"type": "string"}, "echo": {"type": "string"}}},
                runner=runner,
                timeout_seconds=10.0,
            )
        ]
    )
    return tools, completed


def _linear_tool_ir(node_count: int, *, gate_index: int | None = None) -> dict[str, Any]:
    nodes: list[dict[str, Any]] = [{"id": "start", "type": "start", "config": {"title": "开始"}}]
    edges: list[dict[str, Any]] = []
    prev = "start"
    for idx in range(1, node_count):
        if idx == node_count - 1:
            nodes.append(
                {
                    "id": "end",
                    "type": "end",
                    "config": {"title": "结束", "outputs": {"last": {"type": "ref", "content": [prev, "tag"]}}},
                }
            )
            edges.append({"id": f"e_{prev}_end", "source": prev, "target": "end"})
            continue
        node_id = f"n{idx}"
        tag = "gate" if gate_index == idx else f"step{idx}"
        nodes.append(
            {
                "id": node_id,
                "type": "tool",
                "config": {
                    "title": f"工具步骤{idx}",
                    "tool_id": "gated_tool",
                    "inputs": {
                        "invoice_no": {"type": "ref", "content": ["start", "invoice_no"]},
                        "tag": {"type": "constant", "content": tag},
                    },
                    "timeout_seconds": 10.0,
                },
            }
        )
        edges.append({"id": f"e_{prev}_{node_id}", "source": prev, "target": node_id})
        prev = node_id
    return {
        "schema_version": "1.0",
        "workflow_id": f"linear_sse_{node_count}_{gate_index}",
        "input_schema": {
            "type": "object",
            "properties": {"invoice_no": {"type": "string"}},
            "required": ["invoice_no"],
        },
        "output_schema": {"type": "object", "properties": {"last": {"type": "string"}}},
        "nodes": nodes,
        "edges": edges,
        "limits": {"run_timeout_seconds": 30, "max_node_executions": 50},
    }


@pytest.mark.parametrize("mode", ["header", "query"])
def test_a7_sse_disconnect_after_four_events_reconnects_without_loss_or_duplicate(mode: Literal["header", "query"]) -> None:
    gate = threading.Event()
    tool_started = threading.Event()
    tools, _ = _slow_gated_tool_registry("gated_tool", gate, tool_started, delay=0.02)
    ir = _linear_tool_ir(9, gate_index=6)  # 9 nodes total, node n6 blocks on gate
    app = create_app(tool_registry=tools, sse_heartbeat_interval=0.05)
    client_a_events: list[dict[str, Any]] = []

    with TestClient(app) as client:
        handle = client.post("/api/v1/workflows/x/runs", json={"ir": ir, "input": _SEED_INPUT}).json()
        run_id = handle["run_id"]
        stream_url = f"/api/v1/runs/{run_id}/stream"

        def read_client_a() -> None:
            with client.stream("GET", stream_url) as resp:
                client_a_events.extend(_sse_envs_from_iter(resp.iter_lines()))

        thread_a = threading.Thread(target=read_client_a, daemon=True)
        thread_a.start()
        try:
            # Client B consumes first 4 business events and disconnects.
            client_b_first: list[dict[str, Any]] = []
            with client.stream("GET", stream_url) as resp_b1:
                assert resp_b1.status_code == 200
                for line in resp_b1.iter_lines():
                    if line.startswith("data: "):
                        client_b_first.append(json.loads(line[6:]))
                        if len(client_b_first) == 4:
                            break
            assert len(client_b_first) == 4
            assert tool_started.wait(timeout=3.0)
            assert client.get(f"/api/v1/runs/{run_id}").json()["status"] == "running"

            fourth_seq = int(client_b_first[-1]["seq"])
            # Reconnect while run is still blocked inside n6 gate.
            client_b_rest: list[dict[str, Any]] = []
            headers = {} if mode == "query" else {"Last-Event-ID": str(fourth_seq)}
            params = {"last_event_id": str(fourth_seq)} if mode == "query" else {}
            with client.stream("GET", stream_url, headers=headers, params=params) as resp_b2:
                assert resp_b2.status_code == 200
                for line in resp_b2.iter_lines():
                    if line.startswith("data: "):
                        client_b_rest.append(json.loads(line[6:]))
                        # Once replay delivers an event past seq 4 while still running, release gate.
                        gate.set()
            thread_a.join(timeout=5.0)
            assert not thread_a.is_alive(), "Client A SSE stream did not terminate after run completion"
        finally:
            gate.set()
            thread_a.join(timeout=2.0)

    client_b_combined = client_b_first + [e for e in client_b_rest if int(e["seq"]) > fourth_seq]
    a_seqs = [int(e["seq"]) for e in client_a_events]
    b_seqs = [int(e["seq"]) for e in client_b_combined]
    assert a_seqs == list(range(1, len(a_seqs) + 1))
    assert b_seqs == a_seqs
    assert [e["type"] for e in client_b_combined] == [e["type"] for e in client_a_events]
    assert client_b_combined[-1]["type"] == "run.completed"


def test_sse_last_event_id_header_precedence_and_reconnect_to_terminal_run() -> None:
    with TestClient(create_app()) as client:
        run_id = client.post("/api/v1/workflows/invoice_minimal/runs", json={"input": dict(_SEED_INPUT)}).json()["run_id"]
        all_events = _read_sse_events(client, run_id)
        assert all_events[0]["type"] == "run.started" and all_events[-1]["type"] == "run.completed"
        cut = all_events[5]["seq"]

        only_query = _read_sse_events(client, run_id, cut, query_param=True)
        assert [e["seq"] for e in only_query] == [e["seq"] for e in all_events if e["seq"] > cut]

        # Header takes precedence over query param; also non-integer values safely fall back to 0.
        resp = client.get(f"/api/v1/runs/{run_id}/stream?last_event_id={cut}", headers={"Last-Event-ID": str(cut - 2)})
        header_envs = _sse_envs_from_iter(resp.iter_lines())
        assert header_envs[0]["seq"] == cut - 1
        fallback = _read_sse_events(client, run_id, None)
        assert fallback == all_events
        bad_header = client.get(f"/api/v1/runs/{run_id}/stream", headers={"Last-Event-ID": "not-a-number"})
        assert _sse_envs_from_iter(bad_header.iter_lines())[0]["seq"] == 1


def test_heartbeat_comment_frames_do_not_advance_business_seq() -> None:
    gate = threading.Event()
    tool_started = threading.Event()
    tools, _ = _slow_gated_tool_registry("gated_tool", gate, tool_started, delay=0)
    ir = _linear_tool_ir(4, gate_index=1)
    with TestClient(create_app(tool_registry=tools, sse_heartbeat_interval=0.05)) as client:
        run_id = client.post("/api/v1/workflows/x/runs", json={"ir": ir, "input": _SEED_INPUT}).json()["run_id"]
        try:
            assert tool_started.wait(timeout=3.0)
            raw_lines: list[str] = []
            with client.stream("GET", f"/api/v1/runs/{run_id}/stream") as resp:
                for line in resp.iter_lines():
                    raw_lines.append(line)
                    if raw_lines.count(": heartbeat") >= 3:
                        gate.set()
            business_envs = _sse_envs_from_iter(raw_lines)
        finally:
            gate.set()

        assert ": heartbeat" in raw_lines
        seqs = [int(e["seq"]) for e in business_envs]
        assert seqs == list(range(1, len(seqs) + 1))
        persisted = _read_sse_events(client, run_id)
        assert [e["seq"] for e in persisted] == seqs
        id_lines = [line for line in raw_lines if line.startswith("id: ")]
        assert len(id_lines) == len(business_envs)


async def _run_race_case(mode: Literal["in_history", "after_snapshot"], monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    storage = InMemoryStorage()
    await storage.create_run(
        {
            "run_id": "r-race",
            "thread_id": "t-race",
            "workflow_id": "wf",
            "status": "running",
            "input_json": {},
            "output_json": None,
            "error": None,
            "node_states": {},
            "started_at": "2026-12-29T00:00:00+00:00",
            "finished_at": None,
        }
    )
    manager = WorkflowRunManager(
        storage=storage,
        checkpointer=MemorySaver(),
        agent_registry=default_agent_registry(),
        tool_registry=default_tool_registry(),
        heartbeat_interval=0.05,
    )
    for i in range(3):
        await manager._publish("r-race", "node.completed", {"node_id": f"n{i}"})

    orig_list = storage.list_events
    injected = {"done": False}
    pending_tasks: list[asyncio.Task[Any]] = []

    async def publish_after_delay() -> None:
        await asyncio.sleep(0.01)
        await manager._publish("r-race", "run.completed", {"output": {"ok": True}})

    async def racing_list(run_id: str, *, after_seq: int = 0) -> list[dict[str, Any]]:
        if injected["done"]:
            return await orig_list(run_id, after_seq=after_seq)
        injected["done"] = True
        if mode == "in_history":
            await manager._publish(run_id, "node.completed", {"node_id": "during-history"})
            snapshot = await orig_list(run_id, after_seq=after_seq)
            pending_tasks.append(asyncio.create_task(publish_after_delay()))
            return snapshot
        snapshot = await orig_list(run_id, after_seq=after_seq)
        await manager._publish(run_id, "node.completed", {"node_id": "after-snapshot"})
        await manager._publish(run_id, "run.completed", {"output": {"ok": True}})
        return snapshot

    monkeypatch.setattr(storage, "list_events", racing_list)
    received: list[dict[str, Any]] = []
    try:
        async with aclosing(manager.stream_events("r-race", after_seq=0)) as stream:
            received = [item async for item in stream if item is not None]
        await asyncio.gather(*pending_tasks)
    finally:
        for task in pending_tasks:
            if not task.done():
                task.cancel()
    assert manager._subscribers == {}
    return received


@pytest.mark.parametrize("mode", ["in_history", "after_snapshot"])
async def test_r3_subscribe_before_replay_no_gap_loss_or_duplicate(
    mode: Literal["in_history", "after_snapshot"], monkeypatch: pytest.MonkeyPatch
) -> None:
    received = await _run_race_case(mode, monkeypatch)
    assert [int(e["seq"]) for e in received] == [1, 2, 3, 4, 5]
    assert len(received) == 5


async def test_concurrent_publish_and_append_event_seq_monotonic_no_duplicates() -> None:
    storage = InMemoryStorage()
    await storage.create_run(
        {
            "run_id": "r-conc",
            "thread_id": "t-conc",
            "workflow_id": "wf",
            "status": "running",
            "input_json": {},
            "output_json": None,
            "error": None,
            "node_states": {},
            "started_at": "2026-12-29T00:00:00+00:00",
            "finished_at": None,
        }
    )
    direct = await asyncio.gather(*(storage.append_event("r-conc", event_type="node.completed", ts="t", data={"i": i}) for i in range(30)))
    assert sorted(int(e["seq"]) for e in direct) == list(range(1, 31))

    manager = WorkflowRunManager(
        storage=storage,
        checkpointer=MemorySaver(),
        agent_registry=default_agent_registry(),
        tool_registry=default_tool_registry(),
        heartbeat_interval=0.05,
    )
    await storage.append_event("r-conc", event_type="run.started", ts="t", data={})
    await storage.update_run("r-conc", status="running")
    collected: list[dict[str, Any]] = []

    async def consume() -> None:
        async with aclosing(manager.stream_events("r-conc", after_seq=30)) as stream:
            async for item in stream:
                if item is None:
                    continue
                collected.append(item)
                if item["type"] == "run.completed":
                    break

    consumer = asyncio.create_task(consume())
    await asyncio.sleep(0.01)
    await asyncio.gather(*(manager._publish("r-conc", "node.completed", {"node_id": f"p{i}"}) for i in range(20)))
    await manager._publish("r-conc", "run.completed", {"output": {}})
    await asyncio.wait_for(consumer, timeout=2.0)
    assert [int(e["seq"]) for e in collected] == list(range(31, 53))
    all_stored = await storage.list_events("r-conc")
    assert [int(e["seq"]) for e in all_stored] == list(range(1, 53))


@pytest.mark.parametrize("bad", [0, -1, float("inf"), float("nan"), True, "30", 100000])
def test_run_timeout_and_node_timeout_invalid_values_rejected(bad: object) -> None:
    ir = copy.deepcopy(INVOICE_TEMPLATE_IR)
    ir["limits"]["run_timeout_seconds"] = bad
    report = validate_workflow(ir)
    assert report.valid is False
    assert any(i.code == "limits_invalid" and i.field_path == "limits.run_timeout_seconds" for i in report.issues)

    ir2 = copy.deepcopy(INVOICE_TEMPLATE_IR)
    ir2["nodes"][2]["config"]["timeout_seconds"] = bad
    report2 = validate_workflow(ir2)
    assert report2.valid is False
    assert any(i.code == "timeout_invalid" and i.node_id == "verify_invoice" for i in report2.issues)


@pytest.mark.parametrize("bad", [0, -1, 1.5, True, "20", 100000])
def test_max_node_executions_invalid_values_rejected(bad: object) -> None:
    ir = copy.deepcopy(INVOICE_TEMPLATE_IR)
    ir["limits"]["max_node_executions"] = bad
    report = validate_workflow(ir)
    assert report.valid is False
    assert any(i.code == "limits_invalid" and i.field_path == "limits.max_node_executions" for i in report.issues)


def test_runtime_node_timeout_seconds_enforced_and_worker_cancelled() -> None:
    finally_called = threading.Event()

    async def hanging_runner(_inputs: Mapping[str, Any]) -> dict[str, Any]:
        try:
            await asyncio.sleep(30)
        finally:
            finally_called.set()
        return {"verified": True}

    tools = ToolRegistry(
        [
            ToolDefinition(
                tool_id="invoice_verify",
                title="发票真伪查验",
                input_schema={"type": "object", "properties": {"invoice_no": {"type": "string"}}, "required": ["invoice_no"]},
                output_schema={"type": "object"},
                runner=hanging_runner,
            )
        ]
    )
    ir = copy.deepcopy(INVOICE_TEMPLATE_IR)
    ir["nodes"][2]["config"]["timeout_seconds"] = 0.1  # verify_invoice node
    started = time.monotonic()
    with TestClient(create_app(tool_registry=tools)) as client:
        run_id = client.post("/api/v1/workflows/invoice_minimal/runs", json={"ir": ir, "input": _SEED_INPUT}).json()["run_id"]
        detail = _wait_status(client, run_id, ("failed",), timeout=3.0)
        elapsed = time.monotonic() - started
        assert detail["status"] == "failed", detail
        assert "timeout_seconds" in detail["error"] or "超时" in detail["error"]
        assert detail["node_states"]["verify_invoice"]["status"] == "failed"
        events = _read_sse_events(client, run_id)
        assert any(e["type"] == "node.failed" and e["data"]["node_id"] == "verify_invoice" for e in events)
        assert events[-1]["type"] == "run.failed"
    assert elapsed < 2.0
    assert finally_called.wait(timeout=1.0)


def test_runtime_run_timeout_seconds_terminates_run_within_bound() -> None:
    cancelled_cleanly = threading.Event()

    async def slow_runner(_inputs: Mapping[str, Any]) -> dict[str, Any]:
        try:
            await asyncio.sleep(30)
        finally:
            cancelled_cleanly.set()
        return {"ok": True}

    tools = ToolRegistry(
        [
            ToolDefinition(
                tool_id="slow_tool",
                title="慢工具",
                input_schema={"type": "object"},
                output_schema={"type": "object"},
                runner=slow_runner,
                timeout_seconds=60.0,
            )
        ]
    )
    ir = {
        "schema_version": "1.0",
        "workflow_id": "run_timeout_wf",
        "input_schema": {"type": "object"},
        "nodes": [
            {"id": "start", "type": "start", "config": {}},
            {"id": "slow", "type": "tool", "config": {"tool_id": "slow_tool", "inputs": {}, "timeout_seconds": 60}},
            {"id": "end", "type": "end", "config": {"outputs": {}}},
        ],
        "edges": [
            {"id": "s_sl", "source": "start", "target": "slow"},
            {"id": "sl_e", "source": "slow", "target": "end"},
        ],
        "limits": {"run_timeout_seconds": 0.12, "max_node_executions": 20},
    }
    assert validate_workflow(ir, tool_registry=tools).valid is True
    started = time.monotonic()
    with TestClient(create_app(tool_registry=tools)) as client:
        run_id = client.post("/api/v1/workflows/run_timeout_wf/runs", json={"ir": ir, "input": {}}).json()["run_id"]
        detail = _wait_status(client, run_id, ("failed",), timeout=3.0)
        elapsed = time.monotonic() - started
        assert detail["status"] == "failed"
        assert "run_timeout_seconds" in detail["error"]
        events = _read_sse_events(client, run_id)
        assert events[-1]["type"] == "run.failed"
    assert elapsed < 2.0
    assert cancelled_cleanly.wait(timeout=1.0)


def test_runtime_max_node_executions_limits_node_starts() -> None:
    ir = copy.deepcopy(PARALLEL_INVOICE_TEMPLATE_IR)
    ir["limits"]["max_node_executions"] = 3
    with TestClient(create_app()) as client:
        run_id = client.post("/api/v1/workflows/invoice_parallel/runs", json={"ir": ir, "input": _SEED_INPUT}).json()["run_id"]
        detail = _wait_status(client, run_id, ("failed",), timeout=3.0)
        assert detail["status"] == "failed"
        assert "max_node_executions" in detail["error"]
        events = _read_sse_events(client, run_id)
        started_nodes = [e for e in events if e["type"] == "node.started"]
        assert len(started_nodes) <= 3
        assert events[-1]["type"] == "run.failed"


def test_cancel_running_run_converges_and_emits_run_cancelled_and_is_idempotent() -> None:
    tool_started = threading.Event()
    cancelled_cleanly = threading.Event()

    async def slow_forever(_inputs: Mapping[str, Any]) -> dict[str, Any]:
        tool_started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled_cleanly.set()
            raise
        return {"tag": "done"}

    tools = ToolRegistry(
        [
            ToolDefinition(
                tool_id="slow_forever",
                title="长耗时工具",
                input_schema={"type": "object"},
                output_schema={"type": "object"},
                runner=slow_forever,
                timeout_seconds=60.0,
            )
        ]
    )
    ir = _linear_tool_ir(4)
    for node in ir["nodes"]:
        if node["type"] == "tool":
            node["config"]["tool_id"] = "slow_forever"
            node["config"]["inputs"] = {}

    with TestClient(create_app(tool_registry=tools, sse_heartbeat_interval=0.05)) as client:
        run_id = client.post("/api/v1/workflows/x/runs", json={"ir": ir, "input": dict(_SEED_INPUT)}).json()["run_id"]
        assert tool_started.wait(timeout=3.0)

        live_events: list[dict[str, Any]] = []

        def watch_sse() -> None:
            with client.stream("GET", f"/api/v1/runs/{run_id}/stream") as resp:
                live_events.extend(_sse_envs_from_iter(resp.iter_lines()))

        watcher = threading.Thread(target=watch_sse, daemon=True)
        watcher.start()
        time.sleep(0.05)
        t0 = time.monotonic()
        cancelled = client.post(f"/api/v1/runs/{run_id}/cancel")
        t_resp = time.monotonic() - t0
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["status"] == "cancelled"
        t_status = time.monotonic() - t0
        assert t_resp < 1.5 and t_status < 5.0

        watcher.join(timeout=3.0)
        assert not watcher.is_alive(), "Live SSE did not close after run.cancelled"
        assert any(e["type"] == "run.cancelled" for e in live_events)
        assert cancelled_cleanly.wait(timeout=1.0)

        detail = client.get(f"/api/v1/runs/{run_id}").json()
        assert detail["status"] == "cancelled" and detail["finished_at"]
        assert all(v["status"] != "running" for v in detail["node_states"].values())

        replayed = _read_sse_events(client, run_id)
        assert [e["seq"] for e in replayed] == list(range(1, len(replayed) + 1))
        assert sum(1 for e in replayed if e["type"] == "run.cancelled") == 1

        again = client.post(f"/api/v1/runs/{run_id}/cancel")
        assert again.status_code == 200 and again.json().get("idempotent") is True
        after_again = _read_sse_events(client, run_id)
        assert sum(1 for e in after_again if e["type"] == "run.cancelled") == 1


def test_cancel_completed_failed_and_unknown_runs_status_codes() -> None:
    async def boom(_inputs: Mapping[str, Any]) -> dict[str, Any]:
        msg = "模拟工具崩溃"
        raise RuntimeError(msg)

    default_verify = default_tool_registry().get("invoice_verify")
    assert default_verify is not None
    tools = ToolRegistry(
        [
            default_verify,
            ToolDefinition(
                tool_id="boom_tool",
                title="崩溃工具",
                input_schema={"type": "object"},
                output_schema={"type": "object"},
                runner=boom,
            ),
        ]
    )
    fail_ir = copy.deepcopy(INVOICE_TEMPLATE_IR)
    fail_ir["nodes"][2]["config"] = {"tool_id": "boom_tool", "inputs": {}}
    with TestClient(create_app(tool_registry=tools)) as client:
        run_id = client.post("/api/v1/workflows/invoice_minimal/runs", json={"input": _SEED_INPUT}).json()["run_id"]
        _wait_status(client, run_id, ("succeeded",))
        assert client.post(f"/api/v1/runs/{run_id}/cancel").status_code == 409
        assert client.post("/api/v1/runs/does-not-exist/cancel").status_code == 404

        fail_id = client.post("/api/v1/workflows/invoice_minimal/runs", json={"ir": fail_ir, "input": _SEED_INPUT}).json()["run_id"]
        detail = _wait_status(client, fail_id, ("failed",))
        assert detail["status"] == "failed"
        assert client.post(f"/api/v1/runs/{fail_id}/cancel").status_code == 409


def test_cancel_pending_approval_voids_interrupt_and_resume_returns_409() -> None:
    storage = InMemoryStorage()
    with TestClient(create_app(storage=storage, sse_heartbeat_interval=0.05)) as client:
        run_id = client.post("/api/v1/workflows/invoice_approval/runs", json={"input": _SEED_INPUT}).json()["run_id"]
        detail = _wait_status(client, run_id, ("interrupted",))
        assert detail["status"] == "interrupted"
        pending = client.get("/api/v1/interrupts", params={"status": "pending", "run_id": run_id}).json()["interrupts"]
        assert len(pending) == 1
        iid = pending[0]["interrupt_id"]

        cancel = client.post(f"/api/v1/runs/{run_id}/cancel")
        assert cancel.status_code == 200 and cancel.json()["status"] == "cancelled"
        assert cancel.json()["cancelled_interrupts"] == 1

        assert client.get("/api/v1/interrupts", params={"status": "pending", "run_id": run_id}).json()["interrupts"] == []
        all_int = client.get("/api/v1/interrupts", params={"status": "all", "run_id": run_id}).json()["interrupts"]
        assert len(all_int) == 1 and all_int[0]["status"] == "cancelled"

        for req_id in ("req-after-cancel-1", "req-after-cancel-1"):
            resume = client.post(
                f"/api/v1/runs/{run_id}/interrupts/{iid}/resume",
                json={"decision": "approve", "comment": "尝试恢复", "request_id": req_id},
            )
            assert resume.status_code == 409

        events = _read_sse_events(client, run_id)
        assert sum(1 for e in events if e["type"] == "run.cancelled") == 1
        assert [e["seq"] for e in events] == list(range(1, len(events) + 1))


def test_cancel_during_active_resume_converges_cancelled_without_deadlock() -> None:
    after_tool_started = threading.Event()

    async def after_resume_runner(_inputs: Mapping[str, Any]) -> dict[str, Any]:
        after_tool_started.set()
        await asyncio.sleep(30)
        return {"ok": True}

    # Build approval IR whose approve branch goes through a slow tool before end.
    ir = copy.deepcopy(INVOICE_APPROVAL_TEMPLATE_IR)
    nodes = ir["nodes"]
    nodes.append(
        {
            "id": "slow_after",
            "type": "tool",
            "config": {"tool_id": "slow_after_tool", "inputs": {}, "timeout_seconds": 60},
        }
    )
    # Replace approved_summary -> end with approved_summary -> slow_after -> end; reject unchanged.
    ir["edges"] = [e for e in ir["edges"] if e["id"] != "edge_approved_end"]
    ir["edges"].append({"id": "app_slow", "source": "approved_summary", "target": "slow_after"})
    ir["edges"].append({"id": "slow_end", "source": "slow_after", "target": "end"})
    base_tool = default_tool_registry().get("invoice_verify")
    assert base_tool is not None
    tools = ToolRegistry(
        [
            base_tool,
            ToolDefinition(
                tool_id="slow_after_tool",
                title="审批后慢工具",
                input_schema={"type": "object"},
                output_schema={"type": "object"},
                runner=after_resume_runner,
            ),
        ]
    )
    with TestClient(create_app(tool_registry=tools)) as client:
        run_id = client.post("/api/v1/workflows/invoice_approval/runs", json={"ir": ir, "input": _SEED_INPUT}).json()["run_id"]
        _wait_status(client, run_id, ("interrupted",))
        iid = client.get("/api/v1/interrupts", params={"status": "pending", "run_id": run_id}).json()["interrupts"][0]["interrupt_id"]

        resume_result: list[int] = []

        def do_resume() -> None:
            r = client.post(f"/api/v1/runs/{run_id}/interrupts/{iid}/resume", json={"decision": "approve", "request_id": "req-race-cancel"})
            resume_result.append(r.status_code)

        rt = threading.Thread(target=do_resume, daemon=True)
        rt.start()
        assert after_tool_started.wait(timeout=5.0)
        cancel = client.post(f"/api/v1/runs/{run_id}/cancel")
        assert cancel.status_code == 200 and cancel.json()["status"] == "cancelled"
        rt.join(timeout=3.0)
        assert not rt.is_alive(), "Resume thread deadlocked on cancel"
        assert resume_result and resume_result[0] == 200

        detail = client.get(f"/api/v1/runs/{run_id}").json()
        assert detail["status"] == "cancelled"
        all_int = client.get("/api/v1/interrupts", params={"status": "all", "run_id": run_id}).json()["interrupts"]
        assert all(i["status"] == "cancelled" for i in all_int)
        events = _read_sse_events(client, run_id)
        assert sum(1 for e in events if e["type"] == "run.cancelled") == 1
