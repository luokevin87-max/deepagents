"""FastAPI application factory with memory/Postgres switchable persistence."""

from __future__ import annotations

import os
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from workflow_platform.audit import AuditMiddleware
from workflow_platform.cross_track.guards import validate_subagent_specs
from workflow_platform.cross_track.memory_bridge import CrossTrackMemoryBridge
from workflow_platform.dynamic.graph_registry import GraphRegistry
from workflow_platform.dynamic.run_manager import DynamicRunManager
from workflow_platform.dynamic.run_service import DynamicRunService
from workflow_platform.executor.runner import WorkflowRunManager
from workflow_platform.limits import CallLimitConfig
from workflow_platform.platform.bootstrap import init_agent_platform, platform_router
from workflow_platform.registry import (
    AgentRegistry,
    ApproverRoleRegistry,
    ToolRegistry,
    default_agent_registry,
    default_approver_registry,
    default_tool_registry,
)
from workflow_platform.server.audit_routes import router as audit_router
from workflow_platform.server.dynamic_routes import router as dynamic_router
from workflow_platform.server.hardening_bootstrap import init_audit_store, init_storage_and_saver
from workflow_platform.server.routes import router
from workflow_platform.server.scene_routes import router as scene_router
from workflow_platform.server.template_routes import router as template_router
from workflow_platform.storage.dynamic_assets import DynamicPlatformStore

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Mapping, Sequence

    from deepagents import SceneMemoryStore
    from fastapi import Request
    from langgraph.checkpoint.base import BaseCheckpointSaver

    from workflow_platform.cross_track.guards import PlaybookFormat
    from workflow_platform.server.permissions import RequestContext
    from workflow_platform.storage.base import PlatformStorage


@dataclass(frozen=True)
class PlatformSettings:
    """Backend configuration for persistence, checkpointer, and single-instance lock."""

    checkpointer_mode: str = "memory"
    database_url: str | None = None
    single_instance_lock: bool = False

    @classmethod
    def from_env(cls) -> PlatformSettings:
        """Build settings from `DATABASE_URL`/`CHECKPOINTER_MODE`/`SINGLE_INSTANCE_LOCK` env vars.

        Lock defaults to True when a database URL is configured and the lock env var
        is unset. Used only by the module-level `app` (uvicorn `module:app`), never by
        programmatic `create_app(settings=None)` calls.
        """
        database_url = os.environ.get("DATABASE_URL") or os.environ.get("WORKFLOW_PLATFORM_DATABASE_URL") or None
        mode = (
            os.environ.get("CHECKPOINTER_MODE") or os.environ.get("WORKFLOW_PLATFORM_CHECKPOINTER_MODE") or ("postgres" if database_url else "memory")
        )
        lock_raw = os.environ.get("SINGLE_INSTANCE_LOCK") or os.environ.get("WORKFLOW_PLATFORM_SINGLE_INSTANCE_LOCK")
        single_lock = lock_raw.strip().lower() in {"1", "true", "yes", "on"} if lock_raw else bool(database_url)
        return cls(checkpointer_mode=mode, database_url=database_url, single_instance_lock=single_lock)


def _build_memory_bridge(
    scene_memory_store: SceneMemoryStore | None,
    playbook_format: PlaybookFormat,
    injection_max_bytes: int,
) -> CrossTrackMemoryBridge:
    """Build or wrap the shared cross-track scene memory bridge."""
    if scene_memory_store is not None:
        return CrossTrackMemoryBridge(scene_memory_store, playbook_format=playbook_format, injection_max_bytes=injection_max_bytes)
    return CrossTrackMemoryBridge.create_default(playbook_format=playbook_format, injection_max_bytes=injection_max_bytes)


def _cross_track_setup(
    *,
    scene_memory_store: SceneMemoryStore | None,
    cross_track_enabled: bool,
    model_call_run_limit: int,
    tool_call_run_limit: int,
    playbook_format: PlaybookFormat,
    injection_max_bytes: int,
) -> tuple[CrossTrackMemoryBridge, CrossTrackMemoryBridge | None, CallLimitConfig]:
    """Build shared bridge, active hook bridge, and subagent call-limit config."""
    bridge = _build_memory_bridge(scene_memory_store, playbook_format, injection_max_bytes)
    active_bridge = bridge if cross_track_enabled else None
    limits = CallLimitConfig(
        model_run_limit=max(1, model_call_run_limit),
        tool_run_limit=max(1, tool_call_run_limit),
        model_exit_behavior="error",
    )
    return bridge, active_bridge, limits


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
    subagents: Sequence[Mapping[str, object]] | None = None,
    dynamic_subagents: Sequence[Mapping[str, object]] | None = None,
    draft_model: object | None = None,
    graph_registry: GraphRegistry | None = None,
    dynamic_max_concurrency: int = 4,
    cost_per_1k_tokens: float = 0.002,
    pricing: Mapping[str, Mapping[str, float]] | None = None,
    scene_memory_store: SceneMemoryStore | None = None,
    cross_track_enabled: bool = True,
    model_call_run_limit: int = 10,
    tool_call_run_limit: int = 20,
    no_progress_threshold: int = 3,
    budget_ceiling: Mapping[str, float] | None = None,
    playbook_format: PlaybookFormat = "index",
    injection_max_bytes: int = 4000,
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
        subagents: Declarative subagent specs exposed to dynamic workflow `task()`.
        dynamic_subagents: Alias for `subagents` when overriding explicitly.
        draft_model: Optional model or callable used by `/dynamic-workflows/draft`.
        graph_registry: Optional pre-configured `GraphRegistry` instance.
        dynamic_max_concurrency: Max concurrent dynamic graph executions.
        cost_per_1k_tokens: Default token price in USD per 1k tokens when no
            per-model `pricing` entry matches.
        pricing: Optional per-model rates `{"input_per_1k": ..., "output_per_1k": ...}`.
        scene_memory_store: Optional shared `SceneMemoryStore`; defaults to an
            in-memory `StoreBackend` so cross-track scene memory works out of the box.
        cross_track_enabled: Toggle cross-track scene receipt/playbook memory
            bridging (and `NoProgressMiddleware`) (default on). The 05 model/tool
            call-limit middlewares and `BudgetGuardMiddleware` budget guard are
            always injected regardless of this flag.
        model_call_run_limit: Per-subagent/agent model call limit for one run.
        tool_call_run_limit: Per-subagent/agent tool call limit for one run.
        no_progress_threshold: Consecutive identical tool-call rounds before
            `NoProgressMiddleware` stops the agent (`<= 0` disables).
        budget_ceiling: Optional operator token/cost/time budget ceilings.
        playbook_format: Playbook injection layout (`"index"` or `"sections"`).
        injection_max_bytes: Maximum UTF-8 bytes of injected playbook context.

    Returns:
        Configured `FastAPI` app.
    """
    cfg = settings or PlatformSettings()
    agents = agent_registry or default_agent_registry()
    tools = tool_registry or default_tool_registry()
    approvers = approver_registry or default_approver_registry()
    validate_subagent_specs(list(subagents or ()))
    validate_subagent_specs(list(dynamic_subagents or ()))
    dyn_specs = [dict(s) for s in (dynamic_subagents if dynamic_subagents is not None else (subagents or ()))]
    bridge, active_bridge, guard_limits = _cross_track_setup(
        scene_memory_store=scene_memory_store,
        cross_track_enabled=cross_track_enabled,
        model_call_run_limit=model_call_run_limit,
        tool_call_run_limit=tool_call_run_limit,
        playbook_format=playbook_format,
        injection_max_bytes=injection_max_bytes,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
        async with AsyncExitStack() as stack:
            active_storage, saver = await init_storage_and_saver(
                stack,
                settings=cfg,
                storage=storage,
                checkpointer=checkpointer,
                resume_lease_seconds=resume_lease_seconds,
            )
            audit_store = await init_audit_store(stack, active_storage)
            app.state.memory_bridge = bridge
            app.state.agent_platform_scene_override = scene_memory_store
            await init_agent_platform(stack, app, cfg, saver)

            runner_manager = WorkflowRunManager(
                storage=active_storage,
                checkpointer=saver,
                agent_registry=agents,
                tool_registry=tools,
                heartbeat_interval=sse_heartbeat_interval,
                resume_lease_seconds=resume_lease_seconds,
                memory_bridge=active_bridge,
            )
            stack.push_async_callback(runner_manager.aclose)

            dynamic_store = DynamicPlatformStore(active_storage)
            await dynamic_store.init()
            run_service = DynamicRunService(max_concurrency=dynamic_max_concurrency)
            stack.push_async_callback(run_service.aclose)
            graphs = graph_registry or GraphRegistry()
            dynamic_runner = DynamicRunManager(
                storage=active_storage,
                dynamic_store=dynamic_store,
                checkpointer=saver,
                agent_registry=agents,
                tool_registry=tools,
                graph_registry=graphs,
                run_service=run_service,
                subagents=dyn_specs,
                cost_per_1k_tokens=cost_per_1k_tokens,
                pricing=pricing,
                heartbeat_interval=sse_heartbeat_interval,
                resume_lease_seconds=resume_lease_seconds,
                memory_bridge=active_bridge,
                guard_limits=guard_limits,
                budget_ceiling=budget_ceiling,
                no_progress_threshold=no_progress_threshold if cross_track_enabled else 0,
            )
            stack.push_async_callback(dynamic_runner.aclose)
            app.state.storage = active_storage
            app.state.runner = runner_manager
            app.state.checkpointer = saver
            app.state.agent_registry = agents
            app.state.tool_registry = tools
            app.state.dynamic_store = dynamic_store
            app.state.dynamic_runner = dynamic_runner
            app.state.dynamic_run_service = run_service
            app.state.graph_registry = graphs
            app.state.draft_model = draft_model
            app.state.dynamic_subagents = dyn_specs
            app.state.memory_bridge = bridge
            app.state.audit_store = audit_store
            yield

    app = FastAPI(title="Workflow Platform API", version="0.1.0", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(AuditMiddleware)
    app.state.approver_registry = approvers
    app.state.context_resolver = context_resolver
    app.include_router(router)
    app.include_router(dynamic_router)
    app.include_router(scene_router)
    app.include_router(audit_router)
    app.include_router(template_router)
    app.include_router(platform_router)
    return app


app = create_app(PlatformSettings.from_env())
