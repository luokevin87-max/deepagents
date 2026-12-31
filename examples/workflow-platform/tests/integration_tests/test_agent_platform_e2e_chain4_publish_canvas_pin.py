"""Ticket 10 E2E chain 4: risk publish gates (staging-only fallback) and canvas pin non-drift after v2 publish."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from tests.integration_tests.platform_e2e_support import (
    api_json,
    cleanup_activity,
    run_browser,
    start_platform,
)
from workflow_platform.platform.model_resolver import OfflineDemoChatModel

if TYPE_CHECKING:
    from pathlib import Path

    from tests.integration_tests.platform_e2e_support import Harness

NODE_ID = "ai_node"


class _MarkerModel(OfflineDemoChatModel):
    def _decide(self, messages: list[object]) -> tuple[str, list[dict[str, object]]]:
        sys_text = next((str(getattr(m, "content", "")) for m in messages if getattr(m, "type", None) == "system"), "")
        if "E2E_V2_MARKER" in sys_text:
            return "E2E_V2_MARKER|ok", []
        if "E2E_V1_MARKER" in sys_text:
            return "E2E_V1_MARKER|ok", []
        return "E2E_UNKNOWN|ok", []


def _agent_spec(agent_id: str, prompt: str) -> dict[str, object]:
    return {
        "agent_id": agent_id,
        "title": "E2E 画布Pin高危助手",
        "business_owner": "e2e_owner",
        "tech_owner": "e2e_tech",
        "risk_level": "high",
        "approval_required": False,
        "model": "offline-demo",
        "system_prompt": prompt,
        "tools": [],
        "no_progress_threshold": 0,
        "memory_enabled": False,
    }


def _publish_staging_v2(api_base: str, agent_id: str) -> None:
    draft = api_json(api_base, "GET", f"/api/v1/agents/{agent_id}/draft")
    saved = api_json(
        api_base,
        "PUT",
        f"/api/v1/agents/{agent_id}/draft",
        {"spec": _agent_spec(agent_id, "E2E_V2_MARKER 新版本提示词"), "expected_revision": int(draft["revision"])},
    )
    assert int(saved["revision"]) == int(draft["revision"]) + 1
    published = api_json(
        api_base,
        "POST",
        f"/api/v1/agents/{agent_id}/publish",
        {"target_status": "staging", "change_note": "E2E 成员 v2", "approver_comment": "同意灰度"},
    )
    assert published.get("published") is True and int(published.get("version", 0)) == 2, published


def _draft_ir(workflow_id: str) -> dict[str, object]:
    return {
        "schema_version": "1.0",
        "workflow_id": workflow_id,
        "title": "E2E Pin 链路流程",
        "input_schema": {"type": "object", "properties": {}, "required": []},
        "output_schema": {"type": "object", "properties": {"answer": {"type": "string"}}},
        "nodes": [
            {"id": "start", "type": "start", "config": {"title": "开始"}},
            {
                "id": NODE_ID,
                "type": "agent",
                "output_schema": {"type": "object", "properties": {"text": {"type": "string"}, "response": {"type": "string"}}},
                "config": {
                    "title": "Pin 智能助手",
                    "agent_ref": "invoice_extractor",
                    "inputs": {"text": {"type": "constant", "content": "画布 E2E 输入"}},
                },
            },
            {"id": "end", "type": "end", "config": {"title": "结束", "outputs": {"answer": {"type": "ref", "content": [NODE_ID, "text"]}}}},
        ],
        "edges": [
            {"id": "e1", "source": "start", "target": NODE_ID},
            {"id": "e2", "source": NODE_ID, "target": "end"},
        ],
    }


def _publish_via_modal(page: object, expect: object, api_base: str, agent_id: str) -> None:
    page.goto(f"{page.url.split('#')[0]}#/agents/{agent_id}", wait_until="domcontentloaded")
    expect(page.get_by_test_id("pa.agent.publish-open")).to_be_visible(timeout=15000)
    page.get_by_test_id("pa.agent.publish-open").click()
    expect(page.get_by_test_id("pa.publish.modal")).to_be_visible(timeout=10000)
    page.get_by_test_id("pa.publish.target-status").select_option("production")
    page.get_by_test_id("pa.publish.change-note").fill("E2E 高危首发申请")
    page.get_by_test_id("pa.publish.approver-comment").fill("请求批准上线")
    page.get_by_test_id("pa.publish.submit").click()
    expect(page.get_by_test_id("pa.publish.gates")).to_be_visible(timeout=15000)
    expect(page.get_by_test_id("pa.publish.gates")).to_contain_text("评测")
    expect(page.get_by_test_id("pa.publish.success")).to_have_count(0)
    expect(page.get_by_test_id("pa.publish.to-staging")).to_be_visible(timeout=10000)
    page.get_by_test_id("pa.publish.to-staging").click()
    expect(page.get_by_test_id("pa.publish.success")).to_contain_text("v1", timeout=15000)
    page.get_by_test_id("pa.publish.close").click()
    expect(page.get_by_test_id("pa.publish.modal")).to_have_count(0, timeout=10000)
    versions = api_json(api_base, "GET", f"/api/v1/agents/{agent_id}/versions")
    rows = versions.get("versions")
    assert isinstance(rows, list) and any(int(item.get("version", 0)) == 1 for item in rows if isinstance(item, dict)), versions


def _pin_in_canvas_and_run(page: object, expect: object, api_base: str, agent_id: str) -> str:
    page.get_by_test_id("pa.nav.orchestration").click()
    expect(page.get_by_test_id("pa.view.orchestration")).to_be_visible(timeout=15000)
    page.get_by_test_id("pa.orchestration.tab.flow").click()
    expect(page.get_by_test_id("wf.designer.view")).to_be_visible(timeout=20000)
    wf_id = str(page.get_by_test_id("wf.template.select").input_value())
    api_json(api_base, "PUT", f"/api/v1/workflows/{wf_id}/draft", {"draft_ir": _draft_ir(wf_id)})
    page.get_by_test_id("wf.draft.load").click()
    expect(page.get_by_test_id("wf.draft.status")).to_contain_text("草稿已加载", timeout=15000)
    page.get_by_test_id("wf.inspector.node-select").select_option(NODE_ID)
    page.get_by_test_id(f"wf.agent.source.{NODE_ID}").select_option("agent_pin")
    agent_select = page.get_by_test_id(f"pa.cpin.agent-select.{NODE_ID}")
    agent_select.locator(f'option[value="{agent_id}"]').wait_for(state="attached", timeout=15000)
    agent_select.select_option(agent_id)
    version_select = page.get_by_test_id(f"pa.cpin.version-select.{NODE_ID}")
    version_select.locator('option[value="1"]').wait_for(state="attached", timeout=15000)
    version_select.select_option("1")
    expect(page.get_by_test_id(f"pa.cpin.lock-hint.{NODE_ID}")).to_contain_text("已锁定版本 v1", timeout=10000)
    page.get_by_test_id("wf.draft.save").click()
    expect(page.get_by_test_id("wf.draft.status")).to_contain_text("草稿已保存", timeout=15000)
    stored = api_json(api_base, "GET", f"/api/v1/workflows/{wf_id}/draft")["draft_ir"]
    nodes = stored.get("nodes") if isinstance(stored, dict) else []
    node_cfg = next((n.get("config") for n in nodes if isinstance(n, dict) and n.get("id") == NODE_ID), {})
    assert node_cfg.get("agent_source") == "agent_pin" and node_cfg.get("agent_id") == agent_id and node_cfg.get("agent_version") == 1, node_cfg
    page.get_by_test_id("wf.run.button").click()
    expect(page.get_by_test_id("wf.run.status")).to_contain_text("已完成", timeout=30000)
    expect(page.get_by_test_id(f"wf.node.output.{NODE_ID}")).to_contain_text("E2E_V1_MARKER", timeout=15000)
    expect(page.get_by_test_id("wf.run.output")).to_contain_text("E2E_V1_MARKER", timeout=15000)
    return wf_id


def _retry_after_v2(page: object, expect: object, api_base: str, agent_id: str) -> None:
    _publish_staging_v2(api_base, agent_id)
    page.get_by_test_id("wf.run.button").click()
    expect(page.get_by_test_id("wf.run.status")).to_contain_text("已完成", timeout=30000)
    output = page.get_by_test_id(f"wf.node.output.{NODE_ID}")
    expect(output).to_contain_text("E2E_V1_MARKER", timeout=15000)
    assert "E2E_V2_MARKER" not in (output.text_content() or "")


def _run_browser_flow(harness: Harness, *, agent_id: str, captured: dict[str, str]) -> None:
    def flow(page: object, expect: object) -> None:
        _publish_via_modal(page, expect, harness.api_base, agent_id)
        captured["wf"] = _pin_in_canvas_and_run(page, expect, harness.api_base, agent_id)
        _retry_after_v2(page, expect, harness.api_base, agent_id)

    run_browser(harness.web_base, flow)


def test_agent_platform_e2e_chain4_publish_gates_and_canvas_pin(tmp_path: Path) -> None:
    tag = uuid.uuid4().hex[:8]
    agent_id = f"e2e_pin_{tag}"
    captured: dict[str, str] = {}
    with start_platform(tmp_path, model_factory=lambda _name: _MarkerModel()) as harness:
        try:
            api_json(harness.api_base, "POST", "/api/v1/agents", {"spec": _agent_spec(agent_id, "E2E_V1_MARKER 初始提示词")})
            _run_browser_flow(harness, agent_id=agent_id, captured=captured)
        finally:
            wf_ids = [captured["wf"]] if captured.get("wf") else []
            cleanup_activity(harness.dsn, agent_ids=[agent_id], workflow_ids=wf_ids, tags=[tag])
