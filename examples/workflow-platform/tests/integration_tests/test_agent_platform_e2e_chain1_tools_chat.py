"""Ticket 10 E2E chain 1: tools/skills (with SSRF block), agent bindings + 409 conflict, offline chat tool card."""

from __future__ import annotations

import time
import uuid
from typing import TYPE_CHECKING

from tests.integration_tests.platform_e2e_support import (
    api_json,
    cleanup_activity,
    run_browser,
    start_platform,
)

if TYPE_CHECKING:
    from pathlib import Path


def _wait_draft_binding(api_base: str, agent_id: str, tool_id: str, skill_id: str) -> dict[str, object]:
    deadline = time.monotonic() + 12.0
    draft: dict[str, object] = {}
    while time.monotonic() < deadline:
        draft = api_json(api_base, "GET", f"/api/v1/agents/{agent_id}/draft")
        spec = draft.get("spec")
        if isinstance(spec, dict):
            tools = spec.get("tools") or []
            skills = spec.get("skills") or []
            has_tool = any(isinstance(t, dict) and t.get("tool_id") == tool_id for t in tools)
            has_skill = any(isinstance(s, dict) and s.get("skill_id") == skill_id for s in skills)
            if has_tool and has_skill:
                return draft
        time.sleep(0.15)
    msg = f"bindings were not persisted into draft: {draft}"
    raise AssertionError(msg)


def _create_tool_and_skill(page: object, expect: object, tag: str) -> tuple[str, str]:
    tool_id = f"e2e_http_{tag}"
    skill_id = f"e2e_skill_{tag}"
    page.get_by_test_id("pa.nav.tools-skills").click()
    expect(page.get_by_test_id("pa.view.tools-skills")).to_be_visible(timeout=15000)
    page.get_by_test_id("pa.ts.pane.tools").wait_for(state="visible", timeout=10000)
    page.get_by_test_id("pa.tools.create").click()
    expect(page.get_by_test_id("pa.tools.form")).to_be_visible(timeout=10000)
    page.get_by_test_id("pa.tools.form.tool-id").fill(tool_id)
    page.get_by_test_id("pa.tools.form.name").fill(f"E2E HTTP 工具 {tag}")
    page.get_by_test_id("pa.tools.form.description").fill("E2E 工具描述")
    page.get_by_test_id("pa.tools.form.url").fill("http://169.254.169.254/latest/meta-data")
    page.get_by_test_id("pa.tools.form.submit").click()
    expect(page.get_by_test_id("pa.tools.form-error")).to_contain_text("云元数据", timeout=10000)
    page.get_by_test_id("pa.tools.form.url").fill(f"http://127.0.0.1:9/e2e-{tag}")
    page.get_by_test_id("pa.tools.form.submit").click()
    expect(page.get_by_test_id("pa.tools.form")).to_have_count(0, timeout=15000)
    expect(page.get_by_test_id(f"pa.tools.card.{tool_id}")).to_be_visible(timeout=15000)

    page.get_by_test_id("pa.ts.tab.skills").click()
    page.get_by_test_id("pa.skills.create").click()
    expect(page.get_by_test_id("pa.skill.editor")).to_be_visible(timeout=10000)
    page.get_by_test_id("pa.skill.skill-id").fill(skill_id)
    page.get_by_test_id("pa.skill.content.editor").fill(f"---\nname: e2e-skill-{tag}\ndescription: E2E 技能\n---\n\n# 技能说明\nE2E 技能正文 {tag}\n")
    page.get_by_test_id("pa.skill.save").click()
    expect(page.get_by_test_id("pa.skill.save-success")).to_contain_text("新版本不可变", timeout=15000)
    return tool_id, skill_id


def _create_agent_and_bindings(page: object, expect: object, api_base: str, tag: str, tool_id: str, skill_id: str) -> str:
    agent_id = f"e2e_agent_{tag}"
    page.get_by_test_id("pa.nav.agents").click()
    expect(page.get_by_test_id("pa.view.agents")).to_be_visible(timeout=15000)
    page.get_by_test_id("pa.agents.create").click()
    modal = page.get_by_test_id("pa.agents.create-modal")
    expect(modal).to_be_visible(timeout=10000)
    modal.get_by_test_id("pa.agent.field.agent-id").fill(agent_id)
    modal.get_by_test_id("pa.agent.field.title").fill("E2E 链路一助手")
    modal.get_by_test_id("pa.agent.field.system-prompt").fill("你是 E2E 链路一助手,请调用工具核验。")
    modal.get_by_test_id("pa.agent.save-draft").click()
    expect(page.get_by_test_id("pa.agent.field.title")).to_be_visible(timeout=15000)
    page.wait_for_function(f"() => window.location.hash === '#/agents/{agent_id}'", timeout=10000)

    page.get_by_test_id("pa.agent.tab.bindings").click()
    expect(page.get_by_test_id(f"pa.bindings.tool.{tool_id}")).to_be_visible(timeout=15000)
    page.get_by_test_id(f"pa.bindings.tool.{tool_id}").click()
    page.get_by_test_id("pa.bindings.tool.contract_risk_check").click()
    page.get_by_test_id(f"pa.bindings.skill.{skill_id}").click()
    page.get_by_test_id("pa.agent.bindings.save").click()
    _wait_draft_binding(api_base, agent_id, tool_id, skill_id)
    return agent_id


def _verify_conflict_and_chat(page: object, expect: object, api_base: str, agent_id: str) -> None:
    draft = api_json(api_base, "GET", f"/api/v1/agents/{agent_id}/draft")
    spec = dict(draft.get("spec") or {})
    revision = int(draft.get("revision") or 0)
    spec["system_prompt"] = "外部并发修改后的提示词"
    api_json(api_base, "PUT", f"/api/v1/agents/{agent_id}/draft", {"spec": spec, "expected_revision": revision})

    page.get_by_test_id("pa.agent.tab.config").click()
    expect(page.get_by_test_id("pa.agent.field.system-prompt")).to_be_visible(timeout=10000)
    page.get_by_test_id("pa.agent.field.system-prompt").fill("浏览器内冲突保存提示词")
    page.get_by_test_id("pa.agent.save-draft").click()
    expect(page.get_by_test_id("pa.agent.conflict")).to_contain_text("草稿已被他人修改", timeout=10000)
    page.get_by_test_id("pa.agent.reload-draft").click()
    expect(page.get_by_test_id("pa.agent.conflict")).to_have_count(0, timeout=10000)
    expect(page.get_by_test_id("pa.agent.field.system-prompt")).to_have_value("外部并发修改后的提示词", timeout=10000)

    page.get_by_test_id("pa.nav.chat").click()
    expect(page.get_by_test_id("pa.view.chat")).to_be_visible(timeout=15000)
    page.locator(f'option[value="draft:{agent_id}"]').wait_for(state="attached", timeout=15000)
    page.get_by_test_id("pa.chat.agent-select").select_option(f"draft:{agent_id}")
    expect(page.get_by_test_id("pa.chat.gateway-badge")).to_contain_text("内置离线演示模型", timeout=10000)
    page.get_by_test_id("pa.chat.new-thread").click()
    expect(page.get_by_test_id("pa.chat.status")).to_contain_text("未运行", timeout=10000)
    page.get_by_test_id("pa.chat.input").fill("调用工具 contract_risk_check")
    page.get_by_test_id("pa.chat.send").click()
    expect(page.get_by_test_id("pa.chat.status")).to_contain_text("已完成", timeout=25000)
    card = page.locator(".pa-tool-card", has_text="contract_risk_check").first
    expect(card).to_be_visible(timeout=10000)
    expect(card.locator("summary")).to_contain_text("contract_risk_check")
    expect(card.locator("summary")).to_contain_text("success")
    expect(page.get_by_test_id("pa.chat.messages")).to_contain_text("contract_risk_check")


def test_agent_platform_e2e_chain1_tools_chat_agent_flow(tmp_path: Path) -> None:
    tag = uuid.uuid4().hex[:8]
    tool_id = f"e2e_http_{tag}"
    skill_id = f"e2e_skill_{tag}"
    agent_id = f"e2e_agent_{tag}"
    with start_platform(tmp_path) as harness:
        try:

            def flow(page: object, expect: object) -> None:
                created_tool, created_skill = _create_tool_and_skill(page, expect, tag)
                assert (created_tool, created_skill) == (tool_id, skill_id)
                created_agent = _create_agent_and_bindings(page, expect, harness.api_base, tag, tool_id, skill_id)
                _verify_conflict_and_chat(page, expect, harness.api_base, created_agent)

            run_browser(harness.web_base, flow)
        finally:
            cleanup_activity(harness.dsn, agent_ids=[agent_id], tool_ids=[tool_id], skill_ids=[skill_id], tags=[tag])
