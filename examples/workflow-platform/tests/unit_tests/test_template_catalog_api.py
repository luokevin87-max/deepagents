"""API tests for unified business template catalog and legacy template routes."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from workflow_platform.ir.approval_template import INVOICE_APPROVAL_TEMPLATE_IR
from workflow_platform.ir.hardening_templates import builtin_business_templates
from workflow_platform.ir.template_data import (
    CONDITION_INVOICE_TEMPLATE_IR,
    INVOICE_TEMPLATE_IR,
    PARALLEL_INVOICE_TEMPLATE_IR,
)
from workflow_platform.server import create_app


def test_template_catalog_and_item_endpoints_coexist_with_legacy_routes() -> None:
    """`GET /templates` and `/templates/{key}` work without shadowing 4 legacy routes."""
    app = create_app()
    with TestClient(app) as client:
        legacy_expected = {
            "/api/v1/templates/invoice": INVOICE_TEMPLATE_IR,
            "/api/v1/templates/condition": CONDITION_INVOICE_TEMPLATE_IR,
            "/api/v1/templates/approval": INVOICE_APPROVAL_TEMPLATE_IR,
            "/api/v1/templates/parallel": PARALLEL_INVOICE_TEMPLATE_IR,
        }
        for url, expected_ir in legacy_expected.items():
            resp = client.get(url)
            assert resp.status_code == 200
            assert resp.json() == {"ir": expected_ir}

        catalog = client.get("/api/v1/templates")
        assert catalog.status_code == 200
        templates = catalog.json()["templates"]
        assert {t["key"] for t in templates} >= {"invoice_approval", "contract_clause_review", "expense_reimbursement"}

        for key in ("invoice_approval", "contract_clause_review", "expense_reimbursement"):
            item = client.get(f"/api/v1/templates/{key}")
            assert item.status_code == 200
            body = item.json()
            assert body["key"] == key
            assert body["ir"]["workflow_id"] == key
            assert "operation_guide_zh" in body and "branch_rules_zh" in body

        assert client.get("/api/v1/templates/nonexistent_key").status_code == 404
        biz_alias = client.get("/api/v1/business-templates")
        assert biz_alias.status_code == 200
        assert biz_alias.json()["templates"] == templates


def test_builtin_template_run_fallback_supports_new_keys_without_saved_draft() -> None:
    """Run fallback (`_builtin_template` / `_ir_for_run`) resolves new keys directly."""
    app = create_app()
    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/workflows/expense_reimbursement/runs",
            json={"input": {"expense_no": "BX-API-1", "amount": 100, "applicant": "王五"}},
        )
        assert resp.status_code == 200, resp.text


def test_frontend_fallback_json_matches_backend_template_catalog_exactly() -> None:
    """`web/src/business-templates-fallback.json` never drifts from backend IR and guide metadata."""
    path = Path(__file__).resolve().parents[2] / "web" / "src" / "business-templates-fallback.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(payload, list) and len(payload) == 2
    backend_by_key = {item["key"]: item for item in builtin_business_templates()}
    keys = ["key", "title", "workflow_id", "description_zh", "operation_guide_zh", "ir"]
    for entry in payload:
        backend = backend_by_key[entry["key"]]
        expected = {k: backend[k] for k in keys}
        assert entry == expected

    ts_text = path.with_name("business-templates.ts").read_text(encoding="utf-8")
    invoice_guide = backend_by_key["invoice_approval"]["operation_guide_zh"]
    assert f"operation_guide_zh: '{invoice_guide}'" in ts_text
    assert "最终 run 的 end output 字段为 invoice_no/amount/verified/branch" in invoice_guide
    assert "approved_summary" in invoice_guide and "rejected_summary" in invoice_guide and "auto_summary" in invoice_guide
