"""HITL serial hard runtime boundary (`max_subagent_concurrency=1`) + static UX guard tests.

The runtime tests intentionally monkeypatch `concurrent_hitl_issue` (in runner_graph,
run_manager and assets) to return `None` so the static precheck is disabled and only
the runtime hard serialization boundary is verified.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Self

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

import pytest
from fastapi.testclient import TestClient
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables.config import ensure_config
from langchain_core.tools import tool
from langgraph.checkpoint.memory import MemorySaver

import workflow_platform.dynamic.assets as assets_mod
import workflow_platform.dynamic.run_manager as run_manager_mod
import workflow_platform.dynamic.runner_graph as runner_graph_mod
from workflow_platform.cross_track.guards import quickjs_budget, tighten_budget
from workflow_platform.cross_track.hitl_guard import concurrent_hitl_issue
from workflow_platform.cross_track.memory_bridge import CrossTrackMemoryBridge
from workflow_platform.dynamic.graph_registry import GraphRegistry
from workflow_platform.dynamic.run_manager import DynamicRunManager
from workflow_platform.dynamic.runner_graph import _workflow_budget_for_roster, build_run_workflow_tool
from workflow_platform.limits import CallLimitConfig
from workflow_platform.registry import default_agent_registry, default_tool_registry
from workflow_platform.server import create_app
from workflow_platform.storage import InMemoryStorage
from workflow_platform.storage.base import InterruptConflictError, utc_now_iso
from workflow_platform.storage.dynamic_assets import DynamicPlatformStore

HITL_TYPES = ["analyst"]

BYPASS_SCRIPTS: dict[str, str] = {
    "alias": (
        'const f = task; const pA = f({description: "taskA", subagentType: "analyst"}); '
        'const pB = f({description: "taskB", subagentType: "analyst"}); return await Promise.all([pA, pB]);'
    ),
    "optional": (
        'const pA = task?.({description: "taskA", subagentType: "analyst"}); '
        'const pB = task?.({description: "taskB", subagentType: "analyst"}); return await Promise.all([pA, pB]);'
    ),
    "template": (
        'const pA = task({subagentType:"analyst", description:"taskA"}); const s = `${pA}`; '
        'const pB = task({subagentType:"analyst", description:"taskB"}); const t = `${pB}`; return await Promise.all([pA, pB]);'
    ),
    "map": (
        'const arr = ["taskA", "taskB"]; '
        'const rs = arr.map(async d => await task({description: d, subagentType: "analyst"})); return await Promise.all(rs);'
    ),
    "regex": (
        "const re = /'/; "
        "return await Promise.all([task({description: 'taskA', subagentType: 'analyst'}), task({description: 'taskB', subagentType: 'analyst'})]);"
    ),
    "mixed_literal_dynamic": (
        'const t = "analyst"; '
        'return await Promise.all([task({subagentType: "reader", description: "read-only r"}), '
        'task({subagentType: t, description: "taskA"}), task({subagentType: t, description: "taskB"})]);'
    ),
}


def _wrap_script(name: str, body: str) -> str:
    return f'const meta = {{ name: "{name}", description: "d", phases: ["p1"] }};\nphase("p1");\n{body}\n'


# ---------------------------------------------------------------------------
# Static precheck (UX filter) tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "script",
    [
        'const f = task; await Promise.all([f({subagentType:"analyst", description:"a"}), f({subagentType:"analyst", description:"b"})]);',
        'await task?.({subagentType: "analyst", description: "a"});',
        'const s = `${task({subagentType:"analyst", description:"a"})}`;',
        'const rs = arr.map(async d => await task({subagentType:"analyst", description:d})); await Promise.all(rs);',
        "const re = /'/; await Promise.all([task({subagentType:'analyst', description:'a'}), task({subagentType:'analyst', description:'b'})]);",
        "const re = /['\"]/g; await Promise.all([task({subagentType:'analyst', description:'a'}), task({subagentType:'analyst', description:'b'})]);",
        'const t = "analyst"; await Promise.all([task({subagentType: "reader", description: "r"}), task({subagentType: t, description: "b"})]);',
        'const t = "analyst"; const a = task({subagentType: t, description: "a"});',
        *BYPASS_SCRIPTS.values(),
    ],
)
def test_static_guard_catches_bypass_shapes(script: str) -> None:
    wrapped = script if "const meta" in script else f'const meta = {{ name: "wf", phases: ["p1"] }};\n{script}\n'
    assert concurrent_hitl_issue(wrapped, HITL_TYPES) is not None


def test_static_guard_no_false_positives() -> None:
    safe = [
        'const a = "Promise.all(task("; const one = await task({subagentType:"analyst", description:"x"});',
        '// task( Promise.all(task(\nconst one = await task({subagentType:"analyst", description:"x"});',
        '/* Promise.all(task( */ const one = await task({subagentType:"analyst", description:"x"});',
        'const s = `plain ${name} and ${obj.task} and ${items.length}`; const one = await task({subagentType:"analyst", description:"x"});',
        'function task() {} const x = obj.task(1); const one = await task({subagentType:"analyst", description:"x"});',
        'const one = await task({subagentType:"analyst", description:"x"}); const two = await task({subagentType:"analyst", description:"y"});',
        'await Promise.all([task({subagentType:"reader", description:"x"}), task({subagentType:"reader", description:"y"})]);',
        'const r = /a"b/; const one = await task({subagentType:"analyst", description:"x"});',
    ]
    for body in safe:
        script = f'const meta = {{ name: "wf_safe", phases: ["p1"] }};\nphase("p1");\n{body}\n'
        assert concurrent_hitl_issue(script, HITL_TYPES) is None, body


def test_registration_static_precheck_rejects_bypass_ux_scripts() -> None:
    app = create_app(subagents=_runtime_subagents())
    with TestClient(app) as client:
        for case, body in BYPASS_SCRIPTS.items():
            script = _wrap_script(f"reg_bypass_{case}", body)
            resp = client.post(
                "/api/v1/dynamic-workflows",
                json={"script": script, "name": f"reg_bypass_{case}", "owner": "t21", "risk": "high", "approved": True, "approval_required": False},
            )
            assert resp.status_code == 400, f"{case}: expected 400, got {resp.status_code} {resp.text}"
            assert "concurrent_hitl_task_unsupported" in resp.text


async def test_budget_helper_and_tool_envelope_force_serial_for_hitl_roster(monkeypatch: pytest.MonkeyPatch) -> None:
    tight = tighten_budget(None, {"max_subagent_concurrency": 32})
    capped = _workflow_budget_for_roster(None, {"max_subagent_concurrency": 32}, ["analyst"], HITL_TYPES)
    assert quickjs_budget(tight).get("max_subagent_concurrency") == 32
    assert quickjs_budget(capped)["max_subagent_concurrency"] == 1
    uncapped_roster = _workflow_budget_for_roster(None, {"max_subagent_concurrency": 8}, ["reader"], HITL_TYPES)
    assert quickjs_budget(uncapped_roster)["max_subagent_concurrency"] == 8

    captured: list[dict[str, Any]] = []

    async def fake_arun(_script: str, _rt: object, budget: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        captured.append(budget)
        return {"outcome": "success", "result": [], "error": None}

    monkeypatch.setattr(runner_graph_mod, "arun_workflow", fake_arun)
    # Disable static precheck so envelope budget assembly is tested independently.
    monkeypatch.setattr(runner_graph_mod, "concurrent_hitl_issue", lambda *_a, **_k: None)

    @dataclass
    class _RT:
        tools: list[Any] = field(default_factory=list)
        tool_call_id: str = "tc-1"
        config: dict[str, Any] = field(default_factory=lambda: {"configurable": {"thread_id": "budget-thread"}})
        state: dict[str, Any] = field(default_factory=lambda: {"skip_task_cache": True})
        stream_writer: Any = None

    tool_obj = build_run_workflow_tool(task_tool=None, registered_subagents=["analyst", "reader"], hitl_subagent_types=HITL_TYPES)
    coro = tool_obj.coroutine
    assert coro is not None
    for allowed, expected_conc in (("analyst", 1), ("reader", 32)):
        cmd = await coro(
            script='const meta = { name: "wf", phases: ["p1"] };\nreturn 1;\n',
            runtime=_RT(),  # type: ignore[arg-type]
            budget={"max_subagent_concurrency": 32},
            approved=True,
            allowed_subagents=[allowed],
        )
        assert cmd.update["workflow_result"]["outcome"] == "success"
        assert quickjs_budget(captured[-1])["max_subagent_concurrency"] == expected_conc


# ---------------------------------------------------------------------------
# Real runtime hard-boundary tests (static precheck disabled)
# ---------------------------------------------------------------------------

_THREAD_TRACKERS: dict[str, dict[str, Any]] = {}


def _thread_id() -> str:
    conf = ensure_config().get("configurable", {})
    return str(conf.get("thread_id") or "no-thread")


def _tracker() -> dict[str, Any]:
    return _THREAD_TRACKERS.setdefault(
        _thread_id(),
        {"active_model": 0, "peak_model": 0, "active_tool": 0, "peak_tool": 0, "effects": [], "model_calls": []},
    )


class _SerialProbeModel(BaseChatModel):
    @property
    def _llm_type(self) -> str:
        return "t21-serial-probe"

    def bind_tools(self, tools: object, **kwargs: object) -> Self:
        return self

    def _generate(self, messages: list[Any], stop: list[str] | None = None, run_manager: object = None, **kwargs: object) -> ChatResult:
        raise NotImplementedError

    async def _agenerate(self, messages: list[Any], stop: list[str] | None = None, run_manager: object = None, **kwargs: object) -> ChatResult:
        tr = _tracker()
        tr["active_model"] += 1
        tr["peak_model"] = max(tr["peak_model"], tr["active_model"])
        try:
            await asyncio.sleep(0.025)
            human = next((str(m.content) for m in reversed(messages) if m.type == "human"), "")
            tr["model_calls"].append(human)
            names = [str(m.name) for m in messages if m.type == "tool"]
            usage = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
            if "read-only" in human:
                msg = (
                    AIMessage(content="read done", usage_metadata=usage)
                    if "readonly_query" in names
                    else AIMessage(content="", tool_calls=[{"name": "readonly_query", "args": {"q": human}, "id": "q1"}], usage_metadata=usage)
                )
            elif "sensitive_write" not in names:
                msg = AIMessage(content="", tool_calls=[{"name": "sensitive_write", "args": {"path": human}, "id": "w1"}], usage_metadata=usage)
            else:
                wrote = [str(m.content) for m in messages if m.type == "tool" and str(m.content).startswith("wrote:")]
                msg = AIMessage(content=f"OUT[{human}]:{wrote}", usage_metadata=usage)
            return ChatResult(generations=[ChatGeneration(message=msg)])
        finally:
            tr["active_model"] -= 1


def _runtime_subagents() -> list[dict[str, Any]]:
    @tool
    async def sensitive_write(path: str) -> str:
        """Gated side-effect write."""
        tr = _tracker()
        tr["active_tool"] += 1
        tr["peak_tool"] = max(tr["peak_tool"], tr["active_tool"])
        try:
            await asyncio.sleep(0.01)
            tr["effects"].append(path)
            return f"wrote:{path}"
        finally:
            tr["active_tool"] -= 1

    @tool
    def readonly_query(q: str) -> str:
        """Read-only query."""
        return f"read:{q}"

    return [
        {
            "name": "analyst",
            "description": "HITL analyst",
            "model": _SerialProbeModel(),
            "tools": [sensitive_write, readonly_query],
            "interrupt_on": {"sensitive_write": {"allowed_decisions": ["approve", "reject"]}},
        },
        {"name": "reader", "description": "reader", "model": _SerialProbeModel(), "tools": [readonly_query]},
    ]


def _disable_static_precheck(monkeypatch: pytest.MonkeyPatch) -> None:
    # Deliberately disable the static precheck to verify the runtime hard gate alone.
    monkeypatch.setattr(runner_graph_mod, "concurrent_hitl_issue", lambda *_a, **_k: None)
    monkeypatch.setattr(run_manager_mod, "concurrent_hitl_issue", lambda *_a, **_k: None)
    monkeypatch.setattr(assets_mod, "concurrent_hitl_issue", lambda *_a, **_k: None)


async def _make_runtime_manager() -> tuple[DynamicRunManager, InMemoryStorage]:
    storage = InMemoryStorage()
    ds = DynamicPlatformStore(storage)
    m = DynamicRunManager(
        storage=storage,
        dynamic_store=ds,
        checkpointer=MemorySaver(),
        agent_registry=default_agent_registry(),
        tool_registry=default_tool_registry(),
        graph_registry=GraphRegistry(),
        subagents=_runtime_subagents(),
        memory_bridge=CrossTrackMemoryBridge.create_default(),
        guard_limits=CallLimitConfig(model_run_limit=8, tool_run_limit=8, model_exit_behavior="error"),
        no_progress_threshold=4,
    )
    return m, storage


async def _save_and_start(m: DynamicRunManager, storage: InMemoryStorage, script: str, roster: list[str]) -> tuple[str, str]:
    name = str(script.split('name: "', 1)[1].split('"', 1)[0])
    asset = {
        "name": name,
        "version": 1,
        "asset_id": f"{name}@v1",
        "sha256": uuid.uuid4().hex,
        "script": script,
        "meta": {"name": name, "phases": ["p1"]},
        "roster": roster,
        "owner": "t21",
        "risk": "high",
        "approval_required": False,
        "launch_approver_role": "dept_manager",
        "interrupt_approver_role": "finance_lead",
        "budget": None,
        "created_by": "test",
        "created_at": utc_now_iso(),
    }
    await m._dynamic_store.save_asset(asset)
    started = await m.start_dynamic_run(asset, {}, require_launch_approval=False, budget={"max_subagent_concurrency": 32})
    rid = str(started["run_id"])
    for _ in range(400):
        r = await storage.get_run(rid)
        if r and r.get("status") in ("interrupted", "succeeded", "failed", "cancelled"):
            return rid, str(r["thread_id"])
        await asyncio.sleep(0.02)
    r = await storage.get_run(rid)
    return rid, str((r or {}).get("thread_id") or "")


async def _wait_status(storage: InMemoryStorage, rid: str, wanted: tuple[str, ...]) -> dict[str, Any]:
    for _ in range(400):
        r = await storage.get_run(rid)
        if r and r.get("status") in wanted:
            return r
        await asyncio.sleep(0.02)
    return (await storage.get_run(rid)) or {}


@pytest.mark.parametrize("case", list(BYPASS_SCRIPTS))
async def test_runtime_serializes_six_bypass_scripts_without_static_precheck(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    _disable_static_precheck(monkeypatch)
    m, storage = await _make_runtime_manager()
    script = _wrap_script(f"bypass_{case}", BYPASS_SCRIPTS[case])
    try:
        rid, thread_id = await _save_and_start(m, storage, script, ["analyst", "reader"])
        seen_paths: list[str] = []
        for _round in range(5):
            r = await storage.get_run(rid)
            assert r is not None and r["status"] == "interrupted", r
            pend = await storage.list_interrupts(status="pending", run_id=rid)
            assert len(pend) == 1, f"round had concurrent pending interrupts: {len(pend)}"
            actions = pend[0]["payload"]["action_requests"]
            seen_paths.append(str(actions[0]["args"]["path"]))
            res = await m.resume_run(rid, pend[0]["interrupt_id"], decision="approve", comment="ok")
            if res["status"] != "interrupted":
                break
        final = await storage.get_run(rid)
        assert final is not None and final["status"] == "succeeded", final
        tr = _THREAD_TRACKERS[thread_id]
        assert tr["peak_model"] == 1, f"peak concurrent model executions = {tr['peak_model']}"
        assert tr["peak_tool"] == 1, f"peak concurrent tool executions = {tr['peak_tool']}"
        assert sorted(tr["effects"]) == ["taskA", "taskB"]
        await asyncio.sleep(0.15)
        assert tr["effects"].count("taskA") == 1 and tr["effects"].count("taskB") == 1
        assert await storage.list_interrupts(status="pending", run_id=rid) == []
        if case != "mixed_literal_dynamic":
            result = final["output_json"]["result"]
            assert result[0] == "OUT[taskA]:['wrote:taskA']" and result[1] == "OUT[taskB]:['wrote:taskB']"
    finally:
        await m.aclose()


@pytest.mark.parametrize("second_decision", ["approve", "reject"])
async def test_two_round_double_hitl_resume_maps_outputs_and_side_effects(monkeypatch: pytest.MonkeyPatch, second_decision: str) -> None:
    _disable_static_precheck(monkeypatch)
    m, storage = await _make_runtime_manager()
    script = _wrap_script("two_round_hitl", BYPASS_SCRIPTS["alias"])
    try:
        rid, thread_id = await _save_and_start(m, storage, script, ["analyst", "reader"])
        tr = _THREAD_TRACKERS[thread_id]
        # Round 1 pause: only taskA's HITL pending, taskB untouched.
        assert (await storage.get_run(rid))["status"] == "interrupted"  # type: ignore[index]
        pend1 = await storage.list_interrupts(status="pending", run_id=rid)
        assert len(pend1) == 1 and pend1[0]["payload"]["action_requests"][0]["args"]["path"] == "taskA"
        assert tr["effects"] == [] and "taskB" not in tr["model_calls"]

        # Approve taskA -> taskA side effect=1, then taskB first dispatch pauses at taskB HITL.
        r1 = await m.resume_run(rid, pend1[0]["interrupt_id"], decision="approve", comment="go")
        assert r1["status"] == "interrupted", r1
        pend2 = await storage.list_interrupts(status="pending", run_id=rid)
        assert len(pend2) == 1 and pend2[0]["payload"]["action_requests"][0]["args"]["path"] == "taskB"
        assert pend2[0]["interrupt_id"] != pend1[0]["interrupt_id"]
        assert tr["effects"] == ["taskA"]  # taskB HITL fires before its write executes

        # Approve/reject taskB -> taskB side effect = 1/0, run succeeds, outputs map 1-to-1.
        r2 = await m.resume_run(rid, pend2[0]["interrupt_id"], decision=second_decision, comment="go")
        assert r2["status"] == "succeeded", r2
        assert tr["effects"] == (["taskA", "taskB"] if second_decision == "approve" else ["taskA"])
        result = r2["output"]["result"]
        assert result[0] == "OUT[taskA]:['wrote:taskA']"
        expected_b = "OUT[taskB]:['wrote:taskB']" if second_decision == "approve" else "OUT[taskB]:[]"
        assert result[1] == expected_b
        assert tr["peak_model"] == 1 and tr["peak_tool"] == 1
        all_interrupts = await storage.list_interrupts(run_id=rid)
        assert sum(1 for i in all_interrupts if i["status"] == "pending") == 0
        assert tr["effects"].count("taskA") == 1
    finally:
        await m.aclose()


async def test_cancel_at_first_and_second_hitl_pause_leaves_no_pending_or_orphan_effects(monkeypatch: pytest.MonkeyPatch) -> None:
    _disable_static_precheck(monkeypatch)
    for cancel_stage in (1, 2):
        m, storage = await _make_runtime_manager()
        script = _wrap_script(f"cancel_stage_{cancel_stage}", BYPASS_SCRIPTS["alias"])
        try:
            rid, thread_id = await _save_and_start(m, storage, script, ["analyst", "reader"])
            tr = _THREAD_TRACKERS[thread_id]
            if cancel_stage == 2:
                pend = await storage.list_interrupts(status="pending", run_id=rid)
                r = await m.resume_run(rid, pend[0]["interrupt_id"], decision="approve")
                assert r["status"] == "interrupted"
                assert tr["effects"] == ["taskA"]
            detail = await m.cancel_run(rid)
            assert detail["status"] == "cancelled"
            assert await storage.list_interrupts(status="pending", run_id=rid) == []
            events = await storage.list_events(rid, after_seq=0)
            types = [e["type"] for e in events]
            assert types.count("run.cancelled") == 1 and types.count("cost.settled") == 1
            snapshot_effects = list(tr["effects"])
            await asyncio.sleep(0.2)
            assert (await storage.get_run(rid))["status"] == "cancelled"  # type: ignore[index]
            assert tr["effects"] == snapshot_effects
            all_ints = await storage.list_interrupts(run_id=rid)
            non_pending = [i["interrupt_id"] for i in all_ints if i["status"] != "pending"]
            if non_pending:
                with pytest.raises((InterruptConflictError, ValueError)):
                    await m.resume_run(rid, non_pending[0], decision="approve")
        finally:
            await m.aclose()


async def test_non_hitl_roster_promise_all_keeps_parallel_concurrency() -> None:
    m, storage = await _make_runtime_manager()
    body = (
        'const rs = await Promise.all([task({description: "read-only a", subagentType: "reader"}), '
        'task({description: "read-only b", subagentType: "reader"})]); return rs;'
    )
    script = _wrap_script("non_hitl_parallel", body)
    try:
        rid, thread_id = await _save_and_start(m, storage, script, ["reader"])
        r = await _wait_status(storage, rid, ("succeeded", "failed", "interrupted"))
        assert r["status"] == "succeeded", r
        assert _THREAD_TRACKERS[thread_id]["peak_model"] >= 2
    finally:
        await m.aclose()


async def test_uncapped_counterfactual_reaches_peak_concurrency_above_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """Counterfactual control: removing runtime concurrency=1 lets >1 subagents execute concurrently."""
    _disable_static_precheck(monkeypatch)
    orig_helper = runner_graph_mod._workflow_budget_for_roster

    def uncapped_budget(
        ceiling: Mapping[str, Any] | None, budget: Mapping[str, Any] | None, _allowed: Sequence[str], _hitl: Sequence[str]
    ) -> dict[str, Any]:
        merged = orig_helper(ceiling, budget, [], [])
        return {**merged, "max_subagent_concurrency": 16}

    monkeypatch.setattr(runner_graph_mod, "_workflow_budget_for_roster", uncapped_budget)
    m, storage = await _make_runtime_manager()
    script = _wrap_script("uncapped_proof", BYPASS_SCRIPTS["alias"])
    try:
        rid, thread_id = await _save_and_start(m, storage, script, ["analyst", "reader"])
        await _wait_status(storage, rid, ("interrupted", "succeeded", "failed"))
        tr = _THREAD_TRACKERS[thread_id]
        assert tr["peak_model"] >= 2, f"uncapped run did not overlap subagent model calls: {tr['peak_model']}"
        await m.cancel_run(rid)
    finally:
        await m.aclose()
