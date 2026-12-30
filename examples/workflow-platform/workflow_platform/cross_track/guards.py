"""05 loop/budget guardrails and 01 phase playbook middleware for subagents.

Design conclusions (cross-track integration, Ticket 21):

- Why not `SceneMemoryMiddleware` directly on dynamic subagents:
  `SceneMemoryMiddleware` resolves a static `default_scene_id` (or state field)
  for a graph compiled once, and injects via a `playbook_context` state channel
  populated by its own state hooks. The platform compiles one shared
  `workflow_runner` graph and one shared subagent `SubAgent` spec list reused by
  every run and every phase. Phase is only known per run at execution time, and
  subagent state schemas do not declare `playbook_context`.
  `PhasePlaybookMiddleware` therefore subclasses `AgentMiddleware` directly,
  resolves `phase_scene_id(workflow_name, current_phase)` per model request
  (preferring a dispatch-time context snapshot over run-level current phase so
  concurrent subagents never see another phase's playbook), and injects through
  `request.override(system_message=...)` with configurable `playbook_format` and
  `injection_max_bytes` (default 4000). No subagent state channels are added.

- Nested `interrupt_on` under guards and memory middleware (verified by tests):
  HITL `GraphBubbleUp`/`GraphInterrupt` is never caught by `BudgetGuardMiddleware`
  or `PhasePlaybookMiddleware` (neither wraps `handler` in a swallowing except),
  and `ModelCallLimitMiddleware`/`ToolCallLimitMiddleware`/`NoProgressMiddleware`
  do not intercept HITL decisions (HITL is appended by `SubAgentMiddleware` after
  `spec["middleware"]`). So interrupts bubble as platform interrupts to the
  checkpointer. On approve, `sensitive_write` executes exactly once, prior `work`
  is not re-run, and `run_model_call_count` in checkpointed agent state is NOT
  reset on resume (no before_agent reset exists in the limit middleware). On
  reject, 0 sensitive write side effects occur. Call limits and token/cost
  budgets remain active and tightening after resume.

- Budget tightening: asset `budget`, run-request `budget`, and runner `budget`
  only tighten platform ceilings via `min` (`tighten_budget`). Token/cost keys
  (`max_total_tokens`, `max_cost_usd`) are stripped before `arun_workflow`
  (`quickjs_budget`) and enforced per run by `BudgetGuardMiddleware`, which
  raises `WorkflowBudgetExceededError` so the dynamic run ends `failed` with
  the budget reason visible and cumulative tokens/cost bounded.
"""

from __future__ import annotations

import asyncio
import math
import threading
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from langchain.agents.middleware import ModelCallLimitMiddleware, ToolCallLimitMiddleware
from langchain.agents.middleware.types import AgentMiddleware, ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, SystemMessage
from langchain_core.runnables.config import ensure_config

from workflow_platform.cross_track.retrieval import fetch_playbook_context, fetch_playbook_context_sync
from workflow_platform.cross_track.scene_ids import phase_scene_id

if TYPE_CHECKING:
    from deepagents import SceneMemoryStore
    from deepagents.middleware import NoProgressMiddleware

    from workflow_platform.limits import CallLimitConfig

PlaybookFormat = Literal["index", "sections"]

PLATFORM_BUDGET_CEILINGS: dict[str, float] = {
    "vm_timeout": 3.0,
    "max_tasks": 200,
    "max_wall_clock": 7200.0,
    "max_total_tokens": 500_000,
    "max_cost_usd": 50.0,
}
"""Platform ceilings for dynamic budgets; callers can only lower them."""

QUICKJS_BUDGET_KEYS = frozenset(
    {
        "max_tasks",
        "max_wall_clock",
        "max_result_chars",
        "max_stdout_chars",
        "max_subagent_concurrency",
        "vm_timeout",
    }
)
"""Exact budget keys accepted by `langchain_quickjs.arun_workflow`."""

_INT_BUDGET_KEYS = frozenset({"max_tasks", "max_total_tokens", "max_result_chars", "max_stdout_chars", "max_subagent_concurrency"})
_TIGHTENABLE_KEYS = ("vm_timeout", "max_tasks", "max_wall_clock", "max_total_tokens", "max_cost_usd")

CURRENT_RUN_PHASE: ContextVar[tuple[str, str] | None] = ContextVar("cross_track_current_run_phase", default=None)


class WorkflowBudgetExceededError(RuntimeError):
    """Raised when a dynamic run exceeds its token or cost budget."""


def _positive_number(key: str, value: object) -> float:
    """Validate a positive finite numeric budget value (rejecting bool)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0 or not math.isfinite(value):
        msg = f"预算参数 {key} 必须是大于 0 的有限数字, 收到 {value!r}"
        raise ValueError(msg)
    return float(value)


def _apply_budget_overrides(effective: dict[str, float], budget: Mapping[str, Any] | None) -> None:
    """Apply one budget mapping's numeric keys onto `effective` via `min`."""
    if not budget:
        return
    for key in _TIGHTENABLE_KEYS:
        if key in budget and budget[key] is not None:
            effective[key] = min(effective[key], _positive_number(key, budget[key]))
    for key, value in budget.items():
        if key in QUICKJS_BUDGET_KEYS and key not in _TIGHTENABLE_KEYS and value is not None:
            cap = _positive_number(key, value)
            effective[key] = min(effective[key], cap) if key in effective else cap


def tighten_budget(
    ceiling: Mapping[str, float] | None = None,
    *budgets: Mapping[str, Any] | None,
) -> dict[str, float | int]:
    """Merge budgets against platform ceilings using `min` (never widening).

    Args:
        ceiling: Optional operator platform ceiling overrides; still capped by
            `PLATFORM_BUDGET_CEILINGS` so an override cannot widen them.
        *budgets: Asset-level and/or run-request budget mappings to tighten.

    Returns:
        Effective budget dict containing core QuickJS keys plus
        `max_total_tokens` and `max_cost_usd` token/cost budgets.

    Raises:
        ValueError: If a provided budget value is non-positive or non-numeric.
    """
    effective: dict[str, float] = dict(PLATFORM_BUDGET_CEILINGS)
    _apply_budget_overrides(effective, ceiling)
    for budget in budgets:
        _apply_budget_overrides(effective, budget)
    result: dict[str, float | int] = {}
    for key, value in effective.items():
        result[key] = max(1, int(value)) if key in _INT_BUDGET_KEYS else value
    return result


def quickjs_budget(mixed: Mapping[str, Any] | None) -> dict[str, Any]:
    """Strip token/cost budget keys so `arun_workflow` receives valid keys only."""
    if not mixed:
        return {}
    result: dict[str, Any] = {}
    for key, value in mixed.items():
        if key not in QUICKJS_BUDGET_KEYS or value is None:
            continue
        result[key] = max(1, int(value)) if key in _INT_BUDGET_KEYS else float(value)
    return result


@dataclass
class _SubagentCall:
    """One subagent task dispatch observed during a run."""

    subagent_id: str
    subagent_type: str
    phase: str | None
    status: str


@dataclass
class RunTracker:
    """Per-run mutable state shared by phase playbook and budget middlewares."""

    thread_id: str
    run_id: str = ""
    workflow_name: str = ""
    current_phase: str | None = None
    phases_entered: list[str] = field(default_factory=list)
    token_limit: float | None = None
    cost_limit: float | None = None
    used_tokens: int = 0
    cost_usd: float = 0.0
    reserved_tokens: float = 0.0
    reserved_cost: float = 0.0
    sync_lock: threading.Lock = field(default_factory=threading.Lock)
    context_cache: dict[str, str] = field(default_factory=dict)
    injected_refs: dict[str, list[str]] = field(default_factory=dict)
    subagent_calls: dict[str, _SubagentCall] = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def task_dispatches(self) -> int:
        """Number of subagent dispatches started in this run."""
        return len(self.subagent_calls)

    @property
    def task_failures(self) -> int:
        """Number of subagent dispatches that ended in error."""
        return sum(1 for call in self.subagent_calls.values() if call.status == "error")


class RunTrackerRegistry:
    """Thread-safe registry of `RunTracker` instances keyed by graph thread_id."""

    def __init__(self) -> None:
        """Initialize an empty registry with a threading guard."""
        self._items: dict[str, RunTracker] = {}
        self._guard = threading.Lock()

    def register(
        self,
        thread_id: str,
        *,
        run_id: str = "",
        workflow_name: str = "",
        budget: Mapping[str, Any] | None = None,
    ) -> RunTracker:
        """Get or create a run tracker, tightening limits without resetting usage."""
        with self._guard:
            tracker = self._items.get(thread_id)
            if tracker is None:
                tracker = RunTracker(thread_id=thread_id)
                self._items[thread_id] = tracker
            if run_id:
                tracker.run_id = run_id
            if workflow_name:
                tracker.workflow_name = workflow_name
            if budget:
                self._tighten_tracker_limits(tracker, budget)
            return tracker

    @staticmethod
    def _tighten_tracker_limits(tracker: RunTracker, budget: Mapping[str, Any]) -> None:
        """Apply token/cost limits from `budget` onto tracker without resetting usage."""
        if budget.get("max_total_tokens") is not None:
            limit = float(budget["max_total_tokens"])
            tracker.token_limit = min(tracker.token_limit, limit) if tracker.token_limit is not None else limit
        if budget.get("max_cost_usd") is not None:
            cost_limit = float(budget["max_cost_usd"])
            tracker.cost_limit = min(tracker.cost_limit, cost_limit) if tracker.cost_limit is not None else cost_limit

    def get(self, thread_id: str | None) -> RunTracker | None:
        """Return the tracker for `thread_id` if registered."""
        if not thread_id:
            return None
        with self._guard:
            return self._items.get(thread_id)

    def note_phase(self, thread_id: str, phase: str, *, workflow_name: str = "") -> RunTracker:
        """Record entry into `phase` and bind it to the current context snapshot."""
        tracker = self.register(thread_id, workflow_name=workflow_name)
        with tracker.sync_lock:
            tracker.current_phase = phase
            if not tracker.phases_entered or tracker.phases_entered[-1] != phase:
                tracker.phases_entered.append(phase)
        CURRENT_RUN_PHASE.set((thread_id, phase))
        return tracker

    def note_custom_event(self, thread_id: str, event: Mapping[str, Any]) -> None:
        """Consume a `workflow_phase` custom stream event synchronously."""
        if event.get("type") == "workflow_phase" and event.get("phase"):
            phase = str(event["phase"])
            wf_name = str(event.get("workflow_name") or "")
            self.note_phase(thread_id, phase, workflow_name=wf_name)

    def note_subagent(self, thread_id: str, lifecycle: str, sub_id: str, sub_type: object) -> None:
        """Track subagent task start/complete/error for phase receipts."""
        tracker = self.register(thread_id)
        with tracker.sync_lock:
            existing = tracker.subagent_calls.get(sub_id)
            if lifecycle == "start" and existing is None:
                tracker.subagent_calls[sub_id] = _SubagentCall(
                    subagent_id=sub_id,
                    subagent_type=str(sub_type or "subagent"),
                    phase=tracker.current_phase,
                    status="running",
                )
            elif existing is not None and lifecycle in ("complete", "error"):
                existing.status = lifecycle

    def remove(self, thread_id: str | None) -> None:
        """Drop a completed run's tracker to prevent memory growth."""
        if not thread_id:
            return
        with self._guard:
            self._items.pop(thread_id, None)

    def clear(self) -> None:
        """Drop all registered trackers (used on manager shutdown)."""
        with self._guard:
            self._items.clear()


def _current_thread_id() -> str | None:
    """Resolve ambient LangGraph `thread_id` without requiring a runtime object."""
    try:
        config = ensure_config()
    except RuntimeError:
        return None
    conf = config.get("configurable")
    if isinstance(conf, Mapping):
        value = conf.get("thread_id")
        return str(value) if value else None
    return None


def _append_system_text(system_message: SystemMessage | None, text: str) -> SystemMessage:
    """Return a new `SystemMessage` with `text` appended as a text block."""
    block = {"type": "text", "text": text}
    if system_message is None:
        return SystemMessage(content=[block])
    content = system_message.content
    if isinstance(content, str):
        return SystemMessage(content=[{"type": "text", "text": content}, block])
    return SystemMessage(content=[*content, block])


class PhasePlaybookMiddleware(AgentMiddleware):
    """Inject the current phase's scene playbook into subagent system prompts."""

    def __init__(
        self,
        *,
        store: SceneMemoryStore,
        registry: RunTrackerRegistry,
        playbook_format: PlaybookFormat = "index",
        injection_max_bytes: int = 4000,
    ) -> None:
        """Bind scene store, per-run phase registry, and retrieval settings."""
        super().__init__()
        self._store = store
        self._registry = registry
        self._playbook_format = playbook_format
        self._injection_max_bytes = int(injection_max_bytes)

    def _scene_for(self, thread_id: str | None) -> tuple[str, RunTracker | None]:
        """Resolve `(scene_id, tracker)` for the current subagent model call.

        Prefers the dispatch-time phase recorded for this subagent tool call id
        (`lc_subagent_tool_call_id` metadata), so concurrent phases never leak
        playbooks across subagents. Falls back to context snapshot / current phase.
        """
        tracker = self._registry.get(thread_id)
        if tracker is None or not tracker.workflow_name or not thread_id:
            return "", tracker
        phase: str | None = None
        metadata = ensure_config().get("metadata")
        sub_call_id = metadata.get("lc_subagent_tool_call_id") if isinstance(metadata, Mapping) else None
        if isinstance(sub_call_id, str) and sub_call_id in tracker.subagent_calls:
            phase = tracker.subagent_calls[sub_call_id].phase
        if not phase:
            snapshot = CURRENT_RUN_PHASE.get()
            phase = snapshot[1] if snapshot is not None and snapshot[0] == thread_id else tracker.current_phase
        if not phase:
            return "", tracker
        return phase_scene_id(tracker.workflow_name, phase), tracker

    def _remember(self, scene_id: str, tracker: RunTracker, context: str, cited: list[str]) -> str:
        """Cache fetched context and cited IDs on the run tracker."""
        tracker.context_cache[scene_id] = context
        tracker.injected_refs[scene_id] = cited
        return context

    async def _context_for(self, thread_id: str | None) -> tuple[str, str]:
        """Return `(scene_id, context)` cached per run+scene."""
        scene_id, tracker = self._scene_for(thread_id)
        if not scene_id or tracker is None:
            return scene_id, ""
        cached = tracker.context_cache.get(scene_id)
        if cached is not None:
            return scene_id, cached
        context, cited = await fetch_playbook_context(
            self._store,
            scene_id,
            playbook_format=self._playbook_format,
            injection_max_bytes=self._injection_max_bytes,
        )
        return scene_id, self._remember(scene_id, tracker, context, cited)

    def _context_for_sync(self, thread_id: str | None) -> tuple[str, str]:
        """Synchronous counterpart of `_context_for`."""
        scene_id, tracker = self._scene_for(thread_id)
        if not scene_id or tracker is None:
            return scene_id, ""
        cached = tracker.context_cache.get(scene_id)
        if cached is not None:
            return scene_id, cached
        context, cited = fetch_playbook_context_sync(
            self._store,
            scene_id,
            playbook_format=self._playbook_format,
            injection_max_bytes=self._injection_max_bytes,
        )
        return scene_id, self._remember(scene_id, tracker, context, cited)

    @staticmethod
    def _override_with_context(request: ModelRequest, scene_id: str, context: str) -> ModelRequest:
        """Build an overridden model request carrying the playbook block."""
        block = f"## 当前阶段场景 Playbook (scene_id={scene_id})\n{context}"
        return request.override(system_message=_append_system_text(request.system_message, block))

    def wrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelResponse:
        """Inject matching phase playbook synchronously, then call handler."""
        scene_id, context = self._context_for_sync(_current_thread_id())
        if context:
            request = self._override_with_context(request, scene_id, context)
        return handler(request)

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        """Inject matching phase playbook into system message, then await handler."""
        scene_id, context = await self._context_for(_current_thread_id())
        if context:
            request = self._override_with_context(request, scene_id, context)
        return await handler(request)


class BudgetGuardMiddleware(AgentMiddleware):
    """Enforce run-scoped token/cost budgets with in-flight reservations.

    Pre-check and reservation happen atomically under the tracker lock so
    concurrent subagent model calls cannot all pass pre-check on stale usage and
    collectively overspend the run budget. Reservation is released on model
    failure (including `GraphBubbleUp`/cancellation) and settled with real usage
    on completion. `GraphBubbleUp` from `handler` is never swallowed.
    """

    def __init__(
        self,
        *,
        registry: RunTrackerRegistry,
        cost_per_1k_tokens: float = 0.002,
        pricing: Mapping[str, Mapping[str, float]] | None = None,
        reservation_tokens: float = 200.0,
    ) -> None:
        """Bind run tracker registry and token pricing parameters."""
        super().__init__()
        self._registry = registry
        self._cost_per_1k_tokens = float(cost_per_1k_tokens)
        self._pricing = {k: dict(v) for k, v in (pricing or {}).items()}
        self._reservation_tokens = float(reservation_tokens)

    def _response_usage(self, response: ModelResponse) -> tuple[int, float]:
        """Compute `(total_tokens, cost_usd)` for a model response."""
        tokens = 0
        cost = 0.0
        for msg in response.result:
            if not isinstance(msg, AIMessage):
                continue
            usage = msg.usage_metadata
            if usage:
                in_t = int(usage.get("input_tokens") or 0)
                out_t = int(usage.get("output_tokens") or 0)
                total = int(usage.get("total_tokens") or 0) or (in_t + out_t)
                tokens += total
                model_name = str((msg.response_metadata or {}).get("model_name") or "")
                rates = self._pricing.get(model_name)
                if rates is not None:
                    cost += in_t / 1000.0 * float(rates.get("input_per_1k", 0.0)) + out_t / 1000.0 * float(rates.get("output_per_1k", 0.0))
                else:
                    cost += total / 1000.0 * self._cost_per_1k_tokens
            else:
                text = msg.content if isinstance(msg.content, str) else str(msg.content)
                est = max(1, len(text) // 4)
                tokens += est
                cost += est / 1000.0 * self._cost_per_1k_tokens
        return tokens, cost

    @staticmethod
    def _check_limits(tracker: RunTracker) -> None:
        """Raise `WorkflowBudgetExceededError` if settled usage already exceeds limits."""
        if tracker.token_limit is not None and tracker.used_tokens >= tracker.token_limit:
            msg = f"预算超限 max_total_tokens exceeded: used_total_tokens={tracker.used_tokens} >= max_total_tokens={int(tracker.token_limit)}"
            raise WorkflowBudgetExceededError(msg)
        if tracker.cost_limit is not None and tracker.cost_usd >= tracker.cost_limit:
            msg = f"预算超限 max_cost_usd exceeded: cost_usd={tracker.cost_usd:.6f} >= max_cost_usd={tracker.cost_limit:.6f}"
            raise WorkflowBudgetExceededError(msg)

    def _check_projected_limits(self, tracker: RunTracker, reserve_tokens: float, reserve_cost: float) -> None:
        """Reject before model call when in-flight plus reserved usage would exceed limits."""
        projected_tokens = tracker.used_tokens + tracker.reserved_tokens + reserve_tokens
        projected_cost = tracker.cost_usd + tracker.reserved_cost + reserve_cost
        if tracker.token_limit is not None and projected_tokens > tracker.token_limit:
            msg = (
                "预算超限 max_total_tokens exceeded (in-flight reservation): "
                f"projected_tokens={int(projected_tokens)} > max_total_tokens={int(tracker.token_limit)}"
            )
            raise WorkflowBudgetExceededError(msg)
        if tracker.cost_limit is not None and projected_cost > tracker.cost_limit:
            msg = (
                f"预算超限 max_cost_usd exceeded (in-flight reservation): projected_cost={projected_cost:.6f} > max_cost_usd={tracker.cost_limit:.6f}"
            )
            raise WorkflowBudgetExceededError(msg)

    def _reserve_sync(self, tracker: RunTracker) -> tuple[float, float]:
        with tracker.sync_lock:
            self._check_limits(tracker)
            reserve_t = self._reservation_tokens
            reserve_c = reserve_t / 1000.0 * self._cost_per_1k_tokens
            self._check_projected_limits(tracker, reserve_t, reserve_c)
            tracker.reserved_tokens += reserve_t
            tracker.reserved_cost += reserve_c
        return reserve_t, reserve_c

    def _release_sync(self, tracker: RunTracker, reservation: tuple[float, float]) -> None:
        with tracker.sync_lock:
            tracker.reserved_tokens = max(0.0, tracker.reserved_tokens - reservation[0])
            tracker.reserved_cost = max(0.0, tracker.reserved_cost - reservation[1])

    def _settle_sync(self, tracker: RunTracker, reservation: tuple[float, float], response: ModelResponse) -> None:
        with tracker.sync_lock:
            tracker.reserved_tokens = max(0.0, tracker.reserved_tokens - reservation[0])
            tracker.reserved_cost = max(0.0, tracker.reserved_cost - reservation[1])
            tokens, cost = self._response_usage(response)
            tracker.used_tokens += tokens
            tracker.cost_usd += cost
            self._check_limits(tracker)

    async def _reserve_async(self, tracker: RunTracker) -> tuple[float, float]:
        async with tracker.lock:
            self._check_limits(tracker)
            reserve_t = self._reservation_tokens
            reserve_c = reserve_t / 1000.0 * self._cost_per_1k_tokens
            self._check_projected_limits(tracker, reserve_t, reserve_c)
            tracker.reserved_tokens += reserve_t
            tracker.reserved_cost += reserve_c
        return reserve_t, reserve_c

    async def _settle_async(self, tracker: RunTracker, reservation: tuple[float, float], response: ModelResponse | None) -> None:
        async with tracker.lock:
            tracker.reserved_tokens = max(0.0, tracker.reserved_tokens - reservation[0])
            tracker.reserved_cost = max(0.0, tracker.reserved_cost - reservation[1])
            if response is not None:
                tokens, cost = self._response_usage(response)
                tracker.used_tokens += tokens
                tracker.cost_usd += cost
                self._check_limits(tracker)

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        """Enforce pre/post model call budgets atomically; never catch `GraphBubbleUp`."""
        thread_id = _current_thread_id()
        tracker = self._registry.get(thread_id) if thread_id else None
        if tracker is None:
            return await handler(request)
        reservation = await self._reserve_async(tracker)
        response: ModelResponse | None = None
        try:
            response = await handler(request)
        finally:
            await self._settle_async(tracker, reservation, response)
        return response

    def wrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelResponse:
        """Synchronous budget guard for sync subagent invocations."""
        thread_id = _current_thread_id()
        tracker = self._registry.get(thread_id) if thread_id else None
        if tracker is None:
            return handler(request)
        reservation = self._reserve_sync(tracker)
        response: ModelResponse | None = None
        try:
            response = handler(request)
        finally:
            if response is not None:
                self._settle_sync(tracker, reservation, response)
            else:
                self._release_sync(tracker, reservation)
        return response


def validate_subagent_specs(subagents: Sequence[Mapping[str, Any]]) -> None:
    """Reject CompiledSubAgent `runnable` specs and conflicting `continue` limits.

    Raises:
        ValueError: If a spec is pre-compiled (`runnable` key), which bypasses
            `middleware` in `SubAgentMiddleware`, or carries a model/tool call
            limit middleware configured with `exit_behavior="continue"`.
    """
    for spec in subagents:
        if "runnable" in spec:
            msg = (
                f"子代理 {spec.get('name')!r} 使用了 CompiledSubAgent (`runnable`) 规格, 平台跨轨护栏不支持: "
                "SubAgentMiddleware 会忽略 CompiledSubAgent.middleware 并绕过限额中间件。请改用声明式 SubAgent "
                "(提供 name/description/model/tools 字段)。"
            )
            raise ValueError(msg)
        limit_names = {ModelCallLimitMiddleware.__name__, ToolCallLimitMiddleware.__name__}
        for mw in spec.get("middleware") or []:
            is_limit = isinstance(mw, (ModelCallLimitMiddleware, ToolCallLimitMiddleware)) or getattr(mw, "name", None) in limit_names
            if is_limit and getattr(mw, "exit_behavior", None) == "continue":
                msg = (
                    f"子代理 {spec.get('name')!r} 的中间件 {mw.name} 配置了 exit_behavior='continue', "
                    "会与平台 05 限额护栏冲突并放大循环, 平台要求 exit_behavior 为 'end' 或 'error'。"
                )
                raise ValueError(msg)


def runner_recursion_limit(guard_limits: CallLimitConfig) -> int:
    """Return bounded outer `workflow_runner` orchestration graph `recursion_limit`.

    This limit only bounds outer `workflow_runner` graph steps. Declarative
    `SubAgent` specs have no `recursion_limit` field and deepagents compiles child
    graphs bound with their own `recursion_limit` (9999), so child agents do NOT
    inherit `runner_recursion_limit`. Subagent model/tool loop steps are bounded
    by the injected `ModelCallLimitMiddleware`/`ToolCallLimitMiddleware` run limits.
    """
    per_model = 40
    return max(120, min(2000, int(guard_limits.model_run_limit) * per_model))


def apply_cross_track_subagent_guards(
    spec: Mapping[str, Any],
    *,
    guard_limits: CallLimitConfig,
    extra_middleware: Sequence[AgentMiddleware] = (),
    no_progress: NoProgressMiddleware | None = None,
) -> dict[str, Any]:
    """Return a subagent spec copy with platform guards placed ahead of user middleware.

    Platform call-limit middlewares come first and take precedence by name so a
    caller's same-name middleware cannot displace them. Conflicting `continue`
    exit behaviors and `runnable` (CompiledSubAgent) specs are rejected outright.

    Args:
        spec: Original subagent specification mapping.
        guard_limits: Call-limit configuration for model and tool runs.
        extra_middleware: Phase playbook and/or budget middleware instances.
        no_progress: Optional `NoProgressMiddleware` instance.

    Returns:
        New subagent spec dict safe to pass to `SubAgentMiddleware`.

    Raises:
        ValueError: On `runnable` specs or `exit_behavior="continue"` limit middlewares.
    """
    validate_subagent_specs([spec])
    result = dict(spec)
    candidates: list[AgentMiddleware[Any, Any]] = [*guard_limits.to_middleware(), *extra_middleware]
    if no_progress is not None:
        candidates.append(no_progress)
    merged: list[AgentMiddleware[Any, Any]] = []
    seen_names: set[str] = set()
    for middleware in [*candidates, *(spec.get("middleware") or [])]:
        if middleware.name not in seen_names:
            merged.append(middleware)
            seen_names.add(middleware.name)
    result["middleware"] = merged
    return result


__all__ = [
    "CURRENT_RUN_PHASE",
    "PLATFORM_BUDGET_CEILINGS",
    "QUICKJS_BUDGET_KEYS",
    "BudgetGuardMiddleware",
    "PhasePlaybookMiddleware",
    "PlaybookFormat",
    "RunTracker",
    "RunTrackerRegistry",
    "WorkflowBudgetExceededError",
    "apply_cross_track_subagent_guards",
    "quickjs_budget",
    "runner_recursion_limit",
    "tighten_budget",
    "validate_subagent_specs",
]
