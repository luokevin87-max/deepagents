"""Pure offline runbook D3 block rendering helpers (stdlib only, importable as a package)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

PKG_ROOT = Path(__file__).resolve().parents[1]
RUNBOOK_PATH = PKG_ROOT / "docs" / "production-runbook.md"
D3_START_MARKER = "<!-- D3_BASELINE_START -->"
D3_END_MARKER = "<!-- D3_BASELINE_END -->"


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
