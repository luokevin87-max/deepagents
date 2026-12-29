"""Unit tests for dynamic run launch approval, HITL replay, lineage, cost, and cancel."""

from __future__ import annotations

import asyncio
import json
import time
from collections import Counter
from typing import TYPE_CHECKING, Any, Self

import pytest
from fastapi.testclient import TestClient
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool

from workflow_platform.dynamic.assets import register_dynamic_asset
from workflow_platform.dynamic.run_service import DynamicRunService
from workflow_platform.server.app import create_app
from workflow_platform.storage.base import InterruptConflictError

if TYPE_CHECKING:
    from collections.abc import Sequence

    from langchain_core.callbacks import CallbackManagerForLLMRun
    from langchain_core.messages import BaseMessage

SIMPLE_SCRIPT = """const meta = { name: "simple_asset", description: "s", phases: ["准备", "执行"] };
phase("准备");
const r = await task({ description: "summarize", subagentType: "analyst" });
phase("执行");
return { answer: r };
"""

HITL_SCRIPT = """const meta = { name: "hitl_asset", description: "h", phases: ["准备", "执行"] };
phase("准备");
const r = await task({ description: "read then write", subagentType: "analyst" });
phase("执行");
return { done: true, result: r };
"""

LOOP_TASK_SCRIPT = """const meta = { name: "loop_task_asset", phases: ["执行"] };
phase("执行");
let r = {};
while (!r.ok) { r = await task({ description: "work", subagentType: "analyst" }); }
return r;
"""

PURE_LOOP_SCRIPT = """const meta = { name: "loop_pure_asset", phases: ["执行"] };
phase("执行");
while (true) {}
return 1;
"""


def _usage_msg(content: str = "", tool_calls: list[dict[str, Any]] | None = None, tokens: int = 15) -> AIMessage:
    return AIMessage(
        content=content,
        tool_calls=tool_calls or [],
        usage_metadata={"input_tokens": tokens - 5, "output_tokens": 5, "total_tokens": tokens},
        response_metadata={"model_name": "fake-child-model"},
    )


class _SimpleChildModel(BaseChatModel):
    def __init__(self, calls: Counter[str] | None = None) -> None:
        super().__init__()
        self._calls = calls if calls is not None else Counter()

    @property
    def _llm_type(self) -> str:
        return "simple-child"

    def bind_tools(self, tools: Sequence[object], **kwargs: object) -> Self:
        del tools, kwargs
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: object,
    ) -> ChatResult:
        del messages, stop, run_manager, kwargs
        self._calls["model"] += 1
        return ChatResult(generations=[ChatGeneration(message=_usage_msg(content="child analysis done", tokens=20))])


class _HitlChildModel(BaseChatModel):
    def __init__(self, calls: Counter[str]) -> None:
        super().__init__()
        self._calls = calls

    @property
    def _llm_type(self) -> str:
        return "hitl-child"

    def bind_tools(self, tools: Sequence[object], **kwargs: object) -> Self:
        del tools, kwargs
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: object,
    ) -> ChatResult:
        del stop, run_manager, kwargs
        names = [str(m.name) for m in messages if m.type == "tool"]
        self._calls[f"step_{len(names)}"] += 1
        if "work" not in names:
            msg = _usage_msg(tool_calls=[{"name": "work", "args": {"q": "x"}, "id": "call_work_1"}])
        elif "sensitive_write" not in names:
            msg = _usage_msg(tool_calls=[{"name": "sensitive_write", "args": {"path": "reports/out.txt"}, "id": "call_sens_1"}], tokens=28)
        else:
            msg = _usage_msg(content="child done", tokens=9)
        return ChatResult(generations=[ChatGeneration(message=msg)])


def _make_hitl_subagents(calls: Counter[str]) -> list[dict[str, Any]]:
    @tool
    def work(q: str) -> str:
        """Read-only lookup tool."""
        calls["work"] += 1
        return f"worked:{q}"

    @tool
    def sensitive_write(path: str) -> str:
        """Sensitive write tool requiring approval."""
        calls["sensitive_write"] += 1
        return f"wrote:{path}"

    model = _HitlChildModel(calls)
    return [
        {
            "name": "analyst",
            "description": "data analyst subagent",
            "model": model,
            "tools": [work, sensitive_write],
            "interrupt_on": {"sensitive_write": True},
        }
    ]


def _register(client: TestClient, script: str = SIMPLE_SCRIPT, **extra: Any) -> dict[str, Any]:
    body = {"script": script, "owner": "platform", "risk": "medium", "approved": True, **extra}
    resp = client.post("/api/v1/dynamic-workflows", json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _sse_replay(client: TestClient, run_id: str) -> list[dict[str, Any]]:
    with client.stream("GET", f"/api/v1/runs/{run_id}/stream?last_event_id=0") as resp:
        assert resp.status_code == 200
        return [json.loads(line[len("data: ") :]) for line in resp.iter_lines() if line.startswith("data: ")]


def _wait_http_status(client: TestClient, run_id: str, wanted: str, timeout: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    detail: dict[str, Any] = {}
    while time.monotonic() < deadline:
        detail = client.get(f"/api/v1/runs/{run_id}").json()
        if detail.get("status") == wanted:
            return detail
        if detail.get("status") in ("failed", "cancelled"):
            pytest.fail(f"unexpected run status {detail.get('status')}: {detail}")
        time.sleep(0.02)
    pytest.fail(f"run did not reach {wanted}: {detail}")


def test_launch_approval_lifecycle_and_permissions() -> None:
    calls: Counter[str] = Counter()
    subagents = [{"name": "analyst", "description": "a", "model": _SimpleChildModel(calls), "tools": []}]
    app = create_app(subagents=subagents)
    with TestClient(app) as client:
        asset = _register(client, approval_required=True)
        name = asset["name"]
        run = client.post(f"/api/v1/dynamic-workflows/{name}/runs", json={"input": {"k": "v"}}).json()
        rid = run["run_id"]
        assert run["status"] == "interrupted"
        assert run["root_run_id"] == rid and run["parent_run_id"] is None
        assert run["cost_usd"] == 0.0 and run["total_tokens"] == 0
        assert calls["model"] == 0

        pending = client.get(f"/api/v1/interrupts?status=pending&run_id={rid}").json()["interrupts"]
        assert len(pending) == 1
        launch_int = pending[0]
        assert launch_int["node_id"] == "workflow_launch"
        assert launch_int["approver_role"] == "dept_manager"
        assert launch_int["title"] == f"动态工作流启动审批:{name}"
        assert launch_int["payload"]["approval_kind"] == "workflow_launch"
        assert launch_int["payload"]["langgraph_interrupt_id"] is None

        # SSE interrupt envelope was published before any run.started.
        events = client.portal.call(app.state.storage.list_events, rid)
        types = [e["type"] for e in events]
        assert "interrupt" in types and "run.started" not in types

        # Reject launch -> cancelled, error prefix, zero dispatches, single terminal event.
        rej = client.post(
            f"/api/v1/runs/{rid}/interrupts/{launch_int['interrupt_id']}/resume",
            json={"decision": "reject", "comment": "budget cut", "request_id": "rej-1"},
        )
        assert rej.status_code == 200
        assert rej.json()["status"] == "cancelled"
        assert rej.json()["error"].startswith("启动审批已驳回")
        assert calls["model"] == 0
        evs = _sse_replay(client, rid)
        ev_types = [e["type"] for e in evs]
        assert ev_types.count("run.cancelled") == 1
        assert ev_types.count("cost.settled") == 1
        assert ev_types.index("cost.settled") < ev_types.index("run.cancelled")
        after_cancel = client.post(
            f"/api/v1/runs/{rid}/interrupts/{launch_int['interrupt_id']}/resume",
            json={"decision": "approve", "request_id": "after-cancel"},
        )
        assert after_cancel.status_code == 409


def test_launch_approve_override_permission_and_version_pin() -> None:
    calls: Counter[str] = Counter()
    subagents = [{"name": "analyst", "description": "a", "model": _SimpleChildModel(calls), "tools": []}]
    app = create_app(subagents=subagents)
    with TestClient(app) as client:
        asset = _register(client, approval_required=True)
        name = asset["name"]
        # Approve launch drives synchronously to terminal; replay with same request_id is idempotent.
        run2 = client.post(f"/api/v1/dynamic-workflows/{name}/runs", json={"input": {}}).json()
        iid2 = run2["interrupt_id"]
        app1 = client.post(
            f"/api/v1/runs/{run2['run_id']}/interrupts/{iid2}/resume",
            json={"decision": "approve", "request_id": "launch-ok"},
        )
        assert app1.status_code == 200 and app1.json()["status"] == "succeeded"
        calls_after = calls["model"]
        assert calls_after == 1
        again = client.post(
            f"/api/v1/runs/{run2['run_id']}/interrupts/{iid2}/resume",
            json={"decision": "approve", "request_id": "launch-ok"},
        ).json()
        assert again["idempotent"] is True and calls["model"] == calls_after
        ev_types2 = [e["type"] for e in _sse_replay(client, run2["run_id"])]
        assert ev_types2.count("run.completed") == 1 and ev_types2.count("cost.settled") == 1

        # Override launch approval via run body; viewer with `run` permission may start.
        run3 = client.post(
            f"/api/v1/dynamic-workflows/{name}/runs",
            json={"input": {}, "require_launch_approval": False},
            headers={"X-Permissions": "run", "X-User-Role": "viewer"},
        )
        assert run3.status_code == 200, run3.text
        run3_id = run3.json()["run_id"]
        detail3 = _wait_http_status(client, run3_id, "succeeded")
        assert detail3["asset_version"] == asset["version"]
        assert client.get(f"/api/v1/runs/{run3_id}/interrupts").json()["interrupts"] == []

        # Missing `run` permission returns 403.
        r403 = client.post(
            f"/api/v1/dynamic-workflows/{name}/runs",
            json={"input": {}},
            headers={"X-Permissions": "edit", "X-User-Role": "editor"},
        )
        assert r403.status_code == 403

        # Runs pin requested immutable asset version snapshot even after v2 registration.
        script_v2 = SIMPLE_SCRIPT.replace("return { answer: r };", "return { answer: r, v: 2 };")
        v2 = _register(client, script=script_v2, approval_required=True)
        assert v2["version"] == 2
        pinned = client.post(f"/api/v1/dynamic-workflows/{name}/runs", json={"input": {}, "version": 1}).json()
        assert pinned["asset_version"] == 1 and pinned["asset_sha256"] == asset["sha256"]


@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_runtime_hitl_checkpoint_replay_approve_and_reject(decision: str) -> None:
    calls: Counter[str] = Counter()
    subagents = _make_hitl_subagents(calls)
    app = create_app(subagents=subagents)
    with TestClient(app) as client:
        asset = _register(client, script=HITL_SCRIPT, approval_required=False, risk="high")
        run = client.post(f"/api/v1/dynamic-workflows/{asset['name']}/runs", json={"input": {}})
        assert run.status_code == 200, run.text
        rid = run.json()["run_id"]
        _wait_http_status(client, rid, "interrupted")
        pending = client.get(f"/api/v1/interrupts?status=pending&run_id={rid}").json()["interrupts"]
        assert len(pending) == 1
        rt_int = pending[0]
        payload = rt_int["payload"]
        assert payload["approval_kind"] == "interrupt"
        assert payload["langgraph_interrupt_id"]
        assert rt_int["node_id"] != "workflow_launch"
        assert rt_int["approver_role"] == "finance_lead"
        assert payload["action_requests"][0]["name"] == "sensitive_write"
        assert payload["subagent_type"] == "analyst"
        assert payload["subagent_id"]
        assert calls["work"] == 1 and calls["sensitive_write"] == 0

        # SSE interrupt event emitted for runtime interrupt.
        stored = client.portal.call(app.state.storage.list_events, rid)
        assert sum(1 for e in stored if e["type"] == "interrupt") == 1

        iid = rt_int["interrupt_id"]
        res = client.post(
            f"/api/v1/runs/{rid}/interrupts/{iid}/resume",
            json={"decision": decision, "comment": "ok" if decision == "approve" else "no write", "request_id": "rt-1"},
        )
        assert res.status_code == 200, res.text
        assert res.json()["status"] == "succeeded"
        assert calls["work"] == 1  # `work` node restored from checkpoint, not re-executed.
        assert calls["sensitive_write"] == (1 if decision == "approve" else 0)

        detail = client.get(f"/api/v1/runs/{rid}").json()
        assert detail["status"] == "succeeded"
        assert detail["root_run_id"] == rid and detail["parent_run_id"] is None
        assert detail["total_tokens"] > 0 and detail["cost_usd"] > 0
        assert len(detail["subagents"]) == 1
        sub = detail["subagents"][0]
        assert sub["subagent_type"] == "analyst" and sub["status"] == "completed"

        # Idempotent same-request replay and conflicting new request both keep side effects once.
        same = client.post(
            f"/api/v1/runs/{rid}/interrupts/{iid}/resume",
            json={"decision": decision, "request_id": "rt-1"},
        ).json()
        assert same.get("idempotent") is True
        conflict = client.post(
            f"/api/v1/runs/{rid}/interrupts/{iid}/resume",
            json={"decision": decision, "request_id": "rt-other"},
        )
        assert conflict.status_code == 409
        assert calls["sensitive_write"] == (1 if decision == "approve" else 0)

        ev_types = [e["type"] for e in _sse_replay(client, rid)]
        assert ev_types.count("subagent.started") == 1
        assert ev_types.count("interrupt") == 1
        assert ev_types.count("cost.settled") == 1 and ev_types.count("run.completed") == 1
        assert ev_types.index("cost.settled") < ev_types.index("run.completed")
        started_phases = [e["data"]["phase"] for e in _sse_replay(client, rid) if e["type"] == "phase.started"]
        assert started_phases == ["准备", "执行"]


async def test_concurrent_resume_lineage_and_cost_settlement() -> None:
    calls: Counter[str] = Counter()
    subagents = _make_hitl_subagents(calls)
    app = create_app(subagents=subagents)
    async with app.router.lifespan_context(app):
        mgr = app.state.dynamic_runner
        storage = app.state.storage
        asset = await register_dynamic_asset(
            app.state.dynamic_store,
            script=HITL_SCRIPT,
            owner="platform",
            risk="high",
            allowed_subagents=["analyst"],
            approved=True,
            approval_required=False,
        )
        parent = await mgr.start_dynamic_run(asset, {})
        parent_id = parent["run_id"]
        assert parent["root_run_id"] == parent_id and parent["parent_run_id"] is None

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            run = await storage.get_run(parent_id)
            if run and run["status"] == "interrupted":
                break
            await asyncio.sleep(0.02)
        pending = await storage.list_interrupts(status="pending", run_id=parent_id)
        assert len(pending) == 1
        iid = pending[0]["interrupt_id"]

        results = await asyncio.gather(
            mgr.resume_run(parent_id, iid, decision="approve", request_id="race-a"),
            mgr.resume_run(parent_id, iid, decision="approve", request_id="race-b"),
            return_exceptions=True,
        )
        dicts = [r for r in results if isinstance(r, dict)]
        conflicts = [r for r in results if isinstance(r, InterruptConflictError)]
        assert len(dicts) == 1 and len(conflicts) == 1
        assert dicts[0]["status"] == "succeeded"
        assert calls["work"] == 1 and calls["sensitive_write"] == 1

        # Child inherits root_run_id from parent; root terminal settles cost once.
        simple_named = SIMPLE_SCRIPT.replace('name: "simple_asset"', f'name: "{asset["name"]}"')
        child_asset = dict(asset, script=simple_named, meta={"name": asset["name"], "phases": ["准备", "执行"]}, approval_required=True)
        child_paused = await mgr.start_dynamic_run(child_asset, {"child": 1}, parent_run_id=parent_id)
        child_id = child_paused["run_id"]
        assert child_paused["parent_run_id"] == parent_id and child_paused["root_run_id"] == parent_id
        child_detail: dict[str, Any] = {}
        for step in range(4):
            pending_child = await storage.list_interrupts(status="pending", run_id=child_id)
            if not pending_child:
                break
            child_detail = await mgr.resume_run(
                child_id,
                pending_child[0]["interrupt_id"],
                decision="approve",
                request_id=f"child-{step}",
            )
            if child_detail["status"] == "succeeded":
                break
        assert child_detail["status"] == "succeeded"
        assert child_detail["root_run_id"] == parent_id and child_detail["parent_run_id"] == parent_id
        child_events = await storage.list_events(child_id)
        assert [e["type"] for e in child_events].count("cost.settled") == 0

        with pytest.raises(KeyError):
            await mgr.start_dynamic_run(asset, {}, parent_run_id="nonexistent_parent")
        with pytest.raises(ValueError, match="JSON"):
            await mgr.start_dynamic_run(asset, {"bad": object()})

        events = await storage.list_events(parent_id)
        cost_events = [e for e in events if e["type"] == "cost.settled"]
        assert len(cost_events) == 1
        assert cost_events[0]["data"]["root_run_id"] == parent_id
        assert cost_events[0]["data"]["cost_usd"] > 0 and cost_events[0]["data"]["total_tokens"] > 0


async def test_cancel_running_task_loop_and_pure_loop_and_paused() -> None:
    dispatches = Counter()

    @tool
    def ping(q: str) -> str:
        """Ping tool."""
        dispatches["ping"] += 1
        return f"pong:{q}"

    class _LoopModel(BaseChatModel):
        @property
        def _llm_type(self) -> str:
            return "loop-model"

        def bind_tools(self, tools: Sequence[object], **kwargs: object) -> Self:
            del tools, kwargs
            return self

        def _generate(
            self,
            messages: list[BaseMessage],
            stop: list[str] | None = None,
            run_manager: CallbackManagerForLLMRun | None = None,
            **kwargs: object,
        ) -> ChatResult:
            del stop, run_manager, kwargs
            dispatches["model"] += 1
            if not any(m.type == "tool" for m in messages):
                call = {"name": "ping", "args": {"q": "1"}, "id": "p1"}
                return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", tool_calls=[call]))])
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="loop result"))])

    subagents = [{"name": "analyst", "description": "a", "model": _LoopModel(), "tools": [ping]}]
    app = create_app(subagents=subagents)
    async with app.router.lifespan_context(app):
        mgr = app.state.dynamic_runner
        storage = app.state.storage

        # 1. Task loop registered via asset service and run via manager; cancel converges <5s.
        loop_asset = await register_dynamic_asset(
            app.state.dynamic_store,
            script=LOOP_TASK_SCRIPT,
            owner="platform",
            risk="high",
            allowed_subagents=["analyst"],
            approved=True,
            approval_required=False,
        )
        run1 = await mgr.start_dynamic_run(loop_asset, {})
        rid1 = run1["run_id"]
        await asyncio.sleep(0.4)
        assert dispatches["model"] > 0
        t0 = time.monotonic()
        cancelled1 = await mgr.cancel_run(rid1)
        assert cancelled1["status"] == "cancelled" and cancelled1["cancelled_interrupts"] == 0
        while any(not t.done() for k, t in mgr._run_tasks.items() if k == rid1):
            if time.monotonic() - t0 > 5.0:
                pytest.fail("task loop did not settle within 5s after cancel")
            await asyncio.sleep(0.02)
        elapsed1 = time.monotonic() - t0
        assert elapsed1 < 5.0
        after_count = dispatches["model"]
        await asyncio.sleep(0.4)
        assert dispatches["model"] == after_count  # No new task dispatches after cancel.
        ev1 = [e["type"] for e in await storage.list_events(rid1)]
        assert ev1.count("run.cancelled") == 1 and ev1.count("cost.settled") == 1
        assert ev1.index("cost.settled") < ev1.index("run.cancelled")
        with pytest.raises(KeyError):
            await mgr.resume_run(rid1, "missing", decision="approve")


async def test_cancel_pure_loop_and_paused() -> None:
    dispatches = Counter()

    @tool
    def ping(q: str) -> str:
        """Ping tool."""
        dispatches["ping"] += 1
        return f"pong:{q}"

    class _LoopModel(BaseChatModel):
        @property
        def _llm_type(self) -> str:
            return "loop-model"

        def bind_tools(self, tools: Sequence[object], **kwargs: object) -> Self:
            del tools, kwargs
            return self

        def _generate(
            self,
            messages: list[BaseMessage],
            stop: list[str] | None = None,
            run_manager: CallbackManagerForLLMRun | None = None,
            **kwargs: object,
        ) -> ChatResult:
            del stop, run_manager, kwargs
            dispatches["model"] += 1
            if not any(m.type == "tool" for m in messages):
                call = {"name": "ping", "args": {"q": "1"}, "id": "p1"}
                return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", tool_calls=[call]))])
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="loop result"))])

    subagents = [{"name": "analyst", "description": "a", "model": _LoopModel(), "tools": [ping]}]
    app = create_app(subagents=subagents)
    async with app.router.lifespan_context(app):
        mgr = app.state.dynamic_runner
        storage = app.state.storage

        # 2. Pure synchronous JS loop bypassing dry-run, with tighter vm_timeout budget.
        pure_asset = {
            "name": "loop_pure_asset",
            "version": 1,
            "sha256": "b" * 64,
            "script": PURE_LOOP_SCRIPT,
            "meta": {"name": "loop_pure_asset", "phases": ["执行"]},
            "roster": [],
            "approval_required": False,
            "budget": {"vm_timeout": 1.5},
        }
        run2 = await mgr.start_dynamic_run(pure_asset, {})
        rid2 = run2["run_id"]
        await asyncio.sleep(0.3)
        t1 = time.monotonic()
        await mgr.cancel_run(rid2)
        while any(not t.done() for k, t in mgr._run_tasks.items() if k == rid2):
            if time.monotonic() - t1 > 5.0:
                pytest.fail("pure loop did not settle within 5s after cancel")
            await asyncio.sleep(0.05)
        assert time.monotonic() - t1 < 5.0
        assert (await storage.get_run(rid2))["status"] == "cancelled"

        # 3. Approval-paused run cancel cancels pending interrupts and rejects later resume.
        paused_asset = dict(pure_asset, name="paused_cancel", approval_required=True, launch_approver_role="dept_manager")
        run3 = await mgr.start_dynamic_run(paused_asset, {})
        rid3 = run3["run_id"]
        iid3 = run3["interrupt_id"]
        c3 = await mgr.cancel_run(rid3)
        assert c3["status"] == "cancelled" and c3["cancelled_interrupts"] == 1
        ints = await storage.list_interrupts(run_id=rid3)
        assert ints[0]["status"] == "cancelled"
        with pytest.raises(InterruptConflictError):
            await mgr.resume_run(rid3, iid3, decision="approve")


async def test_dynamic_run_service_semaphore_and_aclose() -> None:
    svc = DynamicRunService(max_concurrency=2)
    state = {"active": 0, "peak": 0}

    async def _job() -> None:
        state["active"] += 1
        state["peak"] = max(state["peak"], state["active"])
        await asyncio.sleep(0.03)
        state["active"] -= 1

    tasks = [svc.submit(_job, name=f"j{i}") for i in range(6)]
    await asyncio.gather(*tasks)
    assert state["peak"] == 2

    gate_open = asyncio.Event()

    async def _stuck() -> None:
        await gate_open.wait()

    stuck_task = svc.submit(_stuck, name="stuck")
    await asyncio.sleep(0.02)
    await svc.aclose()
    assert stuck_task.done()
    with pytest.raises(RuntimeError, match="已关闭"):
        svc.submit(_job, name="after-close")

    with pytest.raises(ValueError, match="max_concurrency"):
        DynamicRunService(max_concurrency=0)
