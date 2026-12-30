"""Unit tests for ticket 18: RBAC context, C1 todo isolation, C2 atomic leases, C7 redaction."""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient

from workflow_platform.ir.template_data import INVOICE_APPROVAL_TEMPLATE_IR
from workflow_platform.redact import MASK_PLACEHOLDER, is_sensitive_key, mask_sensitive
from workflow_platform.registry import ApproverRoleRegistry, ToolDefinition, ToolRegistry
from workflow_platform.server import create_app
from workflow_platform.server.permissions import RequestContext
from workflow_platform.storage.base import InterruptConflictError
from workflow_platform.storage.memory import InMemoryStorage

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from fastapi import Request

_PLAINTEXT_A = "sk-live-very-secret-001"
_PLAINTEXT_B = "pw-super-secret-002"
_PLAINTEXT_C = "tok-secret-003"
_PLAINTEXT_D = "cred-secret-004"
_PLAINTEXT_E = "extra-secret-005"
_PLAINTEXT_F = "init-secret-006"


def _jwt(claims: dict[str, Any]) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"none","typ":"JWT"}').decode().rstrip("=")
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"{header}.{payload}.sig"


def _wait_status(client: TestClient, run_id: str, targets: tuple[str, ...], headers: dict[str, str] | None = None) -> dict[str, Any]:
    deadline = datetime.now(UTC) + timedelta(seconds=5)
    while datetime.now(UTC) < deadline:
        detail = client.get(f"/api/v1/runs/{run_id}", headers=headers or {}).json()
        if detail.get("status") in targets:
            return detail
        if detail.get("status") == "failed":
            pytest.fail(f"Run failed unexpectedly: {detail}")
        time.sleep(0.05)
    pytest.fail(f"Run {run_id} did not reach {targets}")


def _start_approval_run(client: TestClient, headers: dict[str, str] | None = None, input_overrides: dict[str, Any] | None = None) -> str:
    payload = {"amount": 88000, "invoice_no": "INV-T18-1", "seller": "供应商甲", **(input_overrides or {})}
    resp = client.post(
        "/api/v1/workflows/invoice_approval/runs",
        json={"ir": copy.deepcopy(INVOICE_APPROVAL_TEMPLATE_IR), "input": payload},
        headers=headers or {},
    )
    assert resp.status_code == 200, resp.text
    run_id = resp.json()["run_id"]
    _wait_status(client, run_id, ("interrupted",), headers)
    return run_id


def test_a6_me_local_default_and_role_header_mapping() -> None:
    with TestClient(create_app()) as client:
        local = client.get("/api/v1/me").json()
        assert local["user_id"] == "local-user"
        assert set(local["permissions"]) == {"edit", "publish", "run", "approve", "audit"}
        assert "finance_lead" in local["roles"]

        zhang = client.get("/api/v1/me", headers={"X-User-Id": "user_finance_zhang"}).json()
        assert zhang == {"user_id": "user_finance_zhang", "roles": ["finance_lead"], "permissions": sorted(set(local["permissions"]))}

        outsider = client.get("/api/v1/me", headers={"X-User-Id": "user_outsider"}).json()
        assert outsider["roles"] == []

        multi = client.get(
            "/api/v1/me",
            headers={"X-User-Role": "viewer, finance_lead", "X-Approver-Roles": "dept_manager"},
        ).json()
        assert multi["roles"] == ["dept_manager", "finance_lead", "viewer"]
        assert set(multi["permissions"]) == {"run", "approve"}

        compat = client.get("/api/v1/me", headers={"X-User-Roles": "editor"}).json()
        assert compat["roles"] == ["editor"] and set(compat["permissions"]) == {"edit", "run"}

        empty_perms = client.get("/api/v1/me", headers={"X-Permissions": ""}).json()
        assert empty_perms["permissions"] == []

        prefixed = client.get("/api/v1/me", headers={"X-Permissions": "workflow:run workflow:approve,edit"}).json()
        assert set(prefixed["permissions"]) == {"run", "approve", "edit"}


def test_a6_jwt_bearer_claims_precedence_and_invalid_401() -> None:
    token = _jwt({"sub": "user_finance_wang", "roles": ["finance_lead"], "scope": "workflow:run workflow:approve"})
    with TestClient(create_app()) as client:
        me = client.get("/api/v1/me", headers={"Authorization": f"Bearer {token}"}).json()
        assert me == {"user_id": "user_finance_wang", "roles": ["finance_lead"], "permissions": ["approve", "run"]}

        role_str = _jwt({"sub": "jwt-editor", "role": "editor", "permissions": ["workflow:edit"]})
        me2 = client.get("/api/v1/me", headers={"Authorization": f"Bearer {role_str}"}).json()
        assert me2 == {"user_id": "jwt-editor", "roles": ["editor"], "permissions": ["edit"]}

        override = client.get(
            "/api/v1/me",
            headers={"Authorization": f"Bearer {token}", "X-User-Id": "header-user", "X-User-Role": "viewer", "X-Permissions": "edit"},
        ).json()
        assert override == {"user_id": "header-user", "roles": ["viewer"], "permissions": ["edit"]}

        for bad in ("Bearer not-a-jwt", "Basic abc", "Bearer a.!!!.b"):
            bad_me = client.get("/api/v1/me", headers={"Authorization": bad})
            assert bad_me.status_code == 401
            bad_run = client.post("/api/v1/workflows/invoice_approval/runs", json={"input": {}}, headers={"Authorization": bad})
            assert bad_run.status_code == 401


def test_a6_context_resolver_hook_wins_and_custom_registry_used() -> None:
    def resolver(request: Request) -> RequestContext:
        assert request.headers.get("x-tenant") == "acme"
        return RequestContext(user_id="sso_finance", permissions=frozenset({"run", "approve"}), roles=frozenset({"custom_lead"}))

    custom_reg = ApproverRoleRegistry({"custom_lead": ["sso_finance", "sso_other"], "finance_lead": ["user_finance_zhang"]})
    with TestClient(create_app(approver_registry=custom_reg, context_resolver=resolver)) as client:
        headers = {"X-Tenant": "acme", "X-User-Id": "ignored", "Authorization": "not-even-a-bearer"}
        me = client.get("/api/v1/me", headers=headers).json()
        assert me == {"user_id": "sso_finance", "roles": ["custom_lead"], "permissions": ["approve", "run"]}
        reg = client.get("/api/v1/registries").json()
        roles_catalog = {item["role"] if "role" in item else item.get("approver_role") for item in reg["approver_roles"]}
        assert "custom_lead" in roles_catalog

        # Custom role in registry is a business approver role and maps run/approve via headers too.
        unhooked = create_app(approver_registry=custom_reg)
        with TestClient(unhooked) as client2:
            mapped = client2.get("/api/v1/me", headers={"X-User-Role": "custom_lead"}).json()
            assert set(mapped["permissions"]) == {"run", "approve"}


def test_a6_route_permission_matrix_and_draft_published_rules() -> None:
    with TestClient(create_app()) as client:
        ir = copy.deepcopy(INVOICE_APPROVAL_TEMPLATE_IR)
        put_draft = client.put("/api/v1/workflows/invoice_approval/draft", json={"draft_ir": ir})
        assert put_draft.status_code == 200

        # viewer: no run/edit/approve
        viewer = {"X-User-Role": "viewer", "X-User-Id": "v1"}
        assert client.post("/api/v1/workflows/invoice_approval/runs", json={"ir": ir}, headers=viewer).status_code == 403
        pub_denied = client.post("/api/v1/workflows/invoice_approval/runs", json={"ir": ir, "mode": "published"}, headers=viewer)
        assert pub_denied.status_code == 403

        # run-only caller: published requires run, draft requires edit
        run_only = {"X-Permissions": "run", "X-User-Id": "runner1"}
        draft_denied = client.post("/api/v1/workflows/invoice_approval/runs", json={"ir": ir, "mode": "draft"}, headers=run_only)
        assert draft_denied.status_code == 403

        pub_draft = client.post("/api/v1/workflows/invoice_approval/publish", json={}, headers={"X-User-Role": "publisher"})
        assert pub_draft.status_code == 200
        pub_started = client.post(
            "/api/v1/workflows/invoice_approval/runs",
            json={"mode": "published", "input": {"amount": 100, "invoice_no": "INV-PUB-1", "seller": "供应商甲"}},
            headers=run_only,
        )
        assert pub_started.status_code == 200
        pub_run_id = pub_started.json()["run_id"]
        _wait_status(client, pub_run_id, ("succeeded",))

        # cancel requires run or edit
        paused_id = _start_approval_run(client)
        assert client.post(f"/api/v1/runs/{paused_id}/cancel", headers=viewer).status_code == 403
        assert client.post(f"/api/v1/runs/{paused_id}/cancel", headers=run_only).status_code == 200

        # modules run still requires run
        assert client.post("/api/v1/modules/invoice_approval/runs", json={"input": {}}, headers=viewer).status_code == 403


def test_a6_run_detail_redacted_for_caller_without_privileged_permissions() -> None:
    with TestClient(create_app()) as client:
        run_id = _start_approval_run(client)
        done = client.post(f"/api/v1/runs/{run_id}/interrupts/{_first_iid(client, run_id)}/resume", json={"decision": "approve"}).json()
        assert done["status"] == "succeeded"

        redacted = client.get(f"/api/v1/runs/{run_id}", headers={"X-User-Role": "viewer", "X-User-Id": "v9"})
        body = redacted.json()
        assert body["output"] == MASK_PLACEHOLDER and body["ir_snapshot"] == MASK_PLACEHOLDER
        assert all(v == MASK_PLACEHOLDER for v in body["node_outputs"].values())
        full = client.get(f"/api/v1/runs/{run_id}", headers={"X-User-Id": "user_finance_zhang"}).json()
        assert isinstance(full["output"], dict) and full["output"] != MASK_PLACEHOLDER
        assert isinstance(full["ir_snapshot"], dict)


def _first_iid(client: TestClient, run_id: str) -> str:
    items = client.get(f"/api/v1/runs/{run_id}/interrupts").json()["interrupts"]
    assert items
    return items[0]["interrupt_id"]


def _two_stage_ir() -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "workflow_id": "two_stage_approval",
        "title": "两级审批",
        "input_schema": {"type": "object", "properties": {"amount": {"type": "number"}}},
        "nodes": [
            {"id": "start", "type": "start", "config": {}},
            {
                "id": "fin_app",
                "type": "approval",
                "config": {
                    "title": "财务初审",
                    "approver_role": "finance_lead",
                    "payload_fields": ["amount"],
                    "allowed_decisions": ["approve", "reject"],
                },
            },
            {
                "id": "dept_app",
                "type": "approval",
                "config": {
                    "title": "部门复审",
                    "approver_role": "dept_manager",
                    "payload_fields": ["amount"],
                    "allowed_decisions": ["approve", "reject"],
                },
            },
            {"id": "end", "type": "end", "config": {"outputs": {"amount": {"type": "ref", "content": ["start", "amount"]}}}},
        ],
        "edges": [
            {"id": "e0", "source": "start", "target": "fin_app"},
            {"id": "e1", "source": "fin_app", "target": "dept_app", "source_handle": "approve"},
            {"id": "e2", "source": "fin_app", "target": "end", "source_handle": "reject"},
            {"id": "e3", "source": "dept_app", "target": "end", "source_handle": "approve"},
            {"id": "e4", "source": "dept_app", "target": "end", "source_handle": "reject"},
        ],
    }


def test_c1_todo_isolation_resume_guards_and_created_by() -> None:
    with TestClient(create_app()) as client:
        fin = {"X-User-Id": "user_finance_zhang"}
        dept = {"X-User-Id": "user_dept_li"}
        outsider = {"X-User-Id": "user_outsider"}
        start = client.post("/api/v1/workflows/two_stage_approval/runs", json={"ir": _two_stage_ir(), "input": {"amount": 42}}, headers=fin)
        assert start.status_code == 200, start.text
        run_id = start.json()["run_id"]
        _wait_status(client, run_id, ("interrupted",))

        fin_todos = client.get("/api/v1/interrupts", headers=fin).json()["interrupts"]
        assert len(fin_todos) == 1 and fin_todos[0]["approver_role"] == "finance_lead"
        assert fin_todos[0]["created_by"] == "user_finance_zhang"
        assert client.get("/api/v1/interrupts", headers=dept).json()["interrupts"] == []
        assert client.get("/api/v1/interrupts", headers=outsider).json()["interrupts"] == []
        # Query approver_role mismatching caller's role yields nothing.
        mismatch = client.get("/api/v1/interrupts?approver_role=dept_manager", headers=fin).json()["interrupts"]
        assert mismatch == []

        # Per-run interrupt query stays unfiltered by caller role.
        run_todos = client.get(f"/api/v1/runs/{run_id}/interrupts", headers=dept).json()["interrupts"]
        assert len(run_todos) == 1
        iid = run_todos[0]["interrupt_id"]

        # Nonexistent target returns 404 even for unauthorized outsider (no state probing).
        missing = client.post("/api/v1/runs/nonexistent/interrupts/missing-iid/resume", json={"decision": "approve"}, headers=outsider)
        assert missing.status_code == 404

        # Cross-role and outsider resume -> 403 before status 409 can leak.
        assert client.post(f"/api/v1/runs/{run_id}/interrupts/{iid}/resume", json={"decision": "approve"}, headers=dept).status_code == 403
        assert client.post(f"/api/v1/runs/{run_id}/interrupts/{iid}/resume", json={"decision": "approve"}, headers=outsider).status_code == 403
        # User with approve permission but wrong role still cannot approve.
        wrong_role_approver = {"X-User-Role": "approver", "X-User-Id": "user_outsider"}
        wrong_resp = client.post(f"/api/v1/runs/{run_id}/interrupts/{iid}/resume", json={"decision": "approve"}, headers=wrong_role_approver)
        assert wrong_resp.status_code == 403

        first = client.post(
            f"/api/v1/runs/{run_id}/interrupts/{iid}/resume",
            json={"decision": "approve", "comment": "ok", "request_id": "req-c1-1"},
            headers=fin,
        )
        assert first.status_code == 200, first.text
        assert first.json()["interrupt"]["resolved_by"] == "user_finance_zhang"
        assert first.json()["interrupt"]["kind"] == "approval"

        # Outsider hitting resolved interrupt gets 403, not 409 or 200.
        after = client.post(f"/api/v1/runs/{run_id}/interrupts/{iid}/resume", json={"decision": "approve", "request_id": "other"}, headers=outsider)
        assert after.status_code == 403
        # Same request_id by authorized role is idempotent.
        replay = client.post(
            f"/api/v1/runs/{run_id}/interrupts/{iid}/resume",
            json={"decision": "approve", "request_id": "req-c1-1"},
            headers={"X-User-Id": "user_finance_wang"},
        )
        assert replay.status_code == 200 and replay.json().get("idempotent") is True
        # Different request_id on resolved interrupt by authorized role -> 409.
        conflict = client.post(
            f"/api/v1/runs/{run_id}/interrupts/{iid}/resume",
            json={"decision": "approve", "request_id": "req-c1-diff"},
            headers=fin,
        )
        assert conflict.status_code == 409

        _wait_status(client, run_id, ("interrupted",))
        second = client.get(f"/api/v1/runs/{run_id}/interrupts").json()["interrupts"][-1]
        assert second["approver_role"] == "dept_manager"
        dept_iid = second["interrupt_id"]
        assert client.post(f"/api/v1/runs/{run_id}/interrupts/{dept_iid}/resume", json={"decision": "approve"}, headers=fin).status_code == 403
        dept_done = client.post(
            f"/api/v1/runs/{run_id}/interrupts/{dept_iid}/resume",
            json={"decision": "approve", "request_id": "req-c1-2"},
            headers=dept,
        )
        assert dept_done.status_code == 200 and dept_done.json()["status"] == "succeeded"
        detail = client.get(f"/api/v1/runs/{run_id}").json()
        assert detail["created_by"] == "user_finance_zhang"
        assert second["created_by"] == "user_finance_zhang"


async def test_c2_memory_claim_lease_complete_and_reaper_state_machine() -> None:
    storage = InMemoryStorage()
    await storage.init()
    iid = "iid-c2-unit"
    await storage.create_interrupt(
        {
            "interrupt_id": iid,
            "run_id": "run-c2-unit",
            "node_id": "n1",
            "title": "审批",
            "approver_role": "finance_lead",
            "payload": {"a": 1},
            "kind": "approval",
            "created_by": "creator1",
        }
    )

    claimed, should = await storage.claim_interrupt(iid, decision="approve", comment="1", request_id="q1")
    assert should is True and claimed is not None and claimed["status"] == "resuming"

    with pytest.raises(InterruptConflictError):
        await storage.claim_interrupt(iid, decision="approve", comment="2", request_id="q2")

    # Simulate lease expiry by moving resume_started_at into the past.
    old_ts = (datetime.now(UTC) - timedelta(seconds=120)).isoformat()
    async with storage._lock:
        storage._interrupts[iid]["resume_started_at"] = old_ts
    reclaimed, should2 = await storage.claim_interrupt(iid, decision="reject", comment="re", request_id="q2", lease_seconds=60.0)
    assert should2 is True and reclaimed is not None and reclaimed["request_id"] == "q2"

    completed = await storage.complete_interrupt(iid, decision="reject", comment="re", resolved_by="user_a")
    assert completed is not None and completed["status"] == "resolved" and completed["resolved_by"] == "user_a"
    again = await storage.complete_interrupt(iid, decision="reject", comment="other", resolved_by="user_b")
    assert again is not None and again["resolved_by"] == "user_a"

    idem, should3 = await storage.claim_interrupt(iid, decision="reject", comment="x", request_id="q2")
    assert should3 is False and idem is not None
    with pytest.raises(InterruptConflictError):
        await storage.claim_interrupt(iid, decision="reject", comment="x", request_id="q3")
    with pytest.raises(InterruptConflictError):
        await storage.claim_interrupt(iid, decision="reject", comment="x", request_id="")

    # Reaper resets expired resuming only, preserves fresh resuming.
    for rid, age in (("iid-old", 300), ("iid-fresh", 1)):
        await storage.create_interrupt({"interrupt_id": rid, "run_id": "r", "node_id": "n", "approver_role": "finance_lead"})
        await storage.claim_interrupt(rid, decision="approve", comment="", request_id=f"req-{rid}")
        ts = (datetime.now(UTC) - timedelta(seconds=age)).isoformat()
        async with storage._lock:
            storage._interrupts[rid]["resume_started_at"] = ts
    reaped = await storage.reap_stale_interrupts(lease_seconds=60.0)
    assert reaped == 1
    assert (await storage.get_interrupt("iid-old"))["status"] == "pending"  # type: ignore[index]
    assert (await storage.get_interrupt("iid-fresh"))["status"] == "resuming"  # type: ignore[index]


def test_c2_lifespan_reaps_stale_interrupts_on_startup() -> None:
    storage = InMemoryStorage()
    iid = "iid-startup-stale"

    async def seed() -> None:
        await storage.create_interrupt({"interrupt_id": iid, "run_id": "run-stale", "node_id": "n", "approver_role": "finance_lead"})
        await storage.claim_interrupt(iid, decision="approve", comment="", request_id="stale-req")
        async with storage._lock:
            storage._interrupts[iid]["resume_started_at"] = (datetime.now(UTC) - timedelta(hours=2)).isoformat()

    asyncio.run(seed())
    with TestClient(create_app(storage=storage, resume_lease_seconds=30.0)) as client:
        rec = client.get("/api/v1/interrupts?status=pending").json()["interrupts"]
        assert [item["interrupt_id"] for item in rec] == [iid]
        assert client.app.state.runner._resume_lease_seconds == 30.0


async def test_c2_concurrent_resume_side_effect_runs_once() -> None:
    counter = {"n": 0}
    slow_tool = ToolDefinition(
        tool_id="effect_tool",
        title="副作用工具",
        input_schema={"type": "object"},
        output_schema={"type": "object"},
        runner=_make_effect_runner(counter),
        side_effect="write",
    )
    tools = ToolRegistry([slow_tool])
    ir = _approval_with_side_effect_ir("effect_tool")
    with TestClient(create_app(tool_registry=tools)) as client:
        run_id = client.post("/api/v1/workflows/effect_wf/runs", json={"ir": ir, "input": {}}).json()["run_id"]
        _wait_status(client, run_id, ("interrupted",))
        iid = _first_iid(client, run_id)
        runner = client.app.state.runner

        results = await asyncio.gather(
            runner.resume_run(run_id, iid, decision="approve", comment="", request_id="r-1", actor_id="user_finance_zhang"),
            runner.resume_run(run_id, iid, decision="approve", comment="", request_id="r-2", actor_id="user_finance_wang"),
            runner.resume_run(run_id, iid, decision="reject", comment="", request_id="r-3", actor_id="user_finance_zhang"),
            return_exceptions=True,
        )
        ok = [r for r in results if isinstance(r, dict)]
        conflicts = [r for r in results if isinstance(r, InterruptConflictError)]
        assert len(ok) == 1 and len(conflicts) == 2, results
        assert ok[0]["status"] == "succeeded" and ok[0]["interrupt"]["resolved_by"] in ("user_finance_zhang", "user_finance_wang")
        stored = await runner._storage.get_interrupt(iid)
        assert stored is not None and stored["resolved_by"] == ok[0]["interrupt"]["resolved_by"]
        assert counter["n"] == 1


def _make_effect_runner(counter: dict[str, int]) -> Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]:
    async def run(_inputs: dict[str, Any]) -> dict[str, Any]:
        counter["n"] += 1
        await asyncio.sleep(0.05)
        return {"done": True}

    return run


def _approval_with_side_effect_ir(tool_id: str) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "workflow_id": "effect_wf",
        "title": "副作用恢复流程",
        "input_schema": {"type": "object"},
        "nodes": [
            {"id": "start", "type": "start", "config": {}},
            {
                "id": "gate",
                "type": "approval",
                "config": {"title": "审批", "approver_role": "finance_lead", "payload_fields": [], "allowed_decisions": ["approve", "reject"]},
            },
            {"id": "effect", "type": "tool", "config": {"tool_id": tool_id, "inputs": {}}},
            {"id": "end", "type": "end", "config": {"outputs": {}}},
        ],
        "edges": [
            {"id": "e1", "source": "start", "target": "gate"},
            {"id": "e2", "source": "gate", "target": "effect", "source_handle": "approve"},
            {"id": "e3", "source": "gate", "target": "end", "source_handle": "reject"},
            {"id": "e4", "source": "effect", "target": "end"},
        ],
    }


def test_c7_redact_rules_and_non_mutation() -> None:
    payload = {
        "api_key": _PLAINTEXT_A,
        "apiKey": "camel-key",
        "password": _PLAINTEXT_B,
        "Authorization": "Bearer tok",
        "nested": {"system_prompt": "sys-secret", "plain": "keep", "token": _PLAINTEXT_C},
        "items": [{"private_key": "pk-secret", "safe": 1}],
        "schema_secret": _PLAINTEXT_D,
        "extra_secret": _PLAINTEXT_E,
    }
    snapshot = copy.deepcopy(payload)
    schema = {
        "type": "object",
        "properties": {
            "schema_secret": {"type": "string", "sensitive": True},
            "nested": {"type": "object", "properties": {"plain": {"type": "string"}}},
            "items": {"type": "array", "items": {"type": "object", "properties": {"schema_secret": {"sensitive": True}}}},
        },
    }
    masked = mask_sensitive(payload, schema=schema, extra_fields=("extra_secret",))
    assert masked == {
        "api_key": MASK_PLACEHOLDER,
        "apiKey": MASK_PLACEHOLDER,
        "password": MASK_PLACEHOLDER,
        "Authorization": MASK_PLACEHOLDER,
        "nested": {"system_prompt": MASK_PLACEHOLDER, "plain": "keep", "token": MASK_PLACEHOLDER},
        "items": [{"private_key": MASK_PLACEHOLDER, "safe": 1}],
        "schema_secret": MASK_PLACEHOLDER,
        "extra_secret": MASK_PLACEHOLDER,
    }
    assert payload == snapshot  # original untouched
    assert is_sensitive_key("PASSWD") and not is_sensitive_key("monkey")


def _sensitive_workflow_bundle() -> tuple[ToolRegistry, dict[str, Any]]:
    def run_secret_tool(_inputs: dict[str, Any]) -> dict[str, Any]:
        return {
            "api_key": _PLAINTEXT_A,
            "password": _PLAINTEXT_B,
            "token": _PLAINTEXT_C,
            "credential": _PLAINTEXT_D,
            "extra_secret": _PLAINTEXT_E,
            "safe_code": "PUB-100",
        }

    tool = ToolDefinition(
        tool_id="secret_vault",
        title="密钥工具",
        input_schema={"type": "object"},
        output_schema={
            "type": "object",
            "properties": {
                "api_key": {"type": "string"},
                "credential": {"type": "string", "sensitive": True},
                "safe_code": {"type": "string"},
            },
        },
        runner=run_secret_tool,
        extra={"sensitive_fields": ["extra_secret"]},
    )
    ir = {
        "schema_version": "1.0",
        "workflow_id": "secret_wf",
        "title": "脱敏验证流程",
        "input_schema": {
            "type": "object",
            "properties": {"init_secret": {"type": "string", "sensitive": True}, "note": {"type": "string"}},
        },
        "nodes": [
            {"id": "start", "type": "start", "config": {}},
            {"id": "vault", "type": "tool", "config": {"tool_id": "secret_vault", "inputs": {}}},
            {
                "id": "fin_gate",
                "type": "approval",
                "config": {
                    "title": "密钥审批",
                    "approver_role": "finance_lead",
                    "payload_fields": ["api_key", "safe_code"],
                    "sensitive_fields": ["safe_code"],
                    "allowed_decisions": ["approve", "reject"],
                },
            },
            {
                "id": "end",
                "type": "end",
                "config": {
                    "outputs": {
                        "api_key": {"type": "ref", "content": ["vault", "api_key"]},
                        "safe_code": {"type": "ref", "content": ["vault", "safe_code"]},
                    }
                },
            },
        ],
        "edges": [
            {"id": "s_v", "source": "start", "target": "vault"},
            {"id": "v_g", "source": "vault", "target": "fin_gate"},
            {"id": "g_e", "source": "fin_gate", "target": "end", "source_handle": "approve"},
            {"id": "g_r", "source": "fin_gate", "target": "end", "source_handle": "reject"},
        ],
    }
    return ToolRegistry([tool]), ir


def test_c7_sse_run_events_and_interrupt_payloads_redacted_detail_plaintext() -> None:
    tools, ir = _sensitive_workflow_bundle()
    with TestClient(create_app(tool_registry=tools)) as client:
        run_id = client.post(
            "/api/v1/workflows/secret_wf/runs",
            json={"ir": ir, "input": {"init_secret": _PLAINTEXT_F, "note": "公开备注"}},
        ).json()["run_id"]
        _wait_status(client, run_id, ("interrupted",))
        storage = client.app.state.storage
        events = asyncio.run(storage.list_events(run_id))
        sse_lines: list[str] = []
        with client.stream("GET", f"/api/v1/runs/{run_id}/stream", headers={"Last-Event-ID": "0"}) as resp:
            for line in resp.iter_lines():
                sse_lines.append(line)
                if line.startswith("event: interrupt"):
                    break
        sse_text = "\n".join(sse_lines)

        stored_blob = json.dumps(events, ensure_ascii=False)
        sse_blob = sse_text
        for secret in (_PLAINTEXT_A, _PLAINTEXT_B, _PLAINTEXT_C, _PLAINTEXT_D, _PLAINTEXT_E, _PLAINTEXT_F):
            assert secret not in stored_blob and secret not in sse_blob, f"plaintext leaked: {secret}"
        assert MASK_PLACEHOLDER in stored_blob and "公开备注" in stored_blob and "PUB-100" in stored_blob

        iid = _first_iid(client, run_id)
        stored_iids = client.get(f"/api/v1/runs/{run_id}/interrupts").json()["interrupts"]
        payload = stored_iids[0]["payload"]
        assert payload["api_key"] == MASK_PLACEHOLDER and payload["safe_code"] == MASK_PLACEHOLDER
        assert _first_iid(client, run_id) == iid

        # Privileged caller still sees plaintext node outputs in run detail (not polluted by redaction).
        detail = client.get(f"/api/v1/runs/{run_id}").json()
        assert detail["node_outputs"]["vault"]["api_key"] == _PLAINTEXT_A
        # Resume uses graph checkpoint, not masked payload, so it succeeds.
        done = client.post(f"/api/v1/runs/{run_id}/interrupts/{iid}/resume", json={"decision": "approve"}).json()
        assert done["status"] == "succeeded"
        final_events = asyncio.run(storage.list_events(run_id))
        assert all(e["type"] != "run.failed" for e in final_events)
