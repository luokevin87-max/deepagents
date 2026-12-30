"""Unit tests for audit middleware, storage, filtering, RBAC, and failure isolation."""

from __future__ import annotations

import copy
import time
from datetime import datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient

from workflow_platform.ir.template_data import INVOICE_APPROVAL_TEMPLATE_IR
from workflow_platform.redact import mask_sensitive as real_mask
from workflow_platform.server import create_app
from workflow_platform.storage.audit_store import AUDIT_SCHEMA_SQL, AuditStore
from workflow_platform.storage.memory import InMemoryStorage

_SIMPLE_SCRIPT = 'const meta = { name: "audit_asset_demo", description: "demo", phases: ["准备"] };\nphase("准备");\nreturn { ok: true };\n'
_INVOICE_INPUT = {"invoice_no": "INV-2026-001", "amount": 80000, "seller": "示例供应商"}
_PUBLISHER = {"X-User-Id": "alice_ops", "X-User-Role": "publisher"}


def _wait_status(client: TestClient, run_id: str, expected: str, timeout: float = 10.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        last = client.get(f"/api/v1/runs/{run_id}").json()
        if last.get("status") == expected:
            return last
        time.sleep(0.05)
    msg = f"run {run_id} did not reach {expected}: {last}"
    raise AssertionError(msg)


def _pending_interrupt_id(client: TestClient, run_id: str) -> str:
    items = client.get("/api/v1/interrupts", params={"status": "pending", "run_id": run_id}).json()["interrupts"]
    assert items, f"no pending interrupt for {run_id}"
    return str(items[0]["interrupt_id"])


def _start_invoice_run(client: TestClient, workflow_id: str = "wf_audit_demo") -> str:
    resp = client.post(f"/api/v1/modules/{workflow_id}/runs", json={"input": _INVOICE_INPUT}, headers=_PUBLISHER)
    assert resp.status_code == 200, resp.text
    run_id = str(resp.json()["run_id"])
    _wait_status(client, run_id, "interrupted")
    return run_id


def _exercise_six_actions(client: TestClient) -> dict[str, str]:
    ir = copy.deepcopy(INVOICE_APPROVAL_TEMPLATE_IR)
    created = client.post(
        "/api/v1/workflows",
        json={"workflow_id": "wf_audit_demo", "title": "审计演示流程", "draft_ir": ir},
        headers=_PUBLISHER,
    )
    assert created.status_code == 200, created.text
    for _ in range(2):
        saved = client.put("/api/v1/workflows/wf_audit_demo/draft", json={"draft_ir": ir}, headers=_PUBLISHER)
        assert saved.status_code == 200, saved.text
    published = client.post("/api/v1/workflows/wf_audit_demo/publish", json={"change_note": "首次发布"}, headers=_PUBLISHER)
    assert published.status_code == 200, published.text
    again = client.post("/api/v1/workflows/wf_audit_demo/publish", json={"change_note": "重复点击"}, headers=_PUBLISHER)
    assert again.json().get("idempotent") is True

    approver = {"X-User-Id": "user_finance_zhang", "X-User-Role": "finance_lead"}
    run_a = _start_invoice_run(client)
    iid_a = _pending_interrupt_id(client, run_a)
    body_a = {"decision": "approve", "comment": "同意付款", "request_id": "req-audit-a1"}
    assert client.post(f"/api/v1/runs/{run_a}/interrupts/{iid_a}/resume", json=body_a, headers=approver).status_code == 200
    _wait_status(client, run_a, "succeeded")
    replay = client.post(f"/api/v1/runs/{run_a}/interrupts/{iid_a}/resume", json=body_a, headers=approver)
    assert replay.json().get("idempotent") is True

    run_b = _start_invoice_run(client)
    iid_b = _pending_interrupt_id(client, run_b)
    rejected = client.post(
        f"/api/v1/runs/{run_b}/interrupts/{iid_b}/resume",
        json={"decision": "reject", "comment": "发票不符", "request_id": "req-audit-b1"},
        headers=approver,
    )
    assert rejected.status_code == 200
    _wait_status(client, run_b, "succeeded")

    run_c = _start_invoice_run(client)
    assert client.post(f"/api/v1/runs/{run_c}/cancel", headers=_PUBLISHER).status_code == 200
    _wait_status(client, run_c, "cancelled")

    dyn = client.post(
        "/api/v1/dynamic-workflows",
        json={"script": _SIMPLE_SCRIPT, "owner": "alice_ops", "risk": "low", "approved": True},
        headers=_PUBLISHER,
    )
    assert dyn.status_code == 200, dyn.text
    return {"run_a": run_a, "run_b": run_b, "run_c": run_c}


def _assert_six_action_records(events: list[dict[str, Any]], ids: dict[str, str]) -> None:
    by_action: dict[str, list[dict[str, Any]]] = {}
    for ev in events:
        by_action.setdefault(ev["action"], []).append(ev)
    assert {"draft.create", "draft.save", "workflow.publish", "approval.resume", "run.cancel", "dynamic.register"} <= set(by_action)

    creates = [e for e in by_action["draft.create"] if e["target_id"] == "wf_audit_demo"]
    assert len(creates) == 1 and creates[0]["version"] == "1"
    assert creates[0]["actor_id"] == "alice_ops" and creates[0]["target_type"] == "workflow"
    datetime.fromisoformat(creates[0]["ts"])

    saves = [e for e in by_action["draft.save"] if e["target_id"] == "wf_audit_demo"]
    assert [e["version"] for e in saves] == ["3", "2"]  # newest first
    assert all(e["detail"]["http_status"] == 200 for e in saves)
    assert len([e for e in by_action["workflow.publish"] if e["target_id"] == "wf_audit_demo"]) == 1

    resumes = {e["target_id"]: e for e in by_action["approval.resume"] if e["target_id"] in {ids["run_a"], ids["run_b"]}}
    assert resumes[ids["run_a"]]["actor_id"] == "user_finance_zhang"
    assert resumes[ids["run_a"]]["detail"]["decision"] == "approve"
    assert resumes[ids["run_a"]]["detail"]["comment"] == "同意付款"
    assert resumes[ids["run_a"]]["detail"]["approver_role"] == "finance_lead"
    assert resumes[ids["run_a"]]["detail"]["interrupt_id"]
    assert resumes[ids["run_a"]]["detail"]["workflow_id"] == "wf_audit_demo"
    assert resumes[ids["run_a"]]["version"] == "1"
    assert resumes[ids["run_b"]]["detail"]["decision"] == "reject"
    assert len([e for e in by_action["run.cancel"] if e["target_id"] == ids["run_c"]]) == 1
    assert len([e for e in by_action["dynamic.register"] if e["target_id"] == "audit_asset_demo"]) == 1


def test_audit_records_six_actions_with_identity_version_and_decision() -> None:
    """Exercise all six audited actions and verify query filters and field shapes."""
    app = create_app()
    with TestClient(app) as client:
        ids = _exercise_six_actions(client)
        audit_resp = client.get("/api/v1/audit-events", params={"limit": 500})
        assert audit_resp.status_code == 200
        _assert_six_action_records(audit_resp.json()["events"], ids)

        filtered = client.get("/api/v1/audit-events", params={"action": "run.cancel", "target_id": ids["run_c"]}).json()["events"]
        assert len(filtered) == 1
        by_actor = client.get("/api/v1/audit-events", params={"actor_id": "user_finance_zhang", "limit": 50}).json()["events"]
        assert len(by_actor) == 2
        assert {e["action"] for e in by_actor} == {"approval.resume"}


def test_audit_rbac_requires_audit_permission() -> None:
    """Require dedicated `audit` permission for audit queries."""
    app = create_app()
    with TestClient(app) as client:
        for role in ("editor", "viewer", "finance_lead"):
            assert client.get("/api/v1/audit-events", headers={"X-User-Role": role}).status_code == 403
        for headers in ({"X-User-Role": "admin"}, {"X-User-Role": "auditor"}, {"X-Permissions": "audit"}, {}):
            assert client.get("/api/v1/audit-events", headers=headers).status_code == 200


def test_audit_skips_3xx_4xx_uses_header_request_id_and_masks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip non-2xx results, prefer X-Request-ID, clip comments, and apply mask_sensitive."""
    app = create_app()
    with TestClient(app, follow_redirects=False) as client:
        ir = copy.deepcopy(INVOICE_APPROVAL_TEMPLATE_IR)
        redirect_resp = client.post("/api/v1/workflows/", json={"workflow_id": "wf_redir", "draft_ir": ir})
        assert redirect_resp.status_code in (307, 308)
        created = client.post("/api/v1/workflows", json={"workflow_id": "wf_hdr_req", "draft_ir": ir})
        assert created.status_code == 200
        duplicate = client.post("/api/v1/workflows", json={"workflow_id": "wf_hdr_req", "draft_ir": ir})
        assert duplicate.status_code == 409
        conflict = client.put("/api/v1/workflows/wf_hdr_req/draft", json={"draft_ir": ir, "expected_revision": 99})
        assert conflict.status_code == 409
        saved = client.put(
            "/api/v1/workflows/wf_hdr_req/draft",
            json={"draft_ir": ir},
            headers={"X-Request-ID": "header-req-123"},
        )
        assert saved.status_code == 200

        seen: list[dict[str, Any]] = []

        def spy_mask(value: object, **kwargs: Any) -> object:
            if isinstance(value, dict):
                seen.append(value)
            return real_mask(value, **kwargs)

        monkeypatch.setattr("workflow_platform.audit.mask_sensitive", spy_mask)
        assert client.post("/api/v1/workflows/wf_hdr_req/publish", json={}, headers=_PUBLISHER).status_code == 200
        run_id = _start_invoice_run(client, workflow_id="wf_hdr_req")
        iid = _pending_interrupt_id(client, run_id)
        long_comment = "长" * 2500
        resp = client.post(
            f"/api/v1/runs/{run_id}/interrupts/{iid}/resume",
            json={"decision": "approve", "comment": long_comment},
            headers={"X-User-Role": "finance_lead", "X-Request-ID": "resume-req-1"},
        )
        assert resp.status_code == 200
        assert seen and len(seen[-1].get("comment", "")) == 2000

        events = client.get("/api/v1/audit-events", params={"limit": 100}).json()["events"]
        creates = [e for e in events if e["action"] == "draft.create" and e["target_id"] == "wf_hdr_req"]
        assert len(creates) == 1  # 307 to /workflows/ was not recorded
        saves = [e for e in events if e["action"] == "draft.save" and e["target_id"] == "wf_hdr_req"]
        assert len(saves) == 1  # 409 optimistic-lock failure was not recorded
        assert saves[0]["detail"]["request_id"] == "header-req-123"
        resumes = [e for e in events if e["action"] == "approval.resume" and e["target_id"] == run_id]
        assert len(resumes[0]["detail"]["comment"]) == 2000
        assert resumes[0]["detail"]["request_id"] == "resume-req-1"


def test_audit_write_failure_and_nonmatching_routes_do_not_break_responses(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prove audit persistence errors never block business responses and SSE GET is unaffected."""
    app = create_app(sse_heartbeat_interval=0.05)
    ir = copy.deepcopy(INVOICE_APPROVAL_TEMPLATE_IR)
    with TestClient(app) as client:
        store: AuditStore = app.state.audit_store

        async def broken_record(**_kwargs: Any) -> dict[str, Any]:
            msg = "simulated audit storage outage"
            raise RuntimeError(msg)

        monkeypatch.setattr(store, "record", broken_record)
        resp = client.post("/api/v1/workflows", json={"workflow_id": "wf_audit_outage", "title": "容错测试", "draft_ir": ir})
        assert resp.status_code == 200
        run_id = client.post("/api/v1/workflows/wf_audit_outage/runs", json={"ir": ir, "input": _INVOICE_INPUT}).json()["run_id"]
        detail = _wait_status(client, run_id, "interrupted")
        assert detail["status"] == "interrupted"
        seen_types: list[str] = []
        with client.stream("GET", f"/api/v1/runs/{run_id}/stream", headers={"Last-Event-ID": "0"}) as stream_resp:
            assert stream_resp.status_code == 200
            for line in stream_resp.iter_lines():
                if line.startswith("event: "):
                    seen_types.append(line[7:])
                if "interrupt" in seen_types:
                    break
        assert "interrupt" in seen_types
        assert app.state.audit_store is store


async def test_audit_store_in_memory_newest_first_cursor_and_limit() -> None:
    """Verify newest-first order, `before_seq` cursor, and latest-N default pagination."""
    store = AuditStore(InMemoryStorage())
    await store.init()
    for idx in range(230):
        await store.record(
            actor_id="u1" if idx % 2 == 0 else "u2",
            action="draft.save" if idx < 230 else "run.cancel",
            target_type="workflow",
            target_id="wf_1",
            version=str(idx + 1),
            detail={"i": idx},
        )
    default_page = await store.list_events()
    assert len(default_page) == 200
    assert default_page[0]["version"] == "230" and default_page[-1]["version"] == "31"
    first = await store.list_events(limit=10)
    page2 = await store.list_events(limit=10, before_seq=first[-1]["audit_seq"])
    assert [int(r["version"]) for r in page2] == list(range(220, 210, -1))
    assert len(await store.list_events(action="draft.save", limit=500)) == 230
    assert len(await store.list_events(actor_id="u2", limit=500)) == 115
    await store.close()


async def test_audit_store_in_memory_close_blocks_init_record_list() -> None:
    """In-memory `AuditStore` matches Postgres closed semantics for every public entry point."""
    store = AuditStore(InMemoryStorage())
    await store.init()
    await store.close()
    await store.close()  # close is idempotent
    with pytest.raises(RuntimeError, match="已关闭"):
        await store.init()
    with pytest.raises(RuntimeError, match="已关闭"):
        await store.record(actor_id="u1", action="draft.save", target_type="workflow", target_id="wf_1")
    with pytest.raises(RuntimeError, match="已关闭"):
        await store.list_events()


def test_audit_schema_indexes_match_order_by_and_filters() -> None:
    """Composite `(filter_col, audit_seq DESC)` indexes exist and draft `(col, ts)` indexes are cleaned up."""
    for name, col in (
        ("idx_audit_events_action_seq", "action"),
        ("idx_audit_events_target_seq", "target_id"),
        ("idx_audit_events_actor_seq", "actor_id"),
    ):
        assert f"CREATE INDEX IF NOT EXISTS {name} ON audit_events ({col}, audit_seq DESC);" in AUDIT_SCHEMA_SQL
    assert "CREATE INDEX IF NOT EXISTS idx_audit_events_target_ts" not in AUDIT_SCHEMA_SQL
    assert "CREATE INDEX IF NOT EXISTS idx_audit_events_action_ts" not in AUDIT_SCHEMA_SQL
    assert "DROP INDEX IF EXISTS idx_audit_events_target_ts;" in AUDIT_SCHEMA_SQL
    assert "DROP INDEX IF EXISTS idx_audit_events_action_ts;" in AUDIT_SCHEMA_SQL
