"""Regression tests for review fixes: plan ledger isolation, shielded usage settle, and terminal receipt locking."""

from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from contextlib import suppress
from typing import TYPE_CHECKING, Any, Self

import pytest
from fastapi.testclient import TestClient
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool
from langgraph.checkpoint.memory import MemorySaver

from workflow_platform.cross_track.guards import apply_cross_track_subagent_guards, runner_recursion_limit
from workflow_platform.cross_track.memory_bridge import CrossTrackMemoryBridge
from workflow_platform.cross_track.scene_ids import phase_scene_id, workflow_scene_id
from workflow_platform.executor.runner import TERMINAL_EVENT_TYPES, WorkflowRunManager
from workflow_platform.limits import CallLimitConfig
from workflow_platform.registry import AgentRegistry, AgentTemplate, ToolDefinition, ToolRegistry, default_agent_registry
from workflow_platform.server import create_app
from workflow_platform.storage import InMemoryStorage
from workflow_platform.storage.base import RunConflictError

if TYPE_CHECKING:
    from workflow_platform.dynamic.run_manager import DynamicRunManager
    from workflow_platform.storage.dynamic_assets import DynamicPlatformStore

_USAGE_10 = {"input_tokens": 5, "output_tokens": 5, "total_tokens": 10}


# ---------------------------------------------------------------------------
# Minor-2: subagent loops bounded by call-limit middleware, not outer recursion_limit
# ---------------------------------------------------------------------------


class _LoopModel(BaseChatModel):
    calls: int = 0

    @property
    def _llm_type(self) -> str:
        return "t21-loop-model"

    def bind_tools(self, tools: object, **kwargs: object) -> Self:
        return self

    def _generate(self, messages: list[Any], stop: list[str] | None = None, run_manager: object = None, **kwargs: object) -> ChatResult:
        del messages, stop, run_manager, kwargs
        self.calls += 1
        msg = AIMessage(content="", tool_calls=[{"name": "echo_tool", "args": {"q": "again"}, "id": f"c{self.calls}"}], usage_metadata=_USAGE_10)
        return ChatResult(generations=[ChatGeneration(message=msg)])


def test_subagent_loop_bounded_by_call_limit_not_outer_recursion_limit() -> None:
    limits = CallLimitConfig(model_run_limit=3, tool_run_limit=4, model_exit_behavior="error")
    assert runner_recursion_limit(limits) >= 120
    model = _LoopModel()

    @tool
    def echo_tool(q: str) -> str:
        """Echo tool."""
        return f"echo:{q}"

    subagents = [apply_cross_track_subagent_guards({"name": "looper", "description": "l", "model": model, "tools": [echo_tool]}, guard_limits=limits)]
    app = create_app(subagents=subagents)
    script = (
        'const meta = { name: "loop_cap_wf", phases: ["p1"] };\nphase("p1");\n'
        'const r = await task({ description: "loop forever", subagentType: "looper" });\nreturn r;\n'
    )
    with TestClient(app) as client:
        reg = client.post(
            "/api/v1/dynamic-workflows",
            json={"script": script, "owner": "t21", "risk": "low", "approved": True, "approval_required": False},
        )
        assert reg.status_code == 200, reg.text
        rid = client.post("/api/v1/dynamic-workflows/loop_cap_wf/runs", json={"input": {}, "require_launch_approval": False}).json()["run_id"]
        detail = _poll_http_status(client, rid, ("succeeded", "failed"))
        assert detail["status"] in ("succeeded", "failed"), detail
        assert 1 <= model.calls <= limits.model_run_limit + 1, f"model calls={model.calls} not bounded by run_limit={limits.model_run_limit}"


def _poll_http_status(client: TestClient, rid: str, wanted: tuple[str, ...], timeout: float = 8.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    detail: dict[str, Any] = {}
    while time.monotonic() < deadline:
        detail = client.get(f"/api/v1/runs/{rid}").json()
        if detail.get("status") in wanted:
            break
        time.sleep(0.03)
    return detail


# ---------------------------------------------------------------------------
# Minor-3: no plan-/phase-plan- placeholders in entries.json; real todos in replay
# ---------------------------------------------------------------------------


class _SimpleReadModel(BaseChatModel):
    @property
    def _llm_type(self) -> str:
        return "t21-simple"

    def bind_tools(self, tools: object, **kwargs: object) -> Self:
        return self

    def _generate(self, messages: list[Any], stop: list[str] | None = None, run_manager: object = None, **kwargs: object) -> ChatResult:
        names = [str(m.name) for m in messages if m.type == "tool"]
        msg = (
            AIMessage(content="done", usage_metadata=_USAGE_10)
            if "plain_read" in names
            else AIMessage(content="", tool_calls=[{"name": "plain_read", "args": {"q": "x"}, "id": "r1"}], usage_metadata=_USAGE_10)
        )
        return ChatResult(generations=[ChatGeneration(message=msg)])


def _fixed_agent_ir(wf_id: str) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "workflow_id": wf_id,
        "title": "无计划台账污染",
        "input_schema": {"type": "object", "properties": {"topic": {"type": "string"}}, "required": ["topic"]},
        "nodes": [
            {"id": "start", "type": "start", "config": {"title": "开始"}},
            {
                "id": "ai_step",
                "type": "agent",
                "config": {"title": "AI 节点", "agent_ref": "memo_agent", "inputs": {"topic": {"type": "ref", "content": ["start", "topic"]}}},
            },
            {"id": "end", "type": "end", "config": {"title": "结束", "outputs": {}}},
        ],
        "edges": [{"id": "e1", "source": "start", "target": "ai_step"}, {"id": "e2", "source": "ai_step", "target": "end"}],
    }


def test_scene_entries_not_polluted_by_plan_placeholders_across_runs() -> None:
    agents = AgentRegistry()
    agents.register(
        AgentTemplate(
            agent_ref="memo_agent",
            title="memo",
            input_schema={"type": "object", "properties": {"topic": {"type": "string"}}},
            output_schema={"type": "object"},
            runner=lambda inputs: {"text": f"ok:{inputs.get('topic')}"},
        )
    )

    @tool
    def plain_read(q: str) -> str:
        """Read tool."""
        return f"ok:{q}"

    ir = _fixed_agent_ir("wf_no_plan_pollution")
    subs = [{"name": "reader", "description": "r", "model": _SimpleReadModel(), "tools": [plain_read]}]
    dyn_name = "dyn_no_plan_pollution"
    dyn_script = (
        f'const meta = {{ name: "{dyn_name}", phases: ["p1"] }};\nphase("p1");\nreturn await task({{ description: "go", subagentType: "reader" }});\n'
    )
    app = create_app(agent_registry=agents, subagents=subs)
    with TestClient(app) as client:
        store = client.app.state.memory_bridge.store
        for idx in range(4):
            run_id = client.post(f"/api/v1/workflows/{ir['workflow_id']}/runs", json={"ir": ir, "input": {"topic": f"t{idx}"}}).json()["run_id"]
            detail = _poll_http_status(client, run_id, ("succeeded", "failed"))
            assert detail["status"] == "succeeded", detail
            flow_scene = workflow_scene_id(ir["workflow_id"])
            node_scene = str(detail["node_states"]["ai_step"]["playbook_scene_id"])
            assert client.get(f"/api/v1/scenes/{flow_scene}/runs/{run_id}/replay").json()["todos"]
            node_case = client.portal.call(store.areplay_plan, node_scene, run_id)
            assert node_case["todos"]
            flow_entries = client.portal.call(store.alist_entries, flow_scene)
            node_entries = client.portal.call(store.alist_entries, node_scene)
            assert [e["memory_id"] for e in flow_entries if e["memory_id"].startswith("plan-")] == []
            assert [e["memory_id"] for e in node_entries if e["memory_id"].startswith("plan-")] == []
            assert len(flow_entries) == 0 and len(node_entries) == 0, (flow_entries, node_entries)

        reg = client.post(
            "/api/v1/dynamic-workflows",
            json={"name": dyn_name, "script": dyn_script, "owner": "t21", "risk": "low", "approved": True, "approval_required": False},
        )
        assert reg.status_code == 200, reg.text
        for _ in range(3):
            rid = client.post(f"/api/v1/dynamic-workflows/{dyn_name}/runs", json={"input": {}, "require_launch_approval": False}).json()["run_id"]
            assert _poll_http_status(client, rid, ("succeeded", "failed"))["status"] == "succeeded"
            p_scene = phase_scene_id(dyn_name, "p1")
            case = client.portal.call(store.areplay_plan, p_scene, rid)
            assert case["todos"] and "reader" in json.dumps(case["todos"], ensure_ascii=False)
            p_entries = client.portal.call(store.alist_entries, p_scene)
            assert [e for e in p_entries if e["memory_id"].startswith("phase-plan-")] == [] and len(p_entries) == 0


# ---------------------------------------------------------------------------
# Minor-4: cancel waits for shielded final usage persistence before settle
# ---------------------------------------------------------------------------


def _slow_usage_subagents() -> list[dict[str, Any]]:
    @tool
    def work(q: str) -> str:
        """Work tool."""
        return f"ok:{q}"

    class _SlowUsageModel(BaseChatModel):
        @property
        def _llm_type(self) -> str:
            return "t21-slow-usage"

        def bind_tools(self, tools: object, **kwargs: object) -> Self:
            return self

        def _generate(self, messages: list[Any], stop: list[str] | None = None, run_manager: object = None, **kwargs: object) -> ChatResult:
            raise NotImplementedError

        async def _agenerate(self, messages: list[Any], stop: list[str] | None = None, run_manager: object = None, **kwargs: object) -> ChatResult:
            names = [str(m.name) for m in messages if m.type == "tool"]
            usage = {"input_tokens": 100, "output_tokens": 50, "total_tokens": 150}
            if "work" not in names:
                msg = AIMessage(
                    content="",
                    tool_calls=[{"name": "work", "args": {"q": "1"}, "id": "w1"}],
                    usage_metadata=usage,
                    response_metadata={"model_name": "slow-usage-model"},
                )
                return ChatResult(generations=[ChatGeneration(message=msg)])
            await asyncio.sleep(60)
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="never"))])

    return [{"name": "worker", "description": "w", "model": _SlowUsageModel(), "tools": [work]}]


def test_cancel_usage_write_slower_than_old_timeout_still_settles_last_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    subs = _slow_usage_subagents()
    name = "slow_usage_cancel_wf"
    script = (
        f'const meta = {{ name: "{name}", phases: ["p1"] }};\nphase("p1");\nreturn await task({{ description: "go", subagentType: "worker" }});\n'
    )
    app = create_app(subagents=subs, cost_per_1k_tokens=0.002)
    with TestClient(app) as client:
        reg = client.post(
            "/api/v1/dynamic-workflows",
            json={"script": script, "owner": "t21", "risk": "low", "approved": True, "approval_required": False},
        )
        assert reg.status_code == 200, reg.text
        rid = client.post(f"/api/v1/dynamic-workflows/{name}/runs", json={"input": {}, "require_launch_approval": False}).json()["run_id"]
        time.sleep(0.8)  # first model call (150 tokens) + work tool complete, second model call sleeping

        ds = client.app.state.dynamic_store
        orig_add_usage = ds.add_run_usage
        delay_started = threading.Event()

        async def slow_add_usage(*args: Any, **kwargs: Any) -> dict[str, Any]:
            delay_started.set()
            await asyncio.sleep(4.3)
            return await orig_add_usage(*args, **kwargs)

        monkeypatch.setattr(ds, "add_run_usage", slow_add_usage)
        t0 = time.monotonic()
        done = threading.Event()
        statuses: list[int] = []

        def _do_cancel() -> None:
            statuses.append(client.post(f"/api/v1/runs/{rid}/cancel").status_code)
            done.set()

        th = threading.Thread(target=_do_cancel, daemon=True)
        th.start()
        th.join(timeout=10.0)
        elapsed = time.monotonic() - t0
        assert done.is_set() and statuses == [200], f"cancel did not return 200 within 10s: done={done.is_set()}"
        assert elapsed < 8.0, f"cancel elapsed {elapsed:.2f}s >= 8s"

        detail = _poll_http_status(client, rid, ("cancelled",), timeout=5.0)
        assert detail["status"] == "cancelled", detail
        assert delay_started.is_set()
        root_cost = client.get(f"/api/v1/runs/{rid}/root-cost").json()
        assert root_cost["settled"] is True
        sse_text = client.get(f"/api/v1/runs/{rid}/stream?last_event_id=0").text
        events = [json.loads(line[6:]) for line in sse_text.splitlines() if line.startswith("data: ")]
        settled = [e for e in events if e["type"] == "cost.settled"]
        cancelled = [e for e in events if e["type"] == "run.cancelled"]
        assert len(settled) == 1 and len(cancelled) == 1, [e["type"] for e in events]
        sdata = settled[0]["data"]
        assert sdata["total_tokens"] == detail["total_tokens"] == root_cost["total_tokens"]
        assert detail["total_tokens"] >= 150, f"final usage tokens missing from settled total: {sdata}"
        assert sdata["cost_usd"] == pytest.approx(detail["cost_usd"]) == pytest.approx(root_cost["cost_usd"])


# ---------------------------------------------------------------------------
# Minor-5: terminal flow/phase receipts written atomically under `_run_lock` with status
# ---------------------------------------------------------------------------


def _race_tool_ir(tool_id: str, wf_id: str) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "workflow_id": wf_id,
        "title": "终态回执锁竞争",
        "nodes": [
            {"id": "start", "type": "start", "config": {"title": "开始"}},
            {"id": "step", "type": "tool", "config": {"tool_id": tool_id, "title": "步骤", "inputs": {}}, "timeout_seconds": 30.0},
            {"id": "end", "type": "end", "config": {"outputs": {"tag": {"type": "ref", "content": ["step", "tag"]}}}},
        ],
        "edges": [{"id": "e1", "source": "start", "target": "step"}, {"id": "e2", "source": "step", "target": "end"}],
    }


def _patch_flow_receipt_delays(
    bridge: CrossTrackMemoryBridge,
    delays: dict[str, float],
    entered: dict[str, asyncio.Event],
) -> None:
    orig = bridge.record_flow_receipt

    async def wrapped(
        *,
        run_id: str,
        workflow_id: str,
        outcome: str,
        todos: list[dict[str, Any]],
        evidence: list[str],
        tool_calls: list[dict[str, Any]] | None = None,
    ) -> str | None:
        run_status = next((item.split("=", 1)[1] for item in evidence if item.startswith("run_status=")), "")
        entered.setdefault(run_status, asyncio.Event()).set()

        async def _write_once() -> str:
            # Model an already-issued storage write that completes even if caller task is cancelled.
            await asyncio.sleep(delays.get(run_status, 0.01))
            return await orig(run_id=run_id, workflow_id=workflow_id, outcome=outcome, todos=todos, evidence=evidence, tool_calls=tool_calls)

        inner = asyncio.create_task(_write_once())
        with suppress(asyncio.CancelledError):
            await asyncio.shield(inner)
        return None

    bridge.record_flow_receipt = wrapped  # type: ignore[method-assign]


async def _assert_terminal_consistent(storage: InMemoryStorage, bridge: CrossTrackMemoryBridge, wf_id: str, run_id: str) -> None:
    run = await storage.get_run(run_id)
    assert run is not None
    status = str(run["status"])
    assert status in ("succeeded", "failed", "cancelled"), f"run never reached terminal status: {status}"
    events = await storage.list_events(run_id, after_seq=0)
    terminal_events = [e["type"] for e in events if e["type"] in TERMINAL_EVENT_TYPES]
    assert len(terminal_events) == 1, f"expected exactly 1 terminal SSE event, got {terminal_events}"
    ev_type = terminal_events[0]
    case = await bridge.store.areplay_plan(workflow_scene_id(wf_id), run_id)
    if status == "succeeded":
        assert ev_type == "run.completed" and case["outcome"] == "success" and "run_status=succeeded" in case["evidence"], (ev_type, case)
    elif status == "failed":
        assert ev_type == "run.failed" and case["outcome"] == "failure" and "run_status=failed" in case["evidence"], (ev_type, case)
    else:
        assert ev_type == "run.cancelled" and case["outcome"] == "failure" and "run_status=cancelled" in case["evidence"], (ev_type, case)


async def _cancel_after_receipt_entered(mgr: WorkflowRunManager, rid: str, ev: asyncio.Event) -> None:
    await asyncio.wait_for(ev.wait(), timeout=3.0)
    await asyncio.sleep(0.005)
    with suppress(RunConflictError):
        await mgr.cancel_run(rid)


async def _run_one_fixed_race(mode: str, win_delay: float, lose_delay: float) -> None:
    bridge = CrossTrackMemoryBridge.create_default()
    gate = asyncio.Event()
    tool_started = asyncio.Event()

    async def gated_runner(_inputs: dict[str, Any]) -> dict[str, Any]:
        tool_started.set()
        await gate.wait()
        if mode == "failure":
            msg = "intentional race failure"
            raise RuntimeError(msg)
        return {"tag": "ok"}

    storage = InMemoryStorage()
    mgr = WorkflowRunManager(
        storage=storage,
        checkpointer=MemorySaver(),
        agent_registry=default_agent_registry(),
        tool_registry=ToolRegistry(
            [
                ToolDefinition(
                    tool_id="race_tool", title="race_tool", input_schema={"type": "object"}, output_schema={"type": "object"}, runner=gated_runner
                )
            ]
        ),
        memory_bridge=bridge,
    )
    target_key = "succeeded" if mode == "success" else "failed"
    delays = {target_key: win_delay, "cancelled": lose_delay}
    other_key = "failed" if target_key == "succeeded" else "succeeded"
    delays[other_key] = lose_delay
    entered: dict[str, asyncio.Event] = {}
    _patch_flow_receipt_delays(bridge, delays, entered)
    wf_id = f"t21_race_{mode}_{uuid.uuid4().hex[:6]}"
    rid = (await mgr.start_run(_race_tool_ir("race_tool", wf_id), {}))["run_id"]
    try:
        for _ in range(200):
            if tool_started.is_set():
                break
            await asyncio.sleep(0.01)
        assert tool_started.is_set()
        ev = entered.setdefault(target_key, asyncio.Event())
        gate.set()
        cancel_task = asyncio.create_task(_cancel_after_receipt_entered(mgr, rid, ev))
        for _ in range(500):
            r = await storage.get_run(rid)
            if r and r.get("status") in ("succeeded", "failed", "cancelled"):
                break
            await asyncio.sleep(0.01)
        await asyncio.wait_for(cancel_task, timeout=6.0)
        await asyncio.sleep(0.35)  # allow any slow concurrent receipt writer to finish
        await _assert_terminal_consistent(storage, bridge, wf_id, rid)
    finally:
        await mgr.aclose()


@pytest.mark.parametrize("mode", ["success", "failure"])
@pytest.mark.parametrize(("win_delay", "lose_delay"), [(0.25, 0.02), (0.02, 0.25), (0.15, 0.15)])
async def test_fixed_terminal_receipt_race_never_inverts_status_and_flow_case(mode: str, win_delay: float, lose_delay: float) -> None:
    for _trial in range(3):
        await _run_one_fixed_race(mode, win_delay, lose_delay)


def _dyn_race_subagents() -> list[dict[str, Any]]:
    class _RaceModel(BaseChatModel):
        @property
        def _llm_type(self) -> str:
            return "t21-race-dyn"

        def bind_tools(self, tools: object, **kwargs: object) -> Self:
            return self

        def _generate(self, messages: list[Any], stop: list[str] | None = None, run_manager: object = None, **kwargs: object) -> ChatResult:
            raise NotImplementedError

        async def _agenerate(self, messages: list[Any], stop: list[str] | None = None, run_manager: object = None, **kwargs: object) -> ChatResult:
            await asyncio.sleep(0.03)
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="ok", usage_metadata=_USAGE_10))])

    return [{"name": "analyst", "description": "a", "model": _RaceModel(), "tools": []}]


def _dyn_receipt_wrappers(
    store: DynamicPlatformStore,
    bridge: CrossTrackMemoryBridge,
    fail_flow_entered: threading.Event,
    *,
    cancel_first: bool,
) -> tuple[Any, Any]:
    orig_receipt = store.arecord_run_receipt
    orig_flow = bridge.record_flow_receipt

    def _delay(*, is_cancel: bool) -> float:
        return 0.01 if cancel_first == is_cancel else 0.12

    async def slow_case(scene_id: str, run_id: str, outcome: str, **kw: Any) -> dict[str, Any] | None:
        ev = list(kw.get("evidence") or [])
        is_cancel = any("cancelled" in str(x) for x in ev)

        async def _write() -> dict[str, Any]:
            await asyncio.sleep(_delay(is_cancel=is_cancel))
            return await orig_receipt(scene_id, run_id, outcome, **kw)

        inner = asyncio.create_task(_write())
        with suppress(asyncio.CancelledError):
            await asyncio.shield(inner)
        return None

    async def slow_flow(*, run_id: str, outcome: str, evidence: list[str], **kw: Any) -> str | None:
        is_cancel = any("run_status=cancelled" in str(x) for x in evidence)
        if not is_cancel:
            fail_flow_entered.set()

        async def _write() -> str:
            await asyncio.sleep(_delay(is_cancel=is_cancel))
            return await orig_flow(run_id=run_id, outcome=outcome, evidence=evidence, **kw)

        inner = asyncio.create_task(_write())
        with suppress(asyncio.CancelledError):
            await asyncio.shield(inner)
        return None

    return slow_case, slow_flow


def _assert_dynamic_race_consistent(client: TestClient, asset_name: str, rid: str) -> None:
    status = client.get(f"/api/v1/runs/{rid}").json()["status"]
    assert status in ("failed", "cancelled")
    sse_text = client.get(f"/api/v1/runs/{rid}/stream?last_event_id=0").text
    events = [json.loads(line[6:]) for line in sse_text.splitlines() if line.startswith("data: ")]
    term = [e["type"] for e in events if e["type"] in TERMINAL_EVENT_TYPES]
    assert len(term) == 1
    f_case = client.get(f"/api/v1/scenes/{workflow_scene_id(asset_name)}/runs/{rid}/replay")
    p_case = client.get(f"/api/v1/scenes/{phase_scene_id(asset_name, 'p1')}/runs/{rid}/replay")
    assert f_case.status_code == 200, f_case.text
    f_body = f_case.json()
    if status == "cancelled":
        assert term == ["run.cancelled"] and f_body["outcome"] == "failure" and "run_status=cancelled" in f_body["evidence"]
        if p_case.status_code == 200:
            assert any("phase_status=cancelled" in e for e in p_case.json()["evidence"])
    else:
        assert term == ["run.failed"] and f_body["outcome"] == "failure" and "run_status=failed" in f_body["evidence"]
        if p_case.status_code == 200:
            assert not any("phase_status=cancelled" in e for e in p_case.json()["evidence"])


@pytest.mark.parametrize("trial_index", range(12))
def test_dynamic_phase_and_flow_receipts_match_terminal_under_fail_cancel_race(monkeypatch: pytest.MonkeyPatch, trial_index: int) -> None:
    name = f"dyn_fail_cancel_race_{trial_index}"
    app = create_app(subagents=_dyn_race_subagents())
    with TestClient(app) as client:
        store = client.app.state.memory_bridge.store
        bridge = client.app.state.memory_bridge
        fail_flow_entered = threading.Event()
        slow_case, slow_flow = _dyn_receipt_wrappers(store, bridge, fail_flow_entered, cancel_first=trial_index % 2 == 1)
        monkeypatch.setattr(store, "arecord_run_receipt", slow_case)
        monkeypatch.setattr(bridge, "record_flow_receipt", slow_flow)
        script = (
            f'const meta = {{ name: "{name}", phases: ["p1"] }};\nphase("p1");\n'
            'for (let i = 0; i < 3; i++) { await task({ description: "x", subagentType: "analyst" }); }\nreturn 1;\n'
        )
        reg = client.post(
            "/api/v1/dynamic-workflows",
            json={"script": script, "name": name, "owner": "t21", "risk": "low", "approved": True, "approval_required": False},
        )
        assert reg.status_code == 200, reg.text
        body = {"input": {}, "require_launch_approval": False, "budget": {"max_tasks": 1}}
        rid = client.post(f"/api/v1/dynamic-workflows/{name}/runs", json=body).json()["run_id"]
        if trial_index % 2 == 1:
            time.sleep(0.02)
        else:
            assert fail_flow_entered.wait(timeout=8.0)
        resp = client.post(f"/api/v1/runs/{rid}/cancel")
        assert resp.status_code in (200, 409), resp.text
        _poll_http_status(client, rid, ("failed", "cancelled"))
        time.sleep(0.35)
        _assert_dynamic_race_consistent(client, name, rid)


def test_dynamic_late_cancel_core_does_not_overwrite_failed_phase_receipt() -> None:
    """Scenario B: fail already committed `failed` + `run.failed`; late cancel must write 0 phase receipts."""

    class _HitlModel(BaseChatModel):
        @property
        def _llm_type(self) -> str:
            return "t21-hitl-b"

        def bind_tools(self, tools: object, **kwargs: object) -> Self:
            return self

        def _generate(self, messages: list[Any], stop: list[str] | None = None, run_manager: object = None, **kwargs: object) -> ChatResult:
            msg = AIMessage(content="", tool_calls=[{"name": "write_gate", "args": {"path": "a"}, "id": "w1"}], usage_metadata=_USAGE_10)
            return ChatResult(generations=[ChatGeneration(message=msg)])

    @tool
    def write_gate(path: str) -> str:
        """Gated write."""
        return f"wrote:{path}"

    subs = [{"name": "writer", "description": "w", "model": _HitlModel(), "tools": [write_gate], "interrupt_on": {"write_gate": True}}]
    name = "dyn_late_cancel_b"
    script = f'const meta = {{ name: "{name}", phases: ["p1"] }};\nphase("p1");\nreturn await task({{ description: "x", subagentType: "writer" }});\n'
    app = create_app(subagents=subs)
    with TestClient(app) as client:
        mgr: DynamicRunManager = client.app.state.dynamic_runner
        reg = client.post(
            "/api/v1/dynamic-workflows",
            json={"script": script, "name": name, "owner": "t21", "risk": "low", "approved": True, "approval_required": False},
        )
        assert reg.status_code == 200, reg.text
        rid = client.post(f"/api/v1/dynamic-workflows/{name}/runs", json={"input": {}, "require_launch_approval": False}).json()["run_id"]
        detail = _poll_http_status(client, rid, ("interrupted", "failed"))
        assert detail["status"] == "interrupted", detail
        ctx = mgr._contexts[rid]

        # Concurrent failure wins first: writes failed phase receipt and commits failed + run.failed.
        asyncio.run(mgr._mark_dynamic_failed(ctx, "concurrent failure before late cancel"))
        assert client.get(f"/api/v1/runs/{rid}").json()["status"] == "failed"
        p_scene = phase_scene_id(name, "p1")
        before = client.get(f"/api/v1/scenes/{p_scene}/runs/{rid}/replay").json()
        assert not any("phase_status=cancelled" in e for e in before["evidence"])

        # Late cancel attempt (e.g. cancel path racing in after status read): must be a no-op.
        client.portal.call(mgr._mark_cancelled_once, rid, ctx.node_states, "late cancel after fail")

        assert client.get(f"/api/v1/runs/{rid}").json()["status"] == "failed"
        after = client.get(f"/api/v1/scenes/{p_scene}/runs/{rid}/replay").json()
        assert not any("phase_status=cancelled" in e for e in after["evidence"]), after["evidence"]
        sse_text = client.get(f"/api/v1/runs/{rid}/stream?last_event_id=0").text
        types = [json.loads(line[6:])["type"] for line in sse_text.splitlines() if line.startswith("data: ")]
        assert types.count("run.failed") == 1 and types.count("run.cancelled") == 0
