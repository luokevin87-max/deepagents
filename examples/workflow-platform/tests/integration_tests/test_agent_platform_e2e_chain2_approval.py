"""Ticket 10 E2E chain 2: HITL approval via chat card (side effect once) and rejection via governance center."""

from __future__ import annotations

import time
import uuid
from typing import TYPE_CHECKING

from langchain_core.messages import ToolMessage

from tests.integration_tests.platform_e2e_support import (
    api_json,
    cleanup_activity,
    run_browser,
    start_platform,
)
from workflow_platform.platform.model_resolver import OfflineDemoChatModel
from workflow_platform.registry import ToolDefinition, default_tool_registry

if TYPE_CHECKING:
    from pathlib import Path


class _ApprovalModel(OfflineDemoChatModel):
    tool_id: str = ""

    def _decide(self, messages: list[object]) -> tuple[str, list[dict[str, object]]]:
        tms = [m for m in messages if isinstance(m, ToolMessage)]
        if tms:
            return f"审批后工具已完成: {tms[-1].content}", []
        return "请求执行受控支付工具", [{"name": self.tool_id, "args": {"amount": 66}, "id": "tc_e2e_chain2_pay"}]


def _register_pay_tool(app: object, tool_id: str, calls: list[dict[str, object]]) -> None:
    def runner(inputs: dict[str, object]) -> dict[str, object]:
        calls.append(dict(inputs))
        return {"paid_amount": inputs.get("amount"), "count": len(calls)}

    registry = getattr(app.state, "tool_registry", None) or default_tool_registry()
    app.state.tool_registry = registry
    registry.register(
        ToolDefinition(
            tool_id=tool_id,
            title="E2E 受控支付工具",
            input_schema={"type": "object", "properties": {"amount": {"type": "integer"}}, "required": ["amount"]},
            output_schema={"type": "object"},
            runner=runner,
            side_effect="write",
        )
    )


def _agent_spec(agent_id: str, tool_id: str) -> dict[str, object]:
    return {
        "agent_id": agent_id,
        "title": "E2E 审批链路助手",
        "model": "offline-demo",
        "system_prompt": "你是支付审批测试助手,只通过受控支付工具执行。",
        "tools": [{"tool_id": tool_id, "tool_version": 1}],
        "interrupt_on": {tool_id: True},
        "no_progress_threshold": 0,
        "memory_enabled": False,
    }


def _wait_pending_approval(api_base: str, agent_id: str, *, expect_count: int = 1) -> list[dict[str, object]]:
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


def _start_chat_run(page: object, expect: object, agent_id: str, text: str) -> None:
    page.get_by_test_id("pa.nav.chat").click()
    expect(page.get_by_test_id("pa.view.chat")).to_be_visible(timeout=15000)
    page.locator(f'option[value="draft:{agent_id}"]').wait_for(state="attached", timeout=15000)
    page.get_by_test_id("pa.chat.agent-select").select_option(f"draft:{agent_id}")
    page.get_by_test_id("pa.chat.new-thread").click()
    expect(page.get_by_test_id("pa.chat.status")).to_contain_text("未运行", timeout=10000)
    page.get_by_test_id("pa.chat.input").fill(text)
    page.get_by_test_id("pa.chat.send").click()
    expect(page.get_by_test_id("pa.chat.status")).to_contain_text("待审批", timeout=20000)
    expect(page.get_by_test_id("pa.hitl.submit")).to_be_visible(timeout=15000)


def _run_browser_flow(page: object, expect: object, api_base: str, agent_id: str, calls: list[dict[str, object]]) -> None:
    _start_chat_run(page, expect, agent_id, "执行受控支付审批工具")
    expect(page.get_by_test_id("pa.hitl.submit")).to_be_visible(timeout=15000)
    assert len(calls) == 0, f"工具在审批前已产生副作用: {calls}"
    card_test_id = page.locator('[data-testid^="pa.hitl.card."]').first.get_attribute("data-testid")
    lid = str(card_test_id or "").split("pa.hitl.card.", 1)[-1]
    assert lid, card_test_id
    page.get_by_test_id(f"pa.hitl.btn.{lid}.approve").click()
    page.get_by_test_id("pa.hitl.submit").click()
    expect(page.get_by_test_id("pa.chat.status")).to_contain_text("已完成", timeout=25000)
    assert len(calls) == 1 and calls[0].get("amount") == 66, f"批准后副作用次数非 1: {calls}"
    expect(page.locator('[data-testid^="pa.hitl.resolved."]').first).to_be_visible(timeout=10000)
    expect(page.get_by_test_id("pa.hitl.submit")).to_have_count(0, timeout=10000)

    _start_chat_run(page, expect, agent_id, "执行受控支付审批工具-待驳回")
    pending = _wait_pending_approval(api_base, agent_id, expect_count=1)
    lid2 = str(pending[0]["lg_interrupt_id"])
    assert lid2 != lid
    page.get_by_test_id("pa.nav.governance").click()
    expect(page.get_by_test_id("pa.view.governance")).to_be_visible(timeout=15000)
    page.get_by_test_id("pa.gov.tab.approvals").click()
    expect(page.get_by_test_id(f"pa.gov.agent-item.{lid2}")).to_be_visible(timeout=15000)
    page.get_by_test_id(f"pa.gov.comment.{lid2}").fill("E2E 驳回意见:金额超限不批准")
    page.get_by_test_id(f"pa.gov.agent-reject.{lid2}").click()
    expect(page.get_by_test_id("pa.gov.agent-notice")).to_contain_text("恢复已发起", timeout=15000)
    assert len(calls) == 1, f"驳回后工具副作用不应执行: {calls}"
    _wait_pending_approval(api_base, agent_id, expect_count=0)


def test_agent_platform_e2e_chain2_approval_approve_and_reject(tmp_path: Path) -> None:
    tag = uuid.uuid4().hex[:8]
    agent_id = f"e2e_appro_{tag}"
    tool_id = f"e2e_pay_{tag}"
    calls: list[dict[str, object]] = []
    with start_platform(tmp_path, model_factory=lambda _name: _ApprovalModel(tool_id=tool_id)) as harness:
        try:
            _register_pay_tool(harness.app, tool_id, calls)
            api_json(harness.api_base, "POST", "/api/v1/agents", {"spec": _agent_spec(agent_id, tool_id)})
            run_browser(
                harness.web_base,
                lambda page, expect: _run_browser_flow(page, expect, harness.api_base, agent_id, calls),
            )
        finally:
            cleanup_activity(harness.dsn, agent_ids=[agent_id], tags=[tag])
