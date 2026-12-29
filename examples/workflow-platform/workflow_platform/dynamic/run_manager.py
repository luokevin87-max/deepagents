"""`DynamicRunManager` subclassing `WorkflowRunManager` for script workflows."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from deepagents.middleware import NoProgressMiddleware
from langchain_core.callbacks import UsageMetadataCallbackHandler
from langchain_core.messages import HumanMessage
from langchain_quickjs import SUBAGENT_STREAM_EVENT_TYPE
from langgraph.types import Command

from workflow_platform.compiler.state_graph import compile_workflow
from workflow_platform.cross_track.guards import (
    BudgetGuardMiddleware,
    PhasePlaybookMiddleware,
    RunTrackerRegistry,
    apply_cross_track_subagent_guards,
    runner_recursion_limit,
    tighten_budget,
    validate_subagent_specs,
)
from workflow_platform.cross_track.hitl_guard import concurrent_hitl_issue, serial_hitl_error_message
from workflow_platform.cross_track.scene_ids import phase_scene_id
from workflow_platform.dynamic.run_service import DynamicRunService
from workflow_platform.dynamic.runner_graph import WORKFLOW_RUNNER_GRAPH_ID, build_workflow_runner_graph
from workflow_platform.executor.runner import TERMINAL_RUN_STATUSES, WorkflowRunManager
from workflow_platform.ir.template_data import (
    CONDITION_INVOICE_TEMPLATE_IR,
    INVOICE_APPROVAL_TEMPLATE_IR,
    INVOICE_TEMPLATE_IR,
    PARALLEL_INVOICE_TEMPLATE_IR,
)
from workflow_platform.limits import CallLimitConfig
from workflow_platform.storage.base import InterruptConflictError, RunConflictError, utc_now_iso

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    from langchain.agents.middleware.types import AgentMiddleware
    from langchain_core.runnables import RunnableConfig
    from langgraph.checkpoint.base import BaseCheckpointSaver
    from langgraph.graph.state import CompiledStateGraph
    from langgraph.types import StateSnapshot

    from workflow_platform.cross_track.memory_bridge import CrossTrackMemoryBridge
    from workflow_platform.dynamic.graph_registry import GraphRegistry
    from workflow_platform.registry import AgentRegistry, ToolRegistry
    from workflow_platform.storage.base import PlatformStorage
    from workflow_platform.storage.dynamic_assets import DynamicPlatformStore

RESUMABLE_STATUSES = frozenset({"interrupted"})
logger = logging.getLogger(__name__)


class _GraphCancelledError(Exception):
    """Internal signal when the graph child task was cancelled by `cancel_run`."""


@dataclass
class _RunContext:
    run_id: str
    thread_id: str
    ir: dict[str, Any]
    node_states: dict[str, dict[str, Any]]
    input_data: dict[str, Any]
    parent_run_id: str | None
    root_run_id: str
    max_phase_index: int = -1
    seen_phase_indexes: set[int] = field(default_factory=set)
    started_phase_indexes: set[int] = field(default_factory=set)
    completed_phase_indexes: set[int] = field(default_factory=set)
    current_phase: str | None = None
    seen_subagent_starts: set[str] = field(default_factory=set)
    finished_subagents: set[tuple[str, str]] = field(default_factory=set)
    active_subagents: dict[str, dict[str, Any]] = field(default_factory=dict)
    subagents: dict[str, dict[str, Any]] = field(default_factory=dict)
    subagent_order: list[str] = field(default_factory=list)


class DynamicRunManager(WorkflowRunManager):
    """Executes immutable dynamic assets with launch approval, HITL, SSE, and cost."""

    def __init__(
        self,
        *,
        storage: PlatformStorage,
        dynamic_store: DynamicPlatformStore,
        checkpointer: BaseCheckpointSaver,
        agent_registry: AgentRegistry,
        tool_registry: ToolRegistry,
        graph_registry: GraphRegistry,
        run_service: DynamicRunService | None = None,
        subagents: Sequence[Mapping[str, Any]] = (),
        cost_per_1k_tokens: float = 0.002,
        pricing: Mapping[str, Mapping[str, float]] | None = None,
        heartbeat_interval: float = 15.0,
        resume_lease_seconds: float = 60.0,
        memory_bridge: CrossTrackMemoryBridge | None = None,
        guard_limits: CallLimitConfig | None = None,
        budget_ceiling: Mapping[str, Any] | None = None,
        no_progress_threshold: int = 3,
    ) -> None:
        """Initialize shared base state, graph registry entries, and guarded subagent tools."""
        validate_subagent_specs(subagents)
        super().__init__(
            storage=storage,
            checkpointer=checkpointer,
            agent_registry=agent_registry,
            tool_registry=tool_registry,
            heartbeat_interval=heartbeat_interval,
            resume_lease_seconds=resume_lease_seconds,
            memory_bridge=memory_bridge,
        )
        self._dynamic_store = dynamic_store
        self._graphs = graph_registry
        self._run_service = run_service or DynamicRunService(max_concurrency=4)
        self._cost_per_1k_tokens = float(cost_per_1k_tokens)
        self._pricing = {k: dict(v) for k, v in (pricing or {}).items()}
        self._trackers = memory_bridge.trackers if memory_bridge is not None else RunTrackerRegistry()
        self._budget_ceiling = dict(budget_ceiling) if budget_ceiling else None
        self._guard_limits = guard_limits or CallLimitConfig(model_run_limit=10, tool_run_limit=20, model_exit_behavior="error")
        extra_mw: list[AgentMiddleware] = []
        if memory_bridge is not None:
            extra_mw.append(
                PhasePlaybookMiddleware(
                    store=memory_bridge.store,
                    registry=self._trackers,
                    playbook_format=memory_bridge.playbook_format,
                    injection_max_bytes=memory_bridge.injection_max_bytes,
                )
            )
        extra_mw.append(BudgetGuardMiddleware(registry=self._trackers, cost_per_1k_tokens=self._cost_per_1k_tokens, pricing=self._pricing))
        no_progress = NoProgressMiddleware(threshold=no_progress_threshold, exit_behavior="error") if no_progress_threshold > 0 else None
        self._subagents_spec = [
            apply_cross_track_subagent_guards(dict(s), guard_limits=self._guard_limits, extra_middleware=extra_mw, no_progress=no_progress)
            for s in subagents
        ]
        self._hitl_subagent_types = [str(s["name"]) for s in subagents if s.get("name") and s.get("interrupt_on")]
        _, names = build_workflow_runner_graph(
            subagents=self._subagents_spec,
            trackers=self._trackers,
            budget_ceiling=self._budget_ceiling,
            load_task_cache=self._dynamic_store.load_task_cache,
            save_task_cache=self._dynamic_store.save_task_cache_entry,
            hitl_subagent_types=self._hitl_subagent_types,
        )
        self._subagent_names: list[str] = names
        self._graphs.register(
            WORKFLOW_RUNNER_GRAPH_ID,
            lambda **_: build_workflow_runner_graph(
                subagents=self._subagents_spec,
                checkpointer=self._checkpointer,
                trackers=self._trackers,
                budget_ceiling=self._budget_ceiling,
                load_task_cache=self._dynamic_store.load_task_cache,
                save_task_cache=self._dynamic_store.save_task_cache_entry,
                hitl_subagent_types=self._hitl_subagent_types,
            )[0],
            kind="dynamic",
            metadata={"tools": ["run_workflow"], "subagent_names": list(names)},
        )
        for template in (INVOICE_TEMPLATE_IR, CONDITION_INVOICE_TEMPLATE_IR, INVOICE_APPROVAL_TEMPLATE_IR, PARALLEL_INVOICE_TEMPLATE_IR):
            graph_id = f"fixed:{template['workflow_id']}"
            if not self._graphs.has(graph_id):
                self._graphs.register_fixed_workflow(
                    graph_id,
                    template,
                    compile_fn=compile_workflow,
                    compile_kwargs={"agent_registry": self._agents, "tool_registry": self._tools, "checkpointer": self._checkpointer},
                )
        self._contexts: dict[str, _RunContext] = {}
        self._meta_cache: dict[str, dict[str, Any]] = {}
        self._graph_step_tasks: dict[str, asyncio.Task[Any]] = {}
        self._usage_tasks: dict[str, asyncio.Task[Any]] = {}

    async def aclose(self) -> None:
        """Release background tasks and clear run trackers on manager shutdown."""
        try:
            await super().aclose()
        finally:
            self._trackers.clear()

    @property
    def subagent_names(self) -> list[str]:
        """Return registered platform subagent names allowed in dynamic scripts."""
        return list(self._subagent_names)

    async def start_dynamic_run(
        self,
        asset: Mapping[str, Any],
        input_data: Mapping[str, Any],
        *,
        parent_run_id: str | None = None,
        require_launch_approval: bool | None = None,
        actor_id: str = "local-user",
        budget: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Persist a dynamic run first, then launch immediately or await launch approval."""
        del actor_id
        hitl_issue = concurrent_hitl_issue(str(asset.get("script") or ""), self._hitl_subagent_types)
        if hitl_issue:
            raise ValueError(serial_hitl_error_message(hitl_issue))
        try:
            payload_input = json.loads(json.dumps(dict(input_data), ensure_ascii=False))
        except (TypeError, ValueError) as exc:
            msg = f"动态工作流 input 必须可 JSON 序列化: {exc}"
            raise ValueError(msg) from exc
        run_id = uuid.uuid4().hex
        root_run_id = (await self._resolve_root_run_id(parent_run_id)) if parent_run_id is not None else run_id
        thread_id = str(uuid.uuid4())
        meta = dict(asset.get("meta") or {})
        phases = [str(p) for p in meta.get("phases") or []]
        node_states = {p: {"status": "pending", "title": p, "index": i} for i, p in enumerate(phases)}
        approval_required = bool(asset.get("approval_required", True)) if require_launch_approval is None else bool(require_launch_approval)
        now = utc_now_iso()
        name = str(asset["name"])
        version = int(asset["version"])
        effective_budget = tighten_budget(self._budget_ceiling, asset.get("budget"), budget)
        ir_snapshot = {
            "kind": "dynamic",
            "workflow_id": name,
            "title": name,
            "asset_name": name,
            "asset_version": version,
            "asset_sha256": asset["sha256"],
            "script": asset["script"],
            "budget": effective_budget,
            "meta": meta,
            "roster": list(asset.get("roster") or []),
            "interrupt_approver_role": asset.get("interrupt_approver_role") or "finance_lead",
        }
        record: dict[str, Any] = {
            "run_id": run_id,
            "thread_id": thread_id,
            "workflow_id": name,
            "mode": "dynamic",
            "version": version,
            "version_label": f"v{version}",
            "draft_revision": None,
            "ir_sha256": asset["sha256"],
            "status": "interrupted" if approval_required else "pending",
            "input_json": payload_input,
            "output_json": None,
            "error": None,
            "node_states": node_states,
            "ir_snapshot": ir_snapshot,
            "interrupt_id": None,
            "started_at": now,
            "updated_at": now,
            "finished_at": None,
        }
        await self._storage.create_run(record)
        run_meta = {
            "run_id": run_id,
            "parent_run_id": parent_run_id,
            "root_run_id": root_run_id,
            "asset_name": name,
            "asset_version": version,
            "asset_sha256": asset["sha256"],
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "cost_usd": 0.0,
            "subagents": [],
        }
        await self._dynamic_store.save_run_meta(run_meta)
        self._meta_cache[run_id] = run_meta
        ctx = _RunContext(
            run_id=run_id,
            thread_id=thread_id,
            ir=ir_snapshot,
            node_states=node_states,
            input_data=payload_input,
            parent_run_id=parent_run_id,
            root_run_id=root_run_id,
        )
        self._contexts[run_id] = ctx
        self._trackers.register(thread_id, run_id=run_id, workflow_name=name, budget=effective_budget)

        if approval_required:
            record["interrupt_id"] = await self._create_launch_interrupt(ctx, asset, payload_input)
            await self._storage.update_run(run_id, status="interrupted", interrupt_id=record["interrupt_id"])
        else:
            task = asyncio.create_task(self._execute_dynamic(ctx, _initial_state(ctx, self._subagent_names)), name=f"dynamic-run:{run_id}")
            self._run_tasks[run_id] = task
            self._track_task(task, run_id)
        return await self.build_detail_payload(record)

    async def _resolve_root_run_id(self, parent_run_id: str) -> str:
        if await self._storage.get_run(parent_run_id) is None:
            msg = f"父运行记录不存在: {parent_run_id}"
            raise KeyError(msg)
        parent_meta = await self._dynamic_store.get_run_meta(parent_run_id)
        if parent_meta is None:
            msg = f"父运行缺少动态运行元数据: {parent_run_id}"
            raise KeyError(msg)
        return str(parent_meta["root_run_id"])

    async def _create_launch_interrupt(self, ctx: _RunContext, asset: Mapping[str, Any], payload_input: dict[str, Any]) -> str:
        interrupt_id = str(uuid.uuid4())
        title = f"动态工作流启动审批:{asset['name']}"
        role = str(asset.get("launch_approver_role") or "dept_manager")
        payload = {
            "approval_kind": "workflow_launch",
            "asset_name": asset["name"],
            "asset_version": int(asset["version"]),
            "sha256": asset["sha256"],
            "phases": list((ctx.ir.get("meta") or {}).get("phases") or []),
            "roster": list(ctx.ir.get("roster") or []),
            "input": payload_input,
            "langgraph_interrupt_id": None,
        }
        record = {
            "interrupt_id": interrupt_id,
            "run_id": ctx.run_id,
            "node_id": "workflow_launch",
            "title": title,
            "approver_role": role,
            "payload": payload,
            "status": "pending",
            "created_at": utc_now_iso(),
        }
        await self._storage.create_interrupt(record)
        await self._dynamic_store.link_interrupt(interrupt_id, ctx.run_id, langgraph_interrupt_id=None, approval_kind="workflow_launch")
        await self._publish(
            ctx.run_id,
            "interrupt",
            {
                "interrupt_id": interrupt_id,
                "node_id": "workflow_launch",
                "title": title,
                "approver_role": role,
                "payload": payload,
            },
        )
        return interrupt_id

    async def _load_context(self, run: Mapping[str, Any]) -> _RunContext:
        run_id = str(run["run_id"])
        if run_id in self._contexts:
            return self._contexts[run_id]
        meta = await self._dynamic_store.get_run_meta(run_id) or {}
        ir = dict(run.get("ir_snapshot") or {})
        node_states = copy.deepcopy(run.get("node_states") or {})
        phases = list((ir.get("meta") or {}).get("phases") or [])
        subagents = list(meta.get("subagents") or [])
        ctx = _RunContext(
            run_id=run_id,
            thread_id=str(run["thread_id"]),
            ir=ir,
            node_states=node_states,
            input_data=dict(run.get("input_json") or {}),
            parent_run_id=meta.get("parent_run_id"),
            root_run_id=str(meta.get("root_run_id") or run_id),
            current_phase=next((p for p in phases if (node_states.get(p) or {}).get("status") in ("running", "waiting")), None),
        )
        for idx, phase in enumerate(phases):
            st = (node_states.get(phase) or {}).get("status")
            if st in ("running", "waiting", "succeeded"):
                ctx.seen_phase_indexes.add(idx)
                ctx.max_phase_index = max(ctx.max_phase_index, idx)
            if st in ("running", "succeeded"):
                ctx.started_phase_indexes.add(idx)
            if st == "succeeded":
                ctx.completed_phase_indexes.add(idx)
        ctx.subagents = {str(s["id"]): dict(s) for s in subagents if isinstance(s, dict) and "id" in s}
        ctx.subagent_order = [str(s["id"]) for s in subagents if isinstance(s, dict) and "id" in s]
        ctx.seen_subagent_starts = set(ctx.subagents)
        self._contexts[run_id] = ctx
        return ctx

    async def _execute_dynamic(self, ctx: _RunContext, payload: object) -> None:
        """Drive one graph invocation through stream, persistence, and terminal handling."""
        run_id = ctx.run_id
        if run_id in self._cancelled_runs:
            await self._mark_cancelled_once(run_id, ctx.node_states, "动态工作流运行被取消")
            return
        raw_budget = ctx.ir.get("budget")
        self._trackers.register(
            ctx.thread_id,
            run_id=run_id,
            workflow_name=str(ctx.ir.get("asset_name") or ""),
            budget=raw_budget if isinstance(raw_budget, Mapping) else None,
        )
        if isinstance(payload, Command):
            await self._seed_tracker_usage(ctx)
        if not isinstance(payload, Command):
            await self._storage.update_run(run_id, status="running", node_states=ctx.node_states)
            await self._publish(
                run_id,
                "run.started",
                {"workflow_id": ctx.ir.get("workflow_id"), "title": ctx.ir.get("title"), "input": ctx.input_data},
            )
        try:
            snapshot = await self._drive_graph(ctx, payload)
        except (_GraphCancelledError, TimeoutError) as exc:
            if run_id in self._cancelled_runs or isinstance(exc, _GraphCancelledError):
                await self._mark_cancelled_once(run_id, ctx.node_states, "动态工作流运行被取消")
            else:
                await self._mark_dynamic_failed(ctx, f"动态工作流执行超时: {exc or 'timeout'}")
            return
        except asyncio.CancelledError:
            await self._mark_cancelled_once(run_id, ctx.node_states, "动态工作流运行被取消")
            raise
        except Exception as exc:  # noqa: BLE001 -- graph boundary converts infra errors to run.failed
            if run_id in self._cancelled_runs:
                await self._mark_cancelled_once(run_id, ctx.node_states, "动态工作流运行被取消")
                return
            await self._mark_dynamic_failed(ctx, str(exc) or type(exc).__name__)
            return
        await self._process_snapshot(ctx, snapshot)

    async def _seed_tracker_usage(self, ctx: _RunContext) -> None:
        """Initialize cumulative guard usage from persisted root usage on resume/rebuild."""
        tracker = self._trackers.get(ctx.thread_id)
        if tracker is None:
            return
        cost_usd, total_tokens = await self._dynamic_store.sum_root_usage(ctx.root_run_id)
        async with tracker.lock:
            tracker.used_tokens = max(tracker.used_tokens, int(total_tokens))
            tracker.cost_usd = max(tracker.cost_usd, float(cost_usd))

    async def _drive_graph(self, ctx: _RunContext, payload: object) -> StateSnapshot:
        graph: CompiledStateGraph[Any, Any, Any, Any] = self._graphs.get_or_load(WORKFLOW_RUNNER_GRAPH_ID)
        usage_handler = UsageMetadataCallbackHandler()
        config: RunnableConfig = {
            "configurable": {"thread_id": ctx.thread_id},
            "callbacks": [usage_handler],
            "recursion_limit": runner_recursion_limit(self._guard_limits),
        }

        async def _consume() -> None:
            async with self._run_service.gate():
                stream = graph.astream(payload, config, stream_mode=["custom", "updates"])
                async for mode, chunk in stream:
                    if mode == "custom" and isinstance(chunk, Mapping):
                        await self._handle_custom(ctx, chunk)

        task = asyncio.create_task(_consume(), name=f"dynamic-graph-step:{ctx.run_id}")
        self._graph_step_tasks[ctx.run_id] = task
        self._track_task(task)
        try:
            await task
        except asyncio.CancelledError as exc:
            task.cancel()
            current = asyncio.current_task()
            if current is not None and current.cancelling() > 0:
                raise
            raise _GraphCancelledError from exc
        finally:
            if self._graph_step_tasks.get(ctx.run_id) is task:
                self._graph_step_tasks.pop(ctx.run_id, None)
            usage_task = asyncio.create_task(self._record_usage(ctx, usage_handler), name=f"dynamic-usage:{ctx.run_id}")
            self._usage_tasks[ctx.run_id] = usage_task

            def _drop_usage(done: asyncio.Task[Any], rid: str = ctx.run_id) -> None:
                if self._usage_tasks.get(rid) is done:
                    self._usage_tasks.pop(rid, None)

            usage_task.add_done_callback(_drop_usage)
            # Shield so cancelling the runner task never cancels `_record_usage`;
            # `cancel_run`/`_mark_cancelled_core` also await this task before settling.
            await asyncio.shield(usage_task)
        return await graph.aget_state(config)

    async def _record_usage(self, ctx: _RunContext, handler: UsageMetadataCallbackHandler) -> None:
        in_toks = out_toks = total_toks = 0
        cost = 0.0
        for model_name, usage in handler.usage_metadata.items():
            i = int(usage.get("input_tokens", 0))
            o = int(usage.get("output_tokens", 0))
            t = int(usage.get("total_tokens", i + o))
            in_toks += i
            out_toks += o
            total_toks += t
            rates = self._pricing.get(model_name)
            if rates is not None:
                cost += i / 1000.0 * float(rates.get("input_per_1k", 0.0)) + o / 1000.0 * float(rates.get("output_per_1k", 0.0))
            else:
                cost += t / 1000.0 * self._cost_per_1k_tokens
        meta = await self._dynamic_store.add_run_usage(
            ctx.run_id,
            input_tokens=in_toks,
            output_tokens=out_toks,
            total_tokens=total_toks,
            cost_usd=round(cost, 8),
            subagents=self._subagent_list(ctx),
        )
        self._meta_cache[ctx.run_id] = meta

    async def _handle_custom(self, ctx: _RunContext, event: Mapping[str, Any]) -> None:
        event_type = event.get("type")
        if event_type == "workflow_phase":
            await self._on_phase_event(ctx, event)
        elif event_type == SUBAGENT_STREAM_EVENT_TYPE:
            await self._on_subagent_event(ctx, event)

    async def _on_phase_event(self, ctx: _RunContext, event: Mapping[str, Any]) -> None:
        idx = int(event.get("index", 0))
        phase = str(event.get("phase") or "")
        total = int(event.get("total_phases") or 0)
        wf_name = event.get("workflow_name") or ctx.ir.get("asset_name")
        if idx > ctx.max_phase_index:
            for prev_idx in sorted(ctx.seen_phase_indexes):
                if prev_idx < idx and prev_idx not in ctx.completed_phase_indexes:
                    await self._complete_phase(ctx, prev_idx, total=total, wf_name=wf_name)
            ctx.max_phase_index = idx
            ctx.current_phase = phase
        ctx.seen_phase_indexes.add(idx)
        entry = dict(ctx.node_states.get(phase) or {})
        if idx >= ctx.max_phase_index and entry.get("status") != "succeeded":
            entry.update(status="running", title=phase, index=idx)
        ctx.node_states[phase] = entry
        await self._storage.update_run(ctx.run_id, node_states=ctx.node_states)
        if idx not in ctx.started_phase_indexes:
            ctx.started_phase_indexes.add(idx)
            await self._publish(
                ctx.run_id,
                "phase.started",
                {"phase": phase, "index": idx, "total_phases": total, "workflow_name": wf_name, "node_id": phase},
            )

    async def _complete_phase(self, ctx: _RunContext, idx: int, *, total: int, wf_name: object) -> None:
        phases = list((ctx.ir.get("meta") or {}).get("phases") or [])
        if idx < 0 or idx >= len(phases):
            return
        ctx.completed_phase_indexes.add(idx)
        phase = phases[idx]
        entry = dict(ctx.node_states.get(phase) or {})
        entry.update(status="succeeded", title=phase, index=idx)
        ctx.node_states[phase] = entry
        scene_id = phase_scene_id(str(wf_name or ctx.ir.get("asset_name") or ""), phase)
        await self._publish(
            ctx.run_id,
            "phase.completed",
            {
                "phase": phase,
                "index": idx,
                "total_phases": total or len(phases),
                "workflow_name": wf_name,
                "node_id": phase,
                "scene_id": scene_id,
            },
        )
        await self._record_phase_receipt(ctx, idx, "success", str(wf_name or ctx.ir.get("asset_name") or ""))

    async def _record_phase_receipt(self, ctx: _RunContext, idx: int, outcome: str, wf_name: str) -> None:
        """Write one phase scene receipt (`phase:<workflow_name>:<phase>`) idempotently."""
        if self._memory_bridge is None or not wf_name:
            return
        phases = list((ctx.ir.get("meta") or {}).get("phases") or [])
        if idx < 0 or idx >= len(phases):
            return
        try:
            phase = phases[idx]
            scene_id = phase_scene_id(wf_name, phase)
            tracker = self._trackers.get(ctx.thread_id)
            calls = [c for c in tracker.subagent_calls.values() if c.phase == phase] if tracker else []
            sub_types = sorted({str(s.get("subagent_type") or "") for s in ctx.subagents.values() if s.get("subagent_type")})
            fallback = f"{phase} (phase, subagent_type={','.join(sub_types) or 'subagent'}) 计划与执行"
            todos: list[dict[str, str]] = []
            for order, c in enumerate(calls, start=1):
                info = ctx.subagents.get(c.subagent_id) or {}
                desc = str(info.get("description") or "").strip()
                st = _phase_todo_status(outcome, c.status)
                label = f"{phase} task#{order} subagent_type={c.subagent_type}" + (f" desc={desc}" if desc else "") + f" status={st}"
                todos.append({"content": label, "status": st})
            if not todos:
                st = _phase_todo_status(outcome, "complete")
                todos.append({"content": f"{fallback} status={st}", "status": st})
            evidence = [
                f"scene_id={scene_id}",
                f"phase_index={idx}",
                f"workflow_name={wf_name}",
                f"run_id={ctx.run_id}",
                f"asset_version={ctx.ir.get('asset_version')}",
            ]
            tool_calls = [{"name": f"subagent:{c.subagent_type}", "status": c.status} for c in calls]
            cited = list(tracker.injected_refs.get(scene_id) or ()) if tracker else []
            phase_outcome: Literal["success", "failure"] = "success" if outcome == "success" else "failure"
            if outcome == "cancelled":
                evidence.append("phase_status=cancelled")
            await self._memory_bridge.store.arecord_run_receipt(
                scene_id,
                ctx.run_id,
                phase_outcome,
                cited_memory_ids=cited or None,
                evidence=evidence,
                todos=todos,
                tool_calls=tool_calls,
                agent_id=wf_name,
            )
        except Exception as exc:  # noqa: BLE001 - phase receipt failure must never change run outcome
            logger.warning("phase receipt skipped for %s idx=%s: %s", wf_name, idx, exc)

    async def _on_subagent_event(self, ctx: _RunContext, event: Mapping[str, Any]) -> None:
        sub_id = str(event.get("id") or "")
        if not sub_id:
            return
        phase = str(event.get("phase") or "")
        existing = dict(ctx.subagents.get(sub_id) or {})
        if sub_id not in ctx.subagents:
            ctx.subagent_order.append(sub_id)
        entry: dict[str, Any] = {
            **existing,
            "id": sub_id,
            "subagent_type": event.get("subagent_type") or existing.get("subagent_type"),
            "label": event.get("label") or existing.get("label"),
            "description": event.get("description") or existing.get("description"),
            "subagent_phase": phase,
        }
        await self._apply_subagent_phase(ctx, sub_id, phase, entry, event)
        if phase == "start" and sub_id not in ctx.seen_subagent_starts:
            ctx.seen_subagent_starts.add(sub_id)
            await self._publish(
                ctx.run_id,
                "subagent.started",
                {
                    "id": sub_id,
                    "subagent_type": entry.get("subagent_type"),
                    "label": entry.get("label"),
                    "description": entry.get("description"),
                    "subagent_phase": "start",
                    "phase": "start",
                    "workflow_phase": ctx.current_phase,
                },
            )
            return
        done_key = (sub_id, phase)
        if phase in ("complete", "error") and done_key not in ctx.finished_subagents:
            ctx.finished_subagents.add(done_key)
            data: dict[str, Any] = {
                "id": sub_id,
                "subagent_type": entry.get("subagent_type"),
                "duration_ms": entry.get("duration_ms"),
                "subagent_phase": phase,
                "phase": phase,
                "workflow_phase": ctx.current_phase,
            }
            if phase == "error":
                data["error"] = entry.get("error")
            await self._publish(ctx.run_id, "subagent.completed" if phase == "complete" else "subagent.failed", data)

    async def _apply_subagent_phase(
        self,
        ctx: _RunContext,
        sub_id: str,
        phase: str,
        entry: dict[str, Any],
        event: Mapping[str, Any],
    ) -> None:
        if phase == "start":
            entry["status"] = "running"
            ctx.active_subagents[sub_id] = entry
        elif phase == "complete":
            entry.update(status="completed", duration_ms=event.get("duration_ms"))
            ctx.active_subagents.pop(sub_id, None)
        elif phase == "error":
            entry.update(status="failed", duration_ms=event.get("duration_ms"), error=event.get("error"))
            ctx.active_subagents.pop(sub_id, None)
        ctx.subagents[sub_id] = entry
        meta = await self._dynamic_store.update_run_subagents(ctx.run_id, self._subagent_list(ctx))
        self._meta_cache[ctx.run_id] = meta

    def _subagent_list(self, ctx: _RunContext) -> list[dict[str, Any]]:
        return [copy.deepcopy(ctx.subagents[i]) for i in ctx.subagent_order if i in ctx.subagents]

    async def _mark_dynamic_failed(self, ctx: _RunContext, error_text: str, envelope: Mapping[str, Any] | None = None) -> None:
        async with await self._run_lock(ctx.run_id):
            current = await self._storage.get_run(ctx.run_id)
            if current is None or current.get("status") in TERMINAL_RUN_STATUSES:
                return
            if ctx.run_id in self._cancelled_runs:
                # Already hold `_run_lock`: delegate to the unlocked core, never wrapper.
                await self._mark_cancelled_core(ctx.run_id, ctx.node_states, "动态工作流运行被取消")
                return
            for entry in ctx.node_states.values():
                if entry.get("status") in ("running", "waiting"):
                    entry["status"] = "failed"
            failed_phase = envelope.get("failed_phase") if envelope else ctx.current_phase
            err_info = envelope.get("error") if envelope else None
            stage = err_info.get("stage") if isinstance(err_info, Mapping) else None
            sub_type = None
            if len(ctx.active_subagents) == 1:
                sub_type = next(iter(ctx.active_subagents.values())).get("subagent_type")
            await self._settle_root_once(ctx.run_id, ctx.root_run_id)
            wf_name = str(ctx.ir.get("asset_name") or "")
            phases = list((ctx.ir.get("meta") or {}).get("phases") or [])
            failed_idx = phases.index(str(failed_phase)) if failed_phase is not None and str(failed_phase) in phases else -1
            pending_indexes = {i for i in ctx.seen_phase_indexes if i not in ctx.completed_phase_indexes}
            if failed_idx >= 0:
                pending_indexes.add(failed_idx)
            for idx in sorted(pending_indexes):
                await self._record_phase_receipt(ctx, idx, "failure", wf_name)
            await self._write_flow_receipt(ctx.run_id, "failure", error_text, node_states=ctx.node_states, target_status="failed")
            self._trackers.remove(ctx.thread_id)
            await self._finalize_terminal(
                ctx.run_id,
                status="failed",
                event_type="run.failed",
                event_data={
                    "error": error_text,
                    "stage": stage or "workflow",
                    "failed_phase": failed_phase,
                    "subagent_type": sub_type,
                },
                error=error_text,
                output_json=dict(envelope) if envelope else None,
                node_states=ctx.node_states,
            )

    async def _settle_root_once(self, run_id: str, root_run_id: str) -> None:
        if run_id != root_run_id:
            return
        cost_usd, total_tokens = await self._dynamic_store.sum_root_usage(root_run_id)
        won = await self._dynamic_store.settle_root_cost(root_run_id, run_id=run_id, cost_usd=cost_usd, total_tokens=total_tokens)
        if won:
            await self._publish(
                root_run_id,
                "cost.settled",
                {"root_run_id": root_run_id, "run_id": run_id, "cost_usd": cost_usd, "total_tokens": total_tokens},
            )

    async def _await_usage_task(self, run_id: str, budget_seconds: float) -> None:
        """Wait (never cancel) a pending usage persistence task within `budget_seconds`."""
        usage_task = self._usage_tasks.get(run_id)
        if usage_task is None or usage_task.done():
            return
        # `asyncio.wait` leaves `usage_task` running on timeout (never cancels `_record_usage`).
        await asyncio.wait({usage_task}, timeout=max(0.0, budget_seconds))

    async def _mark_cancelled_core(self, run_id: str, node_states: dict[str, dict[str, Any]] | None, reason: str) -> None:
        """Unlocked cancel core; caller holds `_run_lock(run_id)`."""
        if run_id in self._cancel_emitted:
            return
        current = await self._storage.get_run(run_id)
        if current is not None and current.get("status") in TERMINAL_RUN_STATUSES:
            return
        # Flush final usage before settling root cost so `cost.settled` includes last tokens.
        await self._await_usage_task(run_id, budget_seconds=5.0)
        meta = await self._dynamic_store.get_run_meta(run_id)
        root_run_id = str(meta["root_run_id"]) if meta else run_id
        # Write all phase cancelled receipts before run status/SSE become terminal.
        await self._settle_root_once(run_id, root_run_id)
        ctx = self._contexts.get(run_id)
        if ctx is not None:
            wf_name = str(ctx.ir.get("asset_name") or "")
            for idx in sorted(ctx.started_phase_indexes - ctx.completed_phase_indexes):
                await self._record_phase_receipt(ctx, idx, "cancelled", wf_name)
        await super()._mark_cancelled_core(run_id, node_states, reason)
        if ctx is not None:
            self._trackers.remove(ctx.thread_id)

    async def cancel_run(self, run_id: str) -> dict[str, Any]:
        """Cancel a dynamic run after graph tasks finish usage persistence, then settle once."""
        started = time.monotonic()
        budget = 7.0  # Total cancel budget <8s (well under the <10s API gate).
        run = await self._storage.get_run(run_id)
        if run is None:
            raise KeyError(run_id)
        status = run.get("status")
        if status == "cancelled":
            payload = await self.build_detail_payload(run)
            payload["idempotent"] = True
            return payload
        if status in TERMINAL_RUN_STATUSES:
            msg = f"运行记录当前状态为 {status}, 已进入终态不能取消"
            raise RunConflictError(msg)
        self._cancelled_runs.add(run_id)
        cancelled_interrupts = await self._storage.cancel_pending_interrupts(run_id)
        inner = self._graph_step_tasks.get(run_id)
        outer = self._run_tasks.get(run_id)
        targets = [t for t in {inner, outer} if t is not None and t is not asyncio.current_task() and not t.done()]
        for task in targets:
            task.cancel()
        if targets:
            # `asyncio.wait` does NOT cancel targets again on timeout (unlike `wait_for(gather(...))`).
            await asyncio.wait(targets, timeout=max(0.0, min(4.5, budget - (time.monotonic() - started) - 1.5)))
        await self._await_usage_task(run_id, budget_seconds=budget - (time.monotonic() - started) - 1.0)
        ctx = self._contexts.get(run_id)
        await self._mark_cancelled_once(run_id, ctx.node_states if ctx else None, "用户手动取消工作流运行")
        updated = await self._storage.get_run(run_id) or run
        payload = await self.build_detail_payload(updated)
        payload["cancelled_interrupts"] = len(cancelled_interrupts)
        return payload

    async def _process_snapshot(self, ctx: _RunContext, snapshot: StateSnapshot) -> None:
        if ctx.run_id in self._cancelled_runs:
            return
        interrupts = tuple(getattr(snapshot, "interrupts", ()) or ())
        if interrupts:
            await self._persist_runtime_interrupts(ctx, interrupts)
            return
        values = snapshot.values if isinstance(snapshot.values, Mapping) else {}
        envelope = values.get("workflow_result")
        if isinstance(envelope, Mapping) and envelope.get("outcome") == "success":
            await self._mark_dynamic_succeeded(ctx, dict(envelope))
            return
        err_text = "动态工作流执行失败"
        if isinstance(envelope, Mapping) and isinstance(envelope.get("error"), Mapping):
            info = envelope["error"]
            err_text = f"{info.get('type', 'WorkflowError')}: {info.get('message', '')}"
        await self._mark_dynamic_failed(ctx, err_text, envelope if isinstance(envelope, Mapping) else None)

    async def _mark_dynamic_succeeded(self, ctx: _RunContext, envelope: dict[str, Any]) -> None:
        async with await self._run_lock(ctx.run_id):
            if ctx.run_id in self._cancelled_runs:
                return
            current = await self._storage.get_run(ctx.run_id)
            if current is None or current.get("status") in TERMINAL_RUN_STATUSES:
                return
            total = len((ctx.ir.get("meta") or {}).get("phases") or [])
            for idx in sorted(ctx.seen_phase_indexes):
                if idx not in ctx.completed_phase_indexes:
                    await self._complete_phase(ctx, idx, total=total, wf_name=ctx.ir.get("asset_name"))
            await self._settle_root_once(ctx.run_id, ctx.root_run_id)
            await self._write_flow_receipt(ctx.run_id, "success", node_states=ctx.node_states, target_status="succeeded")
            self._trackers.remove(ctx.thread_id)
            await self._finalize_terminal(
                ctx.run_id,
                status="succeeded",
                event_type="run.completed",
                event_data={"output": envelope, "result": envelope.get("result")},
                output_json=envelope,
                node_states=ctx.node_states,
            )

    async def _persist_runtime_interrupts(self, ctx: _RunContext, lg_interrupts: Sequence[Any]) -> None:
        existing = await self._storage.list_interrupts(run_id=ctx.run_id)
        known_lg: dict[str, dict[str, Any]] = {}
        for item in existing:
            payload = item.get("payload")
            if isinstance(payload, Mapping) and item.get("status") in ("pending", "resuming") and payload.get("langgraph_interrupt_id"):
                known_lg[str(payload["langgraph_interrupt_id"])] = item
        first_platform_id: str | None = None
        role = str(ctx.ir.get("interrupt_approver_role") or "finance_lead")
        for item in lg_interrupts:
            lg_id = str(getattr(item, "id", "") or "")
            if lg_id in known_lg:
                first_platform_id = first_platform_id or str(known_lg[lg_id]["interrupt_id"])
                continue
            interrupt_id = await self._create_runtime_interrupt(ctx, item, lg_id, role)
            first_platform_id = first_platform_id or interrupt_id
        if first_platform_id is None:
            pending = await self._storage.list_interrupts(status="pending", run_id=ctx.run_id)
            first_platform_id = str(pending[0]["interrupt_id"]) if pending else None
        await self._storage.update_run(ctx.run_id, status="interrupted", node_states=ctx.node_states, interrupt_id=first_platform_id)

    async def _create_runtime_interrupt(self, ctx: _RunContext, item: object, lg_id: str, role: str) -> str:
        raw_value = _json_safe(getattr(item, "value", None))
        action_requests = raw_value.get("action_requests") if isinstance(raw_value, dict) else None
        is_hitl = isinstance(action_requests, list)
        action_names = [str(a.get("name")) for a in action_requests if isinstance(a, Mapping) and a.get("name")] if is_hitl else []
        title = ", ".join(action_names) if action_names else "子代理工具审批" if is_hitl else "动态工作流运行中审批"
        sub_type, sub_id = self._active_subagent_identity(ctx)
        node_id = ctx.current_phase or "workflow_runner"
        review_configs = raw_value.get("review_configs") if isinstance(raw_value, dict) else None
        payload = {
            "approval_kind": "interrupt",
            "langgraph_interrupt_id": lg_id,
            "is_hitl": is_hitl,
            "action_requests": action_requests or [],
            "review_configs": review_configs if isinstance(review_configs, list) else [],
            "raw_value": raw_value,
            "subagent_type": sub_type,
            "subagent_id": sub_id,
            "asset_name": ctx.ir.get("asset_name"),
            "asset_version": ctx.ir.get("asset_version"),
        }
        interrupt_id = str(uuid.uuid4())
        record = {
            "interrupt_id": interrupt_id,
            "run_id": ctx.run_id,
            "node_id": node_id,
            "title": title,
            "approver_role": role,
            "payload": payload,
            "status": "pending",
            "created_at": utc_now_iso(),
        }
        await self._storage.create_interrupt(record)
        await self._dynamic_store.link_interrupt(interrupt_id, ctx.run_id, langgraph_interrupt_id=lg_id, approval_kind="interrupt")
        await self._publish(
            ctx.run_id,
            "interrupt",
            {"interrupt_id": interrupt_id, "node_id": node_id, "title": title, "approver_role": role, "payload": payload},
        )
        return interrupt_id

    @staticmethod
    def _active_subagent_identity(ctx: _RunContext) -> tuple[str | None, str | None]:
        active = list(ctx.active_subagents.items())
        if len(active) == 1:
            return active[0][1].get("subagent_type"), active[0][0]
        return None, None

    async def resume_run(
        self,
        run_id: str,
        interrupt_id: str,
        *,
        decision: str,
        comment: str = "",
        request_id: str | None = None,
        actor_id: str | None = None,
    ) -> dict[str, Any]:
        """Resume launch approval or subagent interrupt atomically once per claim."""
        if decision not in ("approve", "reject"):
            msg = "审批 decision 必须是 approve 或 reject"
            raise ValueError(msg)
        run = await self._storage.get_run(run_id)
        if run is not None:
            ir_snapshot = run.get("ir_snapshot") or {}
            if not (isinstance(ir_snapshot, Mapping) and ir_snapshot.get("kind") == "dynamic"):
                return await super().resume_run(
                    run_id,
                    interrupt_id,
                    decision=decision,
                    comment=comment,
                    request_id=request_id,
                    actor_id=actor_id,
                )
        async with await self._run_lock(run_id):
            run = await self._storage.get_run(run_id)
            record = await self._storage.get_interrupt(interrupt_id)
            if run is None or record is None or record.get("run_id") != run_id:
                raise KeyError(interrupt_id)
            rec_payload = record.get("payload") or {}
            if isinstance(rec_payload, Mapping) and rec_payload.get("approval_kind") != "workflow_launch" and record.get("status") == "pending":
                # Validate HITL decision count and allowed_decisions before consuming interrupt.
                _build_runtime_resume_value(rec_payload, decision, comment)
            claimed, should_invoke = await self._storage.claim_interrupt(
                interrupt_id,
                decision=decision,
                comment=comment,
                request_id=request_id,
                lease_seconds=self._resume_lease_seconds,
            )
            if not should_invoke:
                detail = await self.build_detail_payload(run)
                detail["idempotent"] = True
                detail["interrupt"] = claimed
                return detail
            if run.get("status") not in RESUMABLE_STATUSES or run_id in self._cancelled_runs:
                await self._storage.release_interrupt(interrupt_id, error="run 不在 interrupted 状态")
                msg = f"运行记录当前状态为 {run.get('status')}, 不能从审批恢复"
                raise InterruptConflictError(msg)

        payload = record.get("payload") or {}
        kind = payload.get("approval_kind") if isinstance(payload, Mapping) else None
        if kind == "workflow_launch":
            return await self._resume_launch(run, interrupt_id, decision, comment, actor_id)
        return await self._resume_runtime_interrupt(run, record, interrupt_id, decision, comment, actor_id)

    async def _resume_launch(self, run: dict[str, Any], interrupt_id: str, decision: str, comment: str, actor_id: str | None) -> dict[str, Any]:
        run_id = str(run["run_id"])
        ctx = await self._load_context(run)
        await self._storage.complete_interrupt(interrupt_id, decision=decision, comment=comment, resolved_by=actor_id)
        if decision == "reject":
            reason = f"启动审批已驳回:{comment or '审批人拒绝启动'}"
            await self._storage.cancel_pending_interrupts(run_id)
            await self._mark_cancelled_once(run_id, ctx.node_states, reason)
            return await self.build_detail_payload((await self._storage.get_run(run_id)) or run)

        await self._storage.update_run(run_id, status="running", node_states=ctx.node_states)
        resume_data = {
            "interrupt_id": interrupt_id,
            "node_id": "workflow_launch",
            "decision": decision,
            "comment": comment,
            "approval_kind": "workflow_launch",
        }
        await self._publish(run_id, "run.resumed", resume_data)
        await self._execute_dynamic(ctx, _initial_state(ctx, self._subagent_names))
        return await self.build_detail_payload((await self._storage.get_run(run_id)) or run)

    async def _resume_runtime_interrupt(
        self,
        run: dict[str, Any],
        record: dict[str, Any],
        interrupt_id: str,
        decision: str,
        comment: str,
        actor_id: str | None,
    ) -> dict[str, Any]:
        run_id = str(run["run_id"])
        ctx = await self._load_context(run)
        payload = dict(record.get("payload") or {})
        lg_id = payload.get("langgraph_interrupt_id")
        if not lg_id:
            await self._storage.release_interrupt(interrupt_id, error="缺少 langgraph_interrupt_id")
            msg = "运行中审批缺少 langgraph_interrupt_id, 无法恢复"
            raise ValueError(msg)
        resume_value = _build_runtime_resume_value(payload, decision, comment)
        await self._storage.update_run(run_id, status="running", node_states=ctx.node_states)
        await self._publish(
            run_id,
            "run.resumed",
            {
                "interrupt_id": interrupt_id,
                "node_id": record.get("node_id"),
                "decision": decision,
                "comment": comment,
                "approval_kind": "interrupt",
            },
        )
        try:
            # Same-thread HITL resume sets `skip_task_cache=True` and replays via
            # LangGraph subgraph checkpoints (`dynamic_task_cache` remains an
            # audit/cache-interface record, not the resume-skip mechanism).
            snapshot = await self._drive_graph(
                ctx,
                Command(update={"skip_task_cache": True}, resume={str(lg_id): resume_value}),
            )
        except (_GraphCancelledError, asyncio.CancelledError):
            return await self._resume_cancelled_result(run_id, ctx.node_states)
        except Exception as exc:  # noqa: BLE001 - post-consume boundary fails run once without retry
            if run_id in self._cancelled_runs:
                return await self._resume_cancelled_result(run_id, ctx.node_states)
            # Graph already began consuming resume: never release back to pending for replay.
            logger.warning("dynamic resume consumed interrupt %s then failed: %s", interrupt_id, exc)
            await self._storage.complete_interrupt(
                interrupt_id,
                decision=decision,
                comment=f"{comment}\n[resume-consumed-error] {exc}"[:1500],
                resolved_by=actor_id,
            )
            await self._storage.cancel_pending_interrupts(run_id)
            await self._mark_dynamic_failed(ctx, f"子代理中断恢复执行失败 (中断已消费, 不回滚重试): {exc}")
            return await self.build_detail_payload((await self._storage.get_run(run_id)) or run)

        if run_id in self._cancelled_runs:
            return await self._resume_cancelled_result(run_id, ctx.node_states)
        await self._storage.complete_interrupt(interrupt_id, decision=decision, comment=comment, resolved_by=actor_id)
        await self._process_snapshot(ctx, snapshot)
        return await self.build_detail_payload((await self._storage.get_run(run_id)) or run)

    def run_detail_payload(self, run: dict[str, Any]) -> dict[str, Any]:
        """Extend base run detail with lineage, asset pin, subagents, and cost."""
        payload = super().run_detail_payload(run)
        run_id = str(run["run_id"])
        meta = self._meta_cache.get(run_id)
        ctx = self._contexts.get(run_id)
        payload["kind"] = "dynamic"
        payload["parent_run_id"] = meta.get("parent_run_id") if meta else None
        payload["root_run_id"] = meta.get("root_run_id") if meta else run_id
        payload["asset_name"] = meta.get("asset_name") if meta else run.get("workflow_id")
        payload["asset_version"] = meta.get("asset_version") if meta else run.get("version")
        payload["asset_sha256"] = meta.get("asset_sha256") if meta else run.get("ir_sha256")
        payload["cost_usd"] = meta.get("cost_usd", 0.0) if meta else 0.0
        payload["total_tokens"] = meta.get("total_tokens", 0) if meta else 0
        if ctx is not None and ctx.subagent_order:
            payload["subagents"] = self._subagent_list(ctx)
        else:
            payload["subagents"] = copy.deepcopy(meta.get("subagents") or []) if meta else []
        return payload

    async def build_detail_payload(self, run: Mapping[str, Any]) -> dict[str, Any]:
        """Async run detail that refreshes persisted dynamic metadata first."""
        meta = await self._dynamic_store.get_run_meta(str(run["run_id"]))
        if meta is not None:
            self._meta_cache[str(run["run_id"])] = meta
        return self.run_detail_payload(dict(run))

    async def stream_dynamic_events(self, run_id: str, *, after_seq: int = 0) -> AsyncIterator[dict[str, Any] | None]:
        """Delegate to inherited SSE fan-out with a named helper for typing."""
        async for item in self.stream_events(run_id, after_seq=after_seq):
            yield item


def _initial_state(ctx: _RunContext, registered_names: Sequence[str]) -> dict[str, Any]:
    roster = set(ctx.ir.get("roster") or [])
    allowed = sorted(roster & set(registered_names)) if roster else sorted(registered_names)
    return {
        "messages": [HumanMessage(content=f"Run dynamic workflow {ctx.ir.get('asset_name')}")],
        "script": ctx.ir["script"],
        "workflow_name": ctx.ir.get("asset_name"),
        "inputs": ctx.input_data,
        "budget": ctx.ir.get("budget"),
        "approved": True,
        "allowed_subagents": allowed,
        "skip_task_cache": False,
    }


def _build_runtime_resume_value(payload: Mapping[str, Any], decision: str, comment: str) -> dict[str, Any]:
    """Build HITL `decisions` matching `action_requests` length and `allowed_decisions`."""
    actions = payload.get("action_requests")
    if not (payload.get("is_hitl") or isinstance(actions, list)):
        return {"decision": decision, "comment": comment}
    action_list = list(actions) if isinstance(actions, list) else []
    if not action_list:
        msg = "HITL 审批载荷缺少非空 action_requests, 无法生成等长 decisions"
        raise ValueError(msg)
    raw = payload.get("raw_value")
    raw_configs = raw.get("review_configs") if isinstance(raw, Mapping) else None
    top_configs = payload.get("review_configs")
    review_configs = top_configs if isinstance(top_configs, list) and top_configs else raw_configs
    for candidate in (top_configs, raw_configs):
        if isinstance(candidate, list) and candidate and len(candidate) != len(action_list):
            msg = f"review_configs 数量 ({len(candidate)}) 与 action_requests 数量 ({len(action_list)}) 不一致"
            raise ValueError(msg)
    if isinstance(review_configs, list) and review_configs and len(review_configs) != len(action_list):
        msg = f"review_configs 数量 ({len(review_configs)}) 与 action_requests 数量 ({len(action_list)}) 不一致"
        raise ValueError(msg)
    decisions: list[dict[str, Any]] = []
    for idx, _action in enumerate(action_list):
        allowed = None
        if isinstance(review_configs, list) and idx < len(review_configs) and isinstance(review_configs[idx], Mapping):
            allowed = review_configs[idx].get("allowed_decisions")
        if isinstance(allowed, (list, tuple)) and decision not in allowed:
            msg = f"第 {idx + 1} 个审批工具不允许 decision={decision} (allowed_decisions={list(allowed)})"
            raise ValueError(msg)
        item: dict[str, Any] = {"type": "approve"} if decision == "approve" else {"type": "reject", "message": comment or "Rejected by approver"}
        decisions.append(item)
    return {"decisions": decisions}


def _phase_todo_status(outcome: str, call_status: str) -> str:
    """Map phase outcome and subagent call status onto a concise todo status label."""
    if outcome == "cancelled":
        return "cancelled"
    if outcome == "success":
        return "completed"
    return "failed" if call_status in ("error", "complete") else "pending"


def _json_safe(value: object) -> object:
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        return str(value)
