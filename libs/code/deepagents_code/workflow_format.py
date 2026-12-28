"""Pure formatting and lookup helpers for dynamic workflow CLI output."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence


def declared_workflow_phases(script: str) -> str:
    """Extract declared phases for a workflow start message.

    Args:
        script: Validated workflow JavaScript script text.

    Returns:
        Arrow-separated declared phase titles.
    """
    from langchain_quickjs import parse_workflow_meta

    meta = parse_workflow_meta(script)
    return " → ".join(meta["phases"])


def find_tracked_workflow(
    runs: Sequence[Mapping[str, Any]],
    target: str,
) -> dict[str, Any] | None:
    """Find a tracked run by exact run_id first, then active or latest name.

    Args:
        runs: Tracked run info dicts in start order.
        target: User-supplied run id or workflow name.

    Returns:
        A copy of the matching run info dict, or `None` when nothing matches.
    """
    for item in runs:
        if item.get("run_id") == target:
            return dict(item)
    terminal = {"success", "error", "interrupted", "timeout", "cancelled"}
    active = [
        item
        for item in reversed(list(runs))
        if item.get("workflow_name") == target and item.get("status") not in terminal
    ]
    if active:
        return dict(active[0])
    named = [item for item in runs if item.get("workflow_name") == target]
    return dict(named[-1]) if named else None


def format_workflow_outcome(name: str, outcome: Mapping[str, Any]) -> str:
    """Render a workflow result envelope as plain chat text.

    Args:
        name: Workflow name for display.
        outcome: Workflow result envelope from runner or bridge.

    Returns:
        Multi-line summary with phases, result/cost, or error details.
    """
    phases = outcome.get("phases") or []
    phase_line = " → ".join(str(phase) for phase in phases) or "(none)"
    cost = outcome.get("cost")
    cost_line = (
        f"\nCost: ${float(cost):.6f}"
        if isinstance(cost, int | float) and not isinstance(cost, bool)
        else ""
    )
    run_id = outcome.get("run_id")
    id_line = f"\nRun ID: {run_id}" if run_id else ""
    if outcome.get("outcome") == "success":
        rendered = json.dumps(outcome.get("result"), ensure_ascii=False)
        return (
            f"Workflow '{name}' completed.\n"
            f"Phases: {phase_line}{cost_line}{id_line}\n"
            f"Result: {rendered}"
        )
    error = outcome.get("error")
    error_type = "Error"
    detail = str(error)
    if isinstance(error, Mapping):
        error_type = str(error.get("type") or "Error")
        detail = str(error.get("message") or "")
        rule = error.get("rule")
        if rule:
            detail = f"{detail} (rule: {rule})"
    if error_type == "WorkflowCancelled":
        return f"Workflow '{name}' cancelled.\nPhases: {phase_line}{cost_line}{id_line}"
    failed_stage = (
        error.get("stage") if isinstance(error, Mapping) else None
    ) or outcome.get("failed_phase")
    sub_type = error.get("subagent_type") if isinstance(error, Mapping) else None
    loc_parts: list[str] = []
    if failed_stage:
        loc_parts.append(f"\nStage: {failed_stage}")
    if sub_type:
        loc_parts.append(f"\nSubagent: {sub_type}")
    return (
        f"Workflow '{name}' failed ({error_type}).\n"
        f"Phases: {phase_line}{cost_line}{id_line}\n"
        f"Error: {detail}{''.join(loc_parts)}"
    )


def _stage_progress_tags(item: Mapping[str, Any]) -> str:
    """Render declared phases with per-stage done/running/failed/not-started tags.

    Returns:
        Arrow-separated per-stage status tags.
    """
    raw_declared = item.get("declared_phases") or item.get("phases") or []
    entered = list(item.get("phases") or [])
    raw_result = item.get("result")
    result = raw_result if isinstance(raw_result, Mapping) else {}
    raw_error = result.get("error")
    error = raw_error if isinstance(raw_error, Mapping) else {}
    failed_phase = result.get("failed_phase") or error.get("stage")
    completed = result.get("completed_phases")
    completed_set = set(completed) if isinstance(completed, list) else set()
    terminal = item.get("status") in {
        "success",
        "error",
        "interrupted",
        "timeout",
        "cancelled",
    }
    current = item.get("current_phase")
    tags: list[str] = []
    for phase in raw_declared:
        title = str(phase)
        if title == failed_phase:
            tag = "failed"
        elif title in completed_set or (
            item.get("status") == "success" and title in entered
        ):
            tag = "done"
        elif title in entered and (not terminal or title == current):
            tag = "running" if not terminal else "done"
        else:
            tag = "not started"
        tags.append(f"{title}: {tag}")
    return " → ".join(tags) or "-"


def _run_metrics_text(item: Mapping[str, Any]) -> str:
    """Format stage event completeness and sequence consistency for one run.

    Returns:
        Compact metrics line text, or empty string when no phases declared.
    """
    from deepagents_code.workflow_plan import workflow_phase_metrics

    declared = item.get("declared_phases") or []
    entered = item.get("phases") or []
    if not declared:
        return ""
    metrics = workflow_phase_metrics(declared, entered)
    completeness = metrics["phase_event_completeness"]
    seq_rate = 1.0 if metrics["phase_sequence_consistent"] else 0.0
    return f"stage events={float(completeness):.0%} sequence match={seq_rate:.0%}"


def format_workflow_runs(runs: Sequence[Mapping[str, Any]]) -> str:
    """Render tracked background workflow runs for `/workflows`.

    Args:
        runs: Tracked run info dicts.

    Returns:
        Multi-line summary including status, current phase, and cost.
    """
    lines = [f"Background workflows ({len(runs)}):"]
    for item in reversed(list(runs)):
        cost = item.get("cost_usd")
        cost_text = (
            f"${float(cost):.6f}"
            if isinstance(cost, int | float) and not isinstance(cost, bool)
            else "n/a"
        )
        phases = " → ".join(str(p) for p in (item.get("phases") or [])) or "-"
        current = item.get("current_phase") or "-"
        lines.extend(
            [
                (
                    f"  {item.get('workflow_name')} [{item.get('status')}] "
                    f"run_id={item.get('run_id')} phase={current} "
                    f"cost={cost_text} phases={phases}"
                ),
                f"    Stages: {_stage_progress_tags(item)}",
            ]
        )
        metrics_text = _run_metrics_text(item)
        if metrics_text:
            lines.append(f"    Metrics: {metrics_text}")
    return "\n".join(lines)
