"""Agent platform small-load performance budget (20 pending approvals + 20 concurrent chat SSE streams).

Matches plan section 7.2 / ticket 22 methodology: single uvicorn worker, real Postgres,
SSE readers continuously drain streams while API/health probes run in a measurement window,
and SSE push latency is computed from persisted event timestamps to client receipt.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo

PKG_ROOT = Path(__file__).resolve().parents[1]
if str(PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(PKG_ROOT))

DEFAULT_DSN = "postgresql://postgres:postgres@127.0.0.1:55432/workflow_agent_perf"
DEFAULT_OUT = PKG_ROOT / "benchmarks" / "agent-platform-perf.json"
from agent_platform_perf_metrics import cleanup_activity, latency_summary, postgres_version, sse_latencies  # noqa: E402 - script-dir import
ALLOWED_DB = "workflow_agent_perf"
OWNER_DIR = "e2e_owner,e2e_tech"

THRESHOLDS_MS = {"agent_draft_put": 500.0, "agent_list_get": 500.0, "health_get": 200.0, "sse_frame_push": 1000.0}
_STATUS_OK = 200
_STATUS_REDIRECT = 300
_FRAME_TERMINAL = {"run.completed", "run.failed", "run.cancelled", "run.interrupted"}


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _ensure_database(dsn: str) -> None:
    info = conninfo_to_dict(dsn)
    dbname = str(info.get("dbname") or "")
    if dbname != ALLOWED_DB:
        msg = f"性能脚本仅允许使用专用库 {ALLOWED_DB}, 当前 dbname={dbname!r}"
        raise ValueError(msg)
    admin_dsn = make_conninfo(**{**info, "dbname": "postgres"})
    with psycopg.connect(admin_dsn, connect_timeout=5, autocommit=True) as conn:
        row = conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (dbname,)).fetchone()
        if row is None:
            conn.execute(f"CREATE DATABASE {dbname}")  # noqa: S608 - fixed database name


def _agent_spec(agent_id: str, *, title: str, system_prompt: str, tools: list[dict[str, Any]] | None = None, interrupt: bool = False) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "agent_id": agent_id,
        "title": title,
        "business_owner": "e2e_owner",
        "tech_owner": "e2e_tech",
        "risk_level": "low",
        "approval_required": False,
        "model": "offline-demo",
        "system_prompt": system_prompt,
        "tools": tools or [],
        "no_progress_threshold": 0,
        "memory_enabled": False,
    }
    if interrupt:
        spec["interrupt_on"] = {"contract_risk_check": True}
    return spec


async def _wait_health(client: httpx.AsyncClient, proc: subprocess.Popen[bytes], log_path: Path, timeout: float = 45.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            tail = log_path.read_text(encoding="utf-8", errors="replace")[-3000:]
            msg = f"uvicorn 子进程提前退出 code={proc.returncode}:\n{tail}"
            raise RuntimeError(msg)
        try:
            resp = await client.get("/api/v1/health", timeout=2.0)
            if resp.status_code == _STATUS_OK:
                return
        except httpx.HTTPError:
            pass
        await asyncio.sleep(0.2)
    msg = f"uvicorn 在 {timeout}s 内未就绪"
    raise TimeoutError(msg)


class _LoadState:
    def __init__(self) -> None:
        self.recording = False
        self.stopped = False
        self.put_ms: list[float] = []
        self.list_ms: list[float] = []
        self.health_ms: list[float] = []
        self.put_errors = 0
        self.list_errors = 0
        self.health_errors = 0
        self.status_codes: dict[str, int] = {}
        self.sse_frames: list[tuple[str, int, float]] = []
        self.sse_event_types: dict[str, int] = {}
        self.sse_stream_errors = 0


def _record_code(state: _LoadState, code: int) -> None:
    key = str(code)
    state.status_codes[key] = state.status_codes.get(key, 0) + 1


async def _put_worker(client: httpx.AsyncClient, agent_id: str, spec: dict[str, Any], state: _LoadState, tag: str) -> None:
    expected = 1
    while not state.stopped:
        payload = {**spec, "title": f"性能压测草稿 {tag} r{expected}"}
        t0 = time.perf_counter()
        resp = await client.put(f"/api/v1/agents/{agent_id}/draft", json={"spec": payload, "expected_revision": expected})
        elapsed = (time.perf_counter() - t0) * 1000.0
        if resp.status_code == 200:
            expected = int(resp.json()["revision"])
        if state.recording:
            _record_code(state, resp.status_code)
            if resp.status_code == _STATUS_OK:
                state.put_ms.append(elapsed)
            else:
                state.put_errors += 1
        elif resp.status_code == 409:
            detail = await client.get(f"/api/v1/agents/{agent_id}/draft")
            expected = int(detail.json()["revision"])


async def _list_worker(client: httpx.AsyncClient, state: _LoadState) -> None:
    while not state.stopped:
        t0 = time.perf_counter()
        resp = await client.get("/api/v1/agents")
        elapsed = (time.perf_counter() - t0) * 1000.0
        if state.recording:
            _record_code(state, resp.status_code)
            if _STATUS_OK <= resp.status_code < _STATUS_REDIRECT:
                state.list_ms.append(elapsed)
            else:
                state.list_errors += 1


async def _health_worker(client: httpx.AsyncClient, state: _LoadState, interval: float) -> None:
    while not state.stopped:
        t0 = time.perf_counter()
        resp = await client.get("/api/v1/health")
        elapsed = (time.perf_counter() - t0) * 1000.0
        if state.recording:
            _record_code(state, resp.status_code)
            if resp.status_code == _STATUS_OK:
                state.health_ms.append(elapsed)
            else:
                state.health_errors += 1
        await asyncio.sleep(interval)


async def _chat_stream_reader(client: httpx.AsyncClient, thread_id: str, index: int, state: _LoadState) -> None:
    payload = {"input": f"慢速流式性能窗口样本 {index}", "request_id": f"perf-{uuid.uuid4().hex[:8]}"}
    run_id = ""
    event_name = ""
    seq = 0
    try:
        async with client.stream("POST", f"/api/v1/agent-runtime/threads/{thread_id}/runs/stream", json=payload, timeout=40.0) as resp:
            if resp.status_code != _STATUS_OK:
                if state.recording:
                    state.sse_stream_errors += 1
                return
            async for line in resp.aiter_lines():
                if line.startswith("id: "):
                    with contextlib.suppress(ValueError):
                        seq = int(line[4:].strip())
                elif line.startswith("event: "):
                    event_name = line[7:].strip()
                elif line == "":
                    if state.recording and seq > 0 and event_name:
                        state.sse_event_types[event_name] = state.sse_event_types.get(event_name, 0) + 1
                        if run_id:
                            state.sse_frames.append((run_id, seq, time.time()))
                    elif event_name == "run.started":
                        pass
                    event_name = ""
                    seq = 0
                elif line.startswith("data: "):
                    if '"run_id"' in line and not run_id:
                        with contextlib.suppress(ValueError):
                            data = json.loads(line[6:])
                            if isinstance(data, dict) and isinstance(data.get("run_id"), str):
                                run_id = str(data["run_id"])
    except (httpx.HTTPError, asyncio.CancelledError):
        if state.recording:
            state.sse_stream_errors += 1


async def _start_pending_approvals(client: httpx.AsyncClient, approval_agent: str, count: int) -> list[str]:
    threads: list[str] = []
    for _ in range(count):
        resp = await client.post("/api/v1/agent-runtime/threads", json={"agent_id": approval_agent, "use_draft": True})
        resp.raise_for_status()
        threads.append(str(resp.json()["thread_id"]))

    async def _interrupt_one(thread_id: str, index: int) -> str:
        async with client.stream(
            "POST",
            f"/api/v1/agent-runtime/threads/{thread_id}/runs/stream",
            json={"input": "调用工具 contract_risk_check", "request_id": f"perf-appr-{index}-{uuid.uuid4().hex[:6]}"},
            timeout=30.0,
        ) as resp:
            resp.raise_for_status()
            event_name = ""
            async for line in resp.aiter_lines():
                if line.startswith("event: "):
                    event_name = line[7:].strip()
                elif not line.strip() and event_name in _FRAME_TERMINAL:
                    break
        runs = (await client.get("/api/v1/agent-runtime/runs", params={"thread_id": thread_id})).json()["runs"]
        return str(runs[0]["run_id"])

    await asyncio.gather(*(_interrupt_one(tid, i) for i, tid in enumerate(threads)))
    return threads


async def run_perf(
    *,
    dsn: str,
    out_path: Path,
    pending_count: int,
    chat_runs: int,
    warmup_seconds: float,
    window_seconds: float,
    put_concurrency: int,
    list_concurrency: int,
    health_interval: float,
) -> dict[str, Any]:
    _ensure_database(dsn)
    tag = uuid.uuid4().hex[:8]
    approval_agent = f"perf_appr_{tag}"
    chat_agent = f"perf_chat_{tag}"
    draft_agents = [f"perf_draft_{tag}_{i}" for i in range(max(put_concurrency, 1))]
    all_agents = [approval_agent, chat_agent, *draft_agents]

    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    tmp_dir = Path(tempfile.mkdtemp(prefix="agent_platform_perf_"))
    log_path = tmp_dir / "uvicorn.log"
    env = {
        **os.environ,
        "DATABASE_URL": dsn,
        "CHECKPOINTER_MODE": "postgres",
        "SINGLE_INSTANCE_LOCK": "true",
        "PLATFORM_OWNER_DIRECTORY": OWNER_DIR,
        "PLATFORM_REGISTRY_DIR": str(tmp_dir / "registry"),
    }
    env.pop("PYTHONPATH", None)
    limits = httpx.Limits(max_connections=max(100, pending_count + chat_runs + 30), max_keepalive_connections=40)
    report: dict[str, Any] = {}
    proc: subprocess.Popen[bytes] | None = None
    log_fh = log_path.open("w", encoding="utf-8")
    try:
        proc = subprocess.Popen(  # noqa: S603 - local uvicorn benchmark process
            [sys.executable, "-m", "uvicorn", "workflow_platform.server.app:app", "--host", "127.0.0.1", "--port", str(port), "--workers", "1", "--log-level", "warning"],
            cwd=str(PKG_ROOT),
            env=env,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        async with httpx.AsyncClient(base_url=base_url, limits=limits, timeout=20.0) as client:
            await _wait_health(client, proc, log_path)
            approval_spec = _agent_spec(
                approval_agent,
                title="性能审批助手",
                system_prompt="性能审批测试助手。",
                tools=[{"tool_id": "contract_risk_check", "tool_version": 1}],
                interrupt=True,
            )
            chat_spec = _agent_spec(chat_agent, title="性能对话助手", system_prompt="性能流式测试助手。")
            for spec in (approval_spec, chat_spec):
                resp = await client.post("/api/v1/agents", json={"spec": spec})
                resp.raise_for_status()
            draft_specs: dict[str, dict[str, Any]] = {}
            for agent_id in draft_agents:
                spec = _agent_spec(agent_id, title="性能草稿助手", system_prompt="性能草稿 PUT 测试。")
                resp = await client.post("/api/v1/agents", json={"spec": spec})
                resp.raise_for_status()
                draft_specs[agent_id] = spec

            start_wall = time.time()
            await _start_pending_approvals(client, approval_agent, pending_count)
            pending_payload = (await client.get("/api/v1/agent-approvals", params={"status": "pending"})).json()
            pending_rows = [row for row in pending_payload.get("approvals", []) if str(row.get("agent_id", "")) == approval_agent]
            pending_verified = len(pending_rows) >= pending_count

            chat_threads: list[str] = []
            for _ in range(chat_runs):
                resp = await client.post("/api/v1/agent-runtime/threads", json={"agent_id": chat_agent, "use_draft": True})
                resp.raise_for_status()
                chat_threads.append(str(resp.json()["thread_id"]))

            # Deliberate stale-revision 409 probe is tracked separately and excluded from error rate.
            stale = await client.put(
                f"/api/v1/agents/{draft_agents[0]}/draft",
                json={"spec": draft_specs[draft_agents[0]], "expected_revision": 999999},
            )
            intentional_409 = stale.status_code

            state = _LoadState()
            readers = [asyncio.create_task(_chat_stream_reader(client, tid, i, state)) for i, tid in enumerate(chat_threads)]
            await asyncio.sleep(0.5)
            put_tasks = [asyncio.create_task(_put_worker(client, agent_id, draft_specs[agent_id], state, tag)) for agent_id in draft_agents]
            list_tasks = [asyncio.create_task(_list_worker(client, state)) for _ in range(list_concurrency)]
            health_task = asyncio.create_task(_health_worker(client, state, health_interval))
            try:
                await asyncio.sleep(warmup_seconds)
                state.recording = True
                await asyncio.sleep(window_seconds)
                state.stopped = True
                state.recording = False
            finally:
                state.stopped = True
                for task in [*put_tasks, *list_tasks, health_task]:
                    task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await asyncio.gather(*put_tasks, *list_tasks, health_task, return_exceptions=True)
                for task in readers:
                    task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await asyncio.gather(*readers, return_exceptions=True)
            await asyncio.sleep(0.3)

            sse_push_latencies = sse_latencies(dsn, state.sse_frames)
            put_summary = latency_summary(state.put_ms, state.put_errors)
            list_summary = latency_summary(state.list_ms, state.list_errors)
            health_summary = latency_summary(state.health_ms, state.health_errors)
            sse_summary = latency_summary(sse_push_latencies, 0)
            sse_summary["event_types"] = dict(state.sse_event_types)
            sse_summary["stream_errors"] = state.sse_stream_errors
            unexpected_errors = state.put_errors + state.list_errors + state.health_errors + state.sse_stream_errors
            metrics = {
                "agent_draft_put": put_summary,
                "agent_list_get": list_summary,
                "health_get": health_summary,
                "sse_frame_push": sse_summary,
            }
            checks = {
                "pending_approvals_20": pending_verified,
                "chat_runs_20": len(chat_threads) == chat_runs,
                "intentional_409_probe": intentional_409 == 409,
                "unexpected_http_errors_zero": unexpected_errors == 0,
                "agent_draft_put_p95": put_summary["p95_ms"] <= THRESHOLDS_MS["agent_draft_put"],
                "agent_list_get_p95": list_summary["p95_ms"] <= THRESHOLDS_MS["agent_list_get"],
                "health_get_p95": health_summary["p95_ms"] <= THRESHOLDS_MS["health_get"],
                "sse_frame_push_p95": sse_summary["p95_ms"] <= THRESHOLDS_MS["sse_frame_push"],
                "min_samples": put_summary["sample_count"] >= 10
                and list_summary["sample_count"] >= 10
                and health_summary["sample_count"] >= 10
                and sse_summary["sample_count"] >= 50,
            }
            report = {
                "generated_at": datetime.now(UTC).isoformat(),
                "schema": "agent-platform-perf/v1",
                "pass": all(checks.values()),
                "checks": checks,
                "thresholds_ms": THRESHOLDS_MS,
                "environment": {
                    "machine": platform.machine(),
                    "processor": platform.processor(),
                    "platform": platform.platform(),
                    "python": platform.python_version(),
                    "cpu_count": os.cpu_count(),
                    "postgres_server_version": postgres_version(dsn),
                    "postgres_dsn_host": f"{conninfo_to_dict(dsn).get('host')}:{conninfo_to_dict(dsn).get('port')}",
                    "uvicorn_workers": 1,
                },
                "config": {
                    "pending_approvals": pending_count,
                    "concurrent_chat_streams": chat_runs,
                    "warmup_seconds": warmup_seconds,
                    "window_seconds": window_seconds,
                    "put_concurrency": put_concurrency,
                    "list_concurrency": list_concurrency,
                    "health_interval_seconds": health_interval,
                    "elapsed_seconds": round(time.time() - start_wall, 2),
                    "http_status_counts": state.status_codes,
                    "intentional_409_probe_status": intentional_409,
                    "unexpected_http_error_count": unexpected_errors,
                },
                "metrics": metrics,
            }
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            return report
    finally:
        if proc is not None:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
        log_fh.close()
        shutil.rmtree(tmp_dir, ignore_errors=True)
        cleanup_activity(dsn, all_agents, [tag])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsn", default=os.environ.get("WORKFLOW_AGENT_PERF_DSN", DEFAULT_DSN))
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--pending", type=int, default=20)
    parser.add_argument("--chat-runs", type=int, default=20)
    parser.add_argument("--warmup-seconds", type=float, default=1.0)
    parser.add_argument("--window-seconds", type=float, default=6.0)
    parser.add_argument("--put-concurrency", type=int, default=3)
    parser.add_argument("--list-concurrency", type=int, default=3)
    parser.add_argument("--health-interval", type=float, default=0.05)
    args = parser.parse_args(argv)
    report = asyncio.run(
        run_perf(
            dsn=args.dsn,
            out_path=Path(args.out),
            pending_count=args.pending,
            chat_runs=args.chat_runs,
            warmup_seconds=args.warmup_seconds,
            window_seconds=args.window_seconds,
            put_concurrency=args.put_concurrency,
            list_concurrency=args.list_concurrency,
            health_interval=args.health_interval,
        )
    )
    summary = {key: report["metrics"][key] for key in ("agent_draft_put", "agent_list_get", "health_get", "sse_frame_push")}
    print(json.dumps({"pass": report["pass"], "checks": report["checks"], "metrics": summary}, ensure_ascii=False, indent=2))
    return 0 if report["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
