"""Subprocess child orchestrator for Ticket 21 headless cross-track E2E.

Runs outside pytest with the package `.venv` Python (no `-I` or custom PYTHONPATH
bootstrap needed because playwright and editable packages are installed in the
test environment). Starts uvicorn and static http.server children, builds the web
bundle into a temp dir, and drives headless Chromium through two full chains.

Screenshots are kept under `tempfile.gettempdir()/wf_e2e_artifacts/<run_id>/` and
reported on stdout via `E2E_SUMMARY`. Exits 0 on pass, 42 on missing prerequisites
when `WORKFLOW_PLATFORM_REQUIRE_E2E` is not `1`, and non-zero on any failure.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from playwright.sync_api import Error as PlaywrightError, expect, sync_playwright
from production_e2e_chains import run_production_chains

from workflow_platform.cross_track.scene_ids import node_scene_id, phase_scene_id, workflow_scene_id

if TYPE_CHECKING:
    from collections.abc import Callable

    from playwright.sync_api import Page

SKIP_EXIT_CODE = 42
T = TypeVar("T")


def _require_e2e() -> bool:
    return os.environ.get("WORKFLOW_PLATFORM_REQUIRE_E2E") == "1"


def _q(value: object) -> str:
    return urllib.parse.quote(str(value), safe="")


def _emit(line: str) -> None:
    sys.stdout.write(f"{line}\n")
    sys.stdout.flush()


def _skip(reason: str) -> None:
    _emit(f"E2E_SKIP: {reason}")
    raise SystemExit(1 if _require_e2e() else SKIP_EXIT_CODE)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _api_json(
    api_base: str,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req_headers = {"Content-Type": "application/json"} if data is not None else {}
    req_headers.update(headers or {})
    req = urllib.request.Request(f"{api_base}{path}", data=data, headers=req_headers, method=method)  # noqa: S310 - loopback only
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - loopback E2E server URL
            raw = resp.read().decode("utf-8")
            return int(resp.status), json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            parsed = {"detail": raw}
        return int(exc.code), parsed


def _api_sse(api_base: str, run_id: str) -> tuple[list[str], list[dict[str, Any]]]:
    url = f"{api_base}/api/v1/runs/{_q(run_id)}/stream?last_event_id=0"
    with urllib.request.urlopen(url, timeout=30) as resp:  # noqa: S310 - loopback SSE stream
        text = resp.read().decode("utf-8")
    types: list[str] = []
    payloads: list[dict[str, Any]] = []
    for line in text.splitlines():
        if line.startswith("event: "):
            types.append(line[7:].strip())
        elif line.startswith("data: "):
            payloads.append(json.loads(line[6:]))
    return types, payloads


def _wait_until(predicate: Callable[[], T | None], timeout: float = 25.0, interval: float = 0.15, desc: str = "condition") -> T:
    deadline = time.monotonic() + timeout
    last: Any = None
    while time.monotonic() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(interval)
    msg = f"timed out waiting for {desc} (last={last!r})"
    raise AssertionError(msg)


def _wait_http_ready(url: str, timeout: float = 30.0) -> None:
    def _ok() -> bool:
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:  # noqa: S310 - loopback E2E server URL
                return int(resp.status) == 200
        except (urllib.error.URLError, TimeoutError, OSError):
            return False

    _wait_until(_ok, timeout=timeout, interval=0.2, desc=f"HTTP ready {url}")


def _wait_run_status(api_base: str, run_id: str, wanted: str, timeout: float = 30.0) -> dict[str, Any]:
    def _poll() -> dict[str, Any] | None:
        status, body = _api_json(api_base, "GET", f"/api/v1/runs/{_q(run_id)}")
        if status != 200:
            return None
        if body.get("status") == wanted:
            return body
        if wanted != "failed" and body.get("status") in ("failed", "cancelled"):
            msg = f"run {run_id} reached {body.get('status')} instead of {wanted}: {body.get('error')}"
            raise AssertionError(msg)
        return None

    return _wait_until(_poll, timeout=timeout, desc=f"run {run_id} status {wanted}")


def _pending_interrupts(api_base: str, run_id: str, *, exclude_launch: bool = False) -> list[dict[str, Any]]:
    status, body = _api_json(api_base, "GET", f"/api/v1/interrupts?status=pending&run_id={_q(run_id)}")
    assert status == 200, body
    return [r for r in body.get("interrupts", []) if not exclude_launch or r.get("node_id") != "workflow_launch"]


def _approve_in_center(page: Page, interrupt_id: str, comment: str, *, expected_label: str | None = None) -> None:
    page.get_by_test_id("wf.view-tab.approval-center").click()
    page.get_by_test_id("ac.refresh").click()
    approve_btn = page.get_by_test_id(f"ac.approve.{interrupt_id}")
    expect(approve_btn).to_be_visible(timeout=20000)
    if expected_label is not None:
        badge = page.get_by_test_id(f"ac.kind.{interrupt_id}")
        expect(badge).to_contain_text(expected_label, timeout=5000)
    approve_btn.click()
    modal = page.get_by_test_id("ac.modal")
    expect(modal).to_be_visible(timeout=5000)
    page.get_by_test_id("ac.modal.comment").fill(comment)
    page.get_by_test_id("ac.modal.confirm").click()
    expect(modal).not_to_be_visible(timeout=30000)


def _assert_replay(api_base: str, scene_id: str, run_id: str, outcome: str = "success") -> dict[str, Any]:
    status, body = _api_json(api_base, "GET", f"/api/v1/scenes/{_q(scene_id)}/runs/{_q(run_id)}/replay")
    assert status == 200, f"scene replay missing for {scene_id}/{run_id}: {body}"
    assert body["outcome"] == outcome and body["todos"], f"unexpected replay body: {body}"
    return body


def _seed_playbook(api_base: str, scene_id: str, marker: str) -> None:
    status, body = _api_json(api_base, "POST", "/e2e/test-support/seed-playbook", {"scene_id": scene_id, "marker": marker})
    assert status == 200 and body.get("ok") is True, (status, body)


def _observations(api_base: str) -> dict[str, Any]:
    status, body = _api_json(api_base, "GET", "/e2e/test-support/observations")
    assert status == 200, body
    return body


def _assert_root_cost_consistent(api_base: str, run_id: str, detail: dict[str, Any]) -> dict[str, Any]:
    types, bodies = _api_sse(api_base, run_id)
    assert types.count("cost.settled") == 1, f"expected 1 cost.settled event, got {types}"
    settled = [b for b in bodies if b.get("type") == "cost.settled"]
    assert len(settled) == 1, settled
    sdata = settled[0]["data"]
    assert sdata["total_tokens"] == detail["total_tokens"] and detail["total_tokens"] > 0, (sdata, detail)
    assert abs(float(sdata["cost_usd"]) - float(detail["cost_usd"])) < 1e-8, (sdata, detail)

    rc_status, root_cost = _api_json(api_base, "GET", f"/api/v1/runs/{_q(run_id)}/root-cost")
    assert rc_status == 200 and root_cost.get("settled") is True, root_cost
    assert root_cost["total_tokens"] == detail["total_tokens"], (root_cost, detail)
    assert abs(float(root_cost["cost_usd"]) - float(detail["cost_usd"])) < 1e-8, (root_cost, detail)
    return sdata


def _node_config_from_ir(ir: dict[str, Any], node_id: str) -> dict[str, Any]:
    node = next(n for n in ir.get("nodes", []) if n.get("id") == node_id)
    return dict(node.get("config") or {})


def _edit_and_publish_fixed_chain(page: Page, api_base: str, web_base: str, edit_text: str, marker: str) -> int:
    page.goto(f"{web_base}/?demo=1", wait_until="domcontentloaded")
    expect(page.get_by_test_id("wf.designer.view")).to_be_visible(timeout=20000)
    page.get_by_test_id("wf.approval.template-button").click()
    expect(page.get_by_test_id("wf.input.invoice_no")).to_be_visible(timeout=10000)
    page.get_by_test_id("wf.input.invoice_no").fill("INV-E2E-T21")
    page.get_by_test_id("wf.input.amount").fill("88000")

    # Real canvas edit via inspector node selection + instructions form field.
    page.get_by_test_id("wf.inspector.node-select").select_option("extract_invoice")
    instr = page.get_by_test_id("wf.agent.instructions.extract_invoice")
    expect(instr).to_be_visible(timeout=10000)
    instr.fill(edit_text)
    expect(instr).to_have_value(edit_text)

    _seed_playbook(api_base, node_scene_id("invoice_approval", "extract_invoice"), marker)

    page.get_by_test_id("wf.draft.save").click()
    expect(page.get_by_test_id("wf.draft.status")).to_contain_text("草稿已保存", timeout=15000)
    s_draft, draft_body = _api_json(api_base, "GET", "/api/v1/workflows/invoice_approval/draft")
    assert s_draft == 200 and _node_config_from_ir(draft_body["draft_ir"], "extract_invoice").get("instructions") == edit_text

    page.get_by_test_id("wf.publish.button").click()
    expect(page.get_by_test_id("wf.publish.modal")).to_be_visible(timeout=10000)
    page.get_by_test_id("wf.publish.note-input").fill("Ticket21 E2E 跨轨发布")
    page.get_by_test_id("wf.publish.confirm").click()
    expect(page.get_by_test_id("wf.publish.result")).to_be_visible(timeout=20000)
    _, versions_body = _api_json(api_base, "GET", "/api/v1/workflows/invoice_approval/versions")
    pub_version = int(versions_body["latest_version"])
    assert pub_version >= 1
    s_ver, ver_body = _api_json(api_base, "GET", f"/api/v1/workflows/invoice_approval/versions/{pub_version}")
    assert s_ver == 200 and _node_config_from_ir(ver_body["ir_snapshot"], "extract_invoice").get("instructions") == edit_text
    return pub_version


def _run_fixed_chain(page: Page, api_base: str, web_base: str, artifact_dir: Path) -> str:
    marker = f"E2E_FIXED_PLAYBOOK_{int(time.time())}"
    edit_text = f"E2E画布编辑补充要求_{int(time.time())}"
    pub_version = _edit_and_publish_fixed_chain(page, api_base, web_base, edit_text, marker)
    ext_scene = node_scene_id("invoice_approval", "extract_invoice")
    status, started = _api_json(
        api_base,
        "POST",
        "/api/v1/modules/invoice_approval/runs",
        {"input": {"invoice_no": "INV-E2E-T21", "amount": 88000, "seller": "E2E 跨轨供应商"}, "version": pub_version},
    )
    assert status == 200 and started.get("version") == pub_version, started
    run_id = str(started["run_id"])
    paused = _wait_run_status(api_base, run_id, "interrupted")
    assert paused["node_states"]["extract_invoice"]["exec_count"] == 1
    pending = _pending_interrupts(api_base, run_id)
    assert len(pending) == 1, f"expected 1 pending interrupt, got {pending}"

    _approve_in_center(page, str(pending[0]["interrupt_id"]), "E2E 财务审批通过")
    final = _wait_run_status(api_base, run_id, "succeeded")
    assert final["node_states"]["extract_invoice"]["exec_count"] == 1
    assert final["version"] == pub_version and final["mode"] == "published"
    ext_state = final["node_states"]["extract_invoice"]
    assert ext_state.get("playbook_available") is True and ext_state.get("playbook_injected") is False, ext_state
    assert ext_state.get("playbook_scene_id") == ext_scene

    _, bundle = _api_json(api_base, "GET", f"/api/v1/scenes/{_q(ext_scene)}")
    assert marker in str(bundle.get("context") or ""), f"seeded playbook not retrievable: {bundle.keys()}"
    _assert_replay(api_base, ext_scene, run_id)
    _assert_replay(api_base, workflow_scene_id("invoice_approval"), run_id)
    _, runs_body = _api_json(api_base, "GET", f"/api/v1/scenes/{_q(workflow_scene_id('invoice_approval'))}/runs")
    assert [r.get("run_id") for r in runs_body.get("runs", [])].count(run_id) == 1
    start_missing_status, _ = _api_json(api_base, "GET", f"/api/v1/scenes/{_q(node_scene_id('invoice_approval', 'start'))}/runs/{_q(run_id)}/replay")
    assert start_missing_status == 404

    types, _ = _api_sse(api_base, run_id)
    assert types.count("run.completed") == 1, types
    page.get_by_test_id("wf.view-tab.designer").click()
    expect(page.get_by_test_id("wf.designer.view")).to_be_visible(timeout=10000)
    page.screenshot(path=str(artifact_dir / "chain1_fixed_succeeded.png"), full_page=False)
    return run_id


def _assert_dynamic_run1_evidence(api_base: str, page: Page, asset_name: str, run_id: str, pb_marker: str) -> dict[str, Any]:
    expect(page.get_by_test_id("dyn.run.status")).to_contain_text("succeeded", timeout=20000)
    expect(page.get_by_test_id("dyn.phase.起草")).to_contain_text("succeeded")
    expect(page.get_by_test_id("dyn.phase.执行")).to_contain_text("succeeded")
    expect(page.get_by_test_id("dyn.cancel.button")).to_be_disabled(timeout=10000)

    detail = _wait_run_status(api_base, run_id, "succeeded")
    obs = _observations(api_base)
    assert obs["work_calls"] == 1, f"phase 1 work side effect re-ran on HITL resume: {obs['work_calls']}"
    assert obs["write_calls"] == 1, f"sensitive write did not run exactly once: {obs['write_calls']}"
    assert any(pb_marker in s for s in obs["system_prompts"]), "phase playbook marker missing from subagent system prompts"

    cost_text = page.get_by_test_id("dyn.run.cost").inner_text()
    tokens_part = cost_text.split("total_tokens:")[-1].strip()
    assert int(tokens_part) == detail["total_tokens"] and detail["total_tokens"] > 0, cost_text

    _assert_root_cost_consistent(api_base, run_id, detail)
    types, _ = _api_sse(api_base, run_id)
    assert types.count("run.completed") == 1 and types.count("run.cancelled") == 0

    for phase in ("起草", "执行"):
        case = _assert_replay(api_base, phase_scene_id(asset_name, phase), run_id)
        assert "analyst" in json.dumps(case["todos"], ensure_ascii=False), case["todos"]
    _assert_replay(api_base, workflow_scene_id(asset_name), run_id)
    return detail


def _run_second_dynamic_cancel(page: Page, api_base: str, asset_name: str, first_run_id: str) -> tuple[str, float]:
    page.get_by_test_id(f"dyn.run.{asset_name}@1").click()
    expect(page.get_by_test_id("dyn.run.interrupted-hint")).to_be_visible(timeout=20000)
    expect(page.get_by_test_id("dyn.run.id")).not_to_contain_text(first_run_id, timeout=15000)
    cancel_run_id = page.get_by_test_id("dyn.run.id").inner_text().split("run_id:")[-1].strip()

    # Approve launch via API, then pause inside runtime nested HITL (not launch pending).
    launch_pending = _wait_until(lambda: _pending_interrupts(api_base, cancel_run_id) or None, timeout=15.0, desc="run2 launch pending")
    launch_iid = str(launch_pending[0]["interrupt_id"])
    s_ok, launch_res = _api_json(
        api_base,
        "POST",
        f"/api/v1/runs/{_q(cancel_run_id)}/interrupts/{_q(launch_iid)}/resume",
        {"decision": "approve", "comment": "E2E run2 launch"},
    )
    assert s_ok == 200, launch_res
    rt_pending = _wait_until(
        lambda: _pending_interrupts(api_base, cancel_run_id, exclude_launch=True) or None,
        timeout=30.0,
        desc="run2 runtime HITL",
    )
    assert rt_pending[0]["payload"]["approval_kind"] == "interrupt"

    # Remount dynamic panel to confirm run 2 restoration and cancel button.
    page.get_by_test_id("wf.view-tab.approval-center").click()
    page.get_by_test_id("wf.view-tab.dynamic").click()
    expect(page.get_by_test_id("dyn.run.id")).to_contain_text(cancel_run_id, timeout=15000)
    cancel_btn = page.get_by_test_id("dyn.cancel.button")
    expect(cancel_btn).to_be_enabled(timeout=10000)

    t0 = time.monotonic()
    cancel_btn.click()
    expect(page.get_by_test_id("dyn.run.status")).to_contain_text("cancelled", timeout=10000)
    cancel_elapsed = time.monotonic() - t0
    _emit(f"E2E_CANCEL_SECONDS: {cancel_elapsed:.3f}")
    assert cancel_elapsed < 10.0, f"cancel did not converge within 10s: {cancel_elapsed:.3f}s"

    final_cancel = _wait_run_status(api_base, cancel_run_id, "cancelled", timeout=10.0)
    assert time.monotonic() - t0 < 10.0
    expect(cancel_btn).to_be_disabled(timeout=10000)
    assert _pending_interrupts(api_base, cancel_run_id) == []

    types, _ = _api_sse(api_base, cancel_run_id)
    assert types.count("run.cancelled") == 1 and types.count("run.completed") == 0, types
    _assert_root_cost_consistent(api_base, cancel_run_id, final_cancel)

    phase_case = _assert_replay(api_base, phase_scene_id(asset_name, "执行"), cancel_run_id, outcome="failure")
    assert any("phase_status=cancelled" in str(e) for e in phase_case["evidence"]), phase_case["evidence"]
    _assert_replay(api_base, workflow_scene_id(asset_name), cancel_run_id, outcome="failure")

    # A cancelled run cannot be resumed or cancelled again into non-terminal state.
    iid = rt_pending[0]["interrupt_id"]
    s_resume, _ = _api_json(api_base, "POST", f"/api/v1/runs/{_q(cancel_run_id)}/interrupts/{_q(iid)}/resume", {"decision": "approve"})
    assert s_resume in (400, 404, 409), s_resume
    time.sleep(0.2)
    _, still_cancelled = _api_json(api_base, "GET", f"/api/v1/runs/{_q(cancel_run_id)}")
    assert still_cancelled.get("status") == "cancelled"
    return cancel_run_id, cancel_elapsed


def _run_dynamic_chain(page: Page, api_base: str, artifact_dir: Path) -> tuple[str, str, float]:
    asset_name = "e2e_dyn_cross_track"
    pb_marker = f"E2E_PHASE_PB_MARKER_{int(time.time())}"
    page.get_by_test_id("wf.view-tab.dynamic").click()
    expect(page.get_by_test_id("dyn.draft.block")).to_be_visible(timeout=10000)

    page.get_by_test_id("dyn.goal.input").fill("起草跨轨验收报告流程")
    page.get_by_test_id("dyn.draft.button").click()
    expect(page.get_by_test_id("dyn.draft.result")).to_be_visible(timeout=30000)
    expect(page.get_by_test_id("dyn.draft.phases")).to_contain_text("起草")
    expect(page.get_by_test_id("dyn.draft.phases")).to_contain_text("执行")

    page.get_by_test_id("dyn.save.button").click()
    expect(page.get_by_test_id("dyn.save.notice")).to_contain_text("已批准并保存资产", timeout=15000)

    s_asset, asset_body = _api_json(api_base, "GET", f"/api/v1/dynamic-workflows/{_q(asset_name)}/versions/1")
    assert s_asset == 200 and asset_body.get("version") == 1 and asset_body.get("sha256"), asset_body
    s_reg, reg_body = _api_json(api_base, "GET", "/api/v1/registry/assets")
    assert s_reg == 200 and any(a.get("kind") == "dynamic" and a.get("name") == asset_name for a in reg_body.get("assets", [])), reg_body
    s_graphs, graphs_body = _api_json(api_base, "GET", "/api/v1/graphs")
    assert s_graphs == 200 and "workflow_runner" in json.dumps(graphs_body)

    _seed_playbook(api_base, phase_scene_id(asset_name, "起草"), pb_marker)

    page.get_by_test_id(f"dyn.run.{asset_name}@1").click()
    expect(page.get_by_test_id("dyn.run.detail")).to_be_visible(timeout=20000)
    expect(page.get_by_test_id("dyn.run.interrupted-hint")).to_be_visible(timeout=20000)

    def _run_id_text() -> str:
        txt = page.get_by_test_id("dyn.run.id").inner_text()
        return txt.split("run_id:")[-1].strip() if "run_id:" in txt else ""

    run_id = _wait_until(lambda: _run_id_text() or None, timeout=15.0, desc="first dynamic run id")
    expect(page.get_by_test_id("dyn.cancel.button")).to_be_enabled()

    launch_rows = _pending_interrupts(api_base, run_id)
    assert len(launch_rows) == 1 and launch_rows[0]["node_id"] == "workflow_launch", launch_rows
    assert launch_rows[0]["payload"].get("approval_kind") == "workflow_launch"
    _approve_in_center(page, str(launch_rows[0]["interrupt_id"]), "E2E 启动批准", expected_label="启动前计划批准")

    rt_list = _wait_until(lambda: _pending_interrupts(api_base, run_id, exclude_launch=True) or None, timeout=30.0, desc="runtime HITL")
    assert len(rt_list) == 1 and rt_list[0]["payload"].get("approval_kind") == "interrupt"
    pre_obs = _observations(api_base)
    assert pre_obs["work_calls"] == 1 and pre_obs["write_calls"] == 0, pre_obs
    _approve_in_center(page, str(rt_list[0]["interrupt_id"]), "E2E 敏感写入批准", expected_label="运行中工具审批")

    page.get_by_test_id("wf.view-tab.dynamic").click()
    expect(page.get_by_test_id("dyn.run.detail")).to_be_visible(timeout=15000)
    expect(page.get_by_test_id("dyn.run.id")).to_contain_text(run_id, timeout=15000)
    _assert_dynamic_run1_evidence(api_base, page, asset_name, run_id, pb_marker)
    page.screenshot(path=str(artifact_dir / "chain2_dynamic_succeeded.png"), full_page=False)

    cancel_run_id, cancel_elapsed = _run_second_dynamic_cancel(page, api_base, asset_name, run_id)
    return run_id, cancel_run_id, cancel_elapsed


def _build_web(root: Path, build_dir: Path, api_base: str) -> None:
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["VITE_API_BASE_URL"] = api_base
    npm_bin = shutil.which("npm") or "npm"
    result = subprocess.run(  # noqa: S603 - invoke local npm build in child process
        [npm_bin, "run", "build", "--", "--outDir", str(build_dir), "--emptyOutDir"],
        cwd=str(root / "web"),
        env=env,
        capture_output=True,
        text=True,
        timeout=240,
        check=False,
    )
    if result.returncode != 0 or not (build_dir / "index.html").is_file():
        msg = f"web build failed ({result.returncode}):\n{result.stdout}\n{result.stderr}"
        raise AssertionError(msg)


def _stop_procs(procs: list[subprocess.Popen[bytes] | subprocess.Popen[str]]) -> None:
    for proc in procs:
        if proc.poll() is None:
            proc.terminate()
    for proc in procs:
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=8)


def _start_servers(root: Path, build_dir: Path, api_port: int, web_port: int, artifact_dir: Path) -> tuple[list[subprocess.Popen[str]], Any]:
    child_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    child_env["PYTHONUNBUFFERED"] = "1"
    uv_log = (artifact_dir / "uvicorn.log").open("w", encoding="utf-8")
    procs: list[subprocess.Popen[str]] = []
    try:
        uvicorn_proc = subprocess.Popen(  # noqa: S603 - explicit argv loopback uvicorn
            [
                sys.executable,
                "-m",
                "uvicorn",
                "--app-dir",
                str(root / "tests" / "e2e"),
                "cross_track_e2e_server:build_app",
                "--factory",
                "--host",
                "127.0.0.1",
                "--port",
                str(api_port),
                "--log-level",
                "warning",
            ],
            cwd=str(root),
            env=child_env,
            stdout=uv_log,
            stderr=subprocess.STDOUT,
            text=True,
        )
        procs.append(uvicorn_proc)
        http_proc = subprocess.Popen(  # noqa: S603 - static http.server child
            [
                sys.executable,
                "-m",
                "http.server",
                str(web_port),
                "--bind",
                "127.0.0.1",
                "--directory",
                str(build_dir),
            ],
            cwd=str(root),
            env=child_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        procs.append(http_proc)
    except Exception:
        _stop_procs(procs)
        uv_log.close()
        raise
    return procs, uv_log


def main() -> int:
    root = Path(__file__).resolve().parents[2]
    if not shutil.which("npm") or not shutil.which("node"):
        _skip("npm/node not installed")

    api_port, web_port = _free_port(), _free_port()
    api_base = f"http://127.0.0.1:{api_port}"
    web_base = f"http://127.0.0.1:{web_port}"
    build_root = Path(tempfile.mkdtemp(prefix="wf_t21_build_"))
    stamp = time.strftime("%Y%m%d_%H%M%S")
    artifact_dir = Path(tempfile.gettempdir()) / "wf_e2e_artifacts" / f"e2e_{stamp}_{os.getpid()}"
    artifact_dir.mkdir(parents=True, exist_ok=True)
    _emit(f"E2E_ARTIFACTS_DIR: {artifact_dir}")

    procs: list[subprocess.Popen[str]] = []
    log_handle: Any = None
    try:
        _build_web(root, build_root / "dist", api_base)
        procs, log_handle = _start_servers(root, build_root / "dist", api_port, web_port, artifact_dir)
        _wait_http_ready(f"{api_base}/api/v1/modules")
        _wait_http_ready(f"{web_base}/")

        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(headless=True)
            except PlaywrightError as exc:
                _skip(f"chromium launch unavailable: {str(exc).splitlines()[0]}")
                return 1
            try:
                context = browser.new_context(viewport={"width": 1440, "height": 960})
                page = context.new_page()
                fixed_run_id = _run_fixed_chain(page, api_base, web_base, artifact_dir)
                dyn_run_id, cancelled_run_id, cancel_elapsed = _run_dynamic_chain(page, api_base, artifact_dir)
                production_summary = run_production_chains(page, api_base, web_base, artifact_dir)
                context.close()
            finally:
                browser.close()

        summary = {
            "fixed_run_id": fixed_run_id,
            "dyn_run_id": dyn_run_id,
            "cancelled_run_id": cancelled_run_id,
            "cancel_elapsed_seconds": round(cancel_elapsed, 3),
            "screenshots_dir": str(artifact_dir),
            "production": production_summary,
        }
        _emit(f"E2E_SUMMARY: {json.dumps(summary)}")
        return 0
    finally:
        _stop_procs(procs)
        if log_handle is not None:
            log_handle.close()
        shutil.rmtree(build_root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
