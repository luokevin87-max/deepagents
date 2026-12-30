"""Offline consistency checks between the D3 baseline JSON, runbook text, and headings."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from workflow_platform.runbook_report import (
    D3_END_MARKER,
    D3_START_MARKER,
    RUNBOOK_PATH,
    render_runbook_d3_block,
)

PKG_ROOT = Path(__file__).resolve().parents[2]
BASELINE_JSON = PKG_ROOT / "benchmarks" / "d3-load-baseline.json"


def _assert_no_duplicate_sibling_headings(markdown: str) -> None:
    """Reject duplicate headings sharing the same parent heading path (markdownlint MD024)."""
    stack: list[tuple[int, str]] = []
    seen_paths: list[tuple[str, ...]] = []
    for raw_line in markdown.splitlines():
        stripped = raw_line.strip()
        if not stripped.startswith("#"):
            continue
        hashes = len(stripped) - len(stripped.lstrip("#"))
        if hashes < 1 or hashes > 6 or stripped[hashes : hashes + 1] != " ":
            continue
        title = stripped[hashes:].strip()
        while stack and stack[-1][0] >= hashes:
            stack.pop()
        stack.append((hashes, title))
        path = tuple(t for _, t in stack)
        seen_paths.append(path)
    duplicates = [p for p, n in Counter(seen_paths).items() if n > 1]
    assert not duplicates, f"Runbook has duplicate sibling headings: {duplicates}"


def test_runbook_d3_block_matches_baseline_json_exactly() -> None:
    """Runbook D3 marker interval is byte-identical to `render_runbook_d3_block(report)`."""
    report = json.loads(BASELINE_JSON.read_text(encoding="utf-8"))
    markdown = RUNBOOK_PATH.read_text(encoding="utf-8")
    assert markdown.count(D3_START_MARKER) == 1 and markdown.count(D3_END_MARKER) == 1
    start = markdown.index(D3_START_MARKER)
    end = markdown.index(D3_END_MARKER) + len(D3_END_MARKER)
    rendered = render_runbook_d3_block(report)
    assert markdown[start:end] == rendered, (
        "Runbook D3 block drifted from benchmarks/d3-load-baseline.json. "
        "Sync with: env -u PYTHONPATH .venv/bin/python scripts/load_baseline.py --update-runbook-only"
    )

    put = report["api"]["draft_save_put"]
    get = report["api"]["pending_interrupts_get"]
    sse = report["sse"]
    block = markdown[start:end]
    assert f"{put['p95_ms']:.3f}" in block and f"{get['p95_ms']:.3f}" in block and f"{sse['p95_ms']:.3f}" in block
    assert f"{put['sample_count']}" in block and f"{get['sample_count']}" in block and f"{sse['sample_count']}" in block
    assert json.dumps(report["api"]["http_status_counts"], ensure_ascii=False) in block
    assert f"{sse['max_ms']:.3f}" in block
    assert report["git_sha"] in block


def test_runbook_has_no_duplicate_sibling_headings_or_contradictory_reconcile_text() -> None:
    """Runbook passes MD024 (siblings_only) and does not claim unconditional startup reconcile."""
    markdown = RUNBOOK_PATH.read_text(encoding="utf-8")
    _assert_no_duplicate_sibling_headings(markdown)
    assert "随后 `reconcile_runs_on_startup(storage, checkpointer)` 做重启恢复" not in markdown
    assert markdown.count("### 启动与关闭顺序") == 1
    assert markdown.count("### 健康检查与自动拉起配置") == 1
