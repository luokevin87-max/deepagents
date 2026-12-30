"""Deterministic terminal SSE/receipt atomicity tests under slow scene memory writes.

Uses public `memory_bridge.record_flow_receipt` and `SceneMemoryStore.arecord_run_receipt`
wrappers (no manager private method patching) plus a 30ms SSE heartbeat interval so
a >100ms slow receipt window reliably exposes premature SSE stream closure or
terminal event / receipt reordering on unfixed code.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from typing import TYPE_CHECKING, Any, Self

if TYPE_CHECKING:
    from workflow_platform.cross_track.memory_bridge import CrossTrackMemoryBridge

import pytest
from fastapi.testclient import TestClient
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool

from workflow_platform.cross_track.scene_ids import phase_scene_id, workflow_scene_id
from workflow_platform.registry import ToolDefinition, ToolRegistry
from workflow_platform.server import create_app


def _tool_ir(tool_id: str) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "workflow_id": "t21_term_sse_wf",
        "title": "终态 SSE 原子性",
        "nodes": [
            {"id": "start", "type": "start", "config": {"title": "开始"}},
            {"id": "step", "type": "tool", "config": {"tool_id": tool_id, "title": "步骤", "inputs": {}}, "timeout_seconds": 60.0},
            {"id": "end", "type": "end", "config": {"outputs": {"last": {"type": "ref", "content": ["step", "tag"]}}}},
        ],
        "edges": [{"id": "e1", "source": "start", "target": "step"}, {"id": "e2", "source": "step", "target": "end"}],
    }


def _patch_slow_flow_receipt(monkeypatch: pytest.MonkeyPatch, bridge: CrossTrackMemoryBridge, delay: float = 0.15) -> None:
    orig = bridge.record_flow_receipt

    async def slow_record(*args: Any, **kwargs: Any) -> str:
        await asyncio.sleep(delay)
        return await orig(*args, **kwargs)

    monkeypatch.setattr(bridge, "record_flow_receipt", slow_record)


def _patch_slow_case_receipt(monkeypatch: pytest.MonkeyPatch, bridge: CrossTrackMemoryBridge, delay: float = 0.1) -> None:
    orig = bridge.store.arecord_run_receipt

    async def slow_record(*args: Any, **kwargs: Any):
        await asyncio.sleep(delay)
        return await orig(*args, **kwargs)

    monkeypatch.setattr(bridge.store, "arecord_run_receipt", slow_record)


def _watch_live_sse(client: TestClient, run_id: str) -> tuple[list[dict[str, Any]], threading.Thread]:
    events: list[dict[str, Any]] = []

    def _watch() -> None:
        with client.stream("GET", f"/api/v1/runs/{run_id}/stream") as resp:
            assert resp.status_code == 200
            events.extend([json.loads(line[6:]) for line in resp.iter_lines() if line.startswith("data: ")])

    thread = threading.Thread(target=_watch, daemon=True)
    thread.start()
    return events, thread


def _finish_watch(events: list[dict[str, Any]], thread: threading.Thread) -> list[str]:
    thread.join(timeout=10.0)
    assert not thread.is_alive(), f"SSE stream did not close; events so far: {[e.get('type') for e in events]}"
    return [str(e.get("type")) for e in events]


def _assert_flow_replay(client: TestClient, wf_id: str, run_id: str, expected_run_status: str) -> dict[str, Any]:
    scene = workflow_scene_id(wf_id)
    resp = client.get(f"/api/v1/scenes/{scene}/runs/{run_id}/replay")
    assert resp.status_code == 200, f"flow replay 404 right after SSE close: {scene} {resp.text}"
    body = resp.json()
    assert f"run_status={expected_run_status}" in body["evidence"], body["evidence"]
    runs = client.get(f"/api/v1/scenes/{scene}/runs").json()["runs"]
    assert [r["run_id"] for r in runs].count(run_id) == 1
    return body


def _registry_with_runner(tool_id: str, runner) -> ToolRegistry:
    return ToolRegistry(
        [
            ToolDefinition(
                tool_id=tool_id,
                title=tool_id,
                input_schema={"type": "object", "properties": {}},
                output_schema={"type": "object", "properties": {"tag": {"type": "string"}}},
                runner=runner,
            )
        ]
    )


def test_fixed_cancel_live_sse_receives_run_cancelled_despite_slow_flow_receipt(monkeypatch: pytest.MonkeyPatch) -> None:
    started = threading.Event()

    async def slow_forever(_inputs: dict[str, Any]) -> dict[str, Any]:
        started.set()
        await asyncio.sleep(30)
        return {"tag": "done"}

    app = create_app(tool_registry=_registry_with_runner("t21_slow_cancel", slow_forever), sse_heartbeat_interval=0.03)
    with TestClient(app) as client:
        _patch_slow_flow_receipt(monkeypatch, client.app.state.memory_bridge, 0.15)
        run_id = client.post("/api/v1/workflows/t21_term_sse_wf/runs", json={"ir": _tool_ir("t21_slow_cancel"), "input": {}}).json()["run_id"]
        assert started.wait(timeout=5.0)
        events, thread = _watch_live_sse(client, run_id)
        time.sleep(0.15)
        resp = client.post(f"/api/v1/runs/{run_id}/cancel")
        assert resp.status_code == 200, resp.text
        types = _finish_watch(events, thread)
        assert types.count("run.cancelled") == 1, types
        assert types.count("run.completed") == 0 and types.count("run.failed") == 0
        assert client.get(f"/api/v1/runs/{run_id}").json()["status"] == "cancelled"
        _assert_flow_replay(client, "t21_term_sse_wf", run_id, "cancelled")


@pytest.mark.parametrize("mode", ["success", "failure"])
def test_fixed_success_and_failure_live_sse_match_terminal_status_and_receipts(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    gate = threading.Event()
    started = threading.Event()

    async def gated_tool(_inputs: dict[str, Any]) -> dict[str, Any]:
        started.set()
        await asyncio.to_thread(gate.wait, 10.0)
        if mode == "failure":
            msg = "intentional node failure"
            raise RuntimeError(msg)
        return {"tag": "ok"}

    app = create_app(tool_registry=_registry_with_runner("t21_gated_tool", gated_tool), sse_heartbeat_interval=0.03)
    with TestClient(app) as client:
        _patch_slow_flow_receipt(monkeypatch, client.app.state.memory_bridge, 0.15)
        run_id = client.post("/api/v1/workflows/t21_term_sse_wf/runs", json={"ir": _tool_ir("t21_gated_tool"), "input": {}}).json()["run_id"]
        assert started.wait(timeout=5.0)
        events, thread = _watch_live_sse(client, run_id)
        time.sleep(0.15)
        gate.set()
        thread.join(timeout=10.0)
        types = _finish_watch(events, thread)
        expected_event = "run.completed" if mode == "success" else "run.failed"
        expected_status = "succeeded" if mode == "success" else "failed"
        assert types.count(expected_event) == 1, types
        assert types.count("run.cancelled") == 0
        assert client.get(f"/api/v1/runs/{run_id}").json()["status"] == expected_status
        _assert_flow_replay(client, "t21_term_sse_wf", run_id, expected_status)


class _PhaseModel(BaseChatModel):
    def __init__(self, *, delay: float = 0.0) -> None:
        super().__init__(delay=delay)

    delay: float = 0.0

    @property
    def _llm_type(self) -> str:
        return "t21-phase-model"

    def bind_tools(self, tools: object, **kwargs: object) -> Self:
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs: object) -> ChatResult:
        if self.delay:
            time.sleep(self.delay)
        human = next((str(m.content) for m in reversed(messages) if m.type == "human"), "")
        names = [str(m.name) for m in messages if m.type == "tool"]
        if "step one" in human:
            msg = (
                AIMessage(content="p1 done")
                if "plain_read" in names
                else AIMessage(content="", tool_calls=[{"name": "plain_read", "args": {"q": "a"}, "id": "pr1"}])
            )
        elif "writer" in names:
            msg = AIMessage(content="p2 done")
        else:
            msg = AIMessage(content="", tool_calls=[{"name": "writer", "args": {"path": "y.txt"}, "id": "wr1"}])
        return ChatResult(generations=[ChatGeneration(message=msg)])


def test_dynamic_cancel_at_runtime_hitl_has_cost_phase_flow_receipts_when_sse_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    @tool
    def plain_read(q: str) -> str:
        """Non-HITL read tool for phase 1."""
        return f"ok:{q}"

    @tool
    def writer(path: str) -> str:
        """Gated write for phase 2."""
        return f"wrote:{path}"

    subagents = [
        {
            "name": "worker",
            "description": "w",
            "model": _PhaseModel(),
            "tools": [plain_read, writer],
            "interrupt_on": {"writer": True},
        }
    ]
    name = "t21_term_dyn_cancel2"
    script = (
        f'const meta = {{ name: "{name}", phases: ["准备", "执行"] }};\n'
        'phase("准备");\n'
        'const a = await task({ description: "step one read", subagentType: "worker" });\n'
        'phase("执行");\n'
        'const b = await task({ description: "step two write", subagentType: "worker" });\n'
        "return { a, b };\n"
    )
    app = create_app(subagents=subagents, sse_heartbeat_interval=0.03)
    with TestClient(app) as client:
        bridge = client.app.state.memory_bridge
        reg = client.post(
            "/api/v1/dynamic-workflows",
            json={"name": name, "script": script, "owner": "t21", "risk": "medium", "approved": True, "approval_required": False},
        )
        assert reg.status_code == 200, reg.text
        rid = client.post(f"/api/v1/dynamic-workflows/{name}/runs", json={"input": {}, "require_launch_approval": False}).json()["run_id"]
        deadline = time.monotonic() + 10.0
        detail: dict[str, Any] = {}
        while time.monotonic() < deadline:
            detail = client.get(f"/api/v1/runs/{rid}").json()
            if detail["status"] == "interrupted":
                break
            time.sleep(0.03)
        assert detail["status"] == "interrupted", detail

        _patch_slow_flow_receipt(monkeypatch, bridge, 0.15)
        _patch_slow_case_receipt(monkeypatch, bridge, 0.12)
        events, thread = _watch_live_sse(client, rid)
        time.sleep(0.15)
        assert client.post(f"/api/v1/runs/{rid}/cancel").status_code == 200
        types = _finish_watch(events, thread)
        assert types.count("run.cancelled") == 1 and types.count("cost.settled") == 1, types
        assert client.get(f"/api/v1/runs/{rid}").json()["status"] == "cancelled"
        for ph in ("准备", "执行"):
            scene = phase_scene_id(name, ph)
            r = client.get(f"/api/v1/scenes/{scene}/runs/{rid}/replay")
            assert r.status_code == 200, f"phase replay 404 immediately after SSE close for {ph}: {r.text}"
        exec_replay = client.get(f"/api/v1/scenes/{phase_scene_id(name, '执行')}/runs/{rid}/replay").json()
        assert any("phase_status=cancelled" in str(e) for e in exec_replay["evidence"]), exec_replay["evidence"]
        _assert_flow_replay(client, name, rid, "cancelled")


def test_dynamic_failure_live_sse_has_flow_and_phase_receipts_at_close(monkeypatch: pytest.MonkeyPatch) -> None:
    name = "t21_term_dyn_fail"

    class _PlainModel(BaseChatModel):
        @property
        def _llm_type(self) -> str:
            return "t21-plain-model"

        def bind_tools(self, tools: object, **kwargs: object) -> Self:
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs: object) -> ChatResult:
            time.sleep(0.2)
            return ChatResult(
                generations=[
                    ChatGeneration(message=AIMessage(content="ok", usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}))
                ]
            )

    subagents = [{"name": "analyst", "description": "a", "model": _PlainModel(), "tools": []}]
    script = (
        f'const meta = {{ name: "{name}", phases: ["执行"] }};\n'
        'phase("执行");\n'
        "for (let i = 0; i < 3; i++) { await task({ description: 'x', subagentType: 'analyst' }); }\n"
        "return 1;\n"
    )
    app = create_app(subagents=subagents, sse_heartbeat_interval=0.03)
    with TestClient(app) as client:
        bridge = client.app.state.memory_bridge
        _patch_slow_flow_receipt(monkeypatch, bridge, 0.15)
        _patch_slow_case_receipt(monkeypatch, bridge, 0.1)
        reg = client.post(
            "/api/v1/dynamic-workflows",
            json={"name": name, "script": script, "owner": "t21", "risk": "medium", "approved": True, "approval_required": False},
        )
        assert reg.status_code == 200, reg.text
        run = client.post(
            f"/api/v1/dynamic-workflows/{name}/runs",
            json={"input": {}, "require_launch_approval": False, "budget": {"max_tasks": 1}},
        )
        rid = run.json()["run_id"]
        events, thread = _watch_live_sse(client, rid)
        types = _finish_watch(events, thread)
        assert types.count("run.failed") == 1, types
        assert client.get(f"/api/v1/runs/{rid}").json()["status"] == "failed"
        _assert_flow_replay(client, name, rid, "failed")
        r = client.get(f"/api/v1/scenes/{phase_scene_id(name, '执行')}/runs/{rid}/replay")
        assert r.status_code == 200, r.text
