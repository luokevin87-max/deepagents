"""FastAPI application factory with memory/Postgres switchable persistence."""

from __future__ import annotations

from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from workflow_platform.executor.runner import WorkflowRunManager
from workflow_platform.registry import (
    AgentRegistry,
    ApproverRoleRegistry,
    ToolRegistry,
    default_agent_registry,
    default_approver_registry,
    default_tool_registry,
)
from workflow_platform.server.routes import router
from workflow_platform.storage import InMemoryStorage, PlatformStorage, PostgresStorage

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

    from fastapi import Request
    from langgraph.checkpoint.base import BaseCheckpointSaver

    from workflow_platform.server.permissions import RequestContext


@dataclass(frozen=True)
class PlatformSettings:
    """Backend configuration for persistence and checkpointer selection."""

    checkpointer_mode: str = "memory"
    database_url: str | None = None


def create_app(
    settings: PlatformSettings | None = None,
    *,
    storage: PlatformStorage | None = None,
    checkpointer: BaseCheckpointSaver | None = None,
    agent_registry: AgentRegistry | None = None,
    tool_registry: ToolRegistry | None = None,
    sse_heartbeat_interval: float = 15.0,
    approver_registry: ApproverRoleRegistry | None = None,
    context_resolver: Callable[[Request], RequestContext] | None = None,
    resume_lease_seconds: float = 60.0,
) -> FastAPI:
    """Create the thin FastAPI execution service.

    Args:
        settings: `checkpointer_mode` (`"memory"` or `"postgres"`) and optional
            `database_url`. `database_url` selects `PostgresStorage` for
            `workflow_drafts`/`runs`/`run_events`; without it in-memory storage
            is used. Postgres checkpointer requires `database_url`.
        storage: Optional pre-built storage override (e.g. in tests).
        checkpointer: Optional pre-built checkpointer override.
        agent_registry: Optional pre-registered agent templates.
        tool_registry: Optional whitelist business tools.
        sse_heartbeat_interval: Idle seconds before emitting a `: heartbeat` SSE
            comment frame (default 15s; small values allowed for tests).
        approver_registry: Optional business approver role directory (C1).
        context_resolver: Optional SSO/OIDC hook resolving `RequestContext` (A).
        resume_lease_seconds: Seconds before a `resuming` claim lease expires (C2).

    Returns:
        Configured `FastAPI` app.
    """
    cfg = settings or PlatformSettings()
    agents = agent_registry or default_agent_registry()
    tools = tool_registry or default_tool_registry()
    approvers = approver_registry or default_approver_registry()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
        async with AsyncExitStack() as stack:
            active_storage: PlatformStorage = storage or (PostgresStorage(cfg.database_url) if cfg.database_url else InMemoryStorage())
            await active_storage.init()
            await active_storage.reap_stale_interrupts(lease_seconds=resume_lease_seconds)
            stack.push_async_callback(active_storage.close)

            if checkpointer is not None:
                saver: BaseCheckpointSaver = checkpointer
            elif cfg.checkpointer_mode == "postgres":
                if not cfg.database_url:
                    msg = "checkpointer_mode='postgres' 需要同时配置 database_url"
                    raise ValueError(msg)
                pg_saver = await stack.enter_async_context(AsyncPostgresSaver.from_conn_string(cfg.database_url))
                await pg_saver.setup()
                saver = pg_saver
            else:
                saver = MemorySaver()

            runner_manager = WorkflowRunManager(
                storage=active_storage,
                checkpointer=saver,
                agent_registry=agents,
                tool_registry=tools,
                heartbeat_interval=sse_heartbeat_interval,
                resume_lease_seconds=resume_lease_seconds,
            )
            stack.push_async_callback(runner_manager.aclose)
            app.state.storage = active_storage
            app.state.runner = runner_manager
            app.state.checkpointer = saver
            app.state.agent_registry = agents
            app.state.tool_registry = tools
            yield

    app = FastAPI(title="Workflow Platform API", version="0.1.0", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.state.approver_registry = approvers
    app.state.context_resolver = context_resolver
    app.include_router(router)
    return app


app = create_app()
