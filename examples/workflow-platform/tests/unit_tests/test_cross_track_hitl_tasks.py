"""Dynamic HITL serial fallback, persistent task_cache, multi-action decisions, resume safety."""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Self

from fastapi.testclient import TestClient
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import StructuredTool, tool
from langchain_quickjs import arun_workflow, workflow_task_cache_key
from langgraph.checkpoint.memory import MemorySaver
from pydantic import BaseModel

from workflow_platform.cross_track.memory_bridge import CrossTrackMemoryBridge
from workflow_platform.cross_track.scene_ids import phase_scene_id
from workflow_platform.dynamic.assets import register_dynamic_asset
from workflow_platform.dynamic.graph_registry import GraphRegistry
from workflow_platform.dynamic.run_manager import DynamicRunManager
from workflow_platform.executor.runner import WorkflowRunManager
from workflow_platform.limits import CallLimitConfig
from workflow_platform.registry import default_agent_registry, default_tool_registry
from workflow_platform.server import create_app
from workflow_platform.storage import InMemoryStorage
from workflow_platform.storage.dynamic_assets import DynamicPlatformStore


class _Model(BaseChatModel):
    fn: object = None

    def __init__(self, fn) -> None:
        super().__init__(fn=fn)

    @property
    def _llm_type(self) -> str:
        return "t21-hitl-model"

    def bind_tools(self, tools: object, **kwargs: object) -> Self:
        del tools, kwargs
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs: object) -> ChatResult:
        del stop, run_manager, kwargs
        return ChatResult(generations=[ChatGeneration(message=self.fn(list(messages)))])


def _msg(content: str = "", tool_calls: list[dict] | None = None) -> AIMessage:
    return AIMessage(
        content=content,
        tool_calls=tool_calls or [],
        usage_metadata={"input_tokens": 15, "output_tokens": 5, "total_tokens": 20},
        response_metadata={"model_name": "hitl-test-model"},
    )


def _subagents(counters: Counter[str], *, hitl: bool = True, multi: bool = False) -> list[dict]:
    @tool
    def sensitive_write(path: str) -> str:
        """Side-effect write tool."""
        counters["write"] += 1
        return f"wrote:{path}"

    @tool
    def readonly_query(q: str) -> str:
        """Read-only query tool."""
        counters["read"] += 1
        return f"read:{q}"

    def _reply(messages: list[BaseMessage]) -> AIMessage:
        human_text = next((str(m.content) for m in reversed(messages) if m.type == "human"), "")
        tool_names = [str(m.name) for m in messages if m.type == "tool"]
        if "read-only" in human_text or not hitl:
            if "readonly_query" not in tool_names:
                return _msg(tool_calls=[{"name": "readonly_query", "args": {"q": "x"}, "id": "q1"}])
            return _msg("query done")
        if multi:
            if "sensitive_write" not in tool_names:
                return _msg(
                    tool_calls=[
                        {"name": "sensitive_write", "args": {"path": "a.txt"}, "id": "w_a"},
                        {"name": "sensitive_write", "args": {"path": "b.txt"}, "id": "w_b"},
                    ]
                )
            return _msg("multi write done")
        if "sensitive_write" not in tool_names:
            return _msg(tool_calls=[{"name": "sensitive_write", "args": {"path": "out.txt"}, "id": "w1"}])
        return _msg("write complete")

    spec: dict[str, Any] = {
        "name": "analyst",
        "description": "HITL analyst",
        "model": _Model(_reply),
        "tools": [sensitive_write, readonly_query],
    }
    if hitl:
        spec["interrupt_on"] = {"sensitive_write": {"allowed_decisions": ["approve", "reject"]}}
    return [spec]


def _hitl_script(name: str, body: str) -> str:
    return f'const meta = {{ name: "{name}", description: "t21 hitl", phases: ["执行"] }};\nphase("执行");\n{body}\n'


def _poll_detail(client: TestClient, run_id: str, statuses: tuple[str, ...], timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    detail: dict = {}
    while time.monotonic() < deadline:
        detail = client.get(f"/api/v1/runs/{run_id}").json()
        if detail["status"] in statuses:
            return detail
        time.sleep(0.03)
    return detail


def _register_body(script: str, name: str) -> dict[str, Any]:
    return {"script": script, "name": name, "owner": "t21", "risk": "high", "approved": True, "approval_required": False}


def test_concurrent_hitl_rejected_at_registration_with_zero_side_effects() -> None:
    counters: Counter[str] = Counter()
    app = create_app(subagents=_subagents(counters, hitl=True))
    conc_script = _hitl_script(
        "conc_hitl_bad",
        'await Promise.all([task({ description: "a", subagentType: "analyst" }), task({ description: "b", subagentType: "analyst" })]);',
    )
    var_task_script = _hitl_script(
        "var_task_bad",
        'const p = task({ description: "a", subagentType: "analyst" });\nconst r = await p;\nreturn r;',
    )
    with TestClient(app) as client:
        for script, name in ((conc_script, "conc_hitl_bad"), (var_task_script, "var_task_bad")):
            resp = client.post("/api/v1/dynamic-workflows", json=_register_body(script, name))
            assert resp.status_code == 400, resp.text
            assert "concurrent_hitl_task_unsupported" in str(resp.json()), resp.text
        assert counters["write"] == 0 and counters["read"] == 0

        safe_script = _hitl_script(
            "safe_text_mention",
            'const note = "Promise.all(task( in string is documented";\n'
            "// Promise.all([task(), task()]) in comment\n"
            'const one = await task({ description: "only one", subagentType: "analyst" });\n'
            "return [note, one];",
        )
        reg_ok = client.post("/api/v1/dynamic-workflows", json=_register_body(safe_script, "safe_text_mention"))
        assert reg_ok.status_code == 200, reg_ok.text


def test_concurrent_hitl_rejected_at_run_start_for_stored_asset() -> None:
    counters: Counter[str] = Counter()
    app = create_app(subagents=_subagents(counters, hitl=True))
    conc_script = _hitl_script(
        "legacy_conc_hitl",
        'await Promise.all([task({ description: "a", subagentType: "analyst" }), task({ description: "b", subagentType: "analyst" })]);',
    )
    legacy = {
        "name": "legacy_conc_hitl",
        "version": 1,
        "asset_id": "legacy@v1",
        "sha256": "legacyhash",
        "script": conc_script,
        "meta": {"name": "legacy_conc_hitl", "phases": ["执行"]},
        "roster": ["analyst"],
        "owner": "t21",
        "risk": "high",
        "approval_required": False,
        "launch_approver_role": "dept_manager",
        "interrupt_approver_role": "finance_lead",
        "budget": None,
        "created_by": "test",
        "created_at": "2026-12-29T00:00:00+00:00",
    }
    with TestClient(app) as client:
        store = client.app.state.dynamic_store
        client.portal.call(store.save_asset, legacy)
        start_resp = client.post("/api/v1/dynamic-workflows/legacy_conc_hitl/runs", json={"input": {}, "require_launch_approval": False})
        assert start_resp.status_code == 400, start_resp.text
        assert "concurrent_hitl_task_unsupported" in str(start_resp.json())
        assert counters["write"] == 0 and counters["read"] == 0


def test_non_hitl_subagent_promise_all_still_allowed() -> None:
    counters: Counter[str] = Counter()
    app = create_app(subagents=_subagents(counters, hitl=False))
    script = _hitl_script(
        "parallel_readonly",
        'const rs = await Promise.all([task({ description: "read-only a", subagentType: "analyst" }), '
        'task({ description: "read-only b", subagentType: "analyst" })]);\nreturn rs.length;',
    )
    with TestClient(app) as client:
        reg = client.post("/api/v1/dynamic-workflows", json=_register_body(script, "parallel_readonly"))
        assert reg.status_code == 200, reg.text
        run = client.post("/api/v1/dynamic-workflows/parallel_readonly/runs", json={"input": {}, "require_launch_approval": False})
        detail = _poll_detail(client, run.json()["run_id"], ("succeeded", "failed"))
        assert detail["status"] == "succeeded", detail
        assert counters["read"] == 2


def _make_direct_manager(
    *,
    storage: InMemoryStorage,
    dynamic_store: DynamicPlatformStore,
    checkpointer: MemorySaver,
    subagents: list[dict],
    bridge: CrossTrackMemoryBridge | None = None,
) -> DynamicRunManager:
    return DynamicRunManager(
        storage=storage,
        dynamic_store=dynamic_store,
        checkpointer=checkpointer,
        agent_registry=default_agent_registry(),
        tool_registry=default_tool_registry(),
        graph_registry=GraphRegistry(),
        subagents=subagents,
        memory_bridge=bridge or CrossTrackMemoryBridge.create_default(),
        guard_limits=CallLimitConfig(model_run_limit=8, tool_run_limit=8, model_exit_behavior="error"),
        no_progress_threshold=4,
    )


def _two_phase_subagents(counters: Counter[str], task1_model_calls: Counter[str]) -> list[dict]:
    @tool
    def record_work(step: str) -> str:
        """Counted side-effect step."""
        counters["step_one_tool"] += 1
        return f"recorded:{step}"

    @tool
    def sensitive_write(path: str) -> str:
        """Gated write."""
        counters["sensitive_write"] += 1
        return f"wrote:{path}"

    def _model(messages: list[BaseMessage]) -> AIMessage:
        human_text = next((str(m.content) for m in reversed(messages) if m.type == "human"), "")
        tool_names = [str(m.name) for m in messages if m.type == "tool"]
        if "step one" in human_text:
            task1_model_calls["n"] += 1
            if "record_work" not in tool_names:
                return _msg(tool_calls=[{"name": "record_work", "args": {"step": "one"}, "id": "t1w"}])
            return _msg("task one finished")
        if "sensitive_write" not in tool_names:
            return _msg(tool_calls=[{"name": "sensitive_write", "args": {"path": "cache.txt"}, "id": "t2w"}])
        return _msg("task two finished")

    return [
        {
            "name": "worker",
            "description": "worker",
            "model": _Model(_model),
            "tools": [record_work, sensitive_write],
            "interrupt_on": {"sensitive_write": True},
        }
    ]


async def test_phase1_task_cache_hit_across_resume_and_manager_rebuild() -> None:
    counters: Counter[str] = Counter()
    task1_model_calls: Counter[str] = Counter()
    subagents = _two_phase_subagents(counters, task1_model_calls)
    name = "cache_two_phase_rebuild"
    script = (
        f'const meta = {{ name: "{name}", description: "two phase cache", phases: ["准备", "执行"] }};\n'
        'phase("准备");\n'
        'const a = await task({ description: "step one job", subagentType: "worker" });\n'
        'phase("执行");\n'
        'const b = await task({ description: "step two job", subagentType: "worker" });\n'
        "return { a, b };\n"
    )
    storage = InMemoryStorage()
    dynamic_store = DynamicPlatformStore(storage)
    checkpointer = MemorySaver()
    shared_scene_store = CrossTrackMemoryBridge.create_default().store
    m1 = _make_direct_manager(
        storage=storage,
        dynamic_store=dynamic_store,
        checkpointer=checkpointer,
        subagents=subagents,
        bridge=CrossTrackMemoryBridge(shared_scene_store),
    )
    m2 = None
    try:
        asset = await register_dynamic_asset(
            dynamic_store,
            script=script,
            owner="t21",
            risk="high",
            allowed_subagents=["worker"],
            approved=True,
            approval_required=False,
        )
        started = await m1.start_dynamic_run(asset, {}, require_launch_approval=False)
        rid = started["run_id"]
        detail: dict = {}
        for _ in range(400):
            run = await storage.get_run(rid)
            detail = await m1.build_detail_payload(run or {})
            if detail["status"] in ("interrupted", "failed"):
                break
            await asyncio.sleep(0.02)
        assert detail["status"] == "interrupted", detail
        assert counters["step_one_tool"] == 1 and counters["sensitive_write"] == 0
        task1_calls_at_pause = task1_model_calls["n"]
        iid = str(detail["interrupt_id"])

        thread_id = str((await storage.get_run(rid))["thread_id"])
        assert len(await dynamic_store.load_task_cache(thread_id)) == 1

        m2 = _make_direct_manager(
            storage=storage,
            dynamic_store=dynamic_store,
            checkpointer=checkpointer,
            subagents=subagents,
            bridge=CrossTrackMemoryBridge(shared_scene_store),
        )
        resumed = await m2.resume_run(rid, iid, decision="approve", comment="go", actor_id="rev-cache")
        assert resumed["status"] == "succeeded", resumed
        assert resumed["output"]["result"] == {"a": "task one finished", "b": "task two finished"}
        assert counters["step_one_tool"] == 1 and task1_model_calls["n"] == task1_calls_at_pause
        assert counters["sensitive_write"] == 1
        for ph in ("准备", "执行"):
            case = await shared_scene_store.areplay_plan(phase_scene_id(name, ph), rid)
            assert case["todos"] and "worker" in str(case["todos"])
    finally:
        await m1.aclose()
        if m2 is not None:
            await m2.aclose()


async def test_persisted_task_cache_store_hits_arun_workflow_without_redispatch() -> None:
    class _Args(BaseModel):
        description: str
        subagent_type: str

    store = DynamicPlatformStore(InMemoryStorage())
    await store.init()
    invoke_log: list[str] = []

    def _call(description: str, subagent_type: str) -> str:
        invoke_log.append(description)
        del subagent_type
        return f"live:{description}"

    t_tool = StructuredTool.from_function(func=_call, name="task", description="t", args_schema=_Args)

    @dataclass
    class _Rt:
        tools: list = field(default_factory=lambda: [t_tool])
        tool_call_id: str = "tc-cache-1"
        config: dict = field(default_factory=lambda: {"configurable": {"thread_id": "fresh-t-cache"}})
        stream_writer: object = None

    script = (
        'const meta = { name: "fresh_cache_wf", phases: ["p1"] };\n'
        'phase("p1");\n'
        'const a = await task({ description: "a", subagentType: "w" });\n'
        'const b = await task({ description: "b", subagentType: "w" });\n'
        "return [a, b];\n"
    )

    async def _save(k: str, st: str | None, res: object) -> None:
        await store.save_task_cache_entry("thread-abc", k, st, res)

    r1 = await arun_workflow(script, _Rt(), expected_name="fresh_cache_wf", allowed_subagents=["w"], on_task_complete=_save)
    assert r1["outcome"] == "success" and r1["task_count"] == 2, r1
    loaded = await store.load_task_cache("thread-abc")
    assert len(loaded) == 2

    invoke_log.clear()
    r2 = await arun_workflow(
        script,
        _Rt(),
        expected_name="fresh_cache_wf",
        allowed_subagents=["w"],
        task_cache=loaded,
        on_task_complete=_save,
    )
    assert r2["outcome"] == "success" and r2["task_cache_hits"] == 2, r2
    assert invoke_log == []
    assert workflow_task_cache_key(0, {"description": "a", "subagentType": "w"}) in loaded


def test_multi_action_requests_approve_and_reject_decisions() -> None:
    for decision in ("approve", "reject"):
        counters: Counter[str] = Counter()
        subagents = _subagents(counters, hitl=True, multi=True)
        script = _hitl_script("multi_act_wf", 'const r = await task({ description: "write two", subagentType: "analyst" });\nreturn r;')
        app = create_app(subagents=subagents)
        with TestClient(app) as client:
            reg = client.post("/api/v1/dynamic-workflows", json=_register_body(script, "multi_act_wf"))
            assert reg.status_code == 200, reg.text
            started = client.post("/api/v1/dynamic-workflows/multi_act_wf/runs", json={"input": {}, "require_launch_approval": False})
            rid = started.json()["run_id"]
            detail = _poll_detail(client, rid, ("interrupted", "failed"))
            assert detail["status"] == "interrupted", detail
            pending = client.get(f"/api/v1/interrupts?status=pending&run_id={rid}").json()["interrupts"]
            assert len(pending) == 1 and len(pending[0]["payload"]["action_requests"]) == 2
            iid = pending[0]["interrupt_id"]
            res = client.post(f"/api/v1/runs/{rid}/interrupts/{iid}/resume", json={"decision": decision, "comment": "review"})
            assert res.status_code == 200 and res.json()["status"] == "succeeded", res.text
            assert counters["write"] == (2 if decision == "approve" else 0)


def test_invalid_review_configs_or_disallowed_decision_return_400_before_consuming() -> None:
    counters: Counter[str] = Counter()
    subagents = _subagents(counters, hitl=True, multi=True)
    script = _hitl_script("bad_dec_wf", 'const r = await task({ description: "write two", subagentType: "analyst" });\nreturn r;')
    app = create_app(subagents=subagents)
    with TestClient(app) as client:
        client.post("/api/v1/dynamic-workflows", json=_register_body(script, "bad_dec_wf"))
        rid = client.post("/api/v1/dynamic-workflows/bad_dec_wf/runs", json={"input": {}, "require_launch_approval": False}).json()["run_id"]
        detail = _poll_detail(client, rid, ("interrupted", "failed"))
        assert detail["status"] == "interrupted", detail
        iid = detail["interrupt_id"]
        storage = client.app.state.storage
        orig_get = storage.get_interrupt

        async def _corrupt_get(interrupt_id: str):
            rec = await orig_get(interrupt_id)
            if rec is not None and interrupt_id == iid:
                rec = {**rec, "payload": {**rec["payload"], "review_configs": [{"allowed_decisions": ["reject"]}]}}
            return rec

        storage.get_interrupt = _corrupt_get  # type: ignore[method-assign]
        try:
            resp = client.post(f"/api/v1/runs/{rid}/interrupts/{iid}/resume", json={"decision": "approve"})
        finally:
            storage.get_interrupt = orig_get  # type: ignore[method-assign]
        assert resp.status_code == 400, resp.text
        orig_rec = client.portal.call(orig_get, iid)
        assert orig_rec["status"] == "pending"
        assert client.get(f"/api/v1/runs/{rid}").json()["status"] == "interrupted"
        assert counters["write"] == 0


def test_resume_post_consume_failure_marks_failed_not_pending_retry() -> None:
    counters: Counter[str] = Counter()
    subagents = _subagents(counters, hitl=True)
    script = _hitl_script("post_consume_fail_wf", 'const r = await task({ description: "write", subagentType: "analyst" });\nreturn r;')
    app = create_app(subagents=subagents)
    with TestClient(app) as client:
        client.post("/api/v1/dynamic-workflows", json=_register_body(script, "post_consume_fail_wf"))
        rid = client.post("/api/v1/dynamic-workflows/post_consume_fail_wf/runs", json={"input": {}, "require_launch_approval": False}).json()[
            "run_id"
        ]
        detail = _poll_detail(client, rid, ("interrupted", "failed"))
        assert detail["status"] == "interrupted", detail
        iid = detail["interrupt_id"]
        manager = client.app.state.dynamic_runner

        async def _failing_drive(_ctx, _payload):
            msg = "simulated failure after consuming resume"
            raise RuntimeError(msg)

        manager._drive_graph = _failing_drive
        res = client.post(f"/api/v1/runs/{rid}/interrupts/{iid}/resume", json={"decision": "approve", "comment": "try"})
        assert res.status_code in (200, 409, 500)
        assert client.get(f"/api/v1/runs/{rid}").json()["status"] == "failed"
        assert client.get(f"/api/v1/interrupts?status=pending&run_id={rid}").json()["interrupts"] == []
        rec = client.portal.call(client.app.state.storage.get_interrupt, iid)
        assert rec is not None and rec["status"] != "pending"


async def test_resume_actor_id_forwarded_for_fixed_run_branch() -> None:
    storage = InMemoryStorage()
    await storage.create_run(
        {
            "run_id": "fixed-r1",
            "thread_id": "fixed-t1",
            "workflow_id": "wf-fixed-1",
            "status": "interrupted",
            "ir_snapshot": {"kind": "fixed", "workflow_id": "wf-fixed-1"},
            "input_json": {},
            "node_states": {},
            "version": None,
            "draft_revision": 1,
            "ir_sha256": "x",
            "created_at": "2026-12-29T00:00:00+00:00",
            "updated_at": "2026-12-29T00:00:00+00:00",
        }
    )
    m = _make_direct_manager(storage=storage, dynamic_store=DynamicPlatformStore(storage), checkpointer=MemorySaver(), subagents=[])
    captured: dict = {}

    async def _fake_super_resume(_self: object, run_id: str, interrupt_id: str, **kwargs: object):
        captured.update(kwargs)
        return {"run_id": run_id, "interrupt_id": interrupt_id}

    original = WorkflowRunManager.resume_run
    WorkflowRunManager.resume_run = _fake_super_resume  # type: ignore[method-assign]
    try:
        out = await m.resume_run("fixed-r1", "int-1", decision="approve", actor_id="fixed-actor-7")
    finally:
        WorkflowRunManager.resume_run = original  # type: ignore[method-assign]
    assert out["run_id"] == "fixed-r1"
    assert captured.get("actor_id") == "fixed-actor-7"
    await m.aclose()


async def test_budget_guard_seeds_usage_from_db_root_usage_on_rebuild() -> None:
    storage = InMemoryStorage()
    ds = DynamicPlatformStore(storage)
    m = _make_direct_manager(storage=storage, dynamic_store=ds, checkpointer=MemorySaver(), subagents=[])
    try:
        ds._run_meta["run-u1"] = {
            "run_id": "run-u1",
            "parent_run_id": None,
            "root_run_id": "root-u1",
            "asset_name": "a",
            "asset_version": 1,
            "asset_sha256": "s",
            "input_tokens": 500,
            "output_tokens": 100,
            "total_tokens": 600,
            "cost_usd": 0.012,
            "subagents": [],
        }
        tracker = m._trackers.register("thread-budget-seed", run_id="run-u1", budget={"max_total_tokens": 1000})
        ctx = SimpleNamespace(thread_id="thread-budget-seed", root_run_id="root-u1")
        await m._seed_tracker_usage(ctx)  # type: ignore[arg-type]
        assert tracker.used_tokens == 600 and tracker.cost_usd == 0.012
        assert tracker.token_limit == 1000
    finally:
        await m.aclose()
