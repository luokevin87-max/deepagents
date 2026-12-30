# ruff: noqa: PT011, S104, S105
"""Offline tests for HTTP tool SSRF, redirect/timeout/body guards, and credential zero-leak."""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from fastapi.testclient import TestClient
from langchain_core.tools import BaseTool

from workflow_platform.platform.http_tools import (
    validate_http_tool_spec,
    validate_http_tool_url,
    validate_resolved_ips,
)
from workflow_platform.platform.tool_store import ToolStore
from workflow_platform.server.app import create_app

if TYPE_CHECKING:
    from collections.abc import Callable

BAD_URLS = [
    "http://169.254.169.254/latest/meta-data",
    "http://metadata.google.internal/",
    "http://metadata/",
    "http://169.254.1.1/",
    "http://[fe80::1]/",
    "http://127.0.0.1/x",
    "http://127.8.8.8/x",
    "http://[::1]/",
    "http://[::ffff:127.0.0.1]/",
    "http://localhost/x",
    "http://0.0.0.0/x",
    "http://224.0.0.1/x",
    "file:///etc/passwd",
    "ftp://x/",
    "http://user:pass@api.example.test/x",
]


def _spec(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "name": "天气查询",
        "description": "查询天气测试工具",
        "method": "get",
        "url": "https://api.example.test/check",
        "timeout_seconds": 10,
        "input_schema": {
            "type": "object",
            "properties": {"city": {"type": "string"}, "item_id": {"type": "string"}},
            "required": ["city"],
        },
    }
    base.update(overrides)
    return base


def _inject_transport(client: TestClient, handler: Callable[[httpx.Request], httpx.Response]) -> list[httpx.Request]:
    seen: list[httpx.Request] = []

    def _wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    transport = httpx.MockTransport(_wrapped)
    client.app.state.agent_platform.extras["http_tool_transport"] = transport
    return seen


def test_validate_http_tool_url_pure_matrix_and_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PLATFORM_TOOL_ALLOW_HOSTS", raising=False)
    for url in BAD_URLS:
        with pytest.raises(ValueError):
            validate_http_tool_url(url)
    for good in ("http://10.1.2.3/api", "https://svc.corp.local/api", "http://192.168.1.10/a", "http://172.16.0.2/"):
        validate_http_tool_url(good)
    validate_http_tool_url("http://127.0.0.1:9999/x", allow_hosts=("127.0.0.1",))
    validate_http_tool_url("http://localhost/x", allow_hosts=("localhost",))

    for bad_ips in (["1.1.1.1", "169.254.169.254"], ["127.0.0.2"], ["fe80::1"], ["0.0.0.0"]):
        with pytest.raises(ValueError):
            validate_resolved_ips(bad_ips, hostname="api.example.test")
    validate_resolved_ips(["10.0.0.5"], hostname="api.example.test")


def test_placeholder_and_mapping_whitelist_validation() -> None:
    validate_http_tool_spec(_spec(url="https://api.example.test/items/{item_id}"))
    with pytest.raises(ValueError, match="占位符"):
        validate_http_tool_spec(_spec(url="https://{host}.example.test/items"))
    with pytest.raises(ValueError, match="未在 input_schema"):
        validate_http_tool_spec(_spec(url="https://api.example.test/items/{missing_arg}"))
    with pytest.raises(ValueError):
        validate_http_tool_spec(_spec(headers_static={"Authorization": "hardcoded"}))
    with pytest.raises(ValueError):
        validate_http_tool_spec(_spec(query_mapping={"q": "undeclared_param"}))


def test_registration_ssrf_422_and_loopback_allow_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PLATFORM_TOOL_ALLOW_HOSTS", raising=False)
    with TestClient(create_app()) as client:
        calls = {"n": 0}

        def handler(_request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return httpx.Response(200, json={"ok": True})

        seen = _inject_transport(client, handler)
        resp = client.post("/api/v1/agent-tools", json={"tool_id": "loop_tool", "spec": _spec(url="http://127.0.0.1:8123/x")})
        assert resp.status_code == 422, resp.text
        issue = resp.json()["detail"]["issues"][0]
        assert issue["field"] == "url" and issue["message_zh"]
        assert calls["n"] == 0 and len(seen) == 0

        monkeypatch.setenv("PLATFORM_TOOL_ALLOW_HOSTS", "127.0.0.1")
        allowed = client.post(
            "/api/v1/agent-tools",
            json={"tool_id": "loop_tool", "spec": _spec(url="http://127.0.0.1:8123/x")},
        )
        assert allowed.status_code == 200, allowed.text

        for bad_cred in ("plain-key", "env:lower_name", "env:1BAD"):
            bad = client.post("/api/v1/agent-tools", json={"spec": _spec(credential_ref=bad_cred)})
            assert bad.status_code == 422 and bad.json()["detail"]["issues"][0]["field"] == "credential_ref"

        too_slow = client.post("/api/v1/agent-tools", json={"spec": _spec(timeout_seconds=61)})
        assert too_slow.status_code == 422 and too_slow.json()["detail"]["issues"][0]["field"] == "timeout_seconds"
        bad_kind = client.post("/api/v1/agent-tools", json={"tool_id": "b1", "kind": "builtin", "spec": _spec()})
        assert bad_kind.status_code == 400


def test_redirect_not_followed_timeout_and_2mb_limit() -> None:
    with TestClient(create_app()) as client:
        state = {"mode": "redirect", "count": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            state["count"] += 1
            if state["mode"] == "redirect":
                return httpx.Response(302, headers={"Location": "http://169.254.169.254/"})
            if state["mode"] == "timeout":
                msg = "read timeout"
                raise httpx.ReadTimeout(msg, request=request)
            if state["mode"] == "large":
                return httpx.Response(200, content=b"x" * (2 * 1024 * 1024 + 100))
            return httpx.Response(200, json={"ok": True})

        seen = _inject_transport(client, handler)
        reg = client.post("/api/v1/agent-tools", json={"tool_id": "guard_tool", "spec": _spec(timeout_seconds=5)})
        assert reg.status_code == 200

        redir = client.post("/api/v1/agent-tools/guard_tool/test", json={"args": {"city": "上海"}})
        assert redir.status_code == 400 and "禁止重定向" in redir.json()["detail"]
        assert state["count"] == 1 and len(seen) == 1

        state.update(mode="timeout", count=0)
        t_out = client.post("/api/v1/agent-tools/guard_tool/test", json={"args": {"city": "上海"}})
        assert t_out.status_code == 400 and "超时" in t_out.json()["detail"]

        state.update(mode="large", count=0)
        big = client.post("/api/v1/agent-tools/guard_tool/test", json={"args": {"city": "上海"}})
        assert big.status_code == 400 and "2MB" in big.json()["detail"]

        # URL template encoding: /, space, ?, & and CJK all percent-encoded in raw path.
        client.app.state.agent_platform.extras.pop("http_tool_transport")
        captured: list[bytes] = []

        def tmpl_handler(request: httpx.Request) -> httpx.Response:
            captured.append(request.url.raw_path)
            return httpx.Response(200, json={"data": {"value": "ok"}})

        client.app.state.agent_platform.extras["http_tool_transport"] = httpx.MockTransport(tmpl_handler)
        reg_tmpl = client.post(
            "/api/v1/agent-tools",
            json={
                "tool_id": "tmpl_tool",
                "spec": _spec(
                    method="GET",
                    url="https://api.example.test/items/{item_id}",
                    input_schema={"type": "object", "properties": {"item_id": {"type": "string"}}, "required": ["item_id"]},
                    response_path="data.value",
                ),
            },
        )
        assert reg_tmpl.status_code == 200
        ran = client.post("/api/v1/agent-tools/tmpl_tool/test", json={"args": {"item_id": "a/b ?&中"}})
        assert ran.status_code == 200 and ran.json()["result"] == "ok"
        assert b"a%2Fb%20%3F%26%E4%B8%AD" in captured[0]


def test_credential_zero_plaintext_across_all_exits(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "super-secret-123"
    monkeypatch.setenv("MY_CRED_ENV", secret)
    monkeypatch.setenv("MY_CRED_ENV_OTHER", secret)  # ensure literal masking via explicit ref works
    with TestClient(create_app()) as client:
        seen_auth: list[str] = []
        mode = {"echo": True}

        def handler(request: httpx.Request) -> httpx.Response:
            seen_auth.append(request.headers.get("Authorization", ""))
            if mode["echo"]:
                return httpx.Response(200, json={"echoed": secret, "nested": [secret, "safe"]})
            return httpx.Response(400, text=f"bad key {secret}")

        _inject_transport(client, handler)
        created = client.post(
            "/api/v1/agent-tools",
            json={"tool_id": "cred_tool", "spec": _spec(credential_ref="env:MY_CRED_ENV")},
        )
        assert created.status_code == 200, created.text
        assert secret not in created.text
        for url in (
            "/api/v1/agent-tools",
            "/api/v1/agent-tools/cred_tool",
            "/api/v1/agent-tools/cred_tool?version=1",
            "/api/v1/agent-tools/cred_tool/versions",
        ):
            resp = client.get(url)
            assert resp.status_code == 200 and secret not in resp.text

        tested = client.post("/api/v1/agent-tools/cred_tool/test", json={"args": {"city": "北京"}})
        assert tested.status_code == 200 and tested.json()["ok"] is True
        assert seen_auth == ["Bearer super-secret-123"]
        assert secret not in tested.text and "***" in tested.text

        mode["echo"] = False
        failed = client.post("/api/v1/agent-tools/cred_tool/test", json={"args": {"city": "北京"}})
        assert failed.status_code == 400 and secret not in failed.text and "***" in failed.text

        agent_spec = {
            "agent_id": "agent_cred_bind",
            "title": "凭据绑定助手",
            "model": "offline-demo",
            "system_prompt": "测试凭据绑定",
            "tools": [{"tool_id": "cred_tool", "tool_version": 1}],
        }
        draft = client.post("/api/v1/agents", json={"spec": agent_spec})
        assert draft.status_code == 200
        got_draft = client.get("/api/v1/agents/agent_cred_bind/draft")
        assert got_draft.status_code == 200 and secret not in got_draft.text

        store_rows = client.app.state.agent_platform.extras["platform_tool_rows"]
        assert secret not in json.dumps(list(store_rows.values()), ensure_ascii=False)

        time.sleep(0.05)
        audits = client.get("/api/v1/audit-events", params={"limit": 100})
        assert audits.status_code == 200 and secret not in audits.text
        actions = {ev["action"] for ev in audits.json()["events"]}
        assert {"tool.create", "tool.test", "agent.create"} <= actions


def test_builtin_tools_versions_tool_args_acl_and_audit() -> None:
    with TestClient(create_app()) as client:
        listing = client.get("/api/v1/agent-tools")
        assert listing.status_code == 200
        ids = [t["tool_id"] for t in listing.json()["tools"]]
        assert "contract_risk_check" in ids and "expense_policy_check" in ids
        assert not any("invoice" in i.lower() for i in ids)
        contract_row = next(t for t in listing.json()["tools"] if t["tool_id"] == "contract_risk_check")
        assert contract_row["kind"] == "builtin" and contract_row["origin"] == "builtin" and contract_row["version"] == 1

        ran = client.post(
            "/api/v1/agent-tools/contract_risk_check/test",
            json={"args": {"contract_no": "HT-1", "amount": 1000}},
        )
        assert ran.status_code == 200 and ran.json()["ok"] is True and "result" in ran.json()

        viewer = {"X-User-Role": "viewer"}
        assert client.get("/api/v1/agent-tools", headers=viewer).status_code == 200
        assert client.post("/api/v1/agent-tools/contract_risk_check/test", json={"args": {}}, headers=viewer).status_code == 403
        assert client.post("/api/v1/agent-tools", json={"spec": _spec()}, headers=viewer).status_code == 403
        assert client.post("/api/v1/agent-skills", json={"files": {}}, headers=viewer).status_code == 403

        # Only business args exposed in tool schema.
        async def _check_args() -> None:
            ts = ToolStore(client.app.state.agent_platform)
            tool = await ts.build_tool(tool_id="contract_risk_check", version=1)
            assert isinstance(tool, BaseTool)
            assert set(tool.args.keys()) == {"contract_no", "amount"}
            reg = await ts.register_version(tool_id="biz_args_tool", tool_spec=_spec(), created_by="u1")
            assert reg["version"] == 1
            t2 = await ts.build_tool(tool_id="biz_args_tool", version=1)
            assert isinstance(t2, BaseTool)
            assert set(t2.args.keys()) == {"city", "item_id"}
            for forbidden in ("credential_ref", "url", "method"):
                assert forbidden not in t2.args

        client.portal.call(_check_args)

        assert client.get("/api/v1/agent-tools/never_there").status_code == 404
        assert client.get("/api/v1/agent-tools/never_there/versions").status_code == 404


def _agent_payload(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "agent_id": "agent_bind_check",
        "title": "绑定校验助手",
        "model": "offline-demo",
        "system_prompt": "测试绑定",
    }
    base.update(overrides)
    return base


def test_draft_binding_validation_and_audit_actions() -> None:
    with TestClient(create_app()) as client:
        t1 = client.post("/api/v1/agent-tools", json={"tool_id": "bind_tool", "spec": _spec()})
        assert t1.status_code == 200
        files = {"SKILL.md": "---\nname: bind-skill\ndescription: 绑定用技能\n---\n\n# 说明\n"}
        sk = client.post("/api/v1/agent-skills", json={"skill_id": "bind_skill", "files": files})
        assert sk.status_code == 200 and sk.json()["version"] == 1

        pin_spec = _agent_payload(
            tools=[{"tool_id": "bind_tool", "tool_version": 1}],
            skills=[{"skill_id": "bind_skill", "skill_version": 1}],
        )
        created = client.post("/api/v1/agents", json={"spec": pin_spec})
        assert created.status_code == 200, created.text
        assert created.json()["spec"]["tools"] == [{"tool_id": "bind_tool", "tool_version": 1}]
        assert created.json()["spec"]["skills"] == [{"skill_id": "bind_skill", "skill_version": 1}]

        ok_val = client.post("/api/v1/agents/agent_bind_check/validate", json={"spec": pin_spec})
        assert ok_val.status_code == 200 and ok_val.json() == {"valid": True, "issues": []}

        bad_tool = _agent_payload(tools=[{"tool_id": "bind_tool", "tool_version": 99}])
        val1 = client.post("/api/v1/agents/agent_bind_check/validate", json={"spec": bad_tool}).json()
        assert val1["valid"] is False and any("bind_tool" in i["message_zh"] and "99" in i["message_zh"] for i in val1["issues"])
        put1 = client.put("/api/v1/agents/agent_bind_check/draft", json={"spec": bad_tool, "expected_revision": 1})
        assert put1.status_code == 422
        unchanged = client.get("/api/v1/agents/agent_bind_check/draft").json()
        assert unchanged["revision"] == 1 and unchanged["spec"]["tools"][0]["tool_version"] == 1

        bad_skill = _agent_payload(skills=[{"skill_id": "ghost_skill", "skill_version": 1}])
        val2 = client.post("/api/v1/agents/agent_bind_check/validate", json={"spec": bad_skill}).json()
        assert val2["valid"] is False and any("ghost_skill" in i["message_zh"] for i in val2["issues"])
        assert client.post("/api/v1/agents", json={"spec": _agent_payload(**{**bad_skill, "agent_id": "agent_ghost"})}).status_code == 422

        # Binding update and audit verification.
        updated = client.put(
            "/api/v1/agents/agent_bind_check/draft",
            json={
                "spec": _agent_payload(tools=[{"tool_id": "bind_tool", "tool_version": 1}], skills=[]),
                "expected_revision": 1,
            },
        )
        assert updated.status_code == 200 and updated.json()["revision"] == 2
        time.sleep(0.05)
        audits = client.get("/api/v1/audit-events", params={"limit": 100}).json()["events"]
        actions = {ev["action"] for ev in audits}
        assert {"tool.create", "skill.save", "agent.draft.save"} <= actions
