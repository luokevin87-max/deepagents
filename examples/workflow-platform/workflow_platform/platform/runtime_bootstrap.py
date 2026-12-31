"""Runtime startup bootstrap wiring publisher, graph factory, chat service, and recovery."""

from __future__ import annotations

from typing import TYPE_CHECKING

from workflow_platform.platform.chat_service import ChatService
from workflow_platform.platform.graph_factory import AgentGraphFactory
from workflow_platform.platform.runtime_helpers import get_chat_publisher, recover_orphan_chat_runs

if TYPE_CHECKING:
    from contextlib import AsyncExitStack

    from workflow_platform.platform.bootstrap import AgentPlatformContext


async def init_runtime_bootstrap(ctx: AgentPlatformContext, stack: AsyncExitStack) -> None:
    """Initialize runtime publisher/services and execute startup orphan recovery."""
    publisher = get_chat_publisher(ctx)
    stack.push_async_callback(publisher.aclose)
    ctx.graph_factory = AgentGraphFactory(ctx)
    chat_service = ChatService(ctx)
    ctx.chat_service = chat_service
    stack.push_async_callback(chat_service.aclose)
    await recover_orphan_chat_runs(ctx, publisher)
