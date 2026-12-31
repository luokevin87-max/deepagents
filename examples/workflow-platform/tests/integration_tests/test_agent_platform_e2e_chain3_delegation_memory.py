"""Ticket 10 E2E chain 3: supervisor delegation (inline + pinned ref member) and memory center governance."""

from __future__ import annotations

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

    from tests.integration_tests.platform_e2e_support import Harness


def _member_spec(agent_id: str) -> dict[str, object]:
    return {
        "agent_id": agent_id,
        "title": "E2E 已发布成员",
        "business_owner": "e2e_owner",
        "tech_owner": "e2e_tech",
        "model": "offline-demo",
        "system_prompt": "你是 E2E 已发布成员,请给出简洁结论。",
        "tools": [{"tool_id": "contract_risk_check", "tool_version": 1}],
        "no_progress_threshold": 0,
        "memory_enabled": False,
    }


def _supervisor_spec(supervisor_id: str, member_id: str) -> dict[str, object]:
    return {
        "agent_id": supervisor_id,
        "title": "E2E 团队主管",
        "business_owner": "e2e_owner",
        "tech_owner": "e2e_tech",
        "model": "offline-demo",
        "system_prompt": "你是团队主管,支持记住要点并委派团队处理任务。",
        "tools": [{"tool_id": "contract_risk_check", "tool_version": 1}],
        "subagents": [
            {
                "name": "inline_member",
                "description": "内联成员职责",
                "system_prompt": "你是内联成员,请完成子任务。",
                "model": "offline-demo",
                "tools": [{"tool_id": "contract_risk_check", "tool_version": 1}],
            },
            {"ref_agent_id": member_id, "ref_agent_version": 1, "alias_name": "pin_member"},
        ],
        "memory_enabled": True,
        "scene_memory": {"enabled": True},
        "no_progress_threshold": 0,
    }


def _publish_member(api_base: str, member_id: str) -> None:
    api_json(api_base, "POST", "/api/v1/agents", {"spec": _member_spec(member_id)})
    published = api_json(
        api_base,
        "POST",
        f"/api/v1/agents/{member_id}/publish",
        {"target_status": "staging", "change_note": "E2E 成员 v1", "approver_comment": "同意"},
    )
    assert published.get("published") is True and int(published.get("version", 0)) == 1, published


def _send_chat(page: object, expect: object, text: str, *, timeout: int = 25000) -> None:
    page.get_by_test_id("pa.chat.input").fill(text)
    page.get_by_test_id("pa.chat.send").click()
    expect(page.get_by_test_id("pa.chat.status")).to_contain_text("已完成", timeout=timeout)


def _assert_personal_memory(api_base: str, tag: str) -> str:
    overview = api_json(api_base, "GET", "/api/v1/agent-memory/overview")
    raw_users = overview.get("user_ids")
    user_ids = [str(uid) for uid in raw_users] if isinstance(raw_users, list) else []
    assert user_ids, overview
    uid = user_ids[0]
    detail = api_json(api_base, "GET", f"/api/v1/agent-memory/users/{uid}")
    files = detail.get("files")
    file_rows = [item for item in files if isinstance(item, dict)] if isinstance(files, list) else []
    assert any(tag in str(item.get("content") or "") for item in file_rows), detail
    return uid


def _verify_memory_center(page: object, expect: object, api_base: str, *, uid: str, scene_id: str, memory_id: str, tag: str) -> None:
    page.get_by_test_id("pa.nav.memory").click()
    expect(page.get_by_test_id("pa.view.memory")).to_be_visible(timeout=15000)
    page.get_by_test_id(f"pa.mem.node.user.{uid}").click()
    expect(page.get_by_test_id("pa.mem.view.user")).to_be_visible(timeout=15000)
    expect(page.get_by_test_id("pa.mem.file-content")).to_contain_text("财务场景偏好先审合同", timeout=10000)
    page.get_by_test_id(f"pa.mem.node.scene.{scene_id}").click()
    expect(page.get_by_test_id("pa.mem.view.scene")).to_be_visible(timeout=15000)
    expect(page.get_by_test_id(f"pa.mem.entry.{memory_id}")).to_be_visible(timeout=15000)
    page.get_by_test_id(f"pa.mem.revise.{memory_id}").click()
    expect(page.get_by_test_id("pa.mem.confirm-modal")).to_be_visible(timeout=10000)
    page.get_by_test_id("pa.mem.modal-content").fill(f"修订后的场景沉淀经验 {tag}")
    page.get_by_test_id("pa.mem.modal-reason").fill("E2E 人工复核修正")
    page.get_by_test_id("pa.mem.modal-ok").click()
    expect(page.get_by_test_id("pa.mem.confirm-modal")).to_have_count(0, timeout=15000)
    expect(page.get_by_test_id(f"pa.mem.entry.{memory_id}")).to_contain_text(f"修订后的场景沉淀经验 {tag}", timeout=10000)
    scene = api_json(api_base, "GET", f"/api/v1/agent-memory/scenes/{scene_id}")
    entries = [item for item in (scene.get("entries") or []) if isinstance(item, dict)]
    entry = next((item for item in entries if item.get("memory_id") == memory_id), {})
    assert f"修订后的场景沉淀经验 {tag}" in str(entry.get("content") or ""), scene


def _run_browser_flow(harness: Harness, *, sup_id: str, scene_id: str, memory_id: str, tag: str) -> None:
    def flow(page: object, expect: object) -> None:
        page.get_by_test_id("pa.nav.chat").click()
        expect(page.get_by_test_id("pa.view.chat")).to_be_visible(timeout=15000)
        page.locator(f'option[value="draft:{sup_id}"]').wait_for(state="attached", timeout=15000)
        page.get_by_test_id("pa.chat.agent-select").select_option(f"draft:{sup_id}")
        page.get_by_test_id("pa.chat.new-thread").click()
        expect(page.get_by_test_id("pa.chat.status")).to_contain_text("未运行", timeout=10000)
        _send_chat(page, expect, f"记住: 财务场景偏好先审合同 {tag}")
        expect(page.get_by_test_id("pa.chat.messages")).to_contain_text("写入你的个人记忆文件", timeout=10000)
        uid = _assert_personal_memory(harness.api_base, tag)

        _send_chat(page, expect, f"请委派团队处理合同风险 {tag}", timeout=35000)
        expect(page.get_by_test_id("pa.chat.subagents")).to_be_visible(timeout=15000)
        expect(page.locator('[data-testid^="pa.chat.subagent."]')).to_have_count(2, timeout=15000)
        subagents = page.get_by_test_id("pa.chat.subagents")
        expect(subagents).to_contain_text("inline_member", timeout=10000)
        expect(subagents).to_contain_text("pin_member", timeout=10000)
        expect(subagents).to_contain_text("请委派团队处理合同风险", timeout=10000)
        expect(page.get_by_test_id("pa.chat.messages")).to_contain_text("工具 task 执行完成", timeout=10000)
        _verify_memory_center(page, expect, harness.api_base, uid=uid, scene_id=scene_id, memory_id=memory_id, tag=tag)

    run_browser(harness.web_base, flow)


def test_agent_platform_e2e_chain3_delegation_and_memory_center(tmp_path: Path) -> None:
    tag = uuid.uuid4().hex[:8]
    member_id = f"e2e_member_{tag}"
    sup_id = f"e2e_sup_{tag}"
    with start_platform(tmp_path) as harness:
        try:
            _publish_member(harness.api_base, member_id)
            api_json(harness.api_base, "POST", "/api/v1/agents", {"spec": _supervisor_spec(sup_id, member_id)})
            entry = harness.run_async(harness.ctx.scene_memory_store.aadd_entry(sup_id, f"- E2E 场景沉淀经验 {tag}"))
            raw_memory_id = entry.get("memory_id") if isinstance(entry, dict) else getattr(entry, "memory_id", "")
            memory_id = str(raw_memory_id or "")
            assert memory_id, entry
            _run_browser_flow(harness, sup_id=sup_id, scene_id=sup_id, memory_id=memory_id, tag=tag)
        finally:
            cleanup_activity(harness.dsn, agent_ids=[sup_id, member_id], tags=[tag])
