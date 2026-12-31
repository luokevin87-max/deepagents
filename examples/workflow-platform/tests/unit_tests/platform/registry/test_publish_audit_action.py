"""Verify agent.publish audit is only written on real version publication."""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi.testclient import TestClient

from workflow_platform.server.app import create_app

if TYPE_CHECKING:
    from pathlib import Path


def test_publish_audit_separates_requested_from_published(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PLATFORM_REGISTRY_DIR", str(tmp_path / "reg"))
    monkeypatch.setenv("PLATFORM_OWNER_DIRECTORY", "owner_a")
    aid = "audit_split_agent"
    with TestClient(create_app()) as client:
        spec = {
            "agent_id": aid,
            "title": "审计分流测试",
            "model": "offline-demo",
            "system_prompt": "初始提示词",
            "risk_level": "medium",
            "business_owner": "owner_a",
            "tech_owner": "owner_a",
            "approval_required": False,
        }
        assert client.post("/api/v1/agents", json={"spec": spec}).status_code == 200

        blocked = client.post(f"/api/v1/agents/{aid}/publish", json={"target_status": "staging", "approver_comment": ""})
        assert blocked.status_code == 422
        assert blocked.json()["detail"]["all_passed"] is False

        queued = client.post(
            f"/api/v1/agents/{aid}/publish",
            json={"target_status": "production", "change_note": "申请", "approver_comment": "请审"},
        )
        assert queued.status_code == 200 and queued.json()["pending_approval"] is True
        pa_id = queued.json()["publish_approval_id"]

        req_audits = client.get("/api/v1/audit-events", params={"action": "agent.publish_requested", "target_id": aid}).json()["events"]
        pub_audits = client.get("/api/v1/audit-events", params={"action": "agent.publish", "target_id": aid}).json()["events"]
        assert len(req_audits) == 1 and req_audits[0]["version"] is None
        assert req_audits[0]["detail"].get("pending_approval") is True
        assert pub_audits == []

        dec = client.post(f"/api/v1/agent-publish-approvals/{pa_id}/decision", json={"decision": "approve", "request_id": "aud_req_1"})
        assert dec.status_code == 200 and dec.json()["published"] is True
        pub_after = client.get("/api/v1/audit-events", params={"action": "agent.publish", "target_id": aid}).json()["events"]
        req_after = client.get("/api/v1/audit-events", params={"action": "agent.publish_requested", "target_id": aid}).json()["events"]
        assert len(pub_after) == 1 and pub_after[0]["version"] == str(dec.json()["version"])
        assert len(req_after) == 1
