"""Runtime startup bootstrap entrypoint (B1 fills body without changing signature)."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from contextlib import AsyncExitStack

    from workflow_platform.platform.bootstrap import AgentPlatformContext


async def init_runtime_bootstrap(ctx: AgentPlatformContext, stack: AsyncExitStack) -> None:
    """Initialize runtime publisher/services and orphan recovery (implemented by B1)."""
    _ = (ctx, stack)
