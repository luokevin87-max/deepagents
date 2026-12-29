"""Cross-track integration package: 01 scene memory and 05 loop guardrails.

Uses only public SDK interfaces: `deepagents.SceneMemoryStore`,
`deepagents.backends` (`StoreBackend`/`FilesystemBackend`), and
`deepagents.middleware` (`NoProgressMiddleware`, `SubAgentMiddleware`), plus
`langchain.agents.create_agent` and LangChain agent middleware classes.
"""

from workflow_platform.cross_track.guards import (
    BudgetGuardMiddleware,
    PhasePlaybookMiddleware,
    RunTrackerRegistry,
    WorkflowBudgetExceededError,
    apply_cross_track_subagent_guards,
    quickjs_budget,
    tighten_budget,
)
from workflow_platform.cross_track.hooks import NodeHookContext, NodeLifecycleHooks, NodeOutcome
from workflow_platform.cross_track.memory_bridge import CrossTrackMemoryBridge, default_scene_backend
from workflow_platform.cross_track.scene_ids import node_scene_id, phase_scene_id, workflow_scene_id

__all__ = [
    "BudgetGuardMiddleware",
    "CrossTrackMemoryBridge",
    "NodeHookContext",
    "NodeLifecycleHooks",
    "NodeOutcome",
    "PhasePlaybookMiddleware",
    "RunTrackerRegistry",
    "WorkflowBudgetExceededError",
    "apply_cross_track_subagent_guards",
    "default_scene_backend",
    "node_scene_id",
    "phase_scene_id",
    "quickjs_budget",
    "tighten_budget",
    "workflow_scene_id",
]
