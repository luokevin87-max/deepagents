"""Agent registry compound storage service skeleton owned by batch B2."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping

    from workflow_platform.platform.bootstrap import AgentPlatformContext


class AgentRegistryStore:
    """Coordinates agent draft/version/projection persistence."""

    def __init__(self, ctx: AgentPlatformContext) -> None:
        """Bind the platform context."""
        self.ctx = ctx

    async def create_draft(self, *, agent_id: str, spec: Mapping[str, Any], updated_by: str = "") -> dict[str, Any]:
        """Create an agent draft; placeholder for B2."""
        _ = (agent_id, spec, updated_by)
        msg = "AgentRegistryStore.create_draft 尚未实现(由 B2 填充)"
        raise NotImplementedError(msg)

    async def save_draft(self, *, agent_id: str, spec: Mapping[str, Any], expected_revision: int, updated_by: str = "") -> dict[str, Any]:
        """Save an agent draft with optimistic revision; placeholder for B2."""
        _ = (agent_id, spec, expected_revision, updated_by)
        msg = "AgentRegistryStore.save_draft 尚未实现(由 B2 填充)"
        raise NotImplementedError(msg)

    async def get_draft(self, agent_id: str) -> dict[str, Any] | None:
        """Fetch an agent draft; placeholder for B2."""
        _ = agent_id
        msg = "AgentRegistryStore.get_draft 尚未实现(由 B2 填充)"
        raise NotImplementedError(msg)

    async def list_summaries(self, *, limit: int = 200) -> list[dict[str, Any]]:
        """List registry summaries; placeholder for B2."""
        _ = limit
        msg = "AgentRegistryStore.list_summaries 尚未实现(由 B2 填充)"
        raise NotImplementedError(msg)

    async def insert_published_version(self, *, agent_id: str, version: int, spec: Mapping[str, Any]) -> dict[str, Any]:
        """Insert an immutable published version; placeholder for B2."""
        _ = (agent_id, version, spec)
        msg = "AgentRegistryStore.insert_published_version 尚未实现(由 B2 填充)"
        raise NotImplementedError(msg)
