"""Security, lease heartbeat/rollback, and post-claim failure recovery tests for HITL."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from fastapi.testclient import TestClient
from langchain_core.messages import ToolMessage

from workflow_platform.platform import chat_store
from workflow_platform.platform.model_resolver import OfflineDemoChatModel
from workflow_platform.platform.runtime_helpers import content_text, resolve_thread_spec
from workflow_platform.registry import ToolDefinition, default_tool_registry
from workflow_platform.server.app import create_app

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    import pytest
    from langgraph.graph.state import CompiledStateGraph

    from workflow_platform.platform.chat_service import ChatService

TOOL_A = "ops_sec_pay_a"
TOOL_B = "ops_sec_free_b"


class _SecModel(OfflineDemoChatModel):
    chunk_delay: float = 0.0

    def _decide(self, messages: list[Any]) -> tuple[str, list[dict[str, Any]]]:
        tms = [m for m in messages if isinstance(m, ToolMessage)]
        if tms:
            return f"安全模型答复: {content_text(tms[-1].content)}", []
        return "调用受控支付A", [{"name": TOOL_A, "args": {"amount": 100}, "id": "tc_sec_a_1"}]


def _setup_tools(client: TestClient, calls_a: list[dict[str, Any]], calls_b: list[dict[str, Any]], delay_a: float = 0.0) -> None:
    registry = getattr(client.app.state, "tool_registry", None)
    if registry is None:
        registry = default_tool_registry()
        client.app.state.tool_registry = registry
    for tid, bucket, delay in ((TOOL_A, calls_a, delay_a), (TOOL_B, calls_b, 0.0)):

        def runner(inputs: dict[str, Any], _b: list[dict[str, Any]] = bucket, _d: float = delay) -> dict[str, Any]:
            if _d > 0:
                time.sleep(_d)
            _b.append(dict(inputs))
            return {"done": inputs.get("amount"), "count": len(_b)}

        registry.register(
            ToolDefinition(
                tool_id=tid,
                title=tid,
                input_schema={"type": "object", "properties": {"amount": {"type": "integer"}}, "required": ["amount"]},
                output_schema={"type": "object"},
                runner=runner,
                side_effect="write",
            )
        )
    ctx = client.app.state.agent_platform
    ctx.extras["chat_model_factory"] = lambda _name: _SecModel()


def _make_draft(client: TestClient, aid: str) -> None:
    spec = {
        "agent_id": aid,
        "title": "安全审批测试",
        "model": "offline-demo",
        "system_prompt": "测试工具A审批",
        "tools": [{"tool_id": TOOL_A, "tool_version": 1}, {"tool_id": TOOL_B, "tool_version": 1}],
        "interrupt_on": {TOOL_A: True},
        "no_progress_threshold": 0,
        "memory_enabled": False,
    }
    r = client.post("/api/v1/agents", json={"spec": spec})
    assert r.status_code == 200, r.text


def _interrupt_thread(client: TestClient, aid: str) -> tuple[str, str, str]:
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
    runs = client.get("/api/v1/agent-runtime/runs", params={"thread_id": tid}).json()["runs"]
    run_id = str(runs[0]["run_id"])
    rows = client.get("/api/v1/agent-approvals", params={"run_id": run_id}).json()["approvals"]
    assert len(rows) == 1 and rows[0]["status"] == "pending"
    return tid, run_id, str(rows[0]["lg_interrupt_id"])


def _wait_status(client: TestClient, run_id: str, expected: str, timeout: float = 10.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    row: dict[str, Any] = {}
    while time.monotonic() < deadline:
        row = client.get(f"/api/v1/agent-runtime/runs/{run_id}").json()
        if row.get("status") == expected:
            return row
        time.sleep(0.05)
    msg = f"run {run_id} 未到状态 {expected}: {row}"
    raise AssertionError(msg)


def _has_tool_message_update(mode: str, payload: object) -> bool:
    if mode != "updates" or not isinstance(payload, dict):
        return False
    for value in payload.values():
        if isinstance(value, dict) and isinstance(value.get("messages"), list) and any(isinstance(m, ToolMessage) for m in value["messages"]):
            return True
    return False


class _GraphProxy:
    def __init__(self, real: CompiledStateGraph, mode_flag: dict[str, str]) -> None:
        self._real = real
        self._mode = mode_flag

    async def aget_state(self, config: dict[str, Any], **kw: Any) -> object:
        g: Any = self._real
        return await g.aget_state(config, **kw)

    def astream(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        mode = self._mode["mode"]
        real_astream = self._real.astream

        async def _pre_fail(*a: Any, **kw: Any) -> AsyncIterator[Any]:
            if mode == "pre_fail":
                msg = "模拟首次迭代模型调用失败(中断未消费)"
                raise RuntimeError(msg)
            async for item in real_astream(*a, **kw):
                yield item

        async def _post_tool_fail(*a: Any, **kw: Any) -> AsyncIterator[Any]:
            async for ns, m, payload in real_astream(*a, **kw):
                yield ns, m, payload
                if mode == "post_tool_fail" and _has_tool_message_update(m, payload):
                    msg = "模拟工具已执行后模型步骤失败"
                    raise RuntimeError(msg)

        return _pre_fail(*args, **kwargs) if mode == "pre_fail" else _post_tool_fail(*args, **kwargs)


class _ProxyFactory:
    def __init__(self, graph: _GraphProxy) -> None:
        self._graph = graph

    async def get_graph(self, spec: object, *, cache_key: str | None = None) -> CompiledStateGraph:
        _ = (spec, cache_key)
        g: Any = self._graph
        return g


def _make_proxy(client: TestClient, service: ChatService, mode: str, tid: str) -> _GraphProxy:
    async def _load() -> _GraphProxy:
        thread = await service._relational().get_agent_thread(tid)
        spec = await resolve_thread_spec(service._require_ctx(), thread)
        real_factory = service._graph_factory()
        real_graph = await real_factory.get_graph(spec)
        return _GraphProxy(real_graph, {"mode": mode})

    return client.portal.call(_load)


def test_real_async_gen_failure_before_interrupt_consumed_rolls_back_for_same_request_retry() -> None:
    with TestClient(create_app()) as client:
        calls_a: list[dict[str, Any]] = []
        _setup_tools(client, calls_a, [])
        aid = f"hitl_pre_{uuid4().hex[:8]}"
        _make_draft(client, aid)
        tid, run_id, lid = _interrupt_thread(client, aid)
        service = client.app.state.agent_platform.chat_service
        proxy = _make_proxy(client, service, "pre_fail", tid)
        orig_get = service._graph_factory
        proxy_factory = _ProxyFactory(proxy)
        service._graph_factory = lambda: proxy_factory
        try:
            rid = f"pre_retry_{uuid4().hex[:10]}"
            r1 = client.post(f"/api/v1/agent-approvals/{lid}/decision", json={"request_id": rid, "decisions": [{"type": "approve"}]})
            assert r1.status_code == 200, r1.text
            _wait_status(client, run_id, "interrupted")
            row_ap = client.get(f"/api/v1/agent-approvals/{lid}").json()
            assert row_ap["status"] == "pending" and calls_a == []
            ctx = client.app.state.agent_platform
            assert client.portal.call(lambda: ctx.relational.get_agent_run_request(rid)) is None
            ev_payload = client.get(f"/api/v1/agent-runtime/runs/{run_id}/events").json()
            assert "run.failed" not in json.dumps(ev_payload["events"])

            proxy._mode["mode"] = "normal"
            r2 = client.post(
                f"/api/v1/agent-approvals/{lid}/decision",
                json={"request_id": rid, "decisions": [{"type": "approve"}]},
            )
            assert r2.status_code == 200, r2.text
            _wait_status(client, run_id, "succeeded")
            assert calls_a == [{"amount": 100}]
        finally:
            service._graph_factory = orig_get


def test_real_async_gen_failure_after_tool_executed_marks_failed_without_replay() -> None:
    with TestClient(create_app()) as client:
        calls_a: list[dict[str, Any]] = []
        _setup_tools(client, calls_a, [])
        aid = f"hitl_post_{uuid4().hex[:8]}"
        _make_draft(client, aid)
        tid, run_id, lid = _interrupt_thread(client, aid)
        service = client.app.state.agent_platform.chat_service
        proxy = _make_proxy(client, service, "post_tool_fail", tid)
        orig_get = service._graph_factory
        proxy_factory = _ProxyFactory(proxy)
        service._graph_factory = lambda: proxy_factory
        try:
            r = client.post(f"/api/v1/agent-approvals/{lid}/decision", json={"decisions": [{"type": "approve"}]})
            assert r.status_code == 200
            _wait_status(client, run_id, "failed")
            assert calls_a == [{"amount": 100}]
            row_ap = client.get(f"/api/v1/agent-approvals/{lid}").json()
            assert row_ap["status"] not in ("pending", "resuming")
            ev_payload = client.get(f"/api/v1/agent-runtime/runs/{run_id}/events").json()
            assert "run.failed" in json.dumps(ev_payload["events"])
            retry = client.post(f"/api/v1/agent-approvals/{lid}/decision", json={"decisions": [{"type": "approve"}]})
            assert retry.status_code in (409, 422)
            assert calls_a == [{"amount": 100}]
        finally:
            service._graph_factory = orig_get


def test_edit_cannot_change_tool_name_and_valid_edit_only_args_still_works() -> None:
    with TestClient(create_app()) as client:
        calls_a: list[dict[str, Any]] = []
        calls_b: list[dict[str, Any]] = []
        _setup_tools(client, calls_a, calls_b)
        aid = f"hitl_rename_{uuid4().hex[:8]}"
        _make_draft(client, aid)
        tid, run_id, lid = _interrupt_thread(client, aid)
        url = f"/api/v1/agent-runtime/threads/{tid}/runs/stream"

        bad = client.post(
            url,
            json={
                "resume_decisions": {lid: [{"type": "edit", "edited_action": {"name": TOOL_B, "args": {"amount": 100}}}]},
                "request_id": f"rn_{uuid4().hex[:8]}",
            },
        )
        assert bad.status_code == 422, bad.text
        assert "不能变更工具名称" in bad.json()["detail"]
        assert TOOL_B in bad.json()["detail"] and TOOL_A in bad.json()["detail"]
        assert calls_a == [] and calls_b == []
        assert client.get(f"/api/v1/agent-runtime/runs/{run_id}").json()["status"] == "interrupted"
        assert client.get(f"/api/v1/agent-approvals/{lid}").json()["status"] == "pending"

        ok = client.post(
            url,
            json={
                "resume_decisions": {lid: [{"type": "edit", "edited_action": {"name": TOOL_A, "args": {"amount": 321}}}]},
                "request_id": f"ok_{uuid4().hex[:8]}",
            },
        )
        assert ok.status_code == 200 and "event: run.completed" in ok.text
        assert calls_a == [{"amount": 321}] and calls_b == []


def test_audit_failure_after_claim_rolls_back_and_same_request_id_retry_once_audit() -> None:
    with TestClient(create_app()) as client:
        calls_a: list[dict[str, Any]] = []
        _setup_tools(client, calls_a, [])
        aid = f"hitl_aud_{uuid4().hex[:8]}"
        _make_draft(client, aid)
        _tid, run_id, lid = _interrupt_thread(client, aid)
        audit_store = client.app.state.audit_store
        orig_record = audit_store.record
        fail_flag = {"fail": True}

        async def flaky_record(**kwargs: Any) -> dict[str, Any]:
            if fail_flag["fail"]:
                msg = "audit store temporary outage"
                raise RuntimeError(msg)
            return await orig_record(**kwargs)

        audit_store.record = flaky_record
        rid = f"aud_retry_{uuid4().hex[:8]}"
        body = {"request_id": rid, "decisions": [{"type": "approve"}]}
        r1 = client.post(f"/api/v1/agent-approvals/{lid}/decision", json=body)
        assert r1.status_code in (500, 503), r1.text
        assert "恢复请求受理失败" in r1.text
        assert client.get(f"/api/v1/agent-approvals/{lid}").json()["status"] == "pending"
        assert client.get(f"/api/v1/agent-runtime/runs/{run_id}").json()["status"] == "interrupted"
        ctx = client.app.state.agent_platform
        assert client.portal.call(lambda: ctx.relational.get_agent_run_request(rid)) is None
        assert calls_a == []

        fail_flag["fail"] = False
        audit_store.record = orig_record
        r2 = client.post(f"/api/v1/agent-approvals/{lid}/decision", json=body)
        assert r2.status_code == 200 and r2.json()["idempotent"] is False
        _wait_status(client, run_id, "succeeded")
        assert calls_a == [{"amount": 100}]
        audits = client.portal.call(lambda: audit_store.list_events(action="approval.resume"))
        assert len([a for a in audits if a["target_id"] == run_id]) == 1


def test_approval_responses_mask_secrets_in_action_requests_and_payload() -> None:
    with TestClient(create_app()) as client:
        ctx = client.app.state.agent_platform
        lid = f"sec_{uuid4().hex}"
        run_id = f"arun_sec_{uuid4().hex[:8]}"
        tid = f"th_sec_{uuid4().hex[:8]}"

        async def _seed() -> None:
            await ctx.relational.create_agent_thread(thread_id=tid, agent_id="sec_agent", agent_version=0, user_id="u")
            await ctx.relational.insert_agent_approval(
                {
                    "lg_interrupt_id": lid,
                    "run_id": run_id,
                    "thread_id": tid,
                    "agent_id": "sec_agent",
                    "approver_role": "dept_manager",
                    "action_requests": [{"name": "t_secret", "args": {"api_key": "sk-live-secret-999", "note": "normal"}}],
                    "review_configs": [{"action_name": "t_secret", "allowed_decisions": ["approve"]}],
                    "payload": {"access_token": "tok-secret-777", "keep": "yes"},
                    "status": "pending",
                }
            )

        client.portal.call(_seed)
        list_res = client.get("/api/v1/agent-approvals", params={"run_id": run_id})
        detail_res = client.get(f"/api/v1/agent-approvals/{lid}")
        for resp in (list_res, detail_res):
            assert resp.status_code == 200
            text = resp.text
            assert "sk-live-secret-999" not in text and "tok-secret-777" not in text
            assert "***" in text and "normal" in text and "yes" in text


def test_active_lease_renewal_extends_lease_until_and_survives_reaper(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(chat_store, "_RESUME_LEASE_SECONDS", 0.9)
    with TestClient(create_app()) as client:
        calls_a: list[dict[str, Any]] = []
        _setup_tools(client, calls_a, [], delay_a=2.2)
        aid = f"hitl_renew_{uuid4().hex[:8]}"
        _make_draft(client, aid)
        _tid, run_id, lid = _interrupt_thread(client, aid)
        ctx = client.app.state.agent_platform

        r = client.post(f"/api/v1/agent-approvals/{lid}/decision", json={"decisions": [{"type": "approve"}]})
        assert r.status_code == 200
        first_row = client.get(f"/api/v1/agent-approvals/{lid}").json()
        initial_lease = datetime.fromisoformat(str(first_row["lease_until"]))
        time.sleep(1.4)
        mid_row = client.get(f"/api/v1/agent-approvals/{lid}").json()
        assert mid_row["status"] == "resuming"
        assert datetime.fromisoformat(str(mid_row["lease_until"])) > initial_lease

        reaped = client.portal.call(ctx.relational.reap_expired_agent_approval_leases)
        assert reaped == 0
        assert client.get(f"/api/v1/agent-runtime/runs/{run_id}").json()["status"] == "running"
        _wait_status(client, run_id, "succeeded")
        assert calls_a == [{"amount": 100}]
        assert client.get(f"/api/v1/agent-approvals/{lid}").json()["status"] == "approved"


def test_expired_resuming_lease_taken_over_by_new_claim_without_global_reap() -> None:
    with TestClient(create_app()) as client:
        calls_a: list[dict[str, Any]] = []
        _setup_tools(client, calls_a, [])
        aid = f"hitl_expclaim_{uuid4().hex[:8]}"
        _make_draft(client, aid)
        _tid, run_id, lid = _interrupt_thread(client, aid)
        ctx = client.app.state.agent_platform
        past = datetime.now(UTC) - timedelta(seconds=30)

        async def _make_stale() -> None:
            ok = await ctx.relational.update_agent_approval(
                lid,
                status="resuming",
                expected_status="pending",
                lease_until=past,
                request_id="stale_holder_req",
            )
            assert ok

        client.portal.call(_make_stale)
        assert client.get(f"/api/v1/agent-approvals/{lid}").json()["status"] == "resuming"
        assert client.get(f"/api/v1/agent-runtime/runs/{run_id}").json()["status"] == "interrupted"

        r = client.post(
            f"/api/v1/agent-approvals/{lid}/decision",
            json={"request_id": f"takeover_{uuid4().hex[:8]}", "decisions": [{"type": "approve"}]},
        )
        assert r.status_code == 200, r.text
        _wait_status(client, run_id, "succeeded")
        assert calls_a == [{"amount": 100}]
