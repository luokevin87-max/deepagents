"""Metric summary and cleanup helpers for agent platform performance benchmarks."""

from __future__ import annotations

import contextlib
import math
import statistics
from datetime import UTC, datetime
from typing import Any

import psycopg

def percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    rank = (len(sorted_values) - 1) * (pct / 100.0)
    low = math.floor(rank)
    high = min(low + 1, len(sorted_values) - 1)
    frac = rank - low
    return sorted_values[low] * (1 - frac) + sorted_values[high] * frac


def latency_summary(values_ms: list[float], errors: int = 0) -> dict[str, Any]:
    ordered = sorted(values_ms)
    total = len(values_ms) + errors
    return {
        "sample_count": len(values_ms),
        "error_count": errors,
        "error_rate": (errors / total) if total else 1.0,
        "min_ms": round(min(ordered), 3) if ordered else 0.0,
        "mean_ms": round(statistics.fmean(ordered), 3) if ordered else 0.0,
        "p50_ms": round(percentile(ordered, 50), 3),
        "p95_ms": round(percentile(ordered, 95), 3),
        "p99_ms": round(percentile(ordered, 99), 3),
        "max_ms": round(max(ordered), 3) if ordered else 0.0,
    }



def sse_latencies(dsn: str, frames: list[tuple[str, int, float]]) -> list[float]:
    if not frames:
        return []
    run_ids = sorted({run_id for run_id, _, _ in frames})
    with psycopg.connect(dsn, connect_timeout=5) as conn:
        rows = conn.execute(
            "SELECT run_id, seq, ts FROM agent_chat_events WHERE run_id = ANY(%s)",
            (run_ids,),
        ).fetchall()
    ts_by_key: dict[tuple[str, int], datetime] = {}
    for run_id, seq, ts in rows:
        if isinstance(ts, datetime):
            ts_by_key[(str(run_id), int(seq))] = ts if ts.tzinfo else ts.replace(tzinfo=UTC)
    latencies: list[float] = []
    for run_id, seq, received_epoch in frames:
        ts = ts_by_key.get((run_id, seq))
        if ts is None:
            continue
        latencies.append(max(0.0, (received_epoch - ts.timestamp()) * 1000.0))
    return latencies


def postgres_version(dsn: str) -> str:
    with psycopg.connect(dsn, connect_timeout=5) as conn:
        return str(conn.execute("SHOW server_version").fetchone()[0])


def cleanup_activity(dsn: str, agent_ids: list[str], tags: list[str]) -> None:
    statements: list[tuple[str, tuple[object, ...]]] = [
        ("DELETE FROM agent_chat_events WHERE run_id IN (SELECT run_id FROM agent_chat_runs WHERE agent_id = ANY(%s))", (agent_ids,)),
        ("DELETE FROM agent_chat_events WHERE thread_id IN (SELECT thread_id FROM agent_threads WHERE agent_id = ANY(%s))", (agent_ids,)),
        ("DELETE FROM agent_run_requests WHERE run_id IN (SELECT run_id FROM agent_chat_runs WHERE agent_id = ANY(%s))", (agent_ids,)),
        ("DELETE FROM agent_approvals WHERE agent_id = ANY(%s)", (agent_ids,)),
        ("DELETE FROM agent_chat_runs WHERE agent_id = ANY(%s)", (agent_ids,)),
        ("DELETE FROM agent_threads WHERE agent_id = ANY(%s)", (agent_ids,)),
        ("DELETE FROM agent_drafts WHERE agent_id = ANY(%s)", (agent_ids,)),
    ]
    patterns = [f"%{tag}%" for tag in tags]
    statements += [
        ("DELETE FROM store WHERE prefix LIKE ANY(%s)", (patterns,)),
        ("DELETE FROM store WHERE value::text LIKE ANY(%s)", (patterns,)),
    ]
    with psycopg.connect(dsn, connect_timeout=5, autocommit=True) as conn:
        for sql, params in statements:
            with contextlib.suppress(psycopg.Error):
                conn.execute(sql, params)
