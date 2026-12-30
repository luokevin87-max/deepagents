"""Unit tests for Chinese hardening templates business semantics and registry schemas."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import jsonschema
import pytest
from fastapi.testclient import TestClient

from workflow_platform.compiler.state_graph import compile_workflow
from workflow_platform.ir.approval_template import INVOICE_APPROVAL_TEMPLATE_IR
from workflow_platform.ir.hardening_templates import (
    CONTRACT_CLAUSE_REVIEW_TEMPLATE_IR,
    EXPENSE_REIMBURSEMENT_TEMPLATE_IR,
    HARDENING_TEMPLATES,
    builtin_business_templates,
)
from workflow_platform.ir.validate import compute_ir_sha256, validate_workflow
from workflow_platform.registry import default_agent_registry, default_tool_registry
from workflow_platform.server import create_app


def _wait_terminal(client: TestClient, run_id: str, wanted: set[str], timeout: float = 10.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        last = client.get(f"/api/v1/runs/{run_id}").json()
        if last.get("status") in wanted:
            return last
        time.sleep(0.03)
    msg = f"run {run_id} did not reach {wanted}: {last}"
    raise AssertionError(msg)


@pytest.mark.parametrize("template", HARDENING_TEMPLATES, ids=lambda t: t["key"])
def test_templates_validate_and_compile(template: dict[str, Any]) -> None:
    """All three Chinese templates pass IR validation and compile."""
    ir = template["ir"]
    report = validate_workflow(ir)
    assert report.valid, [issue.model_dump() for issue in report.issues]
    compiled = compile_workflow(ir)
    assert compiled is not None
    for key in ("title", "description", "branch_rules_zh", "operation_guide_zh"):
        assert template[key]
    guide = template["operation_guide_zh"]
    for marker in ("入口路径", "字段示例", "审批角色", "驳回", "防错提示"):
        assert marker in guide


def test_invoice_seller_required_in_metadata_and_ir_hash_unchanged() -> None:
    """Invoice metadata marks `seller` required without changing legacy IR hash."""
    catalog = builtin_business_templates()
    invoice = next(item for item in catalog if item["key"] == "invoice_approval")
    seller_field = next(f for f in invoice["input_fields"] if f["name"] == "seller")
    assert seller_field["required"] is True
    assert compute_ir_sha256(invoice["ir"]) == compute_ir_sha256(INVOICE_APPROVAL_TEMPLATE_IR)


def test_registry_extractors_and_tools_match_declared_schemas() -> None:
    """Runner outputs conform to declared output_schema and include summary fields."""
    agents = default_agent_registry()
    tools = default_tool_registry()
    contract_tpl = agents.get("contract_clause_extractor")
    expense_tpl = agents.get("expense_extractor")
    assert contract_tpl is not None and expense_tpl is not None
    c_out = asyncio.run(contract_tpl.run({"contract_no": "HT-1", "amount": 10, "seller": "S"}))
    e_out = asyncio.run(expense_tpl.run({"expense_no": "BX-1", "amount": 10, "applicant": "A"}))
    jsonschema.validate(c_out, contract_tpl.output_schema)
    jsonschema.validate(e_out, expense_tpl.output_schema)
    assert c_out["clause_summary"] and e_out["category"]
    for tool_id, payload in (
        ("contract_risk_check", {"contract_no": "HT-1", "amount": 10}),
        ("expense_policy_check", {"expense_no": "BX-1", "amount": 10}),
    ):
        tool = tools.get(tool_id)
        assert tool is not None
        out = asyncio.run(tool.run(payload))
        jsonschema.validate(out, tool.output_schema)


@pytest.mark.parametrize(
    ("workflow_id", "id_field", "bad_prefix"),
    [
        ("contract_clause_review", "contract_no", "RISK"),
        ("expense_reimbursement", "expense_no", "INVALID"),
    ],
)
def test_low_amount_clean_auto_approves_and_low_amount_dirty_pauses(workflow_id: str, id_field: str, bad_prefix: str) -> None:
    """Clean low amount auto-approves; dirty low amount still enters approval."""
    app = create_app()
    with TestClient(app) as client:
        clean = client.post(
            f"/api/v1/workflows/{workflow_id}/runs", json={"input": {id_field: "OK-1", "amount": 100, "seller": "S", "applicant": "A"}}
        )
        assert clean.status_code == 200, clean.text
        clean_detail = _wait_terminal(client, clean.json()["run_id"], {"succeeded", "failed"})
        assert clean_detail["status"] == "succeeded", clean_detail
        assert clean_detail["output"]["result"] == "auto_approved"

        dirty = client.post(
            f"/api/v1/workflows/{workflow_id}/runs",
            json={
                "input": {id_field: f"{bad_prefix}-1", "amount": 5000 if workflow_id.startswith("contract") else 500, "seller": "S", "applicant": "A"}
            },
        )
        assert dirty.status_code == 200, dirty.text
        dirty_detail = _wait_terminal(client, dirty.json()["run_id"], {"interrupted", "succeeded", "failed"})
        assert dirty_detail["status"] == "interrupted", dirty_detail
        assert client.post(f"/api/v1/runs/{dirty.json()['run_id']}/cancel").status_code == 200


@pytest.mark.parametrize(
    ("workflow_id", "payload", "role"),
    [
        ("contract_clause_review", {"contract_no": "HT-HIGH", "amount": 250000, "seller": "甲公司"}, "general_manager"),
        ("expense_reimbursement", {"expense_no": "BX-HIGH", "amount": 50000, "applicant": "李四"}, "dept_manager"),
    ],
)
@pytest.mark.parametrize(("decision", "expected_result"), [("approve", "approved"), ("reject", "rejected")])
def test_high_amount_approve_and_reject_produce_distinct_results(
    workflow_id: str,
    payload: dict[str, Any],
    role: str,
    decision: str,
    expected_result: str,
) -> None:
    """Approve/reject branches emit distinct result/decision/comment fields."""
    app = create_app()
    with TestClient(app) as client:
        started = client.post(f"/api/v1/workflows/{workflow_id}/runs", json={"input": payload})
        assert started.status_code == 200, started.text
        run_id = started.json()["run_id"]
        _wait_terminal(client, run_id, {"interrupted"})
        items = client.get("/api/v1/interrupts", params={"status": "pending", "run_id": run_id}).json()["interrupts"]
        assert items
        resp = client.post(
            f"/api/v1/runs/{run_id}/interrupts/{items[0]['interrupt_id']}/resume",
            json={"decision": decision, "comment": "复核意见-01"},
            headers={"X-User-Role": role},
        )
        assert resp.status_code == 200, resp.text
        detail = _wait_terminal(client, run_id, {"succeeded", "failed"})
        assert detail["status"] == "succeeded", detail
        out = detail["output"]
        assert out["result"] == expected_result
        assert out["decision"] == decision
        assert out["comment"] == "复核意见-01"
        assert out["amount"] == payload["amount"]


def test_high_threshold_branch_conditions_reference_valid_upstream_fields() -> None:
    """High-priority branch is `amount >= threshold OR flag == false` in `or` combinator."""
    for ir, flag, threshold in (
        (CONTRACT_CLAUSE_REVIEW_TEMPLATE_IR, "compliant", 100000),
        (EXPENSE_REIMBURSEMENT_TEMPLATE_IR, "verified", 10000),
    ):
        cond = next(n for n in ir["nodes"] if n["type"] == "condition")
        branch = cond["config"]["branches"][0]
        assert branch["combinator"] == "or"
        ops = [(row["left"]["content"], row["op"], row["right"]["content"]) for row in branch["conditions"]]
        assert any(op == "gte" and right == threshold for _left, op, right in ops)
        assert any(left[1] == flag and op == "eq" and right is False for left, op, right in ops)
