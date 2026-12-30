"""Audit rules for platform plain-JSON routes, exclusions, and secret masking."""

from __future__ import annotations

import json
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

import workflow_platform.server.app  # noqa: F401 - initialize server package before audit module
from workflow_platform.audit import _RULES, AuditMiddleware

_OLD_ACTIONS = {"draft.create", "draft.save", "workflow.publish", "approval.resume", "run.cancel", "dynamic.register"}
_NEW_ACTIONS = {
    "agent.create",
    "agent.draft.save",
    "agent.publish",
    "tool.create",
    "tool.test",
    "skill.save",
    "memory.revise",
    "memory.mark_suspect",
    "memory.consolidate",
    "agent.version.status",
}


class _FakeAuditStore:
    def __init__(self) -> None:
        self.records: list[dict] = []

    async def record(self, **kwargs: Any) -> dict:
        self.records.append(kwargs)
        return kwargs


def _make_app(store: _FakeAuditStore) -> FastAPI:
    app = FastAPI()
    app.add_middleware(AuditMiddleware, store=store)

    @app.post("/api/v1/agents")
    async def create_agent(request: Request):
        body = await request.json()
        if body.get("fail"):
            return JSONResponse(status_code=409, content={"detail": "conflict"})
        if body.get("idempotent"):
            return {"agent_id": "dup", "idempotent": True}
        return {"agent_id": body.get("agent_id") or body.get("spec", {}).get("agent_id"), "revision": 1}

    @app.post("/api/v1/agents/{agent_id}/publish")
    async def publish_agent(agent_id: str):
        return {"agent_id": agent_id, "version": 3}

    @app.post("/api/v1/agent-tools")
    async def create_tool(request: Request):
        body = await request.json()
        return {"tool_id": body.get("tool_id", "tool_1"), "version": 1}

    @app.post("/api/v1/agent-tools/{tool_id}/test")
    async def test_tool(tool_id: str):
        return {"tool_id": tool_id, "status": "ok", "version": 2}

    @app.post("/api/v1/agent-memory/scenes/{scene_id}/entries/{memory_id}/revise")
    async def revise(scene_id: str, memory_id: str):
        return {"status": "revised", "scene_id": scene_id, "memory_id": memory_id}

    @app.post("/api/v1/agents/{agent_id}/versions/{version}/status")
    async def version_status(agent_id: str, version: int):
        return {"agent_id": agent_id, "version": version, "status": "offline"}

    return app


def test_platform_rules_disjoint_and_exclusions() -> None:
    old_rules = [r for r in _RULES if r.action in _OLD_ACTIONS]
    new_rules = [r for r in _RULES if r.action in _NEW_ACTIONS]
    assert len(old_rules) == 6 and len(new_rules) == len(_NEW_ACTIONS)
    assert {r.action for r in old_rules}.isdisjoint({r.action for r in new_rules})
    assert len({r.action for r in _RULES}) == len(_RULES)
    excluded = [
        ("POST", "/api/v1/agent-runtime/threads/t1/runs/stream"),
        ("GET", "/api/v1/agent-runtime/runs/r1/stream"),
        ("POST", "/api/v1/agent-approvals/abc/decision"),
        ("GET", "/api/v1/agent-approvals"),
        ("POST", "/api/v1/agent-publish-approvals/p1/decision"),
    ]
    for method, path in excluded:
        assert not any(r.match(method, path) for r in _RULES), (method, path)


def test_platform_audit_fields_secret_mask_non2xx_and_idempotent(monkeypatch) -> None:
    monkeypatch.setenv("TEST_SECRET_KEY", "sk-test-secret-value-12345")
    monkeypatch.setenv("CUSTOM_ENV_REF", "short-ref-secret-7")
    store = _FakeAuditStore()
    with TestClient(_make_app(store)) as client:
        r1 = client.post(
            "/api/v1/agents",
            json={
                "spec": {"agent_id": "agent_alpha", "api_key": "inner-secret"},
                "change_note": "说明含秘密 sk-test-secret-value-12345",
                "credential_ref": "env:CUSTOM_ENV_REF",
            },
            headers={"X-Request-ID": "req-a1", "X-User-Id": "alice", "X-User-Role": "admin"},
        )
        assert r1.status_code == 200
        r2 = client.post("/api/v1/agents", json={"agent_id": "x", "fail": True})
        r3 = client.post("/api/v1/agents", json={"agent_id": "x", "idempotent": True})
        assert r2.status_code == 409 and r3.status_code == 200
        assert len(store.records) == 1
        rec = store.records[0]
        assert rec["action"] == "agent.create" and rec["target_type"] == "agent" and rec["target_id"] == "agent_alpha"
        assert rec["version"] == "1" and rec["detail"]["revision"] == 1 and rec["detail"]["request_id"] == "req-a1"
        assert "spec" not in rec["detail"] and "files" not in rec["detail"] and "credential" not in rec["detail"]
        serialized = json.dumps(rec, ensure_ascii=False)
        assert "sk-test-secret-value-12345" not in serialized and "short-ref-secret-7" not in serialized
        assert "***" in rec["detail"]["change_note"]

        client.post("/api/v1/agents/agent_alpha/publish", json={"target_status": "production", "change_note": "上线"})
        client.post("/api/v1/agent-tools", json={"tool_id": "http_1"})
        client.post("/api/v1/agent-tools/http_1/test", json={"reason": "连通测试"})
        client.post(
            "/api/v1/agent-memory/scenes/sc1/entries/mem1/revise",
            json={"reason": "修正事实", "content": "绝不进入审计全文的正文"},
        )
        by_action = {row["action"]: row for row in store.records}
        assert by_action["agent.publish"]["target_id"] == "agent_alpha" and by_action["agent.publish"]["version"] == "3"
        assert by_action["tool.create"]["target_id"] == "http_1"
        assert by_action["tool.test"]["target_id"] == "http_1"
        assert by_action["memory.revise"]["target_id"] == "sc1:mem1"
        assert "绝不进入审计全文的正文" not in json.dumps(store.records, ensure_ascii=False)


def test_version_status_rule_and_boundary_and_nested_short_secret(monkeypatch) -> None:
    monkeypatch.setenv("MY_CUSTOM_CREDS", "abc12")
    monkeypatch.setenv("BOUNDARY_SECRET", "boundarysecretXYZ1234567")
    store = _FakeAuditStore()
    with TestClient(_make_app(store)) as client:
        assert any(r.match("POST", "/api/v1/agents/a1/versions/2/status") and r.action == "agent.version.status" for r in _RULES)
        resp = client.post("/api/v1/agents/a1/versions/2/status", json={"status": "offline", "change_note": "下线原因"})
        assert resp.status_code == 200
        secret = "boundarysecretXYZ1234567"  # noqa: S105 - synthetic secret fixture
        long_text = "前" * 1990 + secret + "后" * 100
        r = client.post(
            "/api/v1/agents",
            json={
                "agent_id": "a_secret",
                "change_note": long_text,
                "tools": [{"spec": {"credential_ref": "env:MY_CUSTOM_CREDS"}}],
            },
        )
        assert r.status_code == 200
        r2 = client.post(
            "/api/v1/agents",
            json={
                "agent_id": "a_secret2",
                "reason": "短秘密 abc12 出现",
                "tools": [{"spec": {"credential_ref": "env:MY_CUSTOM_CREDS"}}],
            },
        )
        assert r2.status_code == 200
        serialized = json.dumps(store.records, ensure_ascii=False)
        assert "boundarysecretXYZ1234567" not in serialized and "boundarysecret" not in serialized
        assert "abc12" not in serialized and "***" in serialized
        vs = next(row for row in store.records if row["action"] == "agent.version.status")
        assert vs["target_id"] == "a1" and vs["detail"]["status"] == "offline" and vs["version"] == "2"
        assert not any(r.match("POST", "/api/v1/agent-approvals/abc/decision") for r in _RULES)
