"""Offline unit tests for canvas agent version pin validation, status API, and compatibility."""

from __future__ import annotations

import asyncio
import copy
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient

from workflow_platform.ir.schema import IRNode, ValidationIssue, ValidationReport, WorkflowIR
from workflow_platform.ir.template_data import INVOICE_APPROVAL_TEMPLATE_IR, INVOICE_TEMPLATE_IR
from workflow_platform.ir.validate import validate_workflow
from workflow_platform.platform.canvas_agent_bridge import (
    agent_pin_shape_issues,
    collect_agent_pin_issues,
    extract_agent_pin,
    is_agent_pin_node,
    merge_pin_issues,
)
from workflow_platform.server.app import PlatformSettings, create_app

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

_NODE_ID = "ai_pin_node"
_PUB = {"X-User-Role": "publisher", "X-User-Id": "pub_user"}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[TestClient]:
    monkeypatch.setenv("PLATFORM_REGISTRY_DIR", str(tmp_path / "reg"))
    monkeypatch.setenv("PLATFORM_OWNER_DIRECTORY", "o1,t1")
    settings = PlatformSettings(checkpointer_mode="memory", database_url=None, single_instance_lock=False)
    with TestClient(create_app(settings=settings)) as test_client:
        yield test_client


def _spec(agent_id: str, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "agent_id": agent_id,
        "title": f"测试智能体{agent_id[-4:]}",
        "business_owner": "o1",
        "tech_owner": "t1",
        "risk_level": "low",
        "approval_required": False,
        "model": "offline-demo",
        "system_prompt": "你是离线 pin 测试助手",
        "tools": [],
        "no_progress_threshold": 0,
        "memory_enabled": False,
    }
    base.update(overrides)
    return base


def _publish_agent(client: TestClient, spec: dict[str, Any]) -> int:
    aid = str(spec["agent_id"])
    created = client.post("/api/v1/agents", json={"spec": spec})
    assert created.status_code == 200, created.text
    pub = client.post(
        f"/api/v1/agents/{aid}/publish",
        json={"target_status": "production", "change_note": "pin 测试发布", "approver_comment": "同意"},
        headers=_PUB,
    )
    assert pub.status_code == 200 and pub.json().get("published") is True, pub.text
    return int(pub.json()["version"])


def _pin_ir(workflow_id: str, config: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "workflow_id": workflow_id,
        "title": "画布 pin 测试流程",
        "input_schema": {"type": "object", "properties": {"text": {"type": "string", "title": "输入文本"}}, "required": []},
        "output_schema": {"type": "object", "properties": {"answer": {"type": "string"}}},
        "nodes": [
            {"id": "start", "type": "start", "config": {"title": "开始"}},
            {
                "id": _NODE_ID,
                "type": "agent",
                "config": {
                    "title": "智能助手节点",
                    "agent_source": "agent_pin",
                    "inputs": {"text": {"type": "ref", "content": ["start", "text"]}},
                    **config,
                },
            },
            {
                "id": "end",
                "type": "end",
                "config": {"title": "结束", "outputs": {"answer": {"type": "ref", "content": [_NODE_ID, "text"]}}},
            },
        ],
        "edges": [
            {"id": "e1", "source": "start", "target": _NODE_ID},
            {"id": "e2", "source": _NODE_ID, "target": "end"},
        ],
        "limits": {},
    }


def test_pin_pure_helpers_and_shape_issues() -> None:
    assert is_agent_pin_node({"agent_source": "agent_pin"}) is True
    assert is_agent_pin_node(IRNode(id="n", type="agent", config={"agent_source": "agent_pin"})) is True
    assert is_agent_pin_node({"config": {"agent_source": "agent_pin"}}) is True
    assert is_agent_pin_node({"agent_ref": "invoice_extractor"}) is False
    assert is_agent_pin_node({"agent_source": "template", "agent_id": "x", "agent_version": 1}) is False

    assert extract_agent_pin({"agent_id": " a1 ", "agent_version": 2}) == ("a1", 2)
    assert extract_agent_pin({"agent_id": "a1", "agent_version": True}) is None
    assert extract_agent_pin({"agent_id": "a1", "agent_version": 0}) is None
    assert extract_agent_pin({"agent_id": "  ", "agent_version": 1}) is None
    assert extract_agent_pin({"agent_id": "a1", "agent_version": 1.5}) is None

    node = IRNode(
        id=_NODE_ID,
        type="agent",
        config={"agent_source": "agent_pin", "agent_id": "", "agent_version": True, "inputs": []},
    )
    shape = agent_pin_shape_issues(node)
    codes = {item["code"] for item in shape}
    paths = {item["field_path"] for item in shape}
    assert "agent_pin_invalid" in codes and "inputs_invalid" in codes
    assert {"config.agent_id", "config.agent_version"} <= paths
    ok_none_inputs = IRNode(id=_NODE_ID, type="agent", config={"agent_source": "agent_pin", "agent_id": "a", "agent_version": 1})
    assert agent_pin_shape_issues(ok_none_inputs) == []

    report = validate_workflow(_pin_ir("wf_shape", {"agent_id": " ", "agent_version": -1}))
    assert report.valid is False
    pin_issues = [i for i in report.issues if i.code == "agent_pin_invalid"]
    assert len(pin_issues) == 2 and all(i.node_id == _NODE_ID for i in pin_issues)
    assert not any(i.code == "unknown_agent_ref" for i in report.issues)


def test_ir_roundtrip_and_legacy_template_compatibility() -> None:
    raw = _pin_ir(
        "wf_pin_rt",
        {"agent_id": "ag_x", "agent_version": 3, "agent_title": "合同助手"},
    )
    model = WorkflowIR.model_validate(raw)
    dumped = model.model_dump(mode="json")
    node_cfg = next(n["config"] for n in dumped["nodes"] if n["id"] == _NODE_ID)
    assert node_cfg["agent_source"] == "agent_pin"
    assert node_cfg["agent_id"] == "ag_x"
    assert node_cfg["agent_version"] == 3
    assert node_cfg["agent_title"] == "合同助手"
    assert WorkflowIR.model_validate(dumped).model_dump(mode="json") == dumped

    for template in (INVOICE_TEMPLATE_IR, INVOICE_APPROVAL_TEMPLATE_IR):
        legacy = copy.deepcopy(template)
        before = validate_workflow(legacy)
        assert "agent_source" not in str(legacy["nodes"])
        again = validate_workflow(copy.deepcopy(template))
        assert before.valid == again.valid and [i.model_dump() for i in before.issues] == [i.model_dump() for i in again.issues]


def test_collect_none_store_and_merge_immutability() -> None:
    ir = _pin_ir("wf_none_store", {"agent_id": "a", "agent_version": 1})
    issues = asyncio.run(collect_agent_pin_issues(ir, None))
    assert len(issues) == 1 and issues[0].node_id == _NODE_ID and "存储" in issues[0].message_zh
    legacy = copy.deepcopy(INVOICE_TEMPLATE_IR)
    assert asyncio.run(collect_agent_pin_issues(legacy, None)) == []

    base = ValidationReport(valid=True, issues=[])
    extra = [ValidationIssue(code="x", node_id=_NODE_ID, message_zh="测试问题")]
    merged = merge_pin_issues(base, extra)
    assert merged is not base and merged.valid is False and len(merged.issues) == 1
    assert base.valid is True and base.issues == []
    assert merge_pin_issues(base, []) is base


def test_missing_version_rejected_in_validate_run_and_publish(client: TestClient) -> None:
    aid = "pin_miss_agent"
    _publish_agent(client, _spec(aid))
    for version, target_agent in ((99, aid), (1, "nonexistent_agent_xyz")):
        ir = _pin_ir("wf_pin_miss", {"agent_id": target_agent, "agent_version": version})
        val = client.post("/api/v1/workflows/wf_pin_miss/validate", json={"ir": ir})
        assert val.status_code == 200
        body = val.json()
        assert body["valid"] is False
        matched = [i for i in body["issues"] if i["code"] == "agent_pin_not_found" and i["node_id"] == _NODE_ID]
        assert matched and (f"v{version}" in matched[0]["message_zh"]) and "不存在" in matched[0]["message_zh"]

        run = client.post("/api/v1/workflows/wf_pin_miss/runs", json={"ir": ir, "input": {}})
        assert run.status_code == 422
        issues = run.json()["issues"]
        assert any(i["node_id"] == _NODE_ID and "不存在" in i["message_zh"] for i in issues)
        assert any(i["node_id"] == _NODE_ID for i in run.json()["validation_report"]["issues"])

    saved = client.put("/api/v1/workflows/wf_pin_miss/draft", json={"draft_ir": ir})
    assert saved.status_code == 200, saved.text
    pub = client.post("/api/v1/workflows/wf_pin_miss/publish", json={})
    assert pub.status_code == 422
    assert any(i["node_id"] == _NODE_ID and i["code"] == "agent_pin_not_found" for i in pub.json()["issues"])


def test_interrupt_on_pin_rejected_with_guidance(client: TestClient) -> None:
    aid = "pin_hitl_agent"
    ver = _publish_agent(
        client,
        _spec(
            aid,
            tools=[{"tool_id": "contract_risk_check", "tool_version": 1}],
            interrupt_on={"contract_risk_check": True},
        ),
    )
    assert ver == 1
    ir = _pin_ir("wf_pin_hitl", {"agent_id": aid, "agent_version": 1})
    resp = client.post("/api/v1/workflows/wf_pin_hitl/validate", json={"ir": ir})
    assert resp.status_code == 200 and resp.json()["valid"] is False
    hit = [i for i in resp.json()["issues"] if i["code"] == "agent_pin_interrupt_conflict"]
    assert len(hit) == 1 and hit[0]["node_id"] == _NODE_ID
    assert "人工审批" in hit[0]["message_zh"] and "显式" in hit[0]["message_zh"] and "委派编排" in hit[0]["message_zh"]
    run = client.post("/api/v1/workflows/wf_pin_hitl/runs", json={"ir": ir, "input": {}})
    assert run.status_code == 422


def test_offline_status_transition_rejects_pin_and_records_audit(client: TestClient) -> None:
    aid = "pin_offline_agent"
    _publish_agent(client, _spec(aid))
    status_url = f"/api/v1/agents/{aid}/versions/1/status"
    before_row = client.get(f"/api/v1/agents/{aid}/versions/1").json()

    forbidden = client.post(status_url, json={"status": "offline"}, headers={"X-User-Role": "editor"})
    assert forbidden.status_code == 403
    bad_status = client.post(status_url, json={"status": "unknown-state"})
    assert bad_status.status_code == 422
    missing = client.post(f"/api/v1/agents/{aid}/versions/99/status", json={"status": "offline"})
    assert missing.status_code == 404

    ir = _pin_ir("wf_pin_off", {"agent_id": aid, "agent_version": 1})
    ok_val = client.post("/api/v1/workflows/wf_pin_off/validate", json={"ir": ir}).json()
    assert ok_val["valid"] is True

    non_owner_off = client.post(status_url, json={"status": "offline"}, headers=_PUB)
    assert non_owner_off.status_code == 403
    owner_pub = {"X-User-Role": "publisher", "X-User-Id": "o1"}
    off = client.post(status_url, json={"status": "offline"}, headers=owner_pub)
    assert off.status_code == 200, off.text
    row = off.json()
    assert row["status"] == "offline" and row["deprecated"] is True and row["spec"] == before_row["spec"]

    val = client.post("/api/v1/workflows/wf_pin_off/validate", json={"ir": ir}).json()
    assert val["valid"] is False
    assert any(i["code"] == "agent_pin_inactive" and i["node_id"] == _NODE_ID and "已下线" in i["message_zh"] for i in val["issues"])
    run = client.post("/api/v1/workflows/wf_pin_off/runs", json={"ir": ir, "input": {}})
    assert run.status_code == 422 and any(i["node_id"] == _NODE_ID for i in run.json()["issues"])
    pub_saved = client.put("/api/v1/workflows/wf_pin_off/draft", json={"draft_ir": ir})
    assert pub_saved.status_code == 200
    assert client.post("/api/v1/workflows/wf_pin_off/publish", json={}).status_code == 422

    audit = client.get("/api/v1/audit-events", params={"action": "agent.version.status", "limit": 10})
    assert audit.status_code == 200, audit.text
    assert any(e.get("action") == "agent.version.status" for e in audit.json()["events"])


def test_rbac_viewer_cannot_trial_run_pin_workflow(client: TestClient) -> None:
    aid = "pin_rbac_agent"
    _publish_agent(client, _spec(aid))
    ir = _pin_ir("wf_pin_rbac", {"agent_id": aid, "agent_version": 1})
    saved = client.put("/api/v1/workflows/wf_pin_rbac/draft", json={"draft_ir": ir})
    assert saved.status_code == 200
    pub_res = client.post("/api/v1/workflows/wf_pin_rbac/publish", json={})
    assert pub_res.status_code == 200, pub_res.text
    viewer = {"X-User-Role": "viewer"}
    assert client.post("/api/v1/workflows/wf_pin_rbac/runs", json={"ir": ir, "mode": "draft"}, headers=viewer).status_code == 403
    assert client.post("/api/v1/workflows/wf_pin_rbac/runs", json={"mode": "published"}, headers=viewer).status_code == 403
