"""Shared real-Postgres + Chromium harness for ticket 10 agent platform E2E chains."""

from __future__ import annotations

import asyncio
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
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import psycopg
import pytest
import uvicorn

from workflow_platform.server.app import PlatformSettings, create_app

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Iterator

    from fastapi import FastAPI

    from workflow_platform.platform.bootstrap import AgentPlatformContext

ROOT = Path(__file__).resolve().parents[2]
WEB_DIR = ROOT / "web"
_DEFAULT_PG_HOSTS = ("127.0.0.1:5432", "127.0.0.1:55432")
_E2E_DB_NAME = "workflow_agent_e2e"


@dataclass
class Harness:
    """Running platform server + static frontend backed by a real test Postgres."""

    api_base: str
    web_base: str
    dsn: str
    app: FastAPI
    ctx: AgentPlatformContext
    loop: asyncio.AbstractEventLoop

    def run_async(self, coro: Coroutine[object, object, object]) -> object:
        """Run one coroutine on the server event loop and return its result."""
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout=30)


def prereq_missing_reason() -> str | None:
    """Return a human-readable reason when Chromium E2E prerequisites are missing."""
    if importlib.util.find_spec("playwright") is None:
        return "playwright package is not installed in the current environment"
    if not shutil.which("npm") or not shutil.which("node"):
        return "npm/node is not installed"
    return None


def require_e2e() -> bool:
    """Return True when E2E tests must fail instead of skipping."""
    return os.environ.get("WORKFLOW_PLATFORM_REQUIRE_E2E") == "1"


def free_port() -> int:
    """Allocate a free localhost TCP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_http_ready(url: str, timeout: float = 40.0) -> None:
    """Poll an HTTP URL until it responds 200 or fail after timeout."""
    deadline = time.monotonic() + timeout
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:  # noqa: S310 - loopback test URL
                if int(resp.status) == 200:
                    return
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_err = exc
        time.sleep(0.2)
    msg = f"HTTP server not ready at {url}: {last_err}"
    raise AssertionError(msg)


def _parse_json(raw: str) -> dict[str, object]:
    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {"raw": raw}
    return parsed if isinstance(parsed, dict) else {"raw": parsed}


def api_call(
    api_base: str,
    method: str,
    path: str,
    body: dict[str, object] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> tuple[int, dict[str, object]]:
    """Send one JSON HTTP request and return `(status_code, parsed_payload)`."""
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req_headers = {"Content-Type": "application/json"} if data is not None else {}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(f"{api_base}{path}", data=data, headers=req_headers, method=method)  # noqa: S310 - loopback only
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - loopback only
            return int(resp.status), _parse_json(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        return int(exc.code), _parse_json(raw)


def api_json(
    api_base: str,
    method: str,
    path: str,
    body: dict[str, object] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> dict[str, object]:
    """Send one JSON request and assert a 2xx response, returning parsed JSON."""
    status, payload = api_call(api_base, method, path, body, headers, timeout)
    assert 200 <= status < 300, f"{method} {path} failed ({status}): {payload}"
    return payload


def resolve_pg_dsn() -> str:
    """Resolve a real Postgres DSN from env or local CI/dev PostgreSQL services."""
    env_dsn = os.environ.get("WORKFLOW_PLATFORM_TEST_PG_DSN", "").strip()
    if env_dsn:
        return env_dsn
    for host in _DEFAULT_PG_HOSTS:
        admin = f"postgresql://postgres:postgres@{host}/postgres"
        try:
            with psycopg.connect(admin, connect_timeout=2, autocommit=True) as conn:
                row = conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (_E2E_DB_NAME,)).fetchone()
                if row is None:
                    conn.execute(f"CREATE DATABASE {_E2E_DB_NAME}")
        except (psycopg.Error, OSError):
            continue
        return f"postgresql://postgres:postgres@{host}/{_E2E_DB_NAME}"
    msg = "未找到可达的测试 Postgres (工作流平台 E2E 需要真实 Postgres)"
    raise RuntimeError(msg)


def _delete_sql(conn: psycopg.Connection[object], statements: list[tuple[str, tuple[object, ...]]]) -> None:
    for sql, params in statements:
        with contextlib.suppress(psycopg.Error):
            conn.execute(sql, params)


def cleanup_activity(
    dsn: str,
    *,
    agent_ids: list[str] | None = None,
    tool_ids: list[str] | None = None,
    skill_ids: list[str] | None = None,
    workflow_ids: list[str] | None = None,
    tags: list[str] | None = None,
) -> None:
    """Delete E2E-created runs, sessions, platform rows, and store keys for one chain."""
    agents = agent_ids or []
    tools = tool_ids or []
    skills = skill_ids or []
    workflows = workflow_ids or []
    statements: list[tuple[str, tuple[object, ...]]] = []
    if agents:
        statements += [
            ("DELETE FROM agent_chat_events WHERE run_id IN (SELECT run_id FROM agent_chat_runs WHERE agent_id = ANY(%s))", (agents,)),
            ("DELETE FROM agent_chat_events WHERE thread_id IN (SELECT thread_id FROM agent_threads WHERE agent_id = ANY(%s))", (agents,)),
            ("DELETE FROM agent_run_requests WHERE run_id IN (SELECT run_id FROM agent_chat_runs WHERE agent_id = ANY(%s))", (agents,)),
            ("DELETE FROM agent_approvals WHERE agent_id = ANY(%s)", (agents,)),
            ("DELETE FROM agent_chat_runs WHERE agent_id = ANY(%s)", (agents,)),
            ("DELETE FROM agent_threads WHERE agent_id = ANY(%s)", (agents,)),
            ("DELETE FROM agent_publish_approvals WHERE agent_id = ANY(%s)", (agents,)),
            ("DELETE FROM agent_versions WHERE agent_id = ANY(%s)", (agents,)),
            ("DELETE FROM agent_drafts WHERE agent_id = ANY(%s)", (agents,)),
            ("DELETE FROM runtime_assistants WHERE assistant_id = ANY(%s)", ([f"asst_{a}" for a in agents],)),
        ]
    if tools:
        statements.append(("DELETE FROM tool_definitions WHERE tool_id = ANY(%s)", (tools,)))
    if skills:
        statements.append(("DELETE FROM skill_packages WHERE skill_id = ANY(%s)", (skills,)))
    if workflows:
        statements += [
            ("DELETE FROM run_events WHERE run_id IN (SELECT run_id FROM runs WHERE workflow_id = ANY(%s))", (workflows,)),
            ("DELETE FROM interrupts WHERE run_id IN (SELECT run_id FROM runs WHERE workflow_id = ANY(%s))", (workflows,)),
            ("DELETE FROM runs WHERE workflow_id = ANY(%s)", (workflows,)),
            ("DELETE FROM workflow_versions WHERE workflow_id = ANY(%s)", (workflows,)),
            ("DELETE FROM workflow_drafts WHERE workflow_id = ANY(%s)", (workflows,)),
        ]
    if tags:
        patterns = [f"%{tag}%" for tag in tags]
        statements += [
            ("DELETE FROM store WHERE prefix LIKE ANY(%s)", (patterns,)),
            ("DELETE FROM store WHERE key LIKE ANY(%s)", (patterns,)),
            ("DELETE FROM store WHERE value::text LIKE ANY(%s)", (patterns,)),
        ]
    if not statements:
        return
    with psycopg.connect(dsn, connect_timeout=5, autocommit=True) as conn:
        _delete_sql(conn, statements)


def terminate_tree(proc: subprocess.Popen[object] | None) -> None:
    """Terminate a spawned process group and wait for exit."""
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


def build_frontend(dist_dir: Path, api_base: str, env: dict[str, str]) -> None:
    """Build the static frontend pointed at `api_base` into `dist_dir`."""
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


def spawn_static(web_port: int, dist_dir: Path, env: dict[str, str], log_path: Path) -> tuple[subprocess.Popen[object], object]:
    """Serve the built frontend dist with Python's static HTTP server."""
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


def _clean_subprocess_env(extra_env: dict[str, str]) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "DATABASE_URL", "WORKFLOW_PLATFORM_DATABASE_URL")}
    env.update(extra_env)
    return env


def _require_pg_dsn() -> str:
    required = require_e2e()
    missing = prereq_missing_reason()
    if missing:
        if required:
            pytest.fail(missing)
        pytest.skip(missing)
    try:
        return resolve_pg_dsn()
    except RuntimeError as exc:
        if required:
            pytest.fail(str(exc))
        pytest.skip(str(exc))
        return ""


def _prepare_env(tmp_path: Path, extra_env: dict[str, str] | None) -> tuple[dict[str, str], dict[str, str | None]]:
    extra = {
        "PLATFORM_REGISTRY_DIR": str(tmp_path / "registry"),
        "PLATFORM_OWNER_DIRECTORY": "e2e_owner,e2e_tech",
        "PLATFORM_TOOL_ALLOW_HOSTS": "127.0.0.1,localhost",
    }
    if extra_env:
        extra.update(extra_env)
    previous = {key: os.environ.get(key) for key in extra}
    os.environ.update(extra)
    return extra, previous


def _restore_env(previous: dict[str, str | None]) -> None:
    for key, value in previous.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def _start_uvicorn_server(app: FastAPI, api_port: int) -> tuple[uvicorn.Server, threading.Thread, dict[str, asyncio.AbstractEventLoop]]:
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=api_port, log_level="warning"))
    loop_holder: dict[str, asyncio.AbstractEventLoop] = {}

    def _serve() -> None:
        async def _main() -> None:
            loop_holder["loop"] = asyncio.get_running_loop()
            await server.serve()

        asyncio.run(_main())

    thread = threading.Thread(target=_serve, daemon=True, name=f"platform-e2e-{api_port}")
    return server, thread, loop_holder


def _stop_servers(web_proc: subprocess.Popen[object] | None, web_log: object | None, server: uvicorn.Server, thread: threading.Thread) -> None:
    terminate_tree(web_proc)
    if web_log is not None:
        web_log.close()
    server.should_exit = True
    if thread.is_alive():
        thread.join(timeout=10)
    assert not thread.is_alive(), "in-process uvicorn thread did not exit cleanly"


@contextlib.contextmanager
def start_platform(
    tmp_path: Path,
    *,
    extra_env: dict[str, str] | None = None,
    model_factory: Callable[[str], object] | None = None,
) -> Iterator[Harness]:
    """Launch the real FastAPI app on Postgres + static frontend for one E2E chain."""
    dsn = _require_pg_dsn()
    api_port, web_port = free_port(), free_port()
    api_base, web_base = f"http://127.0.0.1:{api_port}", f"http://127.0.0.1:{web_port}"
    dist_dir = tmp_path / "web-dist"
    dist_dir.mkdir(parents=True, exist_ok=True)
    extra, previous_env = _prepare_env(tmp_path, extra_env)
    clean_env = _clean_subprocess_env(extra)
    build_frontend(dist_dir, api_base, clean_env)

    settings = PlatformSettings(checkpointer_mode="postgres", database_url=dsn, single_instance_lock=False)
    app = create_app(settings=settings)
    server, thread, loop_holder = _start_uvicorn_server(app, api_port)
    web_proc: subprocess.Popen[object] | None = None
    web_log: object | None = None
    try:
        thread.start()
        wait_http_ready(f"{api_base}/api/v1/agent-runtime/models", timeout=40)
        ctx = app.state.agent_platform
        assert ctx is not None, "Agent platform context missing after startup"
        if model_factory is not None:
            ctx.extras["chat_model_factory"] = model_factory
        web_proc, web_log = spawn_static(web_port, dist_dir, clean_env, tmp_path / "web.log")
        wait_http_ready(web_base)
        yield Harness(api_base=api_base, web_base=web_base, dsn=dsn, app=app, ctx=ctx, loop=loop_holder["loop"])
    finally:
        _stop_servers(web_proc, web_log, server, thread)
        _restore_env(previous_env)


def run_browser(web_base: str, flow: Callable[[object, object], None]) -> None:
    """Run one browser flow against `web_base` in headless Chromium and assert no page errors."""
    sync_api = importlib.import_module("playwright.sync_api")
    expect = sync_api.expect
    page_errors: list[str] = []
    with sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 960})
            page.on("pageerror", lambda exc: page_errors.append(str(exc)))
            page.goto(web_base, wait_until="domcontentloaded")
            flow(page, expect)
            assert page_errors == [], f"unexpected pageerror events: {page_errors}"
        finally:
            browser.close()
