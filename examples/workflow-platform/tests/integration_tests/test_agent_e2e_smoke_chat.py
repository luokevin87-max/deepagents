"""Real Chromium smoke test for the ticket 04 single-agent streaming chat workbench.

Uses an in-memory backend so CI step 2 needs no `WORKFLOW_PLATFORM_TEST_PG_DSN`.
Never skips when `WORKFLOW_PLATFORM_REQUIRE_E2E=1`; skips cleanly only when local
prerequisites are missing and the requirement flag is unset.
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
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
WEB_DIR = ROOT / "web"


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


def _wait_http_ready(url: str, timeout: float = 30.0) -> None:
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
    assert build.returncode == 0, f"vite build failed:\n{build.stdout[-4000:]}\n{build.stderr[-4000:]}"


def _spawn_api(api_port: int, env: dict[str, str], log_path: Path) -> tuple[subprocess.Popen[Any], Any]:
    log_fh = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(  # noqa: S603 - local uvicorn interpreter invocation
        [
            sys.executable,
            "-m",
            "uvicorn",
            "workflow_platform.server.app:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(api_port),
            "--log-level",
            "warning",
        ],
        cwd=str(ROOT),
        env={
            **env,
            "CHECKPOINTER_MODE": "memory",
            "WORKFLOW_PLATFORM_CHECKPOINTER_MODE": "memory",
            "SINGLE_INSTANCE_LOCK": "false",
            "WORKFLOW_PLATFORM_SINGLE_INSTANCE_LOCK": "false",
        },
        stdout=log_fh,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    return proc, log_fh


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


def _run_browser_flow(web_base: str, page_errors: list[str]) -> None:
    sync_api = importlib.import_module("playwright.sync_api")
    expect = sync_api.expect
    with sync_api.sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.on("pageerror", lambda exc: page_errors.append(str(exc)))
            page.goto(web_base, wait_until="domcontentloaded")
            page.get_by_test_id("pa.nav.chat").click()
            expect(page.get_by_test_id("pa.view.chat")).to_be_visible(timeout=15000)

            page.locator('option[value="draft:chat_e2e_agent"]').wait_for(state="attached", timeout=15000)
            page.get_by_test_id("pa.chat.agent-select").select_option("draft:chat_e2e_agent")
            expect(page.get_by_test_id("pa.chat.gateway-badge")).to_contain_text("内置离线演示模型")

            page.get_by_test_id("pa.chat.new-thread").click()
            expect(page.get_by_test_id("pa.chat.status")).to_contain_text("未运行", timeout=10000)

            page.get_by_test_id("pa.chat.input").fill("你好, 离线演示")
            page.get_by_test_id("pa.chat.send").click()
            expect(page.get_by_test_id("pa.chat.status")).to_contain_text("已完成", timeout=20000)
            expect(page.get_by_test_id("pa.chat.messages")).to_contain_text("内置离线演示模型", timeout=10000)
            expect(page.get_by_test_id("pa.chat.messages")).to_contain_text("你好, 离线演示")
            expect(page.locator(".pa-bubble-user")).to_have_count(1)
            first_tokens = page.get_by_test_id("pa.inspector.tokens").inner_text()
            assert first_tokens != "***" and int(first_tokens) > 0, f"inspector tokens invalid: {first_tokens}"

            page.get_by_test_id("pa.chat.input").fill("调用工具 contract_risk_check")
            page.get_by_test_id("pa.chat.send").click()
            expect(page.get_by_test_id("pa.chat.status")).to_contain_text("已完成", timeout=20000)
            tool_cards = page.locator('[data-testid^="pa.chat.tool."]')
            expect(tool_cards.first).to_be_visible(timeout=10000)
            expect(tool_cards.first.locator("summary")).to_contain_text("contract_risk_check")
            expect(tool_cards.first.locator("summary")).to_contain_text("success")
            expect(page.locator(".pa-bubble-user")).to_have_count(2)
            expect(page.get_by_test_id("pa.chat.messages")).to_contain_text("你好, 离线演示")

            expect(page.get_by_test_id("pa.chat.inspector")).to_be_visible()
            expect(page.get_by_test_id("pa.inspector.loaded-skills")).to_contain_text("上下文已加载技能索引")
            expect(page.get_by_test_id("pa.inspector.read-memory")).to_contain_text("实际读取的记忆文件")
            expect(page.get_by_test_id("pa.chat.inspector")).to_contain_text("护栏限额与余量")
            assert page_errors == [], f"unexpected pageerror events: {page_errors}"
        finally:
            browser.close()


def test_agent_e2e_smoke_chat_workbench_stream_tools_and_inspector(tmp_path: Path) -> None:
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
    api_proc, api_log = _spawn_api(api_port, clean_env, tmp_path / "api.log")
    web_proc, web_log = None, None
    try:
        try:
            _wait_http_ready(f"{api_base}/api/v1/agent-runtime/models", timeout=40)
        except AssertionError as exc:
            log_tail = (tmp_path / "api.log").read_text(errors="replace")[-4000:]
            msg = f"{exc}\n{log_tail}"
            raise AssertionError(msg) from exc
        _api_json(
            api_base,
            "POST",
            "/api/v1/agents",
            {
                "spec": {
                    "agent_id": "chat_e2e_agent",
                    "title": "会话冒烟智能体",
                    "model": "offline-demo",
                    "system_prompt": "你是离线演示助手, 支持工具与记忆。",
                    "tools": [{"tool_id": "contract_risk_check", "tool_version": 1}],
                    "no_progress_threshold": 0,
                }
            },
        )
        web_proc, web_log = _spawn_static(web_port, dist_dir, clean_env, tmp_path / "web.log")
        _wait_http_ready(web_base)
        page_errors: list[str] = []
        _run_browser_flow(web_base, page_errors)
    finally:
        _terminate_tree(web_proc)
        _terminate_tree(api_proc)
        if web_log is not None:
            web_log.close()
        api_log.close()
