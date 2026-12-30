"""Run budget tracker lifecycle helpers skeleton owned by batch B1."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

    from workflow_platform.cross_track.guards import RunTrackerRegistry


def register_run_budget(
    registry: RunTrackerRegistry,
    *,
    thread_id: str,
    run_id: str,
    workflow_name: str,
    budget: Mapping[str, float | int],
) -> None:
    """Register per-thread run budget before a new run; implemented in ticket 04."""
    _ = (registry, thread_id, run_id, workflow_name, budget)
    msg = "register_run_budget 尚未实现(由票 04 填充)"
    raise NotImplementedError(msg)


def clear_run_budget(registry: RunTrackerRegistry, thread_id: str) -> None:
    """Remove per-thread tracker state at run terminal cleanup."""
    _ = (registry, thread_id)
    msg = "clear_run_budget 尚未实现(由票 04 填充)"
    raise NotImplementedError(msg)
