"""Memory usage reporting middleware skeleton owned by batch B1."""

from __future__ import annotations

from typing import TYPE_CHECKING

from langchain.agents.middleware import AgentMiddleware

if TYPE_CHECKING:
    from workflow_platform.cross_track.guards import RunTrackerRegistry


class MemoryUsageReporterMiddleware(AgentMiddleware):
    """Middleware emitting `memory.usage` custom stream events.

    Ticket 04 adds the concrete hook methods emitting `loaded_skills`,
    `injected_bytes`, and `read_memory_paths` through `runtime.stream_writer`.
    """

    def __init__(self, *, budget_registry: RunTrackerRegistry | None = None) -> None:
        """Initialize middleware and optional shared budget registry."""
        super().__init__()
        self.budget_registry = budget_registry
