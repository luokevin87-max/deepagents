"""Lifecycle owner and router aggregation for the agent platform."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from deepagents import SceneMemoryStore
from deepagents.backends import StoreBackend
from fastapi import APIRouter, FastAPI
from langgraph.store.memory import InMemoryStore
from langgraph.store.postgres.aio import AsyncPostgresStore

from workflow_platform.cross_track.guards import RunTrackerRegistry
from workflow_platform.platform import agent_admin_routes, agent_approval_routes, chat_routes, memory_routes, skill_routes, tools_routes
from workflow_platform.platform.registry_bootstrap import init_registry_bootstrap
from workflow_platform.platform.runtime_bootstrap import init_runtime_bootstrap
from workflow_platform.platform.store_memory import InMemoryPlatformStore
from workflow_platform.platform.store_paths import NS_SCENES
from workflow_platform.platform.store_pg import PlatformStorePG

if TYPE_CHECKING:
    from contextlib import AsyncExitStack

    from langgraph.checkpoint.base import BaseCheckpointSaver
    from langgraph.store.base import BaseStore

    from workflow_platform.platform.store_base import PlatformStore
    from workflow_platform.server.app import PlatformSettings

AGENT_GRAPH_FACTORY_ID = "agent_factory"

platform_router = APIRouter()
for _module in (chat_routes, agent_admin_routes, tools_routes, skill_routes, memory_routes, agent_approval_routes):
    platform_router.include_router(_module.router)
platform_router.include_router(agent_approval_routes.publish_router)


@dataclass
class AgentPlatformContext:
    """Shared handles owned by the agent platform lifespan."""

    store: BaseStore
    checkpointer: BaseCheckpointSaver
    settings: PlatformSettings
    app: FastAPI
    scene_store_backend: StoreBackend
    scene_memory_store: SceneMemoryStore
    budget_registry: RunTrackerRegistry
    relational: PlatformStore | None = None
    pg_dsn: str | None = None
    graph_factory: object | None = None
    chat_service: object | None = None
    registry_service: object | None = None
    extras: dict[str, object] = field(default_factory=dict)


async def _build_base_store(stack: AsyncExitStack, settings: PlatformSettings) -> BaseStore:
    if settings.checkpointer_mode == "postgres" and settings.database_url:
        store = await stack.enter_async_context(AsyncPostgresStore.from_conn_string(settings.database_url))
        await store.setup()
        return store
    return InMemoryStore()


async def _build_relational(stack: AsyncExitStack, settings: PlatformSettings) -> PlatformStore:
    pg_enabled = settings.checkpointer_mode == "postgres" and bool(settings.database_url)
    if pg_enabled and settings.database_url:
        relational: PlatformStore = PlatformStorePG(settings.database_url)
        await relational.init()
        stack.push_async_callback(relational.close)
        return relational
    memory_store = InMemoryPlatformStore()
    await memory_store.init()
    return memory_store


async def init_agent_platform(
    stack: AsyncExitStack,
    app: FastAPI,
    settings: PlatformSettings,
    checkpointer: BaseCheckpointSaver,
) -> AgentPlatformContext:
    """Initialize the single Store owner, shared scene memory, budget registry, and subsystems."""
    store = await _build_base_store(stack, settings)
    relational = await _build_relational(stack, settings)
    override = getattr(app.state, "agent_platform_scene_override", None)
    if hasattr(app.state, "agent_platform_scene_override"):
        delattr(app.state, "agent_platform_scene_override")
    if override is not None:
        scene_memory_store: SceneMemoryStore = override
        scene_backend: StoreBackend = override.backend
    else:
        scene_backend = StoreBackend(store=store, namespace=lambda _rt: NS_SCENES)
        scene_memory_store = SceneMemoryStore(backend=scene_backend)
    bridge = getattr(app.state, "memory_bridge", None)
    if bridge is not None:
        bridge.store = scene_memory_store
    ctx = AgentPlatformContext(
        store=store,
        checkpointer=checkpointer,
        settings=settings,
        app=app,
        scene_store_backend=scene_backend,
        scene_memory_store=scene_memory_store,
        budget_registry=RunTrackerRegistry(),
        relational=relational,
        pg_dsn=settings.database_url if settings.checkpointer_mode == "postgres" else None,
    )
    app.state.agent_platform = ctx
    await init_runtime_bootstrap(ctx, stack)
    await init_registry_bootstrap(ctx, stack)
    return ctx
