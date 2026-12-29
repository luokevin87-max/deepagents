"""Cross-track integration tests: 01 scene memory receipts/playbooks + 05 guardrails.

Covers Ticket 21 acceptance for both fixed (`workflow_id` + `node_id`) and dynamic
(`workflow_name` + `phase`) workflows:
- scene_id plans/receipts and playbook injection into embedded agents/subagents;
- call-limit and no-progress middleware injection for fixed model agents and all
  dynamic subagents, JS loop budgets (`max_tasks`/`max_wall_clock`), and token/cost
  budgets (`max_total_tokens`/`max_cost_usd`);
- dynamic nested `interrupt_on` approve/reject under guardrails with once-only
  side effects and active limits after resume.
"""

from __future__ import annotations

import copy
import time
from collections import Counter
from functools import partial
from typing import Self

import pytest
from deepagents import SceneMemoryStore
from deepagents.backends import StoreBackend
from deepagents.middleware import NoProgressMiddleware
from fastapi.testclient import TestClient
from langchain.agents.middleware.types import AgentMiddleware
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, SystemMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool
from langchain_quickjs import arun_workflow
from langgraph.checkpoint.memory import MemorySaver
from langgraph.store.memory import InMemoryStore

from workflow_platform.compiler import compile_workflow
from workflow_platform.cross_track.guards import (
    QUICKJS_BUDGET_KEYS,
    PlaybookFormat,
    apply_cross_track_subagent_guards,
    quickjs_budget,
    tighten_budget,
)
from workflow_platform.cross_track.memory_bridge import CrossTrackMemoryBridge
from workflow_platform.cross_track.scene_ids import node_scene_id, phase_scene_id, workflow_scene_id
from workflow_platform.ir.template_data import INVOICE_APPROVAL_TEMPLATE_IR
from workflow_platform.limits import CallLimitConfig
from workflow_platform.registry import AgentRegistry, AgentTemplate, default_agent_registry
from workflow_platform.server.app import create_app

# ---------------------------------------------------------------------------
# Shared deterministic fakes and helpers
# ---------------------------------------------------------------------------


def _msg_text(message: BaseMessage) -> str:
    content = message.content
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(str(block.get("text") or ""))
        elif isinstance(block, str):
            parts.append(block)
    return "\n".join(parts)


def _system_text(messages: list[BaseMessage]) -> str:
    return "\n".join(_msg_text(m) for m in messages if isinstance(m, SystemMessage))


def _usage_msg(content: str = "", tool_calls: list[dict] | None = None, tokens: int = 20) -> AIMessage:
    return AIMessage(
        content=content,
        tool_calls=tool_calls or [],
        usage_metadata={"input_tokens": max(1, tokens - 5), "output_tokens": 5, "total_tokens": tokens},
        response_metadata={"model_name": "fake-cross-track-model"},
    )


class _FnModel(BaseChatModel):
    """Fake chat model delegating generation to a Python callable."""

    fn: object = None

    def __init__(self, fn) -> None:
        super().__init__(fn=fn)

    @property
    def _llm_type(self) -> str:
        return "cross-track-fn-model"

    def bind_tools(self, tools: object, **kwargs: object) -> Self:
        del tools, kwargs
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs: object) -> ChatResult:
        del stop, run_manager, kwargs
        msg = self.fn(list(messages))
        return ChatResult(generations=[ChatGeneration(message=msg)])


async def _seed_playbook(store: SceneMemoryStore, scene_id: str, marker: str, fmt: PlaybookFormat = "sections") -> None:
    """Consolidate a deterministic playbook/index containing `marker` via public API."""
    await store.aconsolidate(
        scene_id,
        playbook_format=fmt,
        distiller=lambda _payload: {"steps": [marker]},
    )


def _make_store() -> SceneMemoryStore:
    return SceneMemoryStore(backend=StoreBackend(store=InMemoryStore(), namespace=lambda _rt: ("t21-scene-test",)))


def _wait_status(client: TestClient, run_id: str, wanted: str, timeout: float = 8.0) -> dict:
    deadline = time.monotonic() + timeout
    detail: dict = {}
    while time.monotonic() < deadline:
        detail = client.get(f"/api/v1/runs/{run_id}").json()
        if detail.get("status") == wanted:
            return detail
        if wanted != "failed" and detail.get("status") == "failed":
            pytest.fail(f"run failed unexpectedly: {detail.get('error')} detail={detail}")
        time.sleep(0.02)
    pytest.fail(f"run {run_id} did not reach {wanted}: {detail}")
    return detail


def _model_agent_ir(workflow_id: str, *, limits: dict | None = None, extra_config: dict | None = None) -> dict:
    cfg: dict = {
        "title": "受护栏 AI 节点",
        "agent_ref": "guarded_writer",
        "inputs": {"topic": {"type": "ref", "content": ["start", "topic"]}},
        "model_exit_behavior": "error",
    }
    if limits is not None:
        cfg["limits"] = limits
    if extra_config:
        cfg.update(extra_config)
    return {
        "schema_version": "1.0",
        "workflow_id": workflow_id,
        "title": "跨轨模型固定流程",
        "input_schema": {
            "type": "object",
            "properties": {"topic": {"type": "string"}},
            "required": ["topic"],
        },
        "output_schema": {"type": "object", "properties": {"text": {"type": "string"}}},
        "nodes": [
            {"id": "start", "type": "start", "config": {"title": "开始"}},
            {
                "id": "ai_step",
                "type": "agent",
                "config": cfg,
                "output_schema": {"type": "object", "properties": {"text": {"type": "string"}}},
            },
            {
                "id": "end",
                "type": "end",
                "config": {"title": "结束", "outputs": {"text": {"type": "ref", "content": ["ai_step", "text"]}}},
            },
        ],
        "edges": [
            {"id": "e1", "source": "start", "target": "ai_step"},
            {"id": "e2", "source": "ai_step", "target": "end"},
        ],
    }


def _publish_and_run_module(client: TestClient, ir: dict, input_data: dict) -> str:
    wf_id = ir["workflow_id"]
    saved = client.put(f"/api/v1/workflows/{wf_id}/draft", json={"draft_ir": ir})
    assert saved.status_code == 200, saved.text
    pub = client.post(f"/api/v1/workflows/{wf_id}/publish", json={"change_note": "t21"})
    assert pub.status_code == 200, pub.text
    started = client.post(f"/api/v1/modules/{wf_id}/runs", json={"input": input_data})
    assert started.status_code == 200, started.text
    return str(started.json()["run_id"])


def _register_dynamic(client: TestClient, script: str, **extra: object) -> dict:
    body = {"script": script, "owner": "cross-track", "risk": "medium", "approved": True, **extra}
    resp = client.post("/api/v1/dynamic-workflows", json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _dynamic_script(name: str, phases: tuple[str, ...] = ("准备", "执行")) -> str:
    first, second = phases
    return "\n".join(
        [
            f'const meta = {{ name: "{name}", description: "t21", phases: ["{first}", "{second}"] }};',
            f'phase("{first}");',
            'const a = await task({ description: "p1 job", subagentType: "analyst" });',
            f'phase("{second}");',
            'const b = await task({ description: "p2 job", subagentType: "analyst" });',
            "return { a, b };",
            "",
        ]
    )


# ---------------------------------------------------------------------------
# Pure mapping, budget tightening, and subagent spec helpers
# ---------------------------------------------------------------------------


def test_scene_ids_satisfy_validate_segment_and_budget_tightening() -> None:
    store = _make_store()
    samples = [
        node_scene_id("wf/销售", "节点..1"),
        workflow_scene_id("wf/销售"),
        phase_scene_id("报告流程", "起草与复核"),
        node_scene_id("x" * 300, "y" * 300),
    ]
    for scene_id in samples:
        # Public store segment validation accepts these scene_ids (no ValueError).
        assert store.list_runs(scene_id) == []
        assert len(scene_id) <= 200 and "/" not in scene_id
    assert phase_scene_id("报告流程", "起草与复核") == "phase:报告流程:起草与复核"
    assert node_scene_id("wf1", "n1") == "node:wf1:n1"

    tightened = tighten_budget(None, {"max_tasks": 5000, "max_wall_clock": 10.0, "max_total_tokens": 800, "max_cost_usd": 0.05})
    assert tightened["max_tasks"] == 200  # capped by platform ceiling 200, never widened
    assert tightened["max_wall_clock"] == 10.0
    assert tightened["max_total_tokens"] == 800
    tighter_again = tighten_budget(None, tightened, {"max_tasks": 3, "max_total_tokens": 1000})
    assert tighter_again["max_tasks"] == 3 and tighter_again["max_total_tokens"] == 800

    stripped = quickjs_budget({**tightened, "unknown_key": 5})
    assert "max_total_tokens" not in stripped and "max_cost_usd" not in stripped
    assert set(stripped) <= QUICKJS_BUDGET_KEYS

    for bad in (0, -1, True, float("nan"), float("inf"), "5"):
        with pytest.raises(ValueError, match="预算参数"):
            tighten_budget(None, {"max_tasks": bad})

    class _CustomMw(AgentMiddleware):
        pass

    custom = _CustomMw()
    spec = {"name": "s", "middleware": [custom], "interrupt_on": {"write": True}}
    limits = CallLimitConfig(model_run_limit=4, tool_run_limit=6)
    out1 = apply_cross_track_subagent_guards(
        spec,
        guard_limits=limits,
        extra_middleware=[NoProgressMiddleware(threshold=2, exit_behavior="error")],
    )
    out2 = apply_cross_track_subagent_guards(out1, guard_limits=limits)
    names = [m.name for m in out2["middleware"]]
    assert out2["interrupt_on"] == {"write": True} and custom in out2["middleware"]
    assert len(names) == len(set(names)) and len(out1["middleware"]) == len(out2["middleware"])


# ---------------------------------------------------------------------------
# Fixed workflows: playbook injection, receipts, replay API, guardrail limits
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("playbook_format", ["sections", "index"])
def test_fixed_model_agent_playbook_receipts_and_replay_api(playbook_format: PlaybookFormat) -> None:
    store = _make_store()
    marker = f"FIXED_PLAYBOOK_MARKER_{playbook_format}_991"
    wf_id = f"fixed_model_{playbook_format}"
    node_scene = node_scene_id(wf_id, "ai_step")
    system_prompts: list[str] = []

    def _respond(messages: list[BaseMessage]) -> AIMessage:
        system_prompts.append(_system_text(messages))
        return _usage_msg('{"text": "要素提取完成"}')

    registry = default_agent_registry()
    registry.register(
        AgentTemplate(
            agent_ref="guarded_writer",
            title="受护栏写入员",
            input_schema={"type": "object"},
            output_schema={"type": "object"},
            runner=lambda _inputs: {"unused": True},
            model=_FnModel(_respond),
        )
    )
    app = create_app(
        agent_registry=registry,
        scene_memory_store=store,
        playbook_format=playbook_format,
    )
    with TestClient(app) as client:
        client.portal.call(_seed_playbook, store, node_scene, marker, playbook_format)
        ir = _model_agent_ir(wf_id)
        run_id = _publish_and_run_module(client, ir, {"topic": "报销单"})
        detail = _wait_status(client, run_id, "succeeded")
        assert system_prompts and marker in system_prompts[0]
        assert detail["node_states"]["ai_step"]["playbook_injected"] is True
        assert detail["node_states"]["ai_step"]["playbook_scene_id"] == node_scene
        assert detail["flow_scene_id"] == workflow_scene_id(wf_id)

        # Node-level scene receipt + replay API (todos = replayable plan, idempotent by run_id).
        replay = client.get(f"/api/v1/scenes/{node_scene}/runs/{run_id}/replay")
        assert replay.status_code == 200, replay.text
        body = replay.json()
        assert body["outcome"] == "success" and len(body["todos"]) >= 1 and body["tool_calls"]
        runs_before = client.get(f"/api/v1/scenes/{node_scene}/runs").json()["runs"]
        assert [r["run_id"] for r in runs_before].count(run_id) == 1

        # Non-agent node receipts also exist; flow-level receipt has plan todos and is idempotent.
        flow_replay = client.get(f"/api/v1/scenes/{workflow_scene_id(wf_id)}/runs/{run_id}/replay")
        assert flow_replay.status_code == 200 and flow_replay.json()["todos"]
        flow_runs_1 = client.get(f"/api/v1/scenes/{workflow_scene_id(wf_id)}/runs").json()["runs"]
        client.portal.call(
            partial(
                store.arecord_run_receipt,
                workflow_scene_id(wf_id),
                run_id,
                "success",
                todos=flow_replay.json()["todos"],
            )
        )
        flow_runs_2 = client.get(f"/api/v1/scenes/{workflow_scene_id(wf_id)}/runs").json()["runs"]
        assert len(flow_runs_1) == len(flow_runs_2) == 1
        start_replay = client.get(f"/api/v1/scenes/{node_scene_id(wf_id, 'start')}/runs/{run_id}/replay")
        assert start_replay.status_code == 404

        # Scene isolation: a different scene_id does not receive this playbook.
        bundle = client.get(f"/api/v1/scenes/{node_scene}").json()
        assert marker in bundle["context"] and bundle["runs"]
        other_bundle = client.get(f"/api/v1/scenes/{node_scene_id(wf_id, 'other_node')}").json()
        assert marker not in other_bundle["context"]

        # Invalid scene_id returns 400 cleanly.
        assert client.get("/api/v1/scenes/bad%20").status_code == 400


def _make_loop_registry(mode: str, counters: Counter) -> AgentRegistry:
    @tool
    def lookup(q: str) -> str:
        """Lookup a topic string."""
        counters["tool"] += 1
        return f"found:{q}"

    def _respond(_messages: list[BaseMessage]) -> AIMessage:
        counters["model"] += 1
        if mode == "model_limit":
            return _usage_msg(tool_calls=[{"name": "lookup", "args": {"q": f"v{counters['model']}"}, "id": f"c{counters['model']}"}])
        if mode == "tool_limit":
            return _usage_msg(tool_calls=[{"name": "lookup", "args": {"q": f"v{counters['model']}"}, "id": f"c{counters['model']}"}])
        if mode == "no_progress":
            return _usage_msg(tool_calls=[{"name": "lookup", "args": {"q": "same"}, "id": f"same{counters['model']}"}])
        return _usage_msg('{"text": "ok"}')

    registry = default_agent_registry()
    registry.register(
        AgentTemplate(
            agent_ref="guarded_writer",
            title="循环护栏测试员",
            input_schema={"type": "object"},
            output_schema={"type": "object"},
            runner=lambda _inputs: {"unused": True},
            model=_FnModel(_respond),
            tools=(lookup,),
        )
    )
    return registry


@pytest.mark.parametrize(
    ("mode", "limits", "expected_part"),
    [
        ("model_limit", {"model_call_run_limit": 2, "tool_call_run_limit": 20}, "模型调用次数超限"),
        ("tool_limit", {"model_call_run_limit": 30, "tool_call_run_limit": 2}, "工具调用次数超限"),
        ("no_progress", {"model_call_run_limit": 30, "tool_call_run_limit": 30}, "无进展"),
    ],
)
def test_fixed_model_agent_guardrail_limits(mode: str, limits: dict, expected_part: str) -> None:
    counters: Counter[str] = Counter()
    registry = _make_loop_registry(mode, counters)
    wf_id = f"guard_{mode}_wf"
    app = create_app(agent_registry=registry)
    with TestClient(app) as client:
        ir = _model_agent_ir(wf_id, limits=limits, extra_config={"no_progress_threshold": 2} if mode == "no_progress" else None)
        run_id = _publish_and_run_module(client, ir, {"topic": "循环"})
        detail = _wait_status(client, run_id, "failed")
        assert expected_part in str(detail.get("error") or detail.get("node_states", {}).get("ai_step", {}).get("error", ""))
        # Receipts for failed nodes and flow failure are also persisted before run.failed.
        node_scene = node_scene_id(wf_id, "ai_step")
        replay = client.get(f"/api/v1/scenes/{node_scene}/runs/{run_id}/replay")
        assert replay.status_code == 200 and replay.json()["outcome"] == "failure"
    expected_exact = {
        "model_limit": (2, 2),
        "tool_limit": (3, 2),
        "no_progress": (2, 2),
    }[mode]
    assert (counters["model"], counters["tool"]) == expected_exact


def test_fixed_approval_module_chain_scene_receipts_and_resume_once() -> None:
    wf_id = "fixed_approval_cross_track"
    ir = copy.deepcopy(INVOICE_APPROVAL_TEMPLATE_IR)
    ir["workflow_id"] = wf_id
    ir["title"] = "发票审批跨轨验收"
    store = _make_store()
    app = create_app(scene_memory_store=store)
    with TestClient(app) as client:
        # Canvas/API draft save -> publish -> module call -> approval pause.
        run_id = _publish_and_run_module(client, ir, {"invoice_no": "INV-T21-1", "amount": 88000, "seller": "测试供应商"})
        detail = _wait_status(client, run_id, "interrupted")
        assert detail["node_states"]["extract_invoice"]["exec_count"] == 1

        # Completed upstream node receipts already exist while paused for approval.
        ext_scene = node_scene_id(wf_id, "extract_invoice")
        ext_replay = client.get(f"/api/v1/scenes/{ext_scene}/runs/{run_id}/replay")
        assert ext_replay.status_code == 200 and ext_replay.json()["todos"]

        pending = client.get(f"/api/v1/interrupts?status=pending&run_id={run_id}").json()["interrupts"]
        assert pending
        iid = pending[0]["interrupt_id"]
        resumed = client.post(
            f"/api/v1/runs/{run_id}/interrupts/{iid}/resume",
            json={"decision": "approve", "comment": "财务通过", "request_id": "t21-fixed-1"},
        )
        assert resumed.status_code == 200, resumed.text
        final = _wait_status(client, run_id, "succeeded")
        assert final["node_states"]["extract_invoice"]["exec_count"] == 1  # upstream not re-run on resume
        flow_runs = client.get(f"/api/v1/scenes/{workflow_scene_id(wf_id)}/runs").json()["runs"]
        assert len(flow_runs) == 1 and flow_runs[0]["outcome"] == "success"


# ---------------------------------------------------------------------------
# Dynamic workflows: phase playbooks/receipts, budgets, subagent guards, HITL
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("playbook_format", ["sections", "index"])
def test_dynamic_phase_playbook_injection_and_phase_flow_receipts(playbook_format: PlaybookFormat) -> None:
    store = _make_store()
    asset_name = f"dyn_pb_{playbook_format}"
    marker_p1 = f"PHASE_ONE_MARKER_{playbook_format}_111"
    marker_p2 = f"PHASE_TWO_MARKER_{playbook_format}_222"
    calls: list[tuple[str, str]] = []

    @tool
    def analyze(topic: str) -> str:
        """Analyze topic text."""
        return f"analyzed:{topic}"

    # Model calls analyze once per task, then returns final text on second model turn.
    def _child(messages: list[BaseMessage]) -> AIMessage:
        sys_text = _system_text(messages)
        tag = "p1" if marker_p1 in sys_text else "p2" if marker_p2 in sys_text else "none"
        calls.append((tag, sys_text))
        if not any(m.type == "tool" for m in messages):
            return _usage_msg(tool_calls=[{"name": "analyze", "args": {"topic": "t"}, "id": f"call_{len(calls)}"}])
        return _usage_msg(f"done {tag}", tokens=20)

    app = create_app(
        subagents=[{"name": "analyst", "description": "分析师", "model": _FnModel(_child), "tools": [analyze]}],
        scene_memory_store=store,
        playbook_format=playbook_format,
    )
    with TestClient(app) as client:
        client.portal.call(_seed_playbook, store, phase_scene_id(asset_name, "准备"), marker_p1, playbook_format)
        client.portal.call(_seed_playbook, store, phase_scene_id(asset_name, "执行"), marker_p2, playbook_format)
        asset = _register_dynamic(client, _dynamic_script(asset_name), name=asset_name, approval_required=False)
        run = client.post(f"/api/v1/dynamic-workflows/{asset['name']}/runs", json={"input": {}, "require_launch_approval": False})
        assert run.status_code == 200, run.text
        rid = run.json()["run_id"]
        detail = _wait_status(client, rid, "succeeded")
        assert detail["total_tokens"] > 0 and detail["cost_usd"] > 0

        tags = [tag for tag, _ in calls]
        assert "p1" in tags and "p2" in tags, f"expected both phase playbooks in subagent prompts, got {tags}"
        # Isolation: no single model call saw both phase markers.
        assert all(not (marker_p1 in s and marker_p2 in s) for _, s in calls)
        # The first task (phase 准备) injected p1, the second task (phase 执行) injected p2.
        assert tags[0] == "p1" and "p2" in tags[tags.index("p1") + 1 :]

        # Phase scene receipts and flow scene receipt persisted with todos/plans.
        for phase in ("准备", "执行"):
            scene_id = phase_scene_id(asset_name, phase)
            r = client.get(f"/api/v1/scenes/{scene_id}/runs/{rid}/replay")
            assert r.status_code == 200, r.text
            assert r.json()["outcome"] == "success" and r.json()["todos"]
        assert detail["flow_scene_id"] == workflow_scene_id(asset_name)
        events = client.get(f"/api/v1/runs/{rid}/stream?last_event_id=0")
        phase_completed = [line for line in events.text.splitlines() if line.startswith("data: ") and "phase.completed" in line]
        assert phase_completed


async def test_dynamic_budgets_max_tasks_max_wall_clock_and_token_budget() -> None:
    calls: Counter[str] = Counter()

    def _child(messages: list[BaseMessage]) -> AIMessage:
        del messages
        calls["model"] += 1
        return _usage_msg("chunk of analysis result", tokens=1000)

    # 2. max_wall_clock budget on pure JS infinite loop -> QuickJS aborts at loop budget.
    pure_script = 'const meta = { name: "budget_clock", phases: ["执行"] };\nphase("执行");\nwhile (true) {}\nreturn 1;\n'
    clock_budget = quickjs_budget(tighten_budget(None, {"max_wall_clock": 0.3, "max_tasks": 50}))
    t0 = time.monotonic()
    envelope = await arun_workflow(pure_script, None, clock_budget, expected_name="budget_clock")
    elapsed = time.monotonic() - t0
    assert envelope.get("outcome") == "error" and "max_wall_clock" in str(envelope.get("error"))
    assert elapsed < 10.0

    subagents = [{"name": "analyst", "description": "a", "model": _FnModel(_child), "tools": []}]
    app = create_app(subagents=subagents)
    with TestClient(app) as client:
        # 1. max_tasks loop budget (JS loop cap): 5 dispatches pass dry-run, runtime budget caps at 2.
        loop_script = (
            'const meta = { name: "budget_tasks", phases: ["执行"] };\n'
            'phase("执行");\n'
            "let n = 0;\n"
            "for (let i = 0; i < 5; i++) { await task({ description: 'x', subagentType: 'analyst' }); n += 1; }\n"
            "return n;\n"
        )
        _register_dynamic(client, loop_script, approval_required=False)
        r1 = client.post(
            "/api/v1/dynamic-workflows/budget_tasks/runs",
            json={"input": {}, "require_launch_approval": False, "budget": {"max_tasks": 2}},
        )
        assert r1.status_code == 200, r1.text
        d1 = _wait_status(client, r1.json()["run_id"], "failed")
        assert calls["model"] <= 4, f"max_tasks budget not bounding dispatches: {calls}"
        assert d1.get("error")

        # 3. max_total_tokens budget via BudgetGuardMiddleware on subagent model calls.
        tok_script = (
            'const meta = { name: "budget_tokens", phases: ["执行"] };\n'
            'phase("执行");\n'
            "let out = [];\n"
            "for (let i = 0; i < 20; i++) { out.push(await task({ description: 'x', subagentType: 'analyst' })); }\n"
            "return out;\n"
        )
        _register_dynamic(client, tok_script, approval_required=False)
        before_calls = calls["model"]
        r3 = client.post(
            "/api/v1/dynamic-workflows/budget_tokens/runs",
            json={"input": {}, "require_launch_approval": False, "budget": {"max_total_tokens": 1500}},
        )
        assert r3.status_code == 200, r3.text
        d3 = _wait_status(client, r3.json()["run_id"], "failed")
        assert calls["model"] - before_calls <= 5
        assert "max_total_tokens" in str(d3.get("error")) or "预算" in str(d3.get("error"))

        # 4. Invalid budget parameters are rejected at start with HTTP 400.
        r4 = client.post(
            "/api/v1/dynamic-workflows/budget_tasks/runs",
            json={"input": {}, "budget": {"max_tasks": -5}},
        )
        assert r4.status_code == 400


def test_dynamic_subagent_call_limit_and_no_progress_injection() -> None:
    counters: Counter[str] = Counter()

    @tool
    def ping(q: str) -> str:
        """Ping tool."""
        counters["ping"] += 1
        return f"pong:{q}"

    def _limit_model(_messages: list[BaseMessage]) -> AIMessage:
        counters["limit_model"] += 1
        return _usage_msg(tool_calls=[{"name": "ping", "args": {"q": f"v{counters['limit_model']}"}, "id": f"l{counters['limit_model']}"}])

    def _np_model(_messages: list[BaseMessage]) -> AIMessage:
        counters["np_model"] += 1
        return _usage_msg(tool_calls=[{"name": "ping", "args": {"q": "fixed"}, "id": f"n{counters['np_model']}"}])

    subagents = [
        {"name": "limited", "description": "limited", "model": _FnModel(_limit_model), "tools": [ping]},
        {"name": "stuck", "description": "stuck", "model": _FnModel(_np_model), "tools": [ping]},
    ]
    script = (
        'const meta = { name: "guard_sub", phases: ["执行"] };\n'
        'phase("执行");\n'
        "const kind = (input && input.kind) ? input.kind : 'limited';\n"
        "const r = await task({ description: 'go', subagentType: kind });\n"
        "return r;\n"
    )
    app = create_app(subagents=subagents, model_call_run_limit=4, tool_call_run_limit=6, no_progress_threshold=2)
    with TestClient(app) as client:
        _register_dynamic(client, script, name="guard_sub", approval_required=False)
        r1 = client.post(
            "/api/v1/dynamic-workflows/guard_sub/runs",
            json={"input": {"kind": "limited"}, "require_launch_approval": False},
        )
        d1 = _wait_status(client, r1.json()["run_id"], "failed")
        assert counters["limit_model"] == 4 and counters["ping"] == 4
        assert d1.get("error")

        r2 = client.post(
            "/api/v1/dynamic-workflows/guard_sub/runs",
            json={"input": {"kind": "stuck"}, "require_launch_approval": False},
        )
        d2 = _wait_status(client, r2.json()["run_id"], "failed")
        assert "No progress" in str(d2.get("error")) or "无进展" in str(d2.get("error")), d2.get("error")
        assert counters["limit_model"] == 4 and counters["np_model"] == 2


@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_dynamic_nested_interrupt_on_under_guards_and_playbook(decision: str) -> None:
    counters: Counter[str] = Counter()
    systems: list[str] = []
    store = _make_store()

    @tool
    def work(q: str) -> str:
        """Read-only lookup."""
        counters["work"] += 1
        return f"worked:{q}"

    @tool
    def sensitive_write(path: str) -> str:
        """Sensitive write requiring human approval."""
        counters["sensitive_write"] += 1
        return f"wrote:{path}"

    def _hitl_model(messages: list[BaseMessage]) -> AIMessage:
        systems.append(_system_text(messages))
        names = [str(m.name) for m in messages if m.type == "tool"]
        counters["model"] += 1
        if "work" not in names:
            msg = _usage_msg(tool_calls=[{"name": "work", "args": {"q": "x"}, "id": "call_work_1"}])
        elif "sensitive_write" not in names:
            msg = _usage_msg(tool_calls=[{"name": "sensitive_write", "args": {"path": "reports/out.txt"}, "id": "call_sens_1"}], tokens=28)
        else:
            msg = _usage_msg(content="child done", tokens=9)
        return msg

    subagents = [
        {
            "name": "analyst",
            "description": "analyst",
            "model": _FnModel(_hitl_model),
            "tools": [work, sensitive_write],
            "interrupt_on": {"sensitive_write": True},
        }
    ]
    asset_name = f"hitl_guard_{decision}"
    script = _dynamic_script(asset_name, ("起草", "交付")).replace(
        'const b = await task({ description: "p2 job", subagentType: "analyst" });',
        "const b = a;",
    )
    app = create_app(
        subagents=subagents,
        scene_memory_store=store,
        model_call_run_limit=6,
        tool_call_run_limit=6,
    )
    with TestClient(app) as client:
        client.portal.call(_seed_playbook, store, phase_scene_id(asset_name, "起草"), "HITL_PLAYBOOK_MARKER_555")
        asset = _register_dynamic(client, script, name=asset_name, approval_required=False)
        run = client.post(
            f"/api/v1/dynamic-workflows/{asset['name']}/runs",
            json={"input": {}, "require_launch_approval": False},
        )
        assert run.status_code == 200, run.text
        rid = run.json()["run_id"]
        _wait_status(client, rid, "interrupted")
        assert any("HITL_PLAYBOOK_MARKER_555" in s for s in systems)
        assert counters["work"] == 1 and counters["sensitive_write"] == 0

        pending = client.get(f"/api/v1/interrupts?status=pending&run_id={rid}").json()["interrupts"]
        assert len(pending) == 1 and pending[0]["payload"]["action_requests"][0]["name"] == "sensitive_write"
        iid = pending[0]["interrupt_id"]
        res = client.post(
            f"/api/v1/runs/{rid}/interrupts/{iid}/resume",
            json={"decision": decision, "comment": "t21 review", "request_id": f"hitl-{decision}"},
        )
        assert res.status_code == 200, res.text
        assert res.json()["status"] == "succeeded"

        # Upstream work and model loop not re-run from scratch; sensitive side effect at most once.
        assert counters["work"] == 1
        assert counters["sensitive_write"] == (1 if decision == "approve" else 0)
        assert counters["model"] <= 6

        # Idempotent replay and conflicting replay preserve exactly-once side effects.
        same = client.post(
            f"/api/v1/runs/{rid}/interrupts/{iid}/resume",
            json={"decision": decision, "request_id": f"hitl-{decision}"},
        ).json()
        assert same.get("idempotent") is True
        assert counters["sensitive_write"] == (1 if decision == "approve" else 0)

        # Phase and flow receipts present after resume completes.
        assert client.get(f"/api/v1/scenes/{phase_scene_id(asset_name, '起草')}/runs/{rid}/replay").status_code == 200
        assert client.get(f"/api/v1/scenes/{workflow_scene_id(asset_name)}/runs/{rid}/replay").status_code == 200


async def test_subgraph_inner_node_scene_receipts_and_limits() -> None:
    bridge = CrossTrackMemoryBridge.create_default()
    child_id = "child_inner_scene_wf"
    parent_id = "parent_mount_scene_wf"
    child_ir = {
        "schema_version": "1.0",
        "workflow_id": child_id,
        "title": "子流程",
        "nodes": [
            {"id": "start", "type": "start", "config": {"title": "开始"}},
            {
                "id": "inner_agent",
                "type": "agent",
                "config": {"title": "子代理节点", "agent_ref": "invoice_extractor", "inputs": {}},
            },
            {"id": "inner_end", "type": "end", "config": {"title": "结束", "outputs": {}}},
        ],
        "edges": [{"id": "ce", "source": "start", "target": "inner_agent"}, {"id": "ce2", "source": "inner_agent", "target": "inner_end"}],
    }
    # Use a fixture agent template whose runner accepts arbitrary dict inputs.
    agents = default_agent_registry()
    agents.register(
        AgentTemplate(
            agent_ref="sg_fixture",
            title="子流程代理",
            input_schema={"type": "object"},
            output_schema={"type": "object"},
            runner=lambda inputs: {"ok": True, "seen": dict(inputs)},
        )
    )
    child_ir["nodes"][1]["config"]["agent_ref"] = "sg_fixture"
    parent_ir = {
        "schema_version": "1.0",
        "workflow_id": parent_id,
        "title": "父流程",
        "nodes": [
            {"id": "start", "type": "start", "config": {"title": "开始"}},
            {
                "id": "sub1",
                "type": "subgraph",
                "config": {"title": "子流程挂载", "target_workflow_id": child_id, "target_version": 1, "input_mapping": {}},
            },
            {"id": "end", "type": "end", "config": {"title": "结束", "outputs": {}}},
        ],
        "edges": [
            {"id": "e1", "source": "start", "target": "sub1"},
            {"id": "e2", "source": "sub1", "target": "end"},
        ],
    }
    graph = compile_workflow(
        parent_ir,
        agent_registry=agents,
        subgraph_versions={child_id: {1: {"ir_snapshot": child_ir, "version": 1}}},
        node_hooks=bridge.node_hooks,
        run_id="subrun_t21_1",
        checkpointer=MemorySaver(),
    )
    await graph.ainvoke({"inputs": {}, "node_outputs": {}, "meta": {}, "result": {}}, config={"configurable": {"thread_id": "sub_t1"}})
    inner_replay = await bridge.store.areplay_plan(node_scene_id(child_id, "inner_agent"), "subrun_t21_1")
    assert inner_replay["todos"] and inner_replay["outcome"] == "success"
    mount_replay = await bridge.store.areplay_plan(node_scene_id(parent_id, "sub1"), "subrun_t21_1")
    assert mount_replay["todos"] and "sub1" in str(mount_replay["todos"])
    # start/end non-agent nodes do not write node receipts by default.
    for skip_scene in (node_scene_id(child_id, "inner_end"), node_scene_id(child_id, "start")):
        with pytest.raises(KeyError):
            await bridge.store.areplay_plan(skip_scene, "subrun_t21_1")
