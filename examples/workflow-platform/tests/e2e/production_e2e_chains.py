"""Ticket 22 production hardening headless Playwright chains (templates, audit, RBAC)."""

from __future__ import annotations

import copy
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import TYPE_CHECKING, Any, TypeVar

from playwright.sync_api import expect

from workflow_platform.ir.hardening_templates import CONTRACT_CLAUSE_REVIEW_TEMPLATE_IR

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from playwright.sync_api import Page

T = TypeVar("T")

ADMIN_HEADERS = {"X-User-Role": "admin"}
NO_AUDIT_HEADERS = {"X-Permissions": "run", "X-User-Id": "no_audit"}
ALL_AUDIT_ACTIONS = (
    "draft.create",
    "draft.save",
    "workflow.publish",
    "approval.resume",
    "run.cancel",
    "dynamic.register",
)


def _q(value: object) -> str:
    return urllib.parse.quote(str(value), safe="")


def _api(
    api_base: str,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req_headers: dict[str, str] = dict(headers or {})
    if data is not None:
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"{api_base}{path}", data=data, headers=req_headers, method=method)  # noqa: S310 - loopback only
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - loopback E2E server URL
            raw = resp.read().decode("utf-8")
            return int(resp.status), json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            parsed = {"detail": raw}
        return int(exc.code), parsed if isinstance(parsed, dict) else {"detail": parsed}


def _wait_for(predicate: Callable[[], T | None], timeout: float = 20.0, desc: str = "condition") -> T:
    deadline = time.monotonic() + timeout
    last: Any = None
    while time.monotonic() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(0.15)
    msg = f"timed out waiting for {desc} (last={last!r})"
    raise AssertionError(msg)


def _run_detail(api_base: str, run_id: str) -> dict[str, Any]:
    status, body = _api(api_base, "GET", f"/api/v1/runs/{_q(run_id)}")
    assert status == 200, (status, body)
    return body


def _wait_api_status(api_base: str, run_id: str, wanted: str, timeout: float = 25.0) -> dict[str, Any]:
    def _poll() -> dict[str, Any] | None:
        body = _run_detail(api_base, run_id)
        if body.get("status") == wanted:
            return body
        if body.get("status") in ("failed", "cancelled") and wanted != body.get("status"):
            msg = f"run {run_id} reached {body.get('status')} instead of {wanted}: {body.get('error')}"
            raise AssertionError(msg)
        return None

    return _wait_for(_poll, timeout=timeout, desc=f"run {run_id} status {wanted}")


def _pending_interrupts(api_base: str, run_id: str) -> list[dict[str, Any]]:
    status, body = _api(api_base, "GET", f"/api/v1/interrupts?status=pending&run_id={_q(run_id)}")
    assert status == 200, (status, body)
    return list(body.get("interrupts", []))


def _select_template(page: Page, key: str, guide_keyword: str, present: list[str], absent: list[str]) -> None:
    page.get_by_test_id("wf.view-tab.designer").click()
    page.get_by_test_id("wf.template.select").select_option(key)
    guide = page.get_by_test_id("wf.template.guide")
    expect(guide).to_be_visible(timeout=10000)
    expect(guide).to_contain_text(guide_keyword, timeout=5000)
    for field in present:
        expect(page.get_by_test_id(f"wf.input.{field}")).to_be_visible(timeout=10000)
    for field in absent:
        expect(page.get_by_test_id(f"wf.input.{field}")).to_have_count(0, timeout=5000)


def _put_draft(page: Page, workflow_id: str) -> int:
    url_suffix = f"/api/v1/workflows/{workflow_id}/draft"
    with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith(url_suffix), timeout=20000) as info:
        page.get_by_test_id("wf.draft.save").click()
    return int(info.value.status)


def _save_draft(page: Page, workflow_id: str) -> None:
    code = _put_draft(page, workflow_id)
    if code == 409:
        page.get_by_test_id("wf.draft.load").click()
        expect(page.get_by_test_id("wf.draft.status")).to_contain_text("草稿已加载", timeout=15000)
        code = _put_draft(page, workflow_id)
    assert code == 200, f"draft save failed for {workflow_id}: {code}"
    expect(page.get_by_test_id("wf.draft.status")).to_contain_text("草稿已保存", timeout=15000)


def _publish_template(page: Page, api_base: str, workflow_id: str, note: str) -> int:
    page.get_by_test_id("wf.publish.button").click()
    modal = page.get_by_test_id("wf.publish.modal")
    expect(modal).to_be_visible(timeout=10000)
    page.get_by_test_id("wf.publish.note-input").fill(note)
    suffix = f"/api/v1/workflows/{workflow_id}/publish"
    with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(suffix), timeout=20000) as info:
        page.get_by_test_id("wf.publish.confirm").click()
    assert int(info.value.status) == 200, f"publish failed: {info.value.text()}"
    published = info.value.json()
    version = int(published["version"])
    expect(page.get_by_test_id("wf.publish.result")).to_be_visible(timeout=20000)
    expect(page.get_by_test_id("wf.publish.result")).to_contain_text("发布成功", timeout=10000)
    expect(modal).not_to_be_visible(timeout=10000)
    s_ver, ver_body = _api(api_base, "GET", f"/api/v1/workflows/{_q(workflow_id)}/versions")
    assert s_ver == 200 and int(ver_body.get("latest_version") or 0) >= version, ver_body
    return version


def _fill_inputs(page: Page, values: dict[str, str]) -> None:
    for name, value in values.items():
        locator = page.get_by_test_id(f"wf.input.{name}")
        locator.fill(value)
        expect(locator).to_have_value(value)


def _start_trial(page: Page, workflow_id: str) -> str:
    suffix = f"/api/v1/workflows/{workflow_id}/runs"
    with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(suffix), timeout=20000) as info:
        page.get_by_test_id("wf.run.button").click()
    assert int(info.value.status) == 200, f"trial start failed: {info.value.text()}"
    run_id = str(info.value.json()["run_id"])
    assert run_id, info.value.json()
    return run_id


def _decide_in_center(page: Page, api_base: str, run_id: str, decision: str, comment: str) -> None:
    pending = _pending_interrupts(api_base, run_id)
    assert len(pending) == 1, f"expected 1 pending interrupt for {run_id}, got {pending}"
    iid = str(pending[0]["interrupt_id"])
    page.get_by_test_id("wf.view-tab.approval-center").click()
    expect(page.get_by_test_id("approval-center.view")).to_be_visible(timeout=10000)
    page.get_by_test_id("ac.refresh").click()
    btn = page.get_by_test_id(f"ac.{decision}.{iid}")
    expect(btn).to_be_visible(timeout=20000)
    btn.click()
    modal = page.get_by_test_id("ac.modal")
    expect(modal).to_be_visible(timeout=5000)
    page.get_by_test_id("ac.modal.comment").fill(comment)
    suffix = f"/api/v1/runs/{run_id}/interrupts/{iid}/resume"
    with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(suffix), timeout=20000) as info:
        page.get_by_test_id("ac.modal.confirm").click()
    assert int(info.value.status) == 200, f"resume failed: {info.value.text()}"
    expect(modal).not_to_be_visible(timeout=30000)
    page.get_by_test_id("wf.view-tab.designer").click()
    expect(page.get_by_test_id("wf.designer.view")).to_be_visible(timeout=10000)


def _run_hitl_trial(
    page: Page,
    api_base: str,
    workflow_id: str,
    expected_role: str,
    decision: str,
    comment: str,
) -> dict[str, Any]:
    run_id = _start_trial(page, workflow_id)
    expect(page.get_by_test_id("wf.run.status")).to_contain_text("等待审批", timeout=20000)
    paused = _wait_api_status(api_base, run_id, "interrupted")
    assert paused["status"] == "interrupted"
    pending = _pending_interrupts(api_base, run_id)
    assert len(pending) == 1 and pending[0].get("approver_role") == expected_role, pending
    _decide_in_center(page, api_base, run_id, decision, comment)
    expect(page.get_by_test_id("wf.run.status")).to_contain_text("已完成", timeout=20000)
    expect(page.get_by_test_id("wf.run.output")).not_to_be_empty(timeout=10000)
    return _wait_api_status(api_base, run_id, "succeeded")


def _contract_approval_cases(page: Page, api_base: str, wf_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    _fill_inputs(page, {"contract_no": "RISK-E2E-100", "amount": "5000", "seller": "风险合同供应商"})
    approved = _run_hitl_trial(page, api_base, wf_id, "general_manager", "approve", "合同复核通过-E2E")
    out_ok = approved["output"]
    assert out_ok.get("result") == "approved" and out_ok.get("decision") == "approve", out_ok
    assert out_ok.get("comment") == "合同复核通过-E2E", out_ok

    _fill_inputs(page, {"contract_no": "RISK-E2E-101", "amount": "5000", "seller": "风险合同供应商"})
    rejected = _run_hitl_trial(page, api_base, wf_id, "general_manager", "reject", "合同条款驳回-E2E")
    out_rej = rejected["output"]
    assert out_rej.get("result") == "rejected" and out_rej.get("comment") == "合同条款驳回-E2E", out_rej
    assert rejected["run_id"] != approved["run_id"], "second trial must create a distinct run"
    return approved, rejected


def _run_contract_chain(page: Page, api_base: str, artifact_dir: Path) -> dict[str, Any]:
    key, wf_id = "contract_clause_review", "contract_clause_review"
    _select_template(page, key, "合同", ["contract_no", "amount", "seller"], ["invoice_no"])
    _save_draft(page, wf_id)
    pub_version = _publish_template(page, api_base, wf_id, "合同模板E2E发布")
    approved, rejected = _contract_approval_cases(page, api_base, wf_id)

    _fill_inputs(page, {"contract_no": "HT-E2E-OK", "amount": "5000", "seller": "风险合同供应商"})
    auto_run_id = _start_trial(page, wf_id)
    expect(page.get_by_test_id("wf.run.status")).to_contain_text("已完成", timeout=20000)
    auto_detail = _wait_api_status(api_base, auto_run_id, "succeeded")
    assert auto_detail["output"].get("result") == "auto_approved", auto_detail["output"]
    assert _pending_interrupts(api_base, auto_run_id) == []
    expect(page.get_by_test_id("wf.run.output")).to_contain_text("auto_approved", timeout=5000)
    page.screenshot(path=str(artifact_dir / "t22_templates_completed.png"), full_page=True)
    return {
        "published_version": pub_version,
        "approval_run_id": approved["run_id"],
        "reject_run_id": rejected["run_id"],
        "auto_run_id": auto_run_id,
        "results": ["approved", "rejected", "auto_approved"],
    }


def _run_expense_chain(page: Page, api_base: str) -> dict[str, Any]:
    key, wf_id = "expense_reimbursement", "expense_reimbursement"
    _select_template(page, key, "报销", ["expense_no", "amount", "applicant"], ["invoice_no"])
    _save_draft(page, wf_id)
    pub_version = _publish_template(page, api_base, wf_id, "报销模板E2E发布")
    _fill_inputs(page, {"expense_no": "INVALID-E2E-1", "amount": "6000", "applicant": "张三"})
    detail = _run_hitl_trial(page, api_base, wf_id, "dept_manager", "approve", "报销复核通过-E2E")
    out = detail["output"]
    assert out.get("result") == "approved" and out.get("comment") == "报销复核通过-E2E", out
    return {"published_version": pub_version, "approval_run_id": detail["run_id"], "results": ["approved"]}


def _run_invoice_chain(page: Page, api_base: str, artifact_dir: Path) -> dict[str, Any]:
    key, wf_id = "invoice_approval", "invoice_approval"
    _select_template(page, key, "发票", ["invoice_no", "amount", "seller"], [])
    _save_draft(page, wf_id)
    pub_version = _publish_template(page, api_base, wf_id, "发票模板E2E发布")
    _fill_inputs(page, {"invoice_no": "INV-E2E-T22", "amount": "88000", "seller": "发票供应商E2E"})
    detail = _run_hitl_trial(page, api_base, wf_id, "finance_lead", "approve", "发票大额审批通过-E2E")
    summary = (detail.get("node_outputs") or {}).get("approved_summary") or {}
    assert detail["output"] and summary.get("result") == "approved", detail.get("node_outputs")
    assert summary.get("comment") == "发票大额审批通过-E2E", summary
    page.screenshot(path=str(artifact_dir / "t22_audit_verified.png"), full_page=True)
    return {"published_version": pub_version, "approval_run_id": detail["run_id"], "results": [summary["result"]]}


def _ensure_draft_create(api_base: str) -> str:
    wf_id = f"e2e_t22_audit_create_{int(time.time() * 1000)}"
    draft_ir = copy.deepcopy(CONTRACT_CLAUSE_REVIEW_TEMPLATE_IR)
    draft_ir["workflow_id"] = wf_id
    status, body = _api(api_base, "POST", "/api/v1/workflows", {"workflow_id": wf_id, "title": draft_ir["title"], "draft_ir": draft_ir})
    assert status == 200 and body.get("workflow_id") == wf_id, (status, body)
    return wf_id


def _audit_events(api_base: str, **params: object) -> list[dict[str, Any]]:
    qs = urllib.parse.urlencode({k: str(v) for k, v in params.items()})
    path = f"/api/v1/audit-events?{qs}" if qs else "/api/v1/audit-events"
    status, body = _api(api_base, "GET", path, headers=ADMIN_HEADERS)
    assert status == 200, (status, body)
    return list(body.get("events", []))


def _check_approval_audit(api_base: str, run_id: str, decision: str, comment: str) -> None:
    events = _audit_events(api_base, action="approval.resume", target_id=run_id, limit=100)
    matches = [
        e
        for e in events
        if e.get("target_id") == run_id and (e.get("detail") or {}).get("decision") == decision and (e.get("detail") or {}).get("comment") == comment
    ]
    assert matches, f"approval.resume audit missing for {run_id}/{decision}: {events}"
    ev = matches[0]
    assert isinstance(ev.get("actor_id"), str) and ev["actor_id"], ev
    assert ev.get("version") and ev.get("ts"), ev


def _check_workflow_version_audit(events: list[dict[str, Any]], action: str, workflow_id: str) -> None:
    matches = [e for e in events if e.get("action") == action and e.get("target_id") == workflow_id]
    assert matches, f"{action} audit missing for {workflow_id}"
    assert any(
        e.get("version") is not None and str(e["version"]).isdigit() and isinstance(e.get("actor_id"), str) and e["actor_id"] for e in matches
    ), matches


def _cancelled_audit_targets(api_base: str, all_events: list[dict[str, Any]]) -> list[str]:
    cancels = [e for e in all_events if e.get("action") == "run.cancel" and e.get("target_id")]
    cancelled_ids: list[str] = []
    for event in cancels[:20]:
        target = str(event["target_id"])
        if _api(api_base, "GET", f"/api/v1/runs/{_q(target)}")[1].get("status") == "cancelled":
            cancelled_ids.append(target)
    assert cancelled_ids, f"run.cancel audit for a cancelled run missing: {cancels}"
    return cancelled_ids


def _verify_audit_closure(api_base: str, contract: dict[str, Any], expense: dict[str, Any], invoice: dict[str, Any]) -> list[str]:
    created_wf = _ensure_draft_create(api_base)
    all_events = _audit_events(api_base, limit=1000)
    seqs = [int(e["audit_seq"]) for e in all_events]
    assert seqs == sorted(seqs, reverse=True), "audit events must be ordered by audit_seq desc"
    present = {str(e.get("action")) for e in all_events}
    missing = set(ALL_AUDIT_ACTIONS) - present
    assert not missing, f"missing audit actions: {missing}, present={present}"

    _check_approval_audit(api_base, contract["approval_run_id"], "approve", "合同复核通过-E2E")
    _check_approval_audit(api_base, contract["reject_run_id"], "reject", "合同条款驳回-E2E")
    _check_approval_audit(api_base, expense["approval_run_id"], "approve", "报销复核通过-E2E")
    _check_approval_audit(api_base, invoice["approval_run_id"], "approve", "发票大额审批通过-E2E")

    for wf_id in ("contract_clause_review", "expense_reimbursement", "invoice_approval"):
        _check_workflow_version_audit(all_events, "draft.save", wf_id)
        _check_workflow_version_audit(all_events, "workflow.publish", wf_id)
    assert any(e.get("action") == "draft.create" and e.get("target_id") == created_wf for e in all_events)

    assert any(
        e.get("action") == "dynamic.register"
        and (e.get("target_id") == "e2e_dyn_cross_track" or (e.get("detail") or {}).get("name") == "e2e_dyn_cross_track")
        for e in all_events
    ), "dynamic.register audit for e2e_dyn_cross_track missing"
    return _cancelled_audit_targets(api_base, all_events)


def run_production_chains(page: Page, api_base: str, web_base: str, artifact_dir: Path) -> dict[str, Any]:
    """Run all three Chinese templates through UI draft/publish/trial/HITL and verify D1 audit."""
    del web_base
    artifact_dir.mkdir(parents=True, exist_ok=True)
    contract = _run_contract_chain(page, api_base, artifact_dir)
    expense = _run_expense_chain(page, api_base)
    invoice = _run_invoice_chain(page, api_base, artifact_dir)
    cancelled_targets = _verify_audit_closure(api_base, contract, expense, invoice)
    rbac_status, _ = _api(api_base, "GET", "/api/v1/audit-events", headers=NO_AUDIT_HEADERS)
    assert rbac_status == 403, f"expected 403 without audit permission, got {rbac_status}"
    approval_run_ids = [
        contract["approval_run_id"],
        contract["reject_run_id"],
        expense["approval_run_id"],
        invoice["approval_run_id"],
    ]
    return {
        "templates": {
            "contract_clause_review": contract,
            "expense_reimbursement": expense,
            "invoice_approval": invoice,
        },
        "verified_audit_actions": list(ALL_AUDIT_ACTIONS),
        "approval_run_ids": approval_run_ids,
        "cancelled_audit_run_ids": cancelled_targets,
        "rbac_denied": True,
    }
