"""Ticket 10 E2E chain 5: identity/readonly RBAC, governance approval permissions, and audit log lookup."""

from __future__ import annotations

import time
import uuid
from typing import TYPE_CHECKING

from tests.integration_tests.platform_e2e_support import (
    api_call,
    api_json,
    cleanup_activity,
    run_browser,
    start_platform,
)

if TYPE_CHECKING:
    from pathlib import Path

    from tests.integration_tests.platform_e2e_support import Harness

PUBLISHER_HEADERS = {"X-User-Id": "pub_e2e", "X-User-Role": "publisher"}


def _base_spec(agent_id: str, *, interrupt: bool = False) -> dict[str, object]:
    spec: dict[str, object] = {
        "agent_id": agent_id,
        "title": f"E2E 治理助手 {agent_id}",
        "business_owner": "e2e_owner",
        "tech_owner": "e2e_tech",
        "risk_level": "low",
        "approval_required": False,
        "model": "offline-demo",
        "system_prompt": "你是 E2E 治理测试助手。",
        "tools": [{"tool_id": "contract_risk_check", "tool_version": 1}],
        "no_progress_threshold": 0,
        "memory_enabled": False,
    }
    if interrupt:
        spec["interrupt_on"] = {"contract_risk_check": True}
    return spec


def _seed_published_agent(api_base: str, agent_id: str) -> None:
    api_json(api_base, "POST", "/api/v1/agents", {"spec": _base_spec(agent_id)})
    published = api_json(
        api_base,
        "POST",
        f"/api/v1/agents/{agent_id}/publish",
        {"target_status": "staging", "change_note": "E2E 审计动作", "approver_comment": "同意"},
        headers=PUBLISHER_HEADERS,
    )
    assert published.get("published") is True and int(published.get("version", 0)) == 1, published


def _wait_pending_approvals(api_base: str, agent_id: str, *, expect_count: int) -> list[dict[str, object]]:
    deadline = time.monotonic() + 12.0
    rows: list[dict[str, object]] = []
    while time.monotonic() < deadline:
        payload = api_json(api_base, "GET", f"/api/v1/agent-approvals?agent_id={agent_id}&status=pending")
        raw = payload.get("approvals")
        rows = [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []
        if len(rows) == expect_count:
            return rows
        time.sleep(0.15)
    msg = f"pending approvals expected {expect_count}, got {rows}"
    raise AssertionError(msg)


def _start_pending_chat(page: object, expect: object, agent_id: str) -> None:
    page.get_by_test_id("pa.nav.chat").click()
    expect(page.get_by_test_id("pa.view.chat")).to_be_visible(timeout=15000)
    page.locator(f'option[value="draft:{agent_id}"]').wait_for(state="attached", timeout=15000)
    page.get_by_test_id("pa.chat.agent-select").select_option(f"draft:{agent_id}")
    page.get_by_test_id("pa.chat.new-thread").click()
    expect(page.get_by_test_id("pa.chat.status")).to_contain_text("未运行", timeout=10000)
    page.get_by_test_id("pa.chat.input").fill("调用工具 contract_risk_check")
    page.get_by_test_id("pa.chat.send").click()
    expect(page.get_by_test_id("pa.chat.status")).to_contain_text("待审批", timeout=20000)


def _verify_viewer_rbac(page: object, expect: object, api_base: str, lid: str) -> None:
    page.get_by_test_id("wf.identity.preset").select_option("viewer")
    expect(page.get_by_test_id("wf.identity.current")).to_contain_text("user_viewer", timeout=10000)
    status, payload = api_call(
        api_base,
        "POST",
        "/api/v1/agents",
        {"spec": _base_spec(f"e2e_denied_{uuid.uuid4().hex[:6]}")},
        headers={"X-User-Id": "user_viewer", "X-User-Role": "viewer"},
    )
    assert status == 403 and "权限" in str(payload), (status, payload)
    page.get_by_test_id("pa.nav.agents").click()
    expect(page.get_by_test_id("pa.view.agents")).to_be_visible(timeout=15000)
    expect(page.get_by_test_id("pa.agents.create")).to_be_disabled(timeout=10000)
    assert lid


def _verify_dept_manager_approval(page: object, expect: object, api_base: str, gov_id: str, lid: str) -> None:
    page.get_by_test_id("wf.identity.preset").select_option("dept_manager")
    expect(page.get_by_test_id("wf.identity.current")).to_contain_text("user_dept_li", timeout=10000)
    page.get_by_test_id("pa.nav.governance").click()
    expect(page.get_by_test_id("pa.view.governance")).to_be_visible(timeout=15000)
    page.get_by_test_id("pa.gov.tab.approvals").click()
    expect(page.get_by_test_id(f"pa.gov.agent-item.{lid}")).to_be_visible(timeout=15000)
    approve_btn = page.get_by_test_id(f"pa.gov.agent-approve.{lid}")
    expect(approve_btn).to_be_enabled(timeout=10000)
    expect(page.get_by_test_id(f"pa.gov.agent-noperm.{lid}")).to_have_count(0)
    approve_btn.click()
    expect(page.get_by_test_id("pa.gov.agent-notice")).to_contain_text("恢复已发起", timeout=15000)
    _wait_pending_approvals(api_base, gov_id, expect_count=0)


def _verify_audit_panel(page: object, expect: object) -> None:
    page.get_by_test_id("wf.identity.preset").select_option("custom")
    page.get_by_test_id("wf.identity.user-id").fill("user_audit_admin")
    page.get_by_test_id("wf.identity.roles").fill("admin")
    expect(page.get_by_test_id("wf.identity.current")).to_contain_text("user_audit_admin", timeout=10000)
    page.get_by_test_id("pa.gov.tab.audit").click()
    expect(page.get_by_test_id("pa.gov.audit-panel")).to_be_visible(timeout=15000)
    page.get_by_test_id("pa.gov.audit-action-filter").fill("agent.publish")
    page.get_by_test_id("pa.gov.audit-search").click()
    row = page.locator('[data-testid^="pa.gov.audit-row."]').first
    expect(row).to_be_visible(timeout=15000)
    expect(row).to_contain_text("agent.publish")


def _run_browser_flow(harness: Harness, *, gov_id: str, lid_holder: dict[str, str]) -> None:
    def flow(page: object, expect: object) -> None:
        _start_pending_chat(page, expect, gov_id)
        pending = _wait_pending_approvals(harness.api_base, gov_id, expect_count=1)
        lid = str(pending[0]["lg_interrupt_id"])
        lid_holder["lid"] = lid
        _verify_viewer_rbac(page, expect, harness.api_base, lid)
        _verify_dept_manager_approval(page, expect, harness.api_base, gov_id, lid)
        _verify_audit_panel(page, expect)

    run_browser(harness.web_base, flow)


def test_agent_platform_e2e_chain5_rbac_governance_and_audit(tmp_path: Path) -> None:
    tag = uuid.uuid4().hex[:8]
    gov_id = f"e2e_gov_{tag}"
    pub_id = f"e2e_pub_{tag}"
    lid_holder: dict[str, str] = {}
    with start_platform(tmp_path) as harness:
        try:
            _seed_published_agent(harness.api_base, pub_id)
            api_json(harness.api_base, "POST", "/api/v1/agents", {"spec": _base_spec(gov_id, interrupt=True)})
            _run_browser_flow(harness, gov_id=gov_id, lid_holder=lid_holder)
        finally:
            cleanup_activity(harness.dsn, agent_ids=[gov_id, pub_id], tags=[tag])
