"""Offline regression tests for tool spec whitelisting, SSRF edge cases, and subagent pin checks."""

from __future__ import annotations

import asyncio
import socket
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from workflow_platform.platform.http_tools import HttpToolSpecError, _resolve_host_ips, validate_http_tool_url
from workflow_platform.server.app import create_app

SECRET = "super-secret-xyz"  # noqa: S105 - synthetic test-only marker
MUTATIVE_HEADERS = {"X-User-Role": "editor"}


def _http_body(tool_id: str = "tool_clean", **spec_extra: Any) -> dict[str, Any]:
    spec = {
        "name": "外部查询",
        "method": "GET",
        "url": "https://api.example.test/query",
        "input_schema": {"type": "object", "properties": {"q": {"type": "string"}}, "required": []},
    }
    spec.update(spec_extra)
    return {"tool_id": tool_id, "kind": "http", "spec": spec}


def test_unknown_spec_keys_never_persist_or_echo() -> None:
    with TestClient(create_app()) as client:
        resp = client.post(
            "/api/v1/agent-tools",
            json=_http_body(password=SECRET, evil_field={"nested": SECRET}),
            headers=MUTATIVE_HEADERS,
        )
        assert resp.status_code == 200, resp.text
        row = resp.json()
        assert "password" not in row["spec"] and "evil_field" not in row["spec"]

        detail = client.get("/api/v1/agent-tools/tool_clean")
        assert detail.status_code == 200
        listed = client.get("/api/v1/agent-tools")
        for payload in (row, detail.json(), listed.json(), client.app.state.agent_platform.extras.get("platform_tool_rows", {})):
            dumped = str(payload) if isinstance(payload, dict) else repr(payload)
            assert SECRET not in dumped and "password" not in dumped


def test_credential_header_and_static_header_strictness() -> None:
    with TestClient(create_app()) as client:
        bad_header = _http_body("tool_bad_hdr")
        bad_header["spec"]["credential_header"] = "X-Bad Header: injected"
        assert client.post("/api/v1/agent-tools", json=bad_header, headers=MUTATIVE_HEADERS).status_code == 422

        bad_prefix = _http_body("tool_bad_prefix", credential_prefix="Bearer \r\nInjected: 1")
        assert client.post("/api/v1/agent-tools", json=bad_prefix, headers=MUTATIVE_HEADERS).status_code == 422

        for hdr_name in ("X-Api_Key", "Cookie", "X-ApiKey", "Set-Cookie"):
            r = _http_body("tool_bad_static", headers_static={hdr_name: "plain-secret-value"})
            resp = client.post("/api/v1/agent-tools", json=r, headers=MUTATIVE_HEADERS)
            assert resp.status_code == 422, hdr_name
            issues = resp.json()["detail"]["issues"]
            assert any("credential_ref" in i["message_zh"] for i in issues)

        ok = _http_body("tool_ok_static", headers_static={"X-Trace-Id": "trace-1"})
        ok_resp = client.post("/api/v1/agent-tools", json=ok, headers=MUTATIVE_HEADERS)
        assert ok_resp.status_code == 200, ok_resp.text
        assert ok_resp.json()["spec"]["headers_static"] == {"X-Trace-Id": "trace-1"}


def test_legacy_ip_notation_blocked_in_pure_url_validator() -> None:
    for raw_url in (
        "http://0xa9fea9fe/latest/meta-data",
        "http://2852036454/latest/meta-data",
        "http://0xa9.254.169.254/",
        "http://127.1/internal",
        "http://0x7f000001/",
        "http://0177.0.0.1/",
    ):
        with pytest.raises(ValueError, match=r"回环|链路|协议"):
            validate_http_tool_url(raw_url)
    with pytest.raises(ValueError, match=r"回环|链路"):
        validate_http_tool_url("http://0xa9fea9fe/", allow_hosts=("0xa9fea9fe",))
    validate_http_tool_url("http://127.1/ok", allow_hosts=("127.0.0.1",))


async def test_dns_failure_raises_value_error_not_raw_oserror(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        asyncio.get_running_loop(),
        "getaddrinfo",
        AsyncMock(side_effect=socket.gaierror("Name or service not known")),
    )
    with pytest.raises(HttpToolSpecError, match="域名解析失败"):
        await _resolve_host_ips("unresolvable.example.invalid")


def test_builtin_tool_id_collision_and_subagent_pin_validation() -> None:
    with TestClient(create_app()) as client:
        coll = client.post(
            "/api/v1/agent-tools",
            json=_http_body("contract_risk_check"),
            headers=MUTATIVE_HEADERS,
        )
        assert coll.status_code == 422
        assert "内置工具" in coll.text or "冲突" in coll.text
        tools = client.get("/api/v1/agent-tools").json()["tools"]
        ids = [t["tool_id"] for t in tools]
        assert len(ids) == len(set(ids))
        assert next(t for t in tools if t["tool_id"] == "contract_risk_check")["origin"] == "builtin"

        bad_spec = {
            "agent_id": "agent_sub_pin_check",
            "title": "子代理校验",
            "model": "offline-demo",
            "system_prompt": "测试",
            "subagents": [
                {
                    "name": "helper_a",
                    "description": "协助成员",
                    "system_prompt": "协助",
                    "tools": [{"tool_id": "ghost_tool_999", "tool_version": 2}],
                    "skills": [{"skill_id": "ghost_skill_999", "skill_version": 1}],
                }
            ],
        }
        created = client.post("/api/v1/agents", json={"spec": bad_spec})
        assert created.status_code == 422, created.text
        msg_blob = str(created.json()["detail"]["issues"])
        assert "ghost_tool_999" in msg_blob and "ghost_skill_999" in msg_blob and "helper_a" in msg_blob

        valid_sub = {
            **bad_spec,
            "subagents": [
                {
                    "name": "helper_a",
                    "description": "协助成员",
                    "system_prompt": "协助",
                    "tools": [{"tool_id": "contract_risk_check", "tool_version": 1}],
                }
            ],
        }
        ok_create = client.post("/api/v1/agents", json={"spec": valid_sub})
        assert ok_create.status_code == 200, ok_create.text
