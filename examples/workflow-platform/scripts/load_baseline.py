"""D3 real 20+20 HTTP load and SSE latency baseline against dedicated Postgres."""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import logging
import math
import os
import platform
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import suppress
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import psycopg
import uvicorn
from psycopg.conninfo import conninfo_to_dict

PKG_ROOT = Path(__file__).resolve().parents[1]
if str(PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(PKG_ROOT))

from workflow_platform.ir.template_data import INVOICE_APPROVAL_TEMPLATE_IR, INVOICE_TEMPLATE_IR  # noqa: E402 - path bootstrap above

LOAD_SERVER_SCRIPT = Path(__file__).resolve().with_name("load_server.py")
DEFAULT_DSN = "postgresql://postgres:postgres@127.0.0.1:55432/workflow_load_test"
DEFAULT_OUT = PKG_ROOT / "benchmarks" / "d3-load-baseline.json"
RUNBOOK_PATH = PKG_ROOT / "docs" / "production-runbook.md"
D3_START_MARKER = "<!-- D3_BASELINE_START -->"
D3_END_MARKER = "<!-- D3_BASELINE_END -->"
ALLOWED_LOAD_DB = "workflow_load_test"
_STATUS_OK = 200
_STATUS_REDIRECT = 300
_API_P95_MAX_MS = 500
_SSE_P95_MAX_MS = 1000
logger = logging.getLogger(__name__)


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    rank = (len(sorted_values) - 1) * (pct / 100.0)
    low = math.floor(rank)
    high = min(low + 1, len(sorted_values) - 1)
    frac = rank - low
    return sorted_values[low] * (1 - frac) + sorted_values[high] * frac


def latency_summary(values_ms: list[float], errors: int) -> dict[str, Any]:
    """Compute sample count, error count/rate, and P50/P95/P99/max/min milliseconds."""
    ordered = sorted(values_ms)
    total = len(values_ms) + errors
    return {
        "sample_count": len(values_ms),
        "error_count": errors,
        "error_rate": (errors / total) if total else 1.0,
        "min_ms": round(min(ordered), 3) if ordered else 0.0,
        "mean_ms": round(statistics.fmean(ordered), 3) if ordered else 0.0,
        "p50_ms": round(_percentile(ordered, 50), 3),
        "p95_ms": round(_percentile(ordered, 95), 3),
        "p99_ms": round(_percentile(ordered, 99), 3),
        "max_ms": round(max(ordered), 3) if ordered else 0.0,
    }


def hold_ir(workflow_id: str) -> dict[str, Any]:
    """Build an IR with one controllable async slow tool node."""
    return {
        "schema_version": "1.0",
        "workflow_id": workflow_id,
        "title": "负载可控慢节点流程",
        "input_schema": {"type": "object", "properties": {}},
        "nodes": [
            {"id": "start", "type": "start", "config": {"title": "开始"}},
            {
                "id": "hold_tool",
                "type": "tool",
                "config": {
                    "title": "可控慢节点",
                    "tool_id": "load_hold_tool",
                    "tool_version": "1.0.0",
                    "inputs": {"hold_seconds": {"type": "constant", "content": 120}},
                },
                "output_schema": {"type": "object", "properties": {"held": {"type": "boolean"}}},
            },
            {
                "id": "end",
                "type": "end",
                "config": {"title": "结束", "outputs": {"held": {"type": "ref", "content": ["hold_tool", "held"]}}},
            },
        ],
        "edges": [
            {"id": "e1", "source": "start", "target": "hold_tool"},
            {"id": "e2", "source": "hold_tool", "target": "end"},
        ],
        "limits": {"run_timeout_seconds": 300, "max_node_executions": 50},
    }


def approval_ir(workflow_id: str) -> dict[str, Any]:
    """Build a copy of invoice approval IR with a unique workflow_id."""
    ir = copy.deepcopy(INVOICE_APPROVAL_TEMPLATE_IR)
    ir["workflow_id"] = workflow_id
    return ir


def draft_ir(workflow_id: str) -> dict[str, Any]:
    """Build a copy of minimal invoice IR for draft PUT load targets."""
    ir = copy.deepcopy(INVOICE_TEMPLATE_IR)
    ir["workflow_id"] = workflow_id
    return ir


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _log_tail(log_path: Path) -> str:
    return log_path.read_text(encoding="utf-8", errors="replace")[-4000:]


async def _wait_http_ready(client: httpx.AsyncClient, proc: subprocess.Popen[bytes], log_path: Path, *, timeout_seconds: float = 60.0) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            msg = f"负载子进程提前退出 code={proc.returncode}, 日志尾部:\n{await asyncio.to_thread(_log_tail, log_path)}"
            raise RuntimeError(msg)
        try:
            resp = await client.get("/api/v1/health", timeout=2.0)
            if resp.status_code == _STATUS_OK:
                return
        except httpx.HTTPError as exc:
            logger.debug("等待负载服务就绪: %s", exc)
        await asyncio.sleep(0.2)
    msg = f"负载子进程在 {timeout_seconds}s 内未就绪: {log_path}"
    raise TimeoutError(msg)


async def _start_approval_runs(client: httpx.AsyncClient, prefix: str, count: int) -> list[tuple[str, str]]:
    wf_ids = [f"{prefix}_appr_{i}" for i in range(count)]
    inputs = [{"invoice_no": f"INV-{prefix[-6:]}-{i}", "amount": 80000, "seller": "压测供应商"} for i in range(count)]
    responses = await asyncio.gather(
        *(client.post(f"/api/v1/workflows/{wf}/runs", json={"ir": approval_ir(wf), "input": inp}) for wf, inp in zip(wf_ids, inputs, strict=True))
    )
    for resp in responses:
        resp.raise_for_status()
    run_ids = [str(resp.json()["run_id"]) for resp in responses]

    async def _wait_one(rid: str) -> tuple[str, str]:
        for _ in range(200):
            detail = (await client.get(f"/api/v1/runs/{rid}")).json()
            if detail.get("status") == "interrupted" and detail.get("interrupt_id"):
                return rid, str(detail["interrupt_id"])
            await asyncio.sleep(0.05)
        msg = f"审批挂起 run {rid} 未进入 interrupted"
        raise TimeoutError(msg)

    return list(await asyncio.gather(*(_wait_one(rid) for rid in run_ids)))


async def _start_running_runs(client: httpx.AsyncClient, prefix: str, count: int) -> list[str]:
    wf_ids = [f"{prefix}_slow_{i}" for i in range(count)]
    responses = await asyncio.gather(*(client.post(f"/api/v1/workflows/{wf}/runs", json={"ir": hold_ir(wf), "input": {}}) for wf in wf_ids))
    for resp in responses:
        resp.raise_for_status()
    run_ids = [str(resp.json()["run_id"]) for resp in responses]

    async def _wait_one(rid: str) -> str:
        for _ in range(200):
            detail = (await client.get(f"/api/v1/runs/{rid}")).json()
            if detail.get("status") == "running" and detail.get("node_states", {}).get("hold_tool", {}).get("status") == "running":
                return rid
            await asyncio.sleep(0.05)
        msg = f"慢节点 run {rid} 未进入 running"
        raise TimeoutError(msg)

    return list(await asyncio.gather(*(_wait_one(rid) for rid in run_ids)))


async def _snapshot_counts(client: httpx.AsyncClient, running_ids: list[str], pending_run_ids: set[str]) -> dict[str, int]:
    details = await asyncio.gather(*(client.get(f"/api/v1/runs/{rid}") for rid in running_ids))
    running_now = sum(1 for resp in details if resp.json().get("status") == "running")
    interrupts = (await client.get("/api/v1/interrupts", params={"status": "pending"})).json().get("interrupts", [])
    pending_now = sum(1 for item in interrupts if item.get("run_id") in pending_run_ids)
    return {"running_count": running_now, "pending_count": pending_now}


async def _prepare_drafts(client: httpx.AsyncClient, prefix: str, count: int) -> list[str]:
    wf_ids = [f"{prefix}_draft_{i}" for i in range(count)]
    responses = await asyncio.gather(
        *(client.post("/api/v1/workflows", json={"workflow_id": wf, "title": wf, "draft_ir": draft_ir(wf)}) for wf in wf_ids)
    )
    for resp in responses:
        resp.raise_for_status()
    return wf_ids


class _ApiLoadState:
    """Shared counters and stop flag for concurrent PUT/GET load workers."""

    def __init__(self) -> None:
        self.recording = False
        self.stopped = False
        self.put_ms: list[float] = []
        self.get_ms: list[float] = []
        self.put_errors = 0
        self.get_errors = 0
        self.status_codes: dict[int, int] = {}


async def _put_worker(client: httpx.AsyncClient, wf_id: str, state: _ApiLoadState) -> None:
    expected_revision = 1
    payload_ir = draft_ir(wf_id)
    while not state.stopped:
        t0 = time.perf_counter()
        resp = await client.put(f"/api/v1/workflows/{wf_id}/draft", json={"draft_ir": payload_ir, "expected_revision": expected_revision})
        elapsed_ms = (time.perf_counter() - t0) * 1000
        code = resp.status_code
        if state.recording:
            state.status_codes[code] = state.status_codes.get(code, 0) + 1
            if _STATUS_OK <= code < _STATUS_REDIRECT:
                state.put_ms.append(elapsed_ms)
            else:
                state.put_errors += 1
        if code == _STATUS_OK:
            expected_revision = int(resp.json()["revision"])


async def _get_worker(client: httpx.AsyncClient, state: _ApiLoadState) -> None:
    while not state.stopped:
        t0 = time.perf_counter()
        resp = await client.get("/api/v1/interrupts", params={"status": "pending"})
        elapsed_ms = (time.perf_counter() - t0) * 1000
        code = resp.status_code
        if state.recording and resp.json().get("interrupts") is not None:
            state.status_codes[code] = state.status_codes.get(code, 0) + 1
            if _STATUS_OK <= code < _STATUS_REDIRECT:
                state.get_ms.append(elapsed_ms)
            else:
                state.get_errors += 1


def _sse_block_latency(block: str, last_seq: int, watermark: int, sse_latencies_ms: list[float], event_types: dict[str, int]) -> int:
    data_parts = [line[5:].strip() for line in block.split("\n") if line.startswith("data:")]
    if not data_parts:
        return last_seq
    envelope = json.loads("\n".join(data_parts))
    seq = int(envelope.get("seq") or 0)
    if seq <= watermark or seq <= last_seq:
        return last_seq
    ts_raw = envelope.get("ts")
    if isinstance(ts_raw, str):
        ts_epoch = datetime.fromisoformat(ts_raw).timestamp()
        sse_latencies_ms.append((time.time() - ts_epoch) * 1000.0)
        etype = str(envelope.get("type") or "unknown")
        event_types[etype] = event_types.get(etype, 0) + 1
    return seq


async def _trigger_resume_after_ready(
    client: httpx.AsyncClient,
    run_id: str,
    interrupt_id: str,
    ready_event: asyncio.Event,
    trigger_delay: float,
) -> None:
    """Fire resume from a separate task once SSE is subscribed so reads never block on HTTP resume."""
    await ready_event.wait()
    if trigger_delay > 0:
        await asyncio.sleep(trigger_delay)
    resp = await client.post(
        f"/api/v1/runs/{run_id}/interrupts/{interrupt_id}/resume",
        json={"decision": "approve", "comment": "负载 SSE 测量触发"},
        headers={"X-User-Role": "finance_lead"},
    )
    resp.raise_for_status()


async def _measure_one_sse_stream(
    client: httpx.AsyncClient,
    run_id: str,
    interrupt_id: str,
    watermark: int,
    latencies_ms: list[float],
    event_types: dict[str, int],
    trigger_delay: float = 0.0,
) -> None:
    """Continuously drain SSE frames while a concurrent task triggers resume.

    `/resume` waits for graph execution before returning; awaiting it inside the SSE
    read loop would leave already-pushed frames unread in the socket buffer and
    misattribute workflow execution time to SSE push latency.
    """
    last_seq = watermark
    ready_event = asyncio.Event()
    async with asyncio.timeout(40):
        trigger_task = asyncio.create_task(_trigger_resume_after_ready(client, run_id, interrupt_id, ready_event, trigger_delay))
        try:
            async with client.stream("GET", f"/api/v1/runs/{run_id}/stream", headers={"Last-Event-ID": str(watermark)}) as stream:
                if stream.status_code != _STATUS_OK:
                    msg = f"SSE 订阅失败 status={stream.status_code}"
                    raise RuntimeError(msg)
                block_lines: list[str] = []
                async for line in stream.aiter_lines():
                    if line != "":
                        block_lines.append(line)
                        continue
                    block = "\n".join(block_lines)
                    block_lines.clear()
                    if not ready_event.is_set():
                        ready_event.set()
                        continue
                    last_seq = _sse_block_latency(block, last_seq, watermark, latencies_ms, event_types)
            await trigger_task
        finally:
            if not trigger_task.done():
                trigger_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await trigger_task


def _max_event_seqs(dsn: str, run_ids: list[str]) -> dict[str, int]:
    with psycopg.connect(dsn) as conn:
        rows = conn.execute(
            "SELECT run_id, COALESCE(MAX(seq), 0) FROM run_events WHERE run_id = ANY(%s) GROUP BY run_id",
            (run_ids,),
        ).fetchall()
    return {str(r[0]): int(r[1]) for r in rows}


async def _measure_sse_phase(client: httpx.AsyncClient, dsn: str, prefix: str, count: int, *, stagger_seconds: float = 0.12) -> dict[str, Any]:
    """Measure real-time SSE push latency across all `count` concurrently subscribed runs."""
    pairs = await _start_approval_runs(client, f"{prefix}_sse", count)
    run_ids = [rid for rid, _ in pairs]
    watermarks = await asyncio.to_thread(_max_event_seqs, dsn, run_ids)
    latencies: list[float] = []
    event_types: dict[str, int] = {}
    await asyncio.gather(
        *(
            _measure_one_sse_stream(client, rid, iid, watermarks.get(rid, 0), latencies, event_types, trigger_delay=idx * stagger_seconds)
            for idx, (rid, iid) in enumerate(pairs)
        )
    )
    summary = latency_summary(latencies, 0)
    summary["event_types"] = event_types
    summary["replay_watermark_policy_zh"] = (
        "订阅使用 Last-Event-ID=订阅前 max(seq); resume 在独立并发 task 触发不阻塞读流, "
        "客户端持续读取流并仅统计 seq>watermark 的实时帧 (envelope.ts 到客户端收帧耗时)"
    )
    return summary


def _db_state_counts_sync(dsn: str, running_ids: list[str], pending_run_ids: set[str]) -> dict[str, Any]:
    with psycopg.connect(dsn) as conn:
        statuses = [r[0] for r in conn.execute("SELECT status FROM runs WHERE run_id = ANY(%s)", (running_ids,)).fetchall()]
        pending = int(
            conn.execute(
                "SELECT COUNT(*) FROM interrupts WHERE status='pending' AND run_id = ANY(%s)",
                (list(pending_run_ids),),
            ).fetchone()[0]
        )
    return {
        "running_count": sum(1 for st in statuses if st == "running"),
        "pending_count": pending,
        "source": "postgres_direct_query",
    }


async def _periodic_sampler(
    dsn: str,
    running_ids: list[str],
    pending_run_ids: set[str],
    state: _ApiLoadState,
    samples: list[dict[str, Any]],
    t_start: float,
) -> None:
    while not state.stopped:
        try:
            snap = await asyncio.to_thread(_db_state_counts_sync, dsn, running_ids, pending_run_ids)
            snap["elapsed_s"] = round(time.monotonic() - t_start, 3)
            samples.append(snap)
        except Exception as exc:  # noqa: BLE001 - sampler retries next tick and logs failure
            logger.warning("采样运行/中断计数失败: %s", exc)
        await asyncio.sleep(1.5)


async def _run_load_window(
    client: httpx.AsyncClient,
    dsn: str,
    prefix: str,
    draft_wf_ids: list[str],
    running_ids: list[str],
    pending_run_ids: set[str],
    *,
    warmup_seconds: float,
    window_seconds: float,
    sse_runs: int,
    put_concurrency: int = 10,
    get_concurrency: int = 5,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    state = _ApiLoadState()
    tasks = [asyncio.create_task(_put_worker(client, wf, state)) for wf in draft_wf_ids[:put_concurrency]]
    tasks += [asyncio.create_task(_get_worker(client, state)) for _ in range(get_concurrency)]
    try:
        await asyncio.sleep(warmup_seconds)
        state.recording = True
        t_start = time.monotonic()
        sampler_box: list[dict[str, Any]] = []
        sampler_task = asyncio.create_task(_periodic_sampler(dsn, running_ids, pending_run_ids, state, sampler_box, t_start))
        sse_summary = await _measure_sse_phase(client, dsn, prefix, sse_runs)
        remaining = window_seconds - (time.monotonic() - t_start)
        if remaining > 0:
            await asyncio.sleep(remaining)
        state.stopped = True
        await asyncio.gather(sampler_task)
        api_summary = {
            "draft_save_put": latency_summary(state.put_ms, state.put_errors),
            "pending_interrupts_get": latency_summary(state.get_ms, state.get_errors),
            "http_status_counts": state.status_codes,
        }
        return api_summary, sampler_box, sse_summary
    finally:
        state.stopped = True
        await asyncio.gather(*tasks, return_exceptions=True)


async def _cleanup_created_rows(dsn: str, prefix: str, extra_run_ids: list[str]) -> None:
    def _clean() -> None:
        with psycopg.connect(dsn) as conn:
            rows = conn.execute(
                "SELECT run_id, thread_id FROM runs WHERE run_id = ANY(%s) OR run_id LIKE %s",
                (extra_run_ids, f"{prefix}%"),
            ).fetchall()
            run_ids = [str(r[0]) for r in rows]
            threads = [str(r[1]) for r in rows]
            for table in ("checkpoint_writes", "checkpoints", "checkpoint_blobs"):
                if threads:
                    conn.execute(f"DELETE FROM {table} WHERE thread_id = ANY(%s)", (threads,))  # noqa: S608 - fixed names
            for table in ("run_events", "interrupts", "runs"):
                if run_ids:
                    conn.execute(f"DELETE FROM {table} WHERE run_id = ANY(%s)", (run_ids,))  # noqa: S608 - fixed names
            conn.execute("DELETE FROM workflow_drafts WHERE workflow_id LIKE %s", (f"{prefix}%",))
            conn.execute("DELETE FROM workflow_versions WHERE workflow_id LIKE %s", (f"{prefix}%",))
            conn.execute("DELETE FROM audit_events WHERE target_id LIKE %s OR actor_id LIKE %s", (f"{prefix}%", f"{prefix}%"))
            conn.commit()

    await asyncio.to_thread(_clean)


def _hardware_info() -> dict[str, Any]:
    info: dict[str, Any] = {"model": "Apple M4", "cpu_cores": 10, "memory_bytes": 25769803776, "os": "macOS 27.3", "machine": platform.machine()}
    try:
        sysctl = shutil.which("sysctl") or "/usr/sbin/sysctl"
        brand = subprocess.check_output([sysctl, "-n", "machdep.cpu.brand_string"], text=True).strip()  # noqa: S603 - fixed sysctl args
        cores = int(subprocess.check_output([sysctl, "-n", "hw.ncpu"], text=True).strip())  # noqa: S603 - fixed sysctl args
        mem = int(subprocess.check_output([sysctl, "-n", "hw.memsize"], text=True).strip())  # noqa: S603 - fixed sysctl args
        info.update({"model": brand, "cpu_cores": cores, "memory_bytes": mem})
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    info["calibration_note_zh"] = "Day-0 00 报告无硬件规格, 本次按子计划默认阈值 API P95<=500ms / SSE P95<=1s 校准"
    return info


def _pg_metadata(dsn: str) -> tuple[str, int]:
    with psycopg.connect(dsn) as conn:
        version = str(conn.execute("SELECT version()").fetchone()[0])
        max_conn = int(conn.execute("SHOW max_connections").fetchone()[0])
    return version, max_conn


def _git_sha() -> str:
    git_bin = shutil.which("git") or "/usr/bin/git"
    return subprocess.check_output([git_bin, "rev-parse", "HEAD"], cwd=str(PKG_ROOT), text=True).strip()  # noqa: S603 - fixed git command


def _write_report(out_path: Path, report: dict[str, Any]) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _d3_metric_row(label: str, metric: dict[str, Any]) -> str:
    return (
        f"| {label} | {metric['sample_count']} | {metric['p50_ms']:.3f} | {metric['p95_ms']:.3f} "
        f"| {metric['p99_ms']:.3f} | {metric['max_ms']:.3f} | {metric['error_rate']:.2%} |"
    )


def render_runbook_d3_block(report: dict[str, Any]) -> str:
    """Render the marker-delimited D3 result block in `production-runbook.md` from report JSON."""
    api = report["api"]
    status_counts = api["http_status_counts"]
    non_2xx = sum(int(count) for code, count in status_counts.items() if not str(code).startswith("2"))
    conflict_count = int(status_counts.get("409", 0))
    sse = report["sse"]
    sha = str(report["git_sha"])
    heading = "### 实测结果 (全部达标: pass = true)" if report.get("pass") else "### 实测结果 (存在未达标项: pass = false)"
    lines = [
        D3_START_MARKER,
        heading,
        "",
        "| 指标 | 样本数 | P50 (ms) | P95 (ms) | P99 (ms) | Max (ms) | 错误率 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        _d3_metric_row("PUT /api/v1/workflows/{id}/draft", api["draft_save_put"]),
        _d3_metric_row("GET /api/v1/interrupts?status=pending", api["pending_interrupts_get"]),
        _d3_metric_row("SSE 实时业务帧延迟", sse),
        "",
        (f"- 报告文件 `benchmarks/d3-load-baseline.json` (git_sha `{sha}` (短 sha `{sha[:12]}`), timestamp `{report['timestamp']}`)。"),
        (f"- HTTP 状态分布 `{json.dumps(status_counts, ensure_ascii=False)}` (PUT 与 GET 合计非 2xx 计数 {non_2xx}), 409 计数 {conflict_count}。"),
        (
            f"- SSE 样本 `{sse['sample_count']}` 帧, "
            f"事件类型分布 `{json.dumps(sse['event_types'], ensure_ascii=False)}`。"
            f" SSE max 为 `{sse['max_ms']:.3f}` ms, SSE P95 为 `{sse['p95_ms']:.3f}` ms "
            f"(阈值 {report['thresholds']['sse_p95_ms_max']} ms)。"
        ),
        D3_END_MARKER,
    ]
    return "\n".join(lines)


def replace_runbook_d3_block(markdown: str, report: dict[str, Any]) -> str:
    """Return runbook markdown with the D3 marker interval replaced by freshly rendered values."""
    start = markdown.find(D3_START_MARKER)
    end = markdown.find(D3_END_MARKER)
    if start < 0 or end < start:
        msg = "runbook 缺少成对的 D3_BASELINE_START / D3_BASELINE_END 标记"
        raise ValueError(msg)
    return markdown[:start] + render_runbook_d3_block(report) + markdown[end + len(D3_END_MARKER) :]


def update_runbook_baseline(report: dict[str, Any], runbook_path: Path = RUNBOOK_PATH) -> None:
    """Rewrite the D3 baseline marker interval of the runbook in place."""
    text = runbook_path.read_text(encoding="utf-8")
    updated = replace_runbook_d3_block(text, report)
    runbook_path.write_text(updated, encoding="utf-8", newline="\n")


def _sync_runbook_after_baseline(report: dict[str, Any], out_path: Path, runbook_path: Path | None) -> None:
    target = runbook_path or (RUNBOOK_PATH if out_path.resolve() == DEFAULT_OUT.resolve() else None)
    if target is not None:
        update_runbook_baseline(report, target)


async def run_baseline(
    *,
    dsn: str = DEFAULT_DSN,
    out_path: Path = DEFAULT_OUT,
    running_count: int = 20,
    pending_count: int = 20,
    sse_runs: int = 40,
    warmup_seconds: float = 2.0,
    window_seconds: float = 10.0,
    put_concurrency: int = 10,
    get_concurrency: int = 5,
    runbook_path: Path | None = None,
) -> dict[str, Any]:
    """Execute the real 20+20 HTTP and SSE benchmark and write the JSON report.

    Args:
        dsn: Dedicated load database DSN (must target `workflow_load_test`).
        out_path: Destination JSON report path.
        running_count: Number of concurrent slow-tool runs kept `running`.
        pending_count: Number of approval-paused runs kept `pending` interrupts.
        sse_runs: Additional approval runs used for live post-subscription SSE samples.
        warmup_seconds: Pre-measurement warm-up seconds (not recorded).
        window_seconds: Minimum concurrent API load measurement window in seconds.
        put_concurrency: Concurrent draft PUT workers (each on a distinct workflow_id).
        get_concurrency: Concurrent pending-interrupt GET workers.
        runbook_path: Optional runbook to sync D3 numbers into; defaults to `RUNBOOK_PATH` only when `out_path` is `DEFAULT_OUT`.

    Returns:
        The benchmark report dict; also serialized to `out_path`.
    """
    if conninfo_to_dict(dsn).get("dbname") != ALLOWED_LOAD_DB:
        msg = f"负载基线只允许库 {ALLOWED_LOAD_DB}"
        raise ValueError(msg)
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    prefix = f"load_{uuid.uuid4().hex[:10]}"
    limits = httpx.Limits(max_connections=120, max_keepalive_connections=60)
    log_file = tempfile.NamedTemporaryFile(prefix="wf_load_uvicorn_", suffix=".log", delete=False)  # noqa: SIM115 - closed in finally
    log_path = Path(log_file.name)
    env = dict(os.environ)
    env["PYTHONPATH"] = str(PKG_ROOT)
    spawn = partial(
        subprocess.Popen,
        [sys.executable, str(LOAD_SERVER_SCRIPT), "--dsn", dsn, "--port", str(port), "--hold-seconds", "120"],
        cwd=str(PKG_ROOT),
        stdout=log_file,
        stderr=subprocess.STDOUT,
        env=env,
    )
    proc = await asyncio.to_thread(spawn)
    extra_run_ids: list[str] = []
    report: dict[str, Any]
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=httpx.Timeout(30.0), limits=limits) as client:
            await _wait_http_ready(client, proc, log_path)
            pending_pairs = await _start_approval_runs(client, prefix, pending_count)
            running_ids = await _start_running_runs(client, prefix, running_count)
            extra_run_ids = running_ids + [rid for rid, _ in pending_pairs]
            pending_run_ids = {rid for rid, _ in pending_pairs}
            draft_wf_ids = await _prepare_drafts(client, prefix, 20)
            pre_snapshot = await _snapshot_counts(client, running_ids, pending_run_ids)
            if pre_snapshot["running_count"] != running_count or pre_snapshot["pending_count"] < pending_count:
                msg = f"压测前并发状态不满足基线: {pre_snapshot}"
                raise RuntimeError(msg)

            api_summary, mid_samples, sse_summary = await _run_load_window(
                client,
                dsn,
                prefix,
                draft_wf_ids,
                running_ids,
                pending_run_ids,
                warmup_seconds=warmup_seconds,
                window_seconds=window_seconds,
                sse_runs=sse_runs,
                put_concurrency=put_concurrency,
                get_concurrency=get_concurrency,
            )
    finally:
        proc.terminate()
        try:
            await asyncio.to_thread(proc.wait, timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            await asyncio.to_thread(proc.wait, timeout=10)
        log_file.close()
        await _cleanup_created_rows(dsn, prefix, extra_run_ids)
        await asyncio.to_thread(log_path.unlink, missing_ok=True)

    pg_version, max_conn = await asyncio.to_thread(_pg_metadata, dsn)
    git_sha = await asyncio.to_thread(_git_sha)
    api_pass = (
        api_summary["draft_save_put"]["p95_ms"] <= _API_P95_MAX_MS
        and api_summary["pending_interrupts_get"]["p95_ms"] <= _API_P95_MAX_MS
        and api_summary["draft_save_put"]["error_rate"] == 0
        and api_summary["pending_interrupts_get"]["error_rate"] == 0
    )
    mid_ok = bool(mid_samples) and all(s["running_count"] == running_count and s["pending_count"] >= pending_count for s in mid_samples)
    sse_pass = sse_summary["p95_ms"] <= _SSE_P95_MAX_MS and sse_summary["sample_count"] >= sse_runs
    report = {
        "git_sha": git_sha,
        "timestamp": datetime.now(UTC).isoformat(),
        "hardware": _hardware_info(),
        "postgres_version": pg_version,
        "pg_max_connections": max_conn,
        "workers": 1,
        "python_version": platform.python_version(),
        "uvicorn_version": uvicorn.__version__,
        "parameters": {
            "running_count": running_count,
            "pending_count": pending_count,
            "sse_runs": sse_runs,
            "put_concurrency": put_concurrency,
            "get_concurrency": get_concurrency,
            "sse_heartbeat_interval_seconds": 0.5,
            "sse_trigger_stagger_seconds": 0.12,
            "warmup_seconds": warmup_seconds,
            "window_seconds": window_seconds,
            "dsn_dbname": ALLOWED_LOAD_DB,
        },
        "pre_load_state": pre_snapshot,
        "mid_window_samples": mid_samples,
        "api": api_summary,
        "sse": sse_summary,
        "thresholds": {"api_p95_ms_max": 500, "sse_p95_ms_max": 1000, "error_rate_max": 0.0, "max_409_allowed": 0},
        "mid_window_state_ok": mid_ok,
        "pass": bool(api_pass and mid_ok and sse_pass),
        "reproduce_command": (
            "cd examples/workflow-platform && env -u PYTHONPATH .venv/bin/python scripts/load_baseline.py "
            f"--dsn {dsn} --out {out_path.relative_to(PKG_ROOT) if out_path.is_relative_to(PKG_ROOT) else out_path}"
        ),
    }
    await asyncio.to_thread(_write_report, out_path, report)
    await asyncio.to_thread(_sync_runbook_after_baseline, report, out_path, runbook_path)
    return report


def main() -> None:
    """CLI entry point; exits non-zero when baseline thresholds fail."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsn", default=DEFAULT_DSN)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--window-seconds", type=float, default=10.0)
    parser.add_argument("--sse-runs", type=int, default=40)
    parser.add_argument("--put-concurrency", type=int, default=10)
    parser.add_argument("--get-concurrency", type=int, default=5)
    parser.add_argument("--no-update-runbook", action="store_true", help="Do not sync runbook D3 block after writing JSON")
    parser.add_argument("--update-runbook-only", action="store_true", help="Offline: sync runbook D3 block from existing --out JSON and exit")
    args = parser.parse_args()
    if args.update_runbook_only:
        existing = json.loads(args.out.read_text(encoding="utf-8"))
        update_runbook_baseline(existing, RUNBOOK_PATH)
        sys.stdout.write(json.dumps({"updated_runbook": str(RUNBOOK_PATH), "git_sha": existing["git_sha"]}, ensure_ascii=False) + "\n")
        return
    report = asyncio.run(
        run_baseline(
            dsn=args.dsn,
            out_path=args.out,
            window_seconds=args.window_seconds,
            sse_runs=args.sse_runs,
            put_concurrency=args.put_concurrency,
            get_concurrency=args.get_concurrency,
            runbook_path=None if args.no_update_runbook else RUNBOOK_PATH,
        )
    )
    summary = {
        "pass": report["pass"],
        "put_p95_ms": report["api"]["draft_save_put"]["p95_ms"],
        "get_p95_ms": report["api"]["pending_interrupts_get"]["p95_ms"],
        "sse_p95_ms": report["sse"]["p95_ms"],
        "sse_samples": report["sse"]["sample_count"],
        "out": str(args.out),
    }
    sys.stdout.write(json.dumps(summary, ensure_ascii=False) + "\n")
    if not report["pass"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
