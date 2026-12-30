"""Tool definition store service skeleton owned by batch B2."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping

    from workflow_platform.platform.bootstrap import AgentPlatformContext


class ToolStore:
    """Manages immutable tool definitions and credential references."""

    def __init__(self, ctx: AgentPlatformContext) -> None:
        """Bind the platform context."""
        self.ctx = ctx

    async def register_version(self, *, tool_id: str, tool_spec: Mapping[str, Any], created_by: str = "") -> dict[str, Any]:
        """Register a tool version; placeholder for B2."""
        _ = (tool_id, tool_spec, created_by)
        msg = "ToolStore.register_version 尚未实现(由 B2 填充)"
        raise NotImplementedError(msg)

    async def list_tools(self, *, kind: str | None = None) -> list[dict[str, Any]]:
        """List tool definitions; placeholder for B2."""
        _ = kind
        msg = "ToolStore.list_tools 尚未实现(由 B2 填充)"
        raise NotImplementedError(msg)

    async def get_tool_version(self, tool_id: str, version: int | None = None) -> dict[str, Any] | None:
        """Fetch a tool version; placeholder for B2."""
        _ = (tool_id, version)
        msg = "ToolStore.get_tool_version 尚未实现(由 B2 填充)"
        raise NotImplementedError(msg)

    async def build_tool(self, *, tool_id: str, version: int | None = None) -> object:
        """Build a LangChain tool from a definition; placeholder for B2."""
        _ = (tool_id, version)
        msg = "ToolStore.build_tool 尚未实现(由 B2 填充)"
        raise NotImplementedError(msg)
