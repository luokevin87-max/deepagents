"""Pure stage-state tracking for grouping workflow runs in `SubagentPanel`.

Kept free of Textual widget dependencies so workflow grouping semantics
(declared-but-not-started stages, forward-only progress, failure stage) are
deterministic and directly unit-testable.
"""

from __future__ import annotations

from dataclasses import dataclass, field

WORKFLOW_UNGROUPED_STAGE = "(before phases)"


def workflow_stage_key(workflow_id: str, stage: str) -> str:
    """Return the panel `_Phase.eval_id` key for one workflow stage.

    Returns:
        Collision-safe internal key scoped by workflow run/thread id.
    """
    return f"wf:{workflow_id}::{stage}"


@dataclass
class WorkflowGroupInfo:
    """Stage progress state for one workflow run lineage."""

    workflow_id: str
    name: str
    declared_phases: list[str] = field(default_factory=list)
    entered: list[str] = field(default_factory=list)
    completed: list[str] = field(default_factory=list)
    active_stage: str | None = None
    finished: bool = False
    outcome: str | None = None
    stage_errors: dict[str, str] = field(default_factory=dict)

    def declare(self, phases: list[str]) -> None:
        """Merge declared phases preserving first-seen declared order."""
        for title in phases:
            if title and title not in self.declared_phases:
                self.declared_phases.append(title)

    def all_stages(self) -> list[str]:
        """Return ungrouped (if any), declared stages, then extra seen stages."""
        early = (
            [WORKFLOW_UNGROUPED_STAGE]
            if WORKFLOW_UNGROUPED_STAGE in self.entered
            else []
        )
        declared = [s for s in self.declared_phases if s != WORKFLOW_UNGROUPED_STAGE]
        extra = [
            stage
            for stage in self.entered
            if stage not in self.declared_phases and stage != WORKFLOW_UNGROUPED_STAGE
        ]
        return [*early, *declared, *extra]


class WorkflowGroupTracker:
    """Track declared and entered stages per background workflow lineage."""

    def __init__(self) -> None:
        """Initialize empty tracker."""
        self.groups: dict[str, WorkflowGroupInfo] = {}

    def clear(self) -> None:
        """Drop all tracked workflow groups."""
        self.groups.clear()

    def register(
        self, workflow_id: str, name: str, declared_phases: list[str]
    ) -> WorkflowGroupInfo:
        """Ensure a group exists and merge its declared phase list.

        Returns:
            The group info entry for `workflow_id`.
        """
        group = self.groups.get(workflow_id)
        if group is None:
            group = WorkflowGroupInfo(workflow_id=workflow_id, name=name)
            self.groups[workflow_id] = group
        group.declare(declared_phases)
        return group

    def enter_phase(
        self, workflow_id: str, phase: str, name: str | None = None
    ) -> WorkflowGroupInfo:
        """Record `phase()` entry, completing previously active stage.

        Returns:
            Updated group info entry.
        """
        group = self.register(workflow_id, name or workflow_id, [phase])
        if (
            group.active_stage
            and group.active_stage != phase
            and group.active_stage not in group.completed
        ):
            group.completed.append(group.active_stage)
        group.active_stage = phase
        if phase not in group.entered:
            group.entered.append(phase)
        return group

    def record_subagent_error(
        self, workflow_id: str, error_text: str, name: str | None = None
    ) -> WorkflowGroupInfo:
        """Attach a subagent failure message to the active stage.

        Returns:
            Group info for the workflow (created with `[active]` if new).
        """
        group = self.groups.get(workflow_id)
        if group is None:
            group = self.register(workflow_id, name or workflow_id, [])
        stage = group.active_stage or WORKFLOW_UNGROUPED_STAGE
        group.stage_errors.setdefault(stage, error_text)
        return group

    def finish(
        self, workflow_id: str, outcome: str, error_text: str | None = None
    ) -> WorkflowGroupInfo | None:
        """Mark a workflow run finished and settle its stage states.

        Returns:
            The group info, or `None` if the group was never registered.
        """
        group = self.groups.get(workflow_id)
        if group is None:
            return None
        group.finished = True
        group.outcome = outcome
        if outcome == "error":
            stage = group.active_stage
            if stage is not None and error_text:
                group.stage_errors.setdefault(stage, error_text)
        return group

    @staticmethod
    def stage_status(group: WorkflowGroupInfo, stage: str) -> str:
        """Compute one stage's display status: pending/running/done/error/cancelled.

        Returns:
            Status string; `"pending"` denotes declared but not yet started.
        """
        if stage in group.stage_errors:
            return "error"
        if stage in group.completed:
            return "done"
        if not group.finished:
            return "running" if stage == group.active_stage else "pending"
        outcome = group.outcome
        if stage == group.active_stage:
            if outcome == "success":
                return "done"
            if outcome in {"cancelled", "interrupted"}:
                return "cancelled"
            return "error"
        if outcome == "success" and stage in group.entered:
            return "done"
        return "pending"

    def summary(self, workflow_id: str) -> tuple[int, int]:
        """Return `(done_stages, declared_stage_count)` for header display.

        Returns:
            Pair of completed-stage count and declared stage total.
        """
        group = self.groups.get(workflow_id)
        if group is None:
            return (0, 0)
        stages = group.declared_phases or group.all_stages()
        done = sum(1 for s in stages if self.stage_status(group, s) == "done")
        return done, len(stages)
