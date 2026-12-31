"""Real Chromium smoke test for ticket 05 HITL approval card -> same run resume.

Uses an in-process uvicorn server with in-memory checkpointer so CI step 2 needs no
`WORKFLOW_PLATFORM_TEST_PG_DSN`. Never skips when `WORKFLOW_PLATFORM_REQUIRE_E2E=1`.
"""

from __future__ import annotations

import contextlib
import importlib
import importlib.util
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from langchain_core.messages import ToolMessage

from workflow_platform.platform.model_resolver import OfflineDemoChatModel
from workflow_platform.registry import ToolDefinition, default_tool_registry
from workflow_platform.server.app import PlatformSettings, create_app

ROOT = Path(__file__).resolve().parents[2]
WEB_DIR = ROOT / "web"
TOOL_ID = "ops_pay_e2e_hitl"


class _HitlSmokeModel(OfflineDemoChatModel):
    chunk_delay: float = 0.01

    def _decide(self, messages: list[Any]) -> tuple[str, list[dict[str, Any]]]:
        tms = [m for m in messages if isinstance(m, ToolMessage)]
        if tms:
            return f"审批后工具已完成: {tms[-1].content}", []
        return "请求执行受控支付工具", [{"name": TOOL_ID, "args": {"amount": 66}, "id": "tc_hitl_smoke_pay"}]


def _prereq_missing_reason() -> str | None:
    if importlib.util.find_spec("playwright") is None:
        return "playwright package is not installed in the current environment"
    if not shutil.which("npm") or not shutil.which("node"):
        return "npm/node is not installed"
    return None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_http_ready(url: str, timeout: float = 40.0) -> None:
    deadline = time.monotonic() + timeout
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:  # noqa: S310 - local loopback test URL
                if int(resp.status) == 200:
                    return
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_err = exc
        time.sleep(0.2)
    msg = f"HTTP server not ready at {url}: {last_err}"
    raise AssertionError(msg)


def _api_json(api_base: str, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(f"{api_base}{path}", data=data, headers=headers, method=method)  # noqa: S310 - loopback only
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - loopback only
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw else {}


def _terminate_tree(proc: subprocess.Popen[Any] | None) -> None:
    if proc is None:
        return
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGTERM)
    try:
        proc.wait(timeout=8)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=5)


def _build_frontend(dist_dir: Path, api_base: str, env: dict[str, str]) -> None:
    npm_bin = shutil.which("npm") or "npm"
    build = subprocess.run(  # noqa: S603 - resolved npm path with fixed build args
        [npm_bin, "run", "build", "--", "--outDir", str(dist_dir), "--emptyOutDir"],
        cwd=str(WEB_DIR),
        env={**env, "VITE_API_BASE_URL": api_base},
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert build.returncode == 0, f"vite build failed:\n{build.stdout[-3000:]}\n{build.stderr[-3000:]}"


def _spawn_static(web_port: int, dist_dir: Path, env: dict[str, str], log_path: Path) -> tuple[subprocess.Popen[Any], Any]:
    log_fh = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(  # noqa: S603 - local static http.server invocation
        [sys.executable, "-m", "http.server", str(web_port), "--bind", "127.0.0.1", "--directory", str(dist_dir)],
        cwd=str(ROOT),
        env=env,
        stdout=log_fh,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    return proc, log_fh


def _run_browser_flow(web_base: str, agent_id: str, calls: list[dict[str, Any]], page_errors: list[str]) -> None:
    sync_api = importlib.import_module("playwright.sync_api")
    expect = sync_api.expect
    with sync_api.sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 960})
            page.on("pageerror", lambda exc: page_errors.append(str(exc)))
            page.goto(web_base, wait_until="domcontentloaded")
            page.get_by_test_id("pa.nav.chat").click()
            expect(page.get_by_test_id("pa.view.chat")).to_be_visible(timeout=15000)

            page.locator(f'option[value="draft:{agent_id}"]').wait_for(state="attached", timeout=15000)
            page.get_by_test_id("pa.chat.agent-select").select_option(f"draft:{agent_id}")
            page.get_by_test_id("pa.chat.new-thread").click()
            expect(page.get_by_test_id("pa.chat.status")).to_contain_text("未运行", timeout=10000)

            page.get_by_test_id("pa.chat.input").fill("执行受控支付审批工具")
            page.get_by_test_id("pa.chat.send").click()

            expect(page.get_by_test_id("pa.chat.status")).to_contain_text("待审批", timeout=20000)
            expect(page.get_by_test_id("pa.hitl.submit")).to_be_visible(timeout=15000)
            assert len(calls) == 0, f"工具在审批前已产生副作用: {calls}"

            card_test_id = page.locator('[data-testid^="pa.hitl.card."]').first.get_attribute("data-testid")
            lid = str(card_test_id or "").split("pa.hitl.card.", 1)[-1]
            assert lid, card_test_id
            page.get_by_test_id(f"pa.hitl.btn.{lid}.approve").click()
            page.get_by_test_id("pa.hitl.submit").click()

            expect(page.get_by_test_id("pa.chat.status")).to_contain_text("已完成", timeout=20000)
            assert len(calls) == 1 and calls[0].get("amount") == 66, f"工具副作用次数非 1: {calls}"
            expect(page.locator('[data-testid^="pa.hitl.resolved."]').first).to_be_visible(timeout=10000)
            expect(page.get_by_test_id("pa.hitl.submit")).to_have_count(0, timeout=10000)
            assert page_errors == [], f"unexpected pageerror events: {page_errors}"
        finally:
            browser.close()


def test_agent_e2e_smoke_hitl_approval_resume_side_effect_once(tmp_path: Path) -> None:
    required = os.environ.get("WORKFLOW_PLATFORM_REQUIRE_E2E") == "1"
    missing = _prereq_missing_reason()
    if missing and not required:
        pytest.skip(missing)

    api_port, web_port = _free_port(), _free_port()
    api_base, web_base = f"http://127.0.0.1:{api_port}", f"http://127.0.0.1:{web_port}"
    dist_dir = tmp_path / "web-dist"
    dist_dir.mkdir(parents=True, exist_ok=True)
    clean_env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "DATABASE_URL", "WORKFLOW_PLATFORM_DATABASE_URL")}
    _build_frontend(dist_dir, api_base, clean_env)

    calls: list[dict[str, Any]] = []
    agent_id = "hitl_e2e_pay_agent"

    def runner(inputs: dict[str, Any]) -> dict[str, Any]:
        calls.append(dict(inputs))
        return {"paid_amount": inputs.get("amount"), "count": len(calls)}

    settings = PlatformSettings(checkpointer_mode="memory", database_url=None, single_instance_lock=False)
    app = create_app(settings=settings)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=api_port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True, name=f"hitl-e2e-uvicorn-{api_port}")

    web_proc, web_log = None, None
    try:
        thread.start()
        _wait_http_ready(f"{api_base}/api/v1/agent-runtime/models", timeout=40)
        assert app.state.agent_platform is not None

        registry = getattr(app.state, "tool_registry", None) or default_tool_registry()
        app.state.tool_registry = registry
        registry.register(
            ToolDefinition(
                tool_id=TOOL_ID,
                title="受控支付工具",
                input_schema={"type": "object", "properties": {"amount": {"type": "integer"}}, "required": ["amount"]},
                output_schema={"type": "object"},
                runner=runner,
                side_effect="write",
            )
        )
        app.state.agent_platform.extras["chat_model_factory"] = lambda _name: _HitlSmokeModel()

        _api_json(
            api_base,
            "POST",
            "/api/v1/agents",
            {
                "spec": {
                    "agent_id": agent_id,
                    "title": "HITL冒烟智能体",
                    "model": "offline-demo",
                    "system_prompt": "你是支付审批测试助手。",
                    "tools": [{"tool_id": TOOL_ID, "tool_version": 1}],
                    "interrupt_on": {TOOL_ID: True},
                    "no_progress_threshold": 0,
                    "memory_enabled": False,
                }
            },
        )
        web_proc, web_log = _spawn_static(web_port, dist_dir, clean_env, tmp_path / "web.log")
        _wait_http_ready(web_base)
        page_errors: list[str] = []
        _run_browser_flow(web_base, agent_id, calls, page_errors)
    finally:
        _terminate_tree(web_proc)
        if web_log is not None:
            web_log.close()
        server.should_exit = True
        if thread.is_alive():
            thread.join(timeout=10)
        assert not thread.is_alive(), "in-process uvicorn thread did not exit cleanly"
