"""Run budget tracker lifecycle helpers for new-run, interrupt, and terminal states."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from workflow_platform.cross_track.guards import RunTrackerRegistry


def clean_budget_values(budget: object) -> dict[str, float | int]:
    """Return only positive numeric `max_total_tokens` and `max_cost_usd` keys."""
    source: Mapping[str, object] | None = budget if isinstance(budget, Mapping) else None
    if source is None and budget is not None:
        method = getattr(budget, "non_empty_budget", None)
        if callable(method):
            source = method()
    if source is None:
        return {}
    cleaned: dict[str, float | int] = {}
    tokens = source.get("max_total_tokens")
    if isinstance(tokens, (int, float)) and not isinstance(tokens, bool) and tokens > 0 and math.isfinite(tokens):
        cleaned["max_total_tokens"] = int(tokens)
    cost = source.get("max_cost_usd")
    if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost > 0 and math.isfinite(cost):
        cleaned["max_cost_usd"] = float(cost)
    return cleaned


def register_run_budget(
    registry: RunTrackerRegistry,
    *,
    thread_id: str,
    run_id: str,
    workflow_name: str,
    budget: Mapping[str, float | int],
) -> None:
    """Reset any stale per-thread tracker and register fresh non-empty run budget limits."""
    clean = clean_budget_values(budget)
    registry.remove(thread_id)
    registry.register(thread_id, run_id=run_id, workflow_name=workflow_name, budget=clean)


def prepare_run_budget(
    registry: RunTrackerRegistry,
    *,
    thread_id: str,
    run_id: str,
    workflow_name: str,
    budget_ceiling: object = None,
) -> None:
    """Prepare a brand-new run budget by clearing residual tracker usage first."""
    register_run_budget(
        registry,
        thread_id=thread_id,
        run_id=run_id,
        workflow_name=workflow_name,
        budget=clean_budget_values(budget_ceiling),
    )


def clear_run_budget(registry: RunTrackerRegistry, thread_id: str) -> None:
    """Remove per-thread tracker state at run terminal cleanup."""
    registry.remove(thread_id)
