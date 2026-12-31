"""Offline tests for HITL permissions, cancel, lease recovery, and multi-interrupt resume."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, TypedDict
from uuid import uuid4

from fastapi.testclient import TestClient
from langchain_core.messages import ToolMessage
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from workflow_platform.platform.model_resolver import OfflineDemoChatModel
from workflow_platform.platform.runtime_helpers import checkpoint_interrupts
from workflow_platform.registry import ToolDefinition, ToolRegistry
from workflow_platform.server.app import create_app

if TYPE_CHECKING:
    import pytest
    from langgraph.checkpoint.base import BaseCheckpointSaver
    from langgraph.graph.state import CompiledStateGraph

TOOL_NAME = "ops_pay_sec"


class _MultiState(TypedDict, total=False):
    out1: dict[str, Any]
    out2: dict[str, Any]


def _n1(_state: _MultiState) -> dict[str, Any]:
    ans = interrupt(
        {
            "action_requests": [{"name": "step_one", "args": {"n": 1}}],
            "review_configs": [{"action_name": "step_one", "allowed_decisions": ["approve", "edit"]}],
        }
    )
    return {"out1": dict(ans)}


def _n2(_state: _MultiState) -> dict[str, Any]:
    ans = interrupt(
        {
            "action_requests": [{"name": "step_two", "args": {"n": 2}}],
            "review_configs": [{"action_name": "step_two", "allowed_decisions": ["approve"]}],
        }
    )
    return {"out2": dict(ans)}


def _multi_graph(checkpointer: BaseCheckpointSaver) -> CompiledStateGraph:
    builder = StateGraph(_MultiState)
    builder.add_node("n1", _n1)
    builder.add_node("n2", _n2)
    builder.add_edge(START, "n1")
    builder.add_edge(START, "n2")
    builder.add_edge("n1", END)
    builder.add_edge("n2", END)
    graph: CompiledStateGraph = builder.compile(checkpointer=checkpointer)
    return graph


class _FixedFactory:
    def __init__(self, graph: CompiledStateGraph) -> None:
        self._graph = graph

    async def get_graph(self, spec: object, *, cache_key: str | None = None) -> CompiledStateGraph:
        _ = (spec, cache_key)
        return self._graph


class _PayModel(OfflineDemoChatModel):
    chunk_delay: float = 0.0

    def _decide(self, messages: list[Any]) -> tuple[str, list[dict[str, Any]]]:
        tms = [m for m in messages if isinstance(m, ToolMessage)]
        if tms:
            return f"done: {tms[-1].content}", []
        return "pay", [{"name": TOOL_NAME, "args": {"amount": 42}, "id": "tc_sec_1"}]


class _DualModel(OfflineDemoChatModel):
    chunk_delay: float = 0.0

    def _decide(self, messages: list[Any]) -> tuple[str, list[dict[str, Any]]]:
        if any(isinstance(m, ToolMessage) for m in messages):
            return "done", []
        return "dual", [
            {"name": "dual_pay_a", "args": {"amount": 10}, "id": "tc_a"},
            {"name": "dual_pay_b", "args": {"amount": 20}, "id": "tc_b"},
        ]


def _ensure_tool_registry(client: TestClient) -> ToolRegistry:
    registry = getattr(client.app.state, "tool_registry", None)
    if registry is None:
        from workflow_platform.registry import default_tool_registry  # noqa: PLC0415

        registry = default_tool_registry()
        client.app.state.tool_registry = registry
    return registry


def _register_def(client: TestClient, tool_id: str, calls: list[Any]) -> None:
    def runner(inputs: dict[str, Any]) -> dict[str, Any]:
        calls.append({"tool": tool_id, **inputs})
        return {"ok": True, "amount": inputs.get("amount")}

    _ensure_tool_registry(client).register(
        ToolDefinition(
            tool_id=tool_id,
            title=tool_id,
            input_schema={"type": "object", "properties": {"amount": {"type": "integer"}}, "required": ["amount"]},
            output_schema={"type": "object"},
            runner=runner,
            side_effect="write",
        )
    )


def _make_agent(client: TestClient, calls: list[Any], aid: str, allowed: list[str] | None = None) -> None:
    _register_def(client, TOOL_NAME, calls)
    ctx = client.app.state.agent_platform
    ctx.extras["chat_model_factory"] = lambda _n: _PayModel()
    cfg: Any = {"allowed_decisions": allowed} if allowed else True
    spec = {
        "agent_id": aid,
        "title": "安全审批",
        "model": "offline-demo",
        "system_prompt": "测试",
        "tools": [{"tool_id": TOOL_NAME, "tool_version": 1}],
        "interrupt_on": {TOOL_NAME: cfg},
        "no_progress_threshold": 0,
        "memory_enabled": False,
    }
    r = client.post("/api/v1/agents", json={"spec": spec})
    assert r.status_code == 200, r.text


def _interrupt_one(client: TestClient, aid: str) -> tuple[str, str, str]:
    tid = client.post("/api/v1/agent-runtime/threads", json={"agent_id": aid}).json()["thread_id"]
    with client.stream(
        "POST",
        f"/api/v1/agent-runtime/threads/{tid}/runs/stream",
        json={"input": "支付", "request_id": f"in_{uuid4().hex}"},
    ) as resp:
        assert resp.status_code == 200
        hit = False
        for line in resp.iter_lines():
            if line == "event: run.interrupted":
                hit = True
            elif hit and line == "":
                break
        assert hit
    run = client.get("/api/v1/agent-runtime/runs", params={"thread_id": tid}).json()["runs"][0]
    rows = client.get("/api/v1/agent-approvals", params={"run_id": run["run_id"]}).json()["approvals"]
    assert len(rows) == 1 and rows[0]["status"] == "pending"
    return tid, str(run["run_id"]), str(rows[0]["lg_interrupt_id"])


def _wait_status(client: TestClient, run_id: str, expected: str, timeout: float = 8.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    row: dict[str, Any] = {}
    while time.monotonic() < deadline:
        row = client.get(f"/api/v1/agent-runtime/runs/{run_id}").json()
        if row.get("status") == expected:
            return row
        time.sleep(0.05)
    msg = f"状态未到 {expected}: {row}"
    raise AssertionError(msg)


def test_approvals_rbac_approver_role_visibility_and_filters() -> None:
    with TestClient(create_app()) as client:
        aid = f"hitl_rbac_{uuid4().hex[:8]}"
        _make_agent(client, [], aid)
        tid, run_id, lid = _interrupt_one(client, aid)
        base = "/api/v1/agent-approvals"

        for role in ("viewer", "editor"):
            h = {"X-User-Role": role}
            assert client.get(base, headers=h).status_code == 403
            assert client.get(f"{base}/{lid}", headers=h).status_code == 403
            assert client.post(f"{base}/{lid}/decision", json={"decisions": [{"type": "approve"}]}, headers=h).status_code == 403

        outsider = {"X-User-Role": "approver,finance_lead"}
        listed_out = client.get(base, headers=outsider).json()["approvals"]
        assert all(r["lg_interrupt_id"] != lid for r in listed_out)
        assert client.get(f"{base}/{lid}", headers=outsider).status_code == 404
        assert client.post(f"{base}/{lid}/decision", json={"decisions": [{"type": "approve"}]}, headers=outsider).status_code == 404

        insider = {"X-User-Role": "approver,dept_manager"}
        assert client.get(f"{base}/{lid}", headers=insider).status_code == 200
        listed_in = client.get(base, headers=insider, params={"approver_role": "dept_manager", "agent_id": aid}).json()["approvals"]
        assert [r["lg_interrupt_id"] for r in listed_in] == [lid]
        assert client.get(base, params={"approver_role": "finance_lead", "run_id": run_id}).json()["approvals"] == []
        all_rows = client.get(base, params={"status": "all", "thread_id": tid}).json()["approvals"]
        assert len(all_rows) == 1 and "allowed_decisions" in all_rows[0]


def test_cancel_interrupted_voids_approvals_and_blocks_resume() -> None:
    with TestClient(create_app()) as client:
        calls: list[Any] = []
        aid = f"hitl_cancel_{uuid4().hex[:8]}"
        _make_agent(client, calls, aid)
        tid, run_id, lid = _interrupt_one(client, aid)

        r1 = client.post(f"/api/v1/agent-runtime/runs/{run_id}/cancel")
        assert r1.status_code == 200 and r1.json()["status"] == "cancelled"
        r2 = client.post(f"/api/v1/agent-runtime/runs/{run_id}/cancel")
        assert r2.status_code == 200 and r2.json()["idempotent"] is True

        rows = client.get("/api/v1/agent-approvals", params={"status": "all", "run_id": run_id}).json()["approvals"]
        assert rows and all(r["status"] == "cancelled" for r in rows)
        stream_text = client.get(f"/api/v1/agent-runtime/runs/{run_id}/stream").text
        assert "event: run.cancelled" in stream_text and tid

        retry = client.post(f"/api/v1/agent-approvals/{lid}/decision", json={"decisions": [{"type": "approve"}]})
        assert retry.status_code in (404, 409)
        assert calls == []


def test_expired_resuming_lease_reap_restores_pending_then_resumes() -> None:
    with TestClient(create_app()) as client:
        calls: list[Any] = []
        aid = f"hitl_lease_{uuid4().hex[:8]}"
        _make_agent(client, calls, aid)
        tid, run_id, lid = _interrupt_one(client, aid)
        ctx = client.app.state.agent_platform

        async def _claim_expired() -> dict[str, Any]:
            return await ctx.relational.claim_chat_resume(
                run_id=run_id,
                thread_id=tid,
                request_id=f"exp_{uuid4().hex}",
                lg_interrupt_ids=[lid],
                lease_seconds=-1.0,
            )

        claimed = client.portal.call(_claim_expired)
        assert claimed["idempotent"] is False
        assert client.get(f"/api/v1/agent-approvals/{lid}").json()["status"] == "resuming"
        assert client.get(f"/api/v1/agent-runtime/runs/{run_id}").json()["status"] == "running"
        assert calls == []

        reaped = client.portal.call(ctx.relational.reap_expired_agent_approval_leases)
        assert reaped == 1
        assert client.get(f"/api/v1/agent-approvals/{lid}").json()["status"] == "pending"
        assert client.get(f"/api/v1/agent-runtime/runs/{run_id}").json()["status"] == "interrupted"

        ok = client.post(f"/api/v1/agent-approvals/{lid}/decision", json={"decisions": [{"type": "approve"}]})
        assert ok.status_code == 200
        _wait_status(client, run_id, "succeeded")
        assert len(calls) == 1 and calls[0]["amount"] == 42


def test_multi_action_one_interrupt_bad_length_then_mixed_edit_reject() -> None:
    with TestClient(create_app()) as client:
        calls: list[Any] = []
        for name in ("dual_pay_a", "dual_pay_b"):
            _register_def(client, name, calls)
        client.app.state.agent_platform.extras["chat_model_factory"] = lambda _n: _DualModel()
        aid = f"hitl_dual_{uuid4().hex[:8]}"
        spec = {
            "agent_id": aid,
            "title": "多动作",
            "model": "offline-demo",
            "system_prompt": "多动作",
            "tools": [{"tool_id": "dual_pay_a", "tool_version": 1}, {"tool_id": "dual_pay_b", "tool_version": 1}],
            "interrupt_on": {"dual_pay_a": True, "dual_pay_b": True},
            "no_progress_threshold": 0,
            "memory_enabled": False,
        }
        assert client.post("/api/v1/agents", json={"spec": spec}).status_code == 200
        _tid, run_id, _lid = _interrupt_one(client, aid)
        rows = client.get("/api/v1/agent-approvals", params={"run_id": run_id}).json()["approvals"]
        assert len(rows) == 1 and len(rows[0]["action_requests"]) == 2
        lid = rows[0]["lg_interrupt_id"]

        bad_len = client.post(f"/api/v1/agent-approvals/{lid}/decision", json={"decisions": [{"type": "approve"}]})
        assert bad_len.status_code == 422 and calls == []
        assert client.get(f"/api/v1/agent-approvals/{lid}").json()["status"] == "pending"

        dec = [
            {"type": "edit", "edited_action": {"name": "dual_pay_a", "args": {"amount": 777}}},
            {"type": "reject", "message": "第二笔不付"},
        ]
        r = client.post(f"/api/v1/agent-approvals/{lid}/decision", json={"decisions": dec})
        assert r.status_code == 200, r.text
        _wait_status(client, run_id, "succeeded")
        assert calls == [{"tool": "dual_pay_a", "amount": 777}]
        row_ap = client.get(f"/api/v1/agent-approvals/{lid}").json()
        assert row_ap["status"] == "resolved" and len(row_ap["decisions"]) == 2


async def _seed_multi_coro(client: TestClient, graph: CompiledStateGraph) -> tuple[str, str, list[str]]:
    ctx = client.app.state.agent_platform
    tid = f"th_multi_{uuid4().hex[:10]}"
    run_id = f"arun_multi_{uuid4().hex[:10]}"
    snap_spec = {"agent_id": "multi_seed_agent", "title": "多中断", "model": "offline-demo", "system_prompt": "x"}
    await ctx.relational.create_agent_thread(
        thread_id=tid,
        agent_id="multi_seed_agent",
        agent_version=0,
        user_id="u",
        spec_snapshot=snap_spec,
    )
    await ctx.relational.create_chat_run(
        run_id=run_id,
        thread_id=tid,
        agent_id="multi_seed_agent",
        agent_version=0,
        request_id=f"seed_{uuid4().hex}",
    )
    await ctx.relational.update_chat_run_status(run_id, "running", expected_status="pending")
    cfg = {"configurable": {"thread_id": tid}}
    g: Any = graph
    async for _ in g.astream({"out1": {}, "out2": {}}, config=cfg):
        pass
    snapshot = await graph.aget_state(cfg)
    items = checkpoint_interrupts(snapshot)
    service = ctx.chat_service
    entered = await service._enter_interrupted(run_id, tid, ctx.relational, service._publisher(), items)
    assert entered
    return tid, run_id, [i["id"] for i in items]


def test_two_distinct_lid_real_graph_atomic_resume(monkeypatch: pytest.MonkeyPatch) -> None:
    with TestClient(create_app()) as client:
        ctx = client.app.state.agent_platform
        service = ctx.chat_service
        graph = _multi_graph(ctx.checkpointer)
        monkeypatch.setattr(service, "_graph_factory", lambda: _FixedFactory(graph))
        tid, run_id, ids = client.portal.call(_seed_multi_coro, client, graph)
        assert len(ids) == 2 and len(set(ids)) == 2

        partial = client.post(
            f"/api/v1/agent-runtime/threads/{tid}/runs/stream",
            json={"resume_decisions": {ids[0]: [{"type": "approve"}]}, "request_id": f"p_{uuid4().hex}"},
        )
        assert partial.status_code in (409, 422), partial.text
        assert client.get(f"/api/v1/agent-runtime/runs/{run_id}").json()["status"] == "interrupted"
        rows = client.get("/api/v1/agent-approvals", params={"status": "all", "run_id": run_id}).json()["approvals"]
        assert len(rows) == 2 and all(r["status"] == "pending" for r in rows)

        full_map = {ids[0]: [{"type": "approve"}], ids[1]: [{"type": "approve"}]}
        ok = client.post(
            f"/api/v1/agent-runtime/threads/{tid}/runs/stream",
            json={"resume_decisions": full_map, "request_id": f"ok_{uuid4().hex}"},
        )
        assert ok.status_code == 200 and "event: run.completed" in ok.text, ok.text[-800:]
        assert client.get(f"/api/v1/agent-runtime/runs/{run_id}").json()["status"] == "succeeded"
        rows_after = client.get("/api/v1/agent-approvals", params={"status": "all", "run_id": run_id}).json()["approvals"]
        assert all(r["status"] == "approved" for r in rows_after)

        snap = client.portal.call(lambda: graph.aget_state({"configurable": {"thread_id": tid}}))
        assert snap.values["out1"]["decisions"][0]["type"] == "approve"
        assert snap.values["out2"]["decisions"][0]["type"] == "approve"
