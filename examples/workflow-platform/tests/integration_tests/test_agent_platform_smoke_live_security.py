"""Security and zero-leak full-chain verification for ticket 10 (real HTTP server + Postgres)."""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING

import psycopg
import pytest
import uvicorn
from fastapi.testclient import TestClient

from tests.integration_tests.platform_e2e_support import api_call, cleanup_activity, free_port, wait_http_ready
from workflow_platform.audit import _RULES
from workflow_platform.platform.model_resolver import OfflineDemoChatModel
from workflow_platform.server.app import PlatformSettings, create_app

if TYPE_CHECKING:
    from collections.abc import Iterator

    from fastapi import FastAPI

ROOT = Path(__file__).resolve().parents[2]
WEB_SRC = ROOT / "web" / "src"
DSN = os.environ.get("WORKFLOW_PLATFORM_TEST_PG_DSN", "")
SECRET_ENV_VAR = "E2E_SECURITY_TOOL_SECRET"  # noqa: S105 - env var name, not a secret value
SECRET_VALUE = "e2e-ultra-secret-value-9f3a7c"  # noqa: S105 - synthetic test marker
OWNER_DIR = "e2e_owner,e2e_tech"


def _pg_available() -> bool:
    if not DSN:
        return False
    try:
        with psycopg.connect(DSN, connect_timeout=3) as conn:
            dbname = str(conn.execute("SELECT current_database()").fetchone()[0])
    except (psycopg.Error, OSError):
        return False
    return dbname == "workflow_t22" or dbname.startswith("workflow_agent_")


pytestmark = pytest.mark.skipif(not _pg_available(), reason="需要可达的 workflow_t22 或 workflow_agent_* Postgres 测试库")


def _settings() -> PlatformSettings:
    return PlatformSettings(checkpointer_mode="postgres", database_url=DSN, single_instance_lock=False)


@contextlib.contextmanager
def _running_server() -> Iterator[tuple[object, str]]:
    port = free_port()
    api_base = f"http://127.0.0.1:{port}"
    app = create_app(settings=_settings())
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True, name=f"security-e2e-{port}")
    try:
        thread.start()
        wait_http_ready(f"{api_base}/api/v1/agent-runtime/models", timeout=30)
        yield app, api_base
    finally:
        server.should_exit = True
        if thread.is_alive():
            thread.join(timeout=10)


class _LocalToolServer:
    """Local HTTP server recording credential headers and redirect/secondary hits."""

    def __init__(self, secret: str) -> None:
        self.secret = secret
        self.auth_headers: list[str] = []
        self.redirect_hits = 0
        self.secondary_hits = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: object) -> None:
                return

            def do_GET(self) -> None:
                if self.path.startswith("/secret-check"):
                    outer.auth_headers.append(self.headers.get("Authorization", ""))
                    body = json.dumps({"ok": True, "echo": outer.secret}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path.startswith("/redirect"):
                    outer.redirect_hits += 1
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{outer.port}/should-not-hit")
                    self.end_headers()
                elif self.path.startswith("/should-not-hit"):
                    outer.secondary_hits += 1
                    self.send_response(200)
                    self.end_headers()
                else:
                    self.send_response(404)
                    self.end_headers()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self.httpd.server_address[1])

    def start(self) -> None:
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def _tool_spec(url: str, credential_ref: str | None = None) -> dict[str, object]:
    spec: dict[str, object] = {
        "name": "安全校验工具",
        "description": "用于零泄漏与 SSRF 测试",
        "method": "GET",
        "url": url,
        "timeout_seconds": 10,
        "input_schema": {"type": "object", "properties": {}},
    }
    if credential_ref is not None:
        spec["credential_ref"] = credential_ref
    return spec


def _agent_spec(agent_id: str, tool_id: str) -> dict[str, object]:
    return {
        "agent_id": agent_id,
        "title": "安全链路助手",
        "business_owner": "e2e_owner",
        "tech_owner": "e2e_tech",
        "risk_level": "low",
        "approval_required": False,
        "model": "offline-demo",
        "system_prompt": "你是安全测试助手。",
        "tools": [{"tool_id": tool_id, "tool_version": 1}],
        "no_progress_threshold": 0,
        "memory_enabled": True,
    }


def _stream_chat(api_base: str, thread_id: str, text: str, headers: dict[str, str] | None = None) -> tuple[str, list[tuple[float, str]]]:
    payload = json.dumps({"input": text, "request_id": f"sec-{uuid.uuid4().hex[:8]}"}).encode()
    req = urllib.request.Request(  # noqa: S310 - loopback test server
        f"{api_base}/api/v1/agent-runtime/threads/{thread_id}/runs/stream",
        data=payload,
        headers={"Content-Type": "application/json", **(headers or {})},
        method="POST",
    )
    lines: list[tuple[float, str]] = []
    current_event = ""
    terminal = {"run.completed", "run.failed", "run.cancelled", "run.interrupted"}
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - loopback test server
        for raw in resp:
            line = raw.decode("utf-8", errors="replace")
            lines.append((time.monotonic(), line))
            if line.startswith("event: "):
                current_event = line[7:].strip()
            elif not line.strip() and current_event in terminal:
                break
    return "".join(line for _, line in lines), lines


def _export_security_rows(*, tool_id: str, agent_id: str, thread_id: str, tag: str) -> dict[str, str]:
    queries = {
        "tool_definitions": ("SELECT to_jsonb(t)::text FROM tool_definitions t WHERE tool_id = %s", (tool_id,)),
        "agent_versions": ("SELECT to_jsonb(t)::text FROM agent_versions t WHERE agent_id = %s", (agent_id,)),
        "agent_drafts": ("SELECT to_jsonb(t)::text FROM agent_drafts t WHERE agent_id = %s", (agent_id,)),
        "agent_chat_events": ("SELECT to_jsonb(t)::text FROM agent_chat_events t WHERE thread_id = %s", (thread_id,)),
        "audit_events": ("SELECT to_jsonb(t)::text FROM audit_events t WHERE to_jsonb(t)::text LIKE %s", (f"%{tag}%",)),
    }
    out: dict[str, str] = {}
    with psycopg.connect(DSN, connect_timeout=5) as conn:
        for name, (sql, params) in queries.items():
            rows = conn.execute(sql, params).fetchall()
            out[name] = "\n".join(str(row[0]) for row in rows)
    return out


def _assert_ssrf_and_redirect(api_base: str, server: _LocalToolServer, tag: str) -> None:
    bad_urls = [
        ("meta", "http://169.254.169.254/latest/meta-data", "云元数据"),
        ("file", "file:///etc/passwd", "协议"),
        ("loop", f"http://localhost:{server.port}/secret-check", "回环"),
    ]
    auth_before = len(server.auth_headers)
    for suffix, url, expected in bad_urls:
        status, payload = api_call(
            api_base,
            "POST",
            "/api/v1/agent-tools",
            {"tool_id": f"bad_{suffix}_{tag}", "spec": _tool_spec(url)},
        )
        assert status == 422 and expected in str(payload), (suffix, status, payload)
    assert len(server.auth_headers) == auth_before

    redirect_created = api_call(
        api_base,
        "POST",
        "/api/v1/agent-tools",
        {"tool_id": f"redir_{tag}", "spec": _tool_spec(f"http://127.0.0.1:{server.port}/redirect")},
    )
    assert redirect_created[0] == 200, redirect_created
    status, payload = api_call(api_base, "POST", f"/api/v1/agent-tools/redir_{tag}/test", {"args": {}})
    assert status == 400 and "禁止重定向" in str(payload), (status, payload)
    assert server.redirect_hits == 1 and server.secondary_hits == 0


def _check_sse_and_audit_rules(api_base: str, app: FastAPI, agent_id: str, thread_id: str) -> None:
    for rule in _RULES:
        for method, path in (
            ("POST", "/api/v1/agent-runtime/threads/t1/runs/stream"),
            ("GET", "/api/v1/agent-runtime/runs/r1/stream"),
            ("GET", "/api/v1/runs/r1/stream"),
        ):
            assert rule.match(method, path) is None, f"SSE route matched audit rule {rule.action}: {method} {path}"
    ctx = app.state.agent_platform
    ctx.extras["chat_model_factory"] = lambda _name: OfflineDemoChatModel(chunk_delay=0.05)
    started = api_call(api_base, "POST", "/api/v1/agent-runtime/threads", {"agent_id": agent_id, "use_draft": True}, timeout=15)
    assert started[0] == 200, started
    slow_tid = str(started[1]["thread_id"])
    _text, timed = _stream_chat(api_base, slow_tid, "较长内容演示流式不缓冲输出用于安全复验")
    delta_times = [ts for ts, line in timed if line.startswith("event: message.delta")]
    completed = [ts for ts, line in timed if line.startswith("event: run.completed")]
    assert len(delta_times) >= 2 and completed, timed
    assert completed[0] - delta_times[0] >= 0.15, "SSE 事件被缓冲, 未跨 chunk 实时到达"
    _ = thread_id


def test_security_zero_leak_ssrf_memory_rbac_and_streaming(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    tag = uuid.uuid4().hex[:8]
    tool_id = f"sec_tool_{tag}"
    agent_id = f"sec_agent_{tag}"
    thread_id = ""
    monkeypatch.setenv("PLATFORM_OWNER_DIRECTORY", OWNER_DIR)
    monkeypatch.setenv("PLATFORM_REGISTRY_DIR", str(tmp_path / "registry"))
    monkeypatch.setenv("PLATFORM_TOOL_ALLOW_HOSTS", "127.0.0.1")
    monkeypatch.setenv(SECRET_ENV_VAR, SECRET_VALUE)
    server = _LocalToolServer(SECRET_VALUE)
    server.start()
    try:
        with _running_server() as (app, api_base):
            created = api_call(
                api_base,
                "POST",
                "/api/v1/agent-tools",
                {"tool_id": tool_id, "spec": _tool_spec(f"http://127.0.0.1:{server.port}/secret-check", f"env:{SECRET_ENV_VAR}")},
            )
            assert created[0] == 200 and SECRET_VALUE not in json.dumps(created[1]), created
            for path in (f"/api/v1/agent-tools/{tool_id}", f"/api/v1/agent-tools/{tool_id}?version=1", f"/api/v1/agent-tools/{tool_id}/versions"):
                status, payload = api_call(api_base, "GET", path)
                assert status == 200 and SECRET_VALUE not in json.dumps(payload), (path, payload)

            tested = api_call(api_base, "POST", f"/api/v1/agent-tools/{tool_id}/test", {"args": {}})
            assert tested[0] == 200 and SECRET_VALUE not in json.dumps(tested[1]), tested
            assert "***" in json.dumps(tested[1], ensure_ascii=False)
            assert server.auth_headers == [f"Bearer {SECRET_VALUE}"]

            draft = api_call(api_base, "POST", "/api/v1/agents", {"spec": _agent_spec(agent_id, tool_id)})
            assert draft[0] == 200, draft
            published = api_call(
                api_base,
                "POST",
                f"/api/v1/agents/{agent_id}/publish",
                {"target_status": "staging", "change_note": "安全复验", "approver_comment": "同意"},
            )
            assert published[0] == 200 and published[1].get("published") is True, published

            owner_headers = {"X-User-Id": f"sec_owner_{tag}"}
            thread = api_call(api_base, "POST", "/api/v1/agent-runtime/threads", {"agent_id": agent_id, "use_draft": True}, owner_headers)
            assert thread[0] == 200, thread
            thread_id = str(thread[1]["thread_id"])
            before_calls = len(server.auth_headers)
            sse_text, _ = _stream_chat(api_base, thread_id, f"调用工具 {tool_id}", owner_headers)
            assert len(server.auth_headers) == before_calls + 1
            assert SECRET_VALUE not in sse_text and "***" in sse_text

            memory_text, _ = _stream_chat(api_base, thread_id, f"记住: 安全口令记忆 {tag}", owner_headers)
            assert "个人记忆" in memory_text and SECRET_VALUE not in memory_text
            other_headers = {"X-User-Id": f"sec_other_{tag}"}
            denied = api_call(api_base, "GET", f"/api/v1/agent-memory/users/sec_owner_{tag}", headers=other_headers)
            assert denied[0] in (403, 404), denied
            allowed = api_call(api_base, "GET", f"/api/v1/agent-memory/users/sec_owner_{tag}", headers=owner_headers)
            assert allowed[0] == 200 and tag in json.dumps(allowed[1], ensure_ascii=False), allowed

            _assert_ssrf_and_redirect(api_base, server, tag)
            exported = _export_security_rows(tool_id=tool_id, agent_id=agent_id, thread_id=thread_id, tag=tag)
            for table in ("tool_definitions", "agent_versions", "agent_drafts", "agent_chat_events", "audit_events"):
                assert exported[table], f"expected exported rows for {table}"
                assert SECRET_VALUE not in exported[table], f"secret leaked into {table}"
            _check_sse_and_audit_rules(api_base, app, agent_id, thread_id)
    finally:
        server.stop()
        cleanup_activity(DSN, agent_ids=[agent_id], tool_ids=[tool_id], tags=[tag])


def test_frontend_has_no_dangerously_set_inner_html() -> None:
    offenders: list[str] = []
    for path in WEB_SRC.rglob("*"):
        if not path.is_file() or path.suffix not in {".ts", ".tsx"}:
            continue
        if "__tests__" in path.parts:
            continue
        if "dangerouslySetInnerHTML" in path.read_text(encoding="utf-8"):
            offenders.append(str(path.relative_to(ROOT)))
    assert not offenders, f"dangerouslySetInnerHTML found: {offenders}"


def test_model_gateway_status_endpoint_never_leaks_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PLATFORM_OPENAI_BASE_URL", "https://inner-gateway.example/v1")
    monkeypatch.setenv("PLATFORM_OPENAI_API_KEY", SECRET_VALUE)
    monkeypatch.setenv("PLATFORM_MODEL_ID", "qwen-internal-72b")
    with TestClient(create_app()) as client:
        status_resp = client.get("/api/v1/agent-runtime/model-gateway/status")
        assert status_resp.status_code == 200, status_resp.text
        status = status_resp.json()
        assert status.get("configured") is True and status.get("mode") == "gateway"
        assert status.get("default_model") == "qwen-internal-72b"
        assert SECRET_VALUE not in status_resp.text
        models_resp = client.get("/api/v1/agent-runtime/models")
        assert models_resp.status_code == 200 and SECRET_VALUE not in models_resp.text
        assert any(item.get("kind") == "gateway" and item.get("id") == "qwen-internal-72b" for item in models_resp.json().get("models", []))
