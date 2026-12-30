"""Skill package store service skeleton owned by batch B2."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping

    from workflow_platform.platform.bootstrap import AgentPlatformContext


class SkillStore:
    """Manages immutable skill packages and Store key materialization."""

    def __init__(self, ctx: AgentPlatformContext) -> None:
        """Bind the platform context."""
        self.ctx = ctx

    async def save_package(self, *, skill_id: str, package_spec: Mapping[str, Any], created_by: str = "") -> dict[str, Any]:
        """Save a skill package version; placeholder for B2."""
        _ = (skill_id, package_spec, created_by)
        msg = "SkillStore.save_package 尚未实现(由 B2 填充)"
        raise NotImplementedError(msg)

    async def list_packages(self) -> list[dict[str, Any]]:
        """List skill packages; placeholder for B2."""
        msg = "SkillStore.list_packages 尚未实现(由 B2 填充)"
        raise NotImplementedError(msg)

    async def get_version(self, skill_id: str, version: int | None = None) -> dict[str, Any] | None:
        """Fetch a skill package version; placeholder for B2."""
        _ = (skill_id, version)
        msg = "SkillStore.get_version 尚未实现(由 B2 填充)"
        raise NotImplementedError(msg)

    async def write_skill_to_store(self, *, skill_id: str, version: int) -> list[str]:
        """Materialize skill files into platform Store; placeholder for B2."""
        _ = (skill_id, version)
        msg = "SkillStore.write_skill_to_store 尚未实现(由 B2 填充)"
        raise NotImplementedError(msg)
