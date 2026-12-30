"""Registry startup bootstrap entrypoint (B2 fills body without changing signature)."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from contextlib import AsyncExitStack

    from workflow_platform.platform.bootstrap import AgentPlatformContext


async def init_registry_bootstrap(ctx: AgentPlatformContext, stack: AsyncExitStack) -> None:
    """Initialize registry services (implemented by B2)."""
    _ = (ctx, stack)
