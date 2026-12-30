"""Three-tier memory center service skeleton owned by batch B2."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping

    from workflow_platform.platform.bootstrap import AgentPlatformContext


class MemoryService:
    """Queries and mutates session, user, and scene memories."""

    def __init__(self, ctx: AgentPlatformContext) -> None:
        """Bind the platform context."""
        self.ctx = ctx

    async def overview(self, *, ctx_user_id: str, is_admin: bool = False) -> dict[str, Any]:
        """Return left-tree memory overview; placeholder for B2."""
        _ = (ctx_user_id, is_admin)
        msg = "MemoryService.overview 尚未实现(由 B2 填充)"
        raise NotImplementedError(msg)

    async def get_session(self, thread_id: str, *, ctx_user_id: str, is_admin: bool = False) -> dict[str, Any]:
        """Return session memory detail; placeholder for B2."""
        _ = (thread_id, ctx_user_id, is_admin)
        msg = "MemoryService.get_session 尚未实现(由 B2 填充)"
        raise NotImplementedError(msg)

    async def get_user_memory(self, user_id: str, *, ctx_user_id: str, is_admin: bool = False) -> dict[str, Any]:
        """Return personal memory files; placeholder for B2."""
        _ = (user_id, ctx_user_id, is_admin)
        msg = "MemoryService.get_user_memory 尚未实现(由 B2 填充)"
        raise NotImplementedError(msg)

    async def get_scene(self, scene_id: str, *, ctx_user_id: str, is_admin: bool = False) -> dict[str, Any]:
        """Return scene memory detail; placeholder for B2."""
        _ = (scene_id, ctx_user_id, is_admin)
        msg = "MemoryService.get_scene 尚未实现(由 B2 填充)"
        raise NotImplementedError(msg)

    async def revise_entry(
        self, *, scene_id: str, memory_id: str, patch: Mapping[str, Any], ctx_user_id: str, is_admin: bool = False
    ) -> dict[str, Any]:
        """Revise a scene memory entry; placeholder for B2."""
        _ = (scene_id, memory_id, patch, ctx_user_id, is_admin)
        msg = "MemoryService.revise_entry 尚未实现(由 B2 填充)"
        raise NotImplementedError(msg)

    async def mark_suspect(self, *, scene_id: str, memory_id: str, reason: str, ctx_user_id: str, is_admin: bool = False) -> dict[str, Any]:
        """Mark a scene memory entry suspect; placeholder for B2."""
        _ = (scene_id, memory_id, reason, ctx_user_id, is_admin)
        msg = "MemoryService.mark_suspect 尚未实现(由 B2 填充)"
        raise NotImplementedError(msg)

    async def consolidate(self, scene_id: str, *, ctx_user_id: str, is_admin: bool = False) -> dict[str, Any]:
        """Consolidate scene memory entries; placeholder for B2."""
        _ = (scene_id, ctx_user_id, is_admin)
        msg = "MemoryService.consolidate 尚未实现(由 B2 填充)"
        raise NotImplementedError(msg)
