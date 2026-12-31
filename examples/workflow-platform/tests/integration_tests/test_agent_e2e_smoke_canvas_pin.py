"""Real Chromium smoke test for ticket 09 canvas AI node pin to published agent version.

Uses in-process uvicorn with in-memory checkpointer so CI step 2 needs no
`WORKFLOW_PLATFORM_TEST_PG_DSN`. Never skips when `WORKFLOW_PLATFORM_REQUIRE_E2E=1`.
"""

from __future__ import annotations

import contextlib
import importlib
import importlib.util
import json
import os
import re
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
from typing import TYPE_CHECKING, Any

import pytest
import uvicorn
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from workflow_platform.server.app import PlatformSettings, create_app

if TYPE_CHECKING:
    from langchain_core.messages import BaseMessage

ROOT = Path(__file__).resolve().parents[2]
WEB_DIR = ROOT / "web"
AGENT_ID = "cpin_e2e_agent"
AGENT_TITLE = "画布Pin冒烟助手"
NODE_ID = "ai_node"


class _PinE2EModel(BaseChatModel):
    """Offline chat model returning marker from system prompt so runs prove pinned version."""

    @property
    def _llm_type(self) -> str:
        return "canvas-pin-e2e"

    def bind_tools(self, tools: object, **kwargs: object) -> _PinE2EModel:
        return self

    def _reply(self, messages: list[BaseMessage]) -> str:
        sys_text = next((m.content for m in messages if m.type == "system"), "")
        text = sys_text if isinstance(sys_text, str) else str(sys_text)
        marker = "E2E_V2_MARKER" if "E2E_V2_MARKER" in text else ("E2E_V1_MARKER" if "E2E_V1_MARKER" in text else "E2E_UNKNOWN")
        return f"{marker}|ok"

    def _generate(self, messages: list[BaseMessage], stop: list[str] | None = None, run_manager: object = None, **kwargs: object) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=self._reply(messages)))])

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: object = None,
        **kwargs: object,
    ) -> ChatResult:
        return self._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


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


def _agent_spec(prompt: str) -> dict[str, Any]:
    return {
        "agent_id": AGENT_ID,
        "title": AGENT_TITLE,
        "business_owner": "o1",
        "tech_owner": "t1",
        "risk_level": "low",
        "approval_required": False,
        "model": "offline-demo",
        "system_prompt": prompt,
        "tools": [],
        "no_progress_threshold": 0,
        "memory_enabled": False,
    }


def _publish_agent_v1(api_base: str) -> None:
    created = _api_json(api_base, "POST", "/api/v1/agents", {"spec": _agent_spec("系统提示 E2E_V1_MARKER")})
    assert created.get("agent_id") == AGENT_ID
    pub = _api_json(
        api_base,
        "POST",
        f"/api/v1/agents/{AGENT_ID}/publish",
        {"target_status": "production", "change_note": "v1", "approver_comment": "同意"},
    )
    assert pub.get("published") is True and pub.get("version") == 1, pub


def _publish_agent_v2(api_base: str) -> None:
    draft = _api_json(api_base, "GET", f"/api/v1/agents/{AGENT_ID}/draft")
    saved = _api_json(
        api_base,
        "PUT",
        f"/api/v1/agents/{AGENT_ID}/draft",
        {"spec": _agent_spec("系统提示 E2E_V2_MARKER"), "expected_revision": int(draft["revision"])},
    )
    assert int(saved["revision"]) == int(draft["revision"]) + 1
    pub = _api_json(
        api_base,
        "POST",
        f"/api/v1/agents/{AGENT_ID}/publish",
        {"target_status": "production", "change_note": "v2", "approver_comment": "同意"},
    )
    assert pub.get("published") is True and pub.get("version") == 2, pub


def _draft_ir(workflow_id: str) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "workflow_id": workflow_id,
        "title": "Pin 冒烟流程",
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
                    "inputs": {"text": {"type": "constant", "content": "画布常量测试输入"}},
                },
            },
            {
                "id": "end",
                "type": "end",
                "config": {"title": "结束", "outputs": {"answer": {"type": "ref", "content": [NODE_ID, "text"]}}},
            },
        ],
        "edges": [
            {"id": "e1", "source": "start", "target": NODE_ID},
            {"id": "e2", "source": NODE_ID, "target": "end"},
        ],
    }


def _setup_pin_in_canvas(page, expect, api_base: str) -> str:
    page.get_by_test_id("pa.nav.orchestration").click()
    expect(page.get_by_test_id("pa.view.orchestration")).to_be_visible(timeout=15000)
    page.get_by_test_id("pa.orchestration.tab.flow").click()
    expect(page.get_by_test_id("wf.designer.view")).to_be_visible(timeout=20000)

    wf_id = page.get_by_test_id("wf.template.select").input_value()
    _api_json(api_base, "PUT", f"/api/v1/workflows/{wf_id}/draft", {"draft_ir": _draft_ir(wf_id)})
    page.get_by_test_id("wf.draft.load").click()
    expect(page.get_by_test_id("wf.draft.status")).to_contain_text("草稿已加载", timeout=15000)

    page.get_by_test_id("wf.inspector.node-select").select_option(NODE_ID)
    source_sel = page.get_by_test_id(f"wf.agent.source.{NODE_ID}")
    expect(source_sel).to_be_visible(timeout=10000)
    source_sel.select_option("agent_pin")

    agent_select = page.get_by_test_id(f"pa.cpin.agent-select.{NODE_ID}")
    agent_select.locator(f'option[value="{AGENT_ID}"]').wait_for(state="attached", timeout=15000)
    agent_select.select_option(AGENT_ID)

    version_select = page.get_by_test_id(f"pa.cpin.version-select.{NODE_ID}")
    version_select.locator('option[value="1"]').wait_for(state="attached", timeout=15000)
    version_select.select_option("1")

    lock_hint = page.get_by_test_id(f"pa.cpin.lock-hint.{NODE_ID}")
    expect(lock_hint).to_contain_text("已锁定版本 v1", timeout=10000)
    expect(lock_hint).to_contain_text("源智能体发新版不影响本流程")
    expect(page.get_by_test_id(f"wf.agent.pin.{NODE_ID}")).to_contain_text(f"{AGENT_TITLE} · v1", timeout=10000)

    page.get_by_test_id("wf.draft.save").click()
    expect(page.get_by_test_id("wf.draft.status")).to_contain_text("草稿已保存", timeout=15000)
    stored = _api_json(api_base, "GET", f"/api/v1/workflows/{wf_id}/draft")["draft_ir"]
    node_cfg = next(n["config"] for n in stored["nodes"] if n["id"] == NODE_ID)
    assert node_cfg["agent_source"] == "agent_pin" and node_cfg["agent_id"] == AGENT_ID and node_cfg["agent_version"] == 1
    return str(wf_id)


def _run_and_assert_canvas(page, expect, api_base: str) -> None:
    goto_link = page.get_by_test_id(f"pa.cpin.goto-agent.{NODE_ID}")
    expect(goto_link).to_have_attribute("href", f"#/agents/{AGENT_ID}")
    before_hash = page.evaluate("() => window.location.hash")
    goto_link.click()
    page.wait_for_function("() => window.location.hash.startsWith('#/agents/')", timeout=10000)
    page.go_back()
    page.wait_for_function(f"() => window.location.hash === {json.dumps(before_hash)}", timeout=10000)
    expect(page.get_by_test_id(f"wf.agent.pin.{NODE_ID}")).to_contain_text(f"{AGENT_TITLE} · v1", timeout=10000)

    page.get_by_test_id("wf.run.button").click()
    expect(page.get_by_test_id("wf.run.status")).to_contain_text("已完成", timeout=30000)
    card = page.get_by_test_id(f"wf.node.card.{NODE_ID}")
    expect(card).to_have_attribute("data-status", "succeeded", timeout=15000)
    expect(card).to_have_class("wf-node-card wf-node-card--succeeded")
    expect(page.get_by_test_id(f"wf.node.output.{NODE_ID}")).to_contain_text("E2E_V1_MARKER", timeout=10000)
    expect(page.get_by_test_id("wf.run.output")).to_contain_text("E2E_V1_MARKER", timeout=10000)

    _publish_agent_v2(api_base)
    page.get_by_test_id("wf.run.button").click()
    expect(page.get_by_test_id("wf.run.status")).to_contain_text("已完成", timeout=30000)
    expect(page.get_by_test_id(f"wf.node.output.{NODE_ID}")).to_contain_text("E2E_V1_MARKER", timeout=15000)
    assert "E2E_V2_MARKER" not in (page.get_by_test_id(f"wf.node.output.{NODE_ID}").text_content() or "")
    _assert_card_validation_outline(page, expect, api_base)


def _assert_card_validation_outline(page, expect, api_base: str) -> None:
    card = page.get_by_test_id(f"wf.node.card.{NODE_ID}")
    expect(card).to_have_attribute("data-has-error", "false")

    def _fail_validate(route) -> None:
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(
                {
                    "valid": False,
                    "issues": [
                        {
                            "code": "agent_pin_inactive",
                            "severity": "error",
                            "node_id": NODE_ID,
                            "field_path": "config.agent_version",
                            "message_zh": "绑定的智能体版本已下线",
                            "suggestion_zh": "改选可用版本",
                        }
                    ],
                    "ir_sha256": "0" * 64,
                    "variable_catalog": {},
                },
                ensure_ascii=False,
            ),
        )

    page.route(f"{api_base}/api/v1/workflows/*/validate", _fail_validate)
    page.get_by_test_id("wf.validate.button").click()
    expect(page.get_by_test_id("wf.validate.modal")).to_be_visible(timeout=10000)
    expect(page.get_by_test_id("wf.validation.issue.0")).to_be_visible()
    expect(card).to_have_class("wf-node-card wf-node-card--succeeded wf-node-card--invalid")
    expect(card).to_have_attribute("data-has-error", "true")
    expect(card).to_have_attribute("data-status", "succeeded")
    page.get_by_test_id("wf.validate.modal.close").click()
    expect(card).to_have_attribute("data-has-error", "true")

    page.unroute(f"{api_base}/api/v1/workflows/*/validate", _fail_validate)
    page.get_by_test_id("wf.validate.button").click()
    expect(page.get_by_test_id("wf.validate.modal")).to_be_visible(timeout=10000)
    expect(card).not_to_have_class(re.compile(r".*wf-node-card--invalid.*"))
    expect(card).to_have_attribute("data-has-error", "false")
    page.get_by_test_id("wf.validate.modal.close").click()


def _run_browser_flow(web_base: str, api_base: str, page_errors: list[str]) -> None:
    sync_api = importlib.import_module("playwright.sync_api")
    expect = sync_api.expect
    with sync_api.sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 960})
            page.on("pageerror", lambda exc: page_errors.append(str(exc)))
            page.goto(web_base, wait_until="domcontentloaded")
            _setup_pin_in_canvas(page, expect, api_base)
            _run_and_assert_canvas(page, expect, api_base)
            assert page_errors == [], f"unexpected pageerror events: {page_errors}"
        finally:
            browser.close()


def test_agent_e2e_smoke_canvas_pin_select_run_and_non_drift(tmp_path: Path) -> None:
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

    prev_reg = os.environ.get("PLATFORM_REGISTRY_DIR")
    prev_owner = os.environ.get("PLATFORM_OWNER_DIRECTORY")
    os.environ["PLATFORM_REGISTRY_DIR"] = str(tmp_path / "reg")
    os.environ["PLATFORM_OWNER_DIRECTORY"] = "o1,t1"

    settings = PlatformSettings(checkpointer_mode="memory", database_url=None, single_instance_lock=False)
    app = create_app(settings=settings)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=api_port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True, name=f"pin-e2e-uvicorn-{api_port}")

    web_proc, web_log = None, None
    try:
        thread.start()
        _wait_http_ready(f"{api_base}/api/v1/agent-runtime/models", timeout=40)
        assert app.state.agent_platform is not None
        app.state.agent_platform.extras["chat_model_factory"] = lambda _name: _PinE2EModel()

        _publish_agent_v1(api_base)
        web_proc, web_log = _spawn_static(web_port, dist_dir, clean_env, tmp_path / "web.log")
        _wait_http_ready(web_base)
        page_errors: list[str] = []
        _run_browser_flow(web_base, api_base, page_errors)
    finally:
        _terminate_tree(web_proc)
        if web_log is not None:
            web_log.close()
        server.should_exit = True
        if thread.is_alive():
            thread.join(timeout=10)
        assert not thread.is_alive(), "in-process uvicorn thread did not exit cleanly"
        if prev_reg is None:
            os.environ.pop("PLATFORM_REGISTRY_DIR", None)
        else:
            os.environ["PLATFORM_REGISTRY_DIR"] = prev_reg
        if prev_owner is None:
            os.environ.pop("PLATFORM_OWNER_DIRECTORY", None)
        else:
            os.environ["PLATFORM_OWNER_DIRECTORY"] = prev_owner
