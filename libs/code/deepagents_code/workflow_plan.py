"""Pure launch/resume plan helpers and phase-contract metrics for workflows."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

_PLAN_DESC_PREVIEW = 100


def build_workflow_launch_plan(
    script: str,
    workflow_name: str,
    *,
    roster: Sequence[Mapping[str, str]] = (),
    budget: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Build the pre-run approval summary for a validated workflow script.

    Args:
        script: Validated JavaScript workflow source text.
        workflow_name: Expected workflow name.
        roster: Optional registered subagent roster (`name`/`description`).
        budget: Optional `WorkflowBudget` overrides shown in the summary.

    Returns:
        Plain dict with `workflow_name`, `phases`, `referenced_subagents`,
        `roster`, `approved_subagents`, and `budget`.
    """
    from langchain_quickjs import extract_workflow_subagent_types, parse_workflow_meta

    meta = parse_workflow_meta(script, expected_name=workflow_name)
    roster_items = [
        {"name": item["name"], "description": str(item.get("description", ""))}
        for item in roster
        if isinstance(item.get("name"), str)
    ]
    return {
        "workflow_name": meta["name"],
        "phases": list(meta["phases"]),
        "referenced_subagents": extract_workflow_subagent_types(script),
        "roster": roster_items,
        "approved_subagents": (
            [item["name"] for item in roster_items] if roster_items else None
        ),
        "budget": dict(budget or {}),
    }


def format_workflow_plan(
    plan: Mapping[str, object], *, heading: str | None = None
) -> str:
    """Render a launch or resume plan as readable multi-line CLI text.

    Args:
        plan: Dict produced by `build_workflow_launch_plan` (optionally with
            resume fields `resume_completed_phases` and `resume_from_phase`).
        heading: Optional custom first line.

    Returns:
        Multi-line plan summary showing phases and subagent roster.
    """
    name = str(plan.get("workflow_name") or "workflow")
    lines = [heading or f"Workflow launch plan: {name}"]
    phases = plan.get("phases")
    phase_items = (
        [str(p) for p in phases]
        if isinstance(phases, Sequence) and not isinstance(phases, str)
        else []
    )
    lines.append("Phases (declared order):")
    lines.extend(f"  {i}. {title}" for i, title in enumerate(phase_items, start=1))

    completed = plan.get("resume_completed_phases")
    if isinstance(completed, Sequence) and not isinstance(completed, str) and completed:
        lines.extend(
            [
                "Resume from completed checkpoint (0 dispatches expected in):",
                "  " + ", ".join(str(p) for p in completed),
            ]
        )
    failed_phase = plan.get("resume_from_phase")
    if isinstance(failed_phase, str) and failed_phase:
        lines.append(f"Resume starting at stage: {failed_phase}")

    refs = plan.get("referenced_subagents")
    ref_items = (
        [str(r) for r in refs]
        if isinstance(refs, Sequence) and not isinstance(refs, str)
        else []
    )
    lines.append(
        "Subagents referenced by script: "
        + (
            ", ".join(ref_items)
            if ref_items
            else "(none literal; runtime roster enforced)"
        )
    )
    roster = plan.get("roster")
    if isinstance(roster, Sequence) and not isinstance(roster, str) and roster:
        lines.append("Registered subagent roster:")
        for item in roster:
            if isinstance(item, Mapping):
                desc = str(item.get("description") or "")[:_PLAN_DESC_PREVIEW]
                lines.append(f"  - {item.get('name')}: {desc}".rstrip())
    else:
        lines.append(
            "Subagent scope: all server-registered subagents (enforced at runtime)."
        )
    return "\n".join(lines)


def workflow_phase_metrics(
    declared: Sequence[str], entered: Sequence[str]
) -> dict[str, float | bool]:
    """Compute phase-event completeness and declared-order consistency metrics.

    Args:
        declared: Phases declared in `meta.phases` order.
        entered: Unique or raw phase titles observed via `workflow_phase`.

    Returns:
        Dict with `phase_event_completeness` (`0.0..1.0`, 1.0 = 100%) and
        `phase_sequence_consistent` (`True` when entered order is an
        order-preserving duplicate-free subsequence of `declared`).
    """
    declared_list = list(declared)
    entered_list = list(entered)
    entered_set = set(entered_list)
    expected_subsequence = [p for p in declared_list if p in entered_set]
    consistent = (
        len(entered_list) == len(entered_set) and entered_list == expected_subsequence
    )
    completeness = (
        len(set(declared_list) & entered_set) / len(declared_list)
        if declared_list
        else 1.0
    )
    return {
        "phase_event_completeness": completeness,
        "phase_sequence_consistent": consistent,
    }


def resume_completed_phases(
    entered: Sequence[str],
    failed_phase: str | None,
    envelope_completed: Sequence[str] | None = None,
) -> list[str]:
    """Derive phases completed before the failed stage for a resume run.

    Args:
        entered: Phases entered in the prior run, in order.
        failed_phase: Phase that failed (active when error occurred), if known.
        envelope_completed: Optional `completed_phases` reported by kernel.

    Returns:
        Ordered list of completed phase titles (tasks here run 0 times).
    """
    if envelope_completed is not None:
        return [str(p) for p in envelope_completed]
    result: list[str] = []
    for title in entered:
        if failed_phase is not None and title == failed_phase:
            break
        if title not in result:
            result.append(title)
    return result
