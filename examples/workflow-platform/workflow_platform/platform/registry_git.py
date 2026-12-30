"""Local git registry writer skeleton owned by batch B2."""

from __future__ import annotations

from pathlib import Path


class LocalGitRegistry:
    """Maintains the local YAML registry repository in an external directory."""

    def __init__(self, root_dir: Path | str, *, mode: str = "local_git") -> None:
        """Store the external repository root path and storage mode."""
        self.root_dir = Path(root_dir)
        self.mode = mode

    async def ensure_ready(self) -> None:
        """Initialize repository baseline commit if missing."""
        msg = "LocalGitRegistry.ensure_ready 尚未实现(由 B2 填充)"
        raise NotImplementedError(msg)

    async def commit_agent_version(self, agent_id: str, version: int, *, agent_yaml: str, config_yaml: str) -> str:
        """Commit `agents/<agent_id>.yaml` and `configs/<agent_id>/v<version>.yaml` in one commit and return SHA."""
        _ = (agent_id, version, agent_yaml, config_yaml)
        msg = "LocalGitRegistry.commit_agent_version 尚未实现(由 B2 填充)"
        raise NotImplementedError(msg)
