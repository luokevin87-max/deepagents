"""Public kernel for executing validated dynamic workflow scripts in QuickJS.

!!! warning "Experimental"
    This module is an early, opt-in building block for dynamic workflows; its
    result envelope and budget options may evolve before stabilization.

Reuses the REPL slot's `task()` subagent bridge (`_repl._Slot` subclassed
inside this package) so `task({description, subagentType, responseSchema})`
keeps `responseSchema`, dispatch ordinals, `subagent` custom stream events,
and `GraphInterrupt` propagation without reimplementing them.

Isolation and governance:
- Runs in a fresh QuickJS context per invocation (`mode="call"` semantics),
  with PTC `tools` and `fs` never installed (`tools=None`, `fs=None`).
- Injects frozen `phase(title)`, `log(...)`, and `input` globals; disables
  `eval` and `Function` globals and runs scripts in strict mode.
- Enforces `phase()` titles and forward-only order, unregistered
  `subagentType` rejection, `max_tasks` dispatch budget, and `max_wall_clock`.
- Governance violations and interrupts are sticky in Python: JS `try/catch`
  cannot swallow them, and no new `task()` dispatches start after a violation.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, NotRequired, TypedDict

from langgraph.errors import GraphBubbleUp
from typing_extensions import override

from langchain_quickjs._repl import (
    _Slot,
    _SlotConfig,
)
from langchain_quickjs._subagent import find_subagent_task_tool
from langchain_quickjs._workflow_meta import (
    ALLOWED_GLOBALS,
    WorkflowMeta,
    WorkflowValidationError,
    parse_workflow_meta,
    validate_workflow_script,
)

__all__ = [
    "WORKFLOW_ALLOWED_GLOBALS",
    "WorkflowBudget",
    "WorkflowErrorInfo",
    "WorkflowMeta",
    "WorkflowResult",
    "WorkflowValidationError",
    "arun_workflow",
    "parse_workflow_meta",
    "run_workflow",
    "validate_workflow_script",
]

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

    from deepagents.backends.protocol import BackendProtocol
    from langchain_core.tools import BaseTool
    from langgraph.prebuilt import ToolRuntime

    from langchain_quickjs._ptc import PTCState
    from langchain_quickjs._repl import EvalOutcome, _PTCBindings

WORKFLOW_ALLOWED_GLOBALS = ALLOWED_GLOBALS
"""Re-export of the static global whitelist for prompt/draft tooling."""

_DEFAULT_MAX_TASKS = 200
_DEFAULT_MAX_WALL_CLOCK = 2 * 60 * 60.0
_DEFAULT_MAX_RESULT_CHARS = 40_000
_DEFAULT_MAX_STDOUT_CHARS = 40_000
_DEFAULT_MAX_CONCURRENCY = 32
_DEFAULT_VM_TIMEOUT = 30.0
_CLOSE_TIMEOUT_SECONDS = 5.0
_RESULT_TRUNCATED_SUFFIX = "… [workflow result truncated]"
_TASK_DESC_LINE_RE = re.compile(r"^- ([A-Za-z0-9][A-Za-z0-9_-]*): ", re.MULTILINE)

_SUBAGENT_REFUSAL_PREFIX = "We cannot invoke subagent "
_SUBAGENT_REFUSAL_MISSING = " because it does not exist"


class WorkflowBudget(TypedDict, total=False):
    """Resource budgets for one workflow run (plain dict for JSON friendliness)."""

    max_tasks: int
    """Maximum number of `task()` calls allowed in one run (default 200)."""

    max_wall_clock: float
    """Maximum wall-clock seconds for the whole run (default 7200 = 2h)."""

    max_result_chars: int
    """Maximum serialized result length before truncation (default 40,000)."""

    max_stdout_chars: int
    """Maximum captured `log`/`console` characters (default 40,000)."""

    max_subagent_concurrency: int
    """Maximum concurrent `task()` subagents (default 32)."""

    vm_timeout: float | None
    """QuickJS VM CPU budget in seconds per eval/await (default 30s)."""


_BUDGET_KEYS = frozenset(
    {
        "max_tasks",
        "max_wall_clock",
        "max_result_chars",
        "max_stdout_chars",
        "max_subagent_concurrency",
        "vm_timeout",
    }
)


@dataclass(frozen=True, slots=True)
class _BudgetConfig:
    """Validated, typed view over `WorkflowBudget`."""

    max_tasks: int = _DEFAULT_MAX_TASKS
    max_wall_clock: float = _DEFAULT_MAX_WALL_CLOCK
    max_result_chars: int = _DEFAULT_MAX_RESULT_CHARS
    max_stdout_chars: int = _DEFAULT_MAX_STDOUT_CHARS
    max_subagent_concurrency: int = _DEFAULT_MAX_CONCURRENCY
    vm_timeout: float | None = _DEFAULT_VM_TIMEOUT

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> _BudgetConfig:
        data = dict(raw or {})
        unknown = set(data) - _BUDGET_KEYS
        if unknown:
            msg = f"Unknown workflow budget keys: {sorted(unknown)}"
            raise ValueError(msg)
        cfg = cls(
            max_tasks=data.get("max_tasks", _DEFAULT_MAX_TASKS),
            max_wall_clock=float(data.get("max_wall_clock", _DEFAULT_MAX_WALL_CLOCK)),
            max_result_chars=data.get("max_result_chars", _DEFAULT_MAX_RESULT_CHARS),
            max_stdout_chars=data.get("max_stdout_chars", _DEFAULT_MAX_STDOUT_CHARS),
            max_subagent_concurrency=data.get(
                "max_subagent_concurrency", _DEFAULT_MAX_CONCURRENCY
            ),
            vm_timeout=data.get("vm_timeout", _DEFAULT_VM_TIMEOUT),
        )
        cfg._validate_positive()
        return cfg

    def _validate_positive(self) -> None:
        checks = {
            "max_tasks": self.max_tasks,
            "max_wall_clock": self.max_wall_clock,
            "max_result_chars": self.max_result_chars,
            "max_stdout_chars": self.max_stdout_chars,
            "max_subagent_concurrency": self.max_subagent_concurrency,
        }
        for name, value in checks.items():
            if isinstance(value, bool) or value <= 0:
                msg = f"Workflow budget `{name}` must be > 0, got {value!r}"
                raise ValueError(msg)
        if self.vm_timeout is not None and self.vm_timeout <= 0:
            msg = (
                "Workflow budget `vm_timeout` must be > 0 or None, "
                f"got {self.vm_timeout!r}"
            )
            raise ValueError(msg)


class WorkflowErrorInfo(TypedDict):
    """Structured error carried in a failed `WorkflowResult`."""

    type: str
    """Error category (e.g. `WorkflowValidationError`, `WorkflowPhaseError`)."""

    message: str
    """Human-readable error message."""

    rule: NotRequired[str]
    """Machine-readable rule name when raised by a static check."""

    line: NotRequired[int]
    """1-based source line for static validation errors."""

    expected: NotRequired[Any]
    """Expected values (such as allowed phases or subagent names), when applicable."""


class WorkflowResult(TypedDict):
    """Outcome envelope of a workflow run."""

    result: Any
    """JSON-compatible return value of the script (`None` on error)."""

    phases: list[str]
    """Phases entered via `phase()`, in forward order (repeats not double-counted)."""

    cost: float | None
    """Cost in USD when bridged by the caller (always `None` in the base kernel)."""

    error: WorkflowErrorInfo | None
    """Structured error details, or `None` when `outcome == "success"`."""

    outcome: Literal["success", "error"]
    """Overall run outcome."""

    task_count: int
    """Number of real subagent dispatches started (`0` for `dry_run=True`)."""

    duration_ms: int
    """Wall-clock duration of the run in milliseconds."""

    workflow_name: str | None
    """Workflow name from `meta.name` when available."""

    result_truncated: bool
    """Whether the script return value was truncated to `max_result_chars`."""

    stdout: str
    """Captured `log`/`console` output."""


class _GovernanceError(Exception):
    """Sticky workflow governance violation that JS try/catch cannot suppress."""

    error_type = "WorkflowGovernanceError"

    def __init__(self, message: str, *, rule: str, expected: object = None) -> None:
        super().__init__(message)
        self.rule = rule
        self.expected = expected


class _PhaseViolationError(_GovernanceError):
    error_type = "WorkflowPhaseError"


class _TaskBudgetError(_GovernanceError):
    error_type = "WorkflowTaskBudgetError"


class _SubagentRosterError(_GovernanceError):
    error_type = "WorkflowSubagentError"


def _emit_custom_event(runtime: Any, event: dict[str, Any]) -> None:
    writer = getattr(runtime, "stream_writer", None) if runtime is not None else None
    if writer is None:
        return
    with suppress(Exception):
        writer(event)


_DEEP_FREEZE_TEMPLATE = """
function() {
  function walk(o) {
    if (o && typeof o === 'object' && !Object.isFrozen(o)) {
      Object.keys(o).forEach(function(k) { walk(o[k]); });
      Object.freeze(o);
    }
    return o;
  }
  return walk(JSON.parse(__WF_INPUT_JSON__));
}
"""


def _deep_freeze_js(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, default=str)
    quoted = json.dumps(raw)
    body = _DEEP_FREEZE_TEMPLATE.strip().replace("__WF_INPUT_JSON__", quoted)
    return f"({body})()"


class _WorkflowSlot(_Slot):
    """Dedicated QuickJS slot for one workflow run.

    Overrides context preparation (no PTC tools or fs ever bound) and the
    internal task dispatch hook so `phase()`, budgets, roster checks, and
    `dry_run` run on the exact same `task()` bridge used by `js_eval`.
    """

    def __init__(
        self,
        name: str,
        config: _SlotConfig,
        *,
        phases: list[str],
        workflow_name: str,
        budget: _BudgetConfig,
        allowed_subagents: Collection[str] | None,
        dry_run: bool,
        inputs: Any,
    ) -> None:
        super().__init__(name, config)
        self._wf_phases_declared = list(phases)
        self._wf_phase_map = {title: idx for idx, title in enumerate(phases)}
        self._wf_name = workflow_name
        self._wf_budget = budget
        self._wf_allowed_subagents = (
            None if allowed_subagents is None else frozenset(allowed_subagents)
        )
        self._wf_dry_run = dry_run
        self._wf_inputs = inputs
        self._wf_phases_entered: list[str] = []
        self._wf_max_phase_idx = -1
        self._wf_task_calls = 0
        self._wf_dispatches = 0
        self._wf_fatal: BaseException | None = None
        self._wf_roster_cache: frozenset[str] | None = None

    @property
    def phases_entered(self) -> list[str]:
        """Return the list of phases entered so far, in order."""
        return list(self._wf_phases_entered)

    @property
    def task_calls(self) -> int:
        """Return the number of `task()` invocations attempted from JS."""
        return self._wf_task_calls

    @property
    def dispatch_count(self) -> int:
        """Return the number of real subagent dispatches started."""
        return self._wf_dispatches

    @property
    def fatal_error(self) -> BaseException | None:
        """Return any sticky governance or interrupt error recorded on this slot."""
        return self._wf_fatal

    def _set_fatal(self, exc: _GovernanceError) -> None:
        if self._wf_fatal is None:
            self._wf_fatal = exc

    def _enter_phase(self, title: Any) -> None:
        if self._wf_fatal is not None:
            raise self._wf_fatal
        if not isinstance(title, str) or title not in self._wf_phase_map:
            exc = _PhaseViolationError(
                f"phase({title!r}) is not declared in meta.phases "
                f"{self._wf_phases_declared}",
                rule="phase_undeclared",
                expected=list(self._wf_phases_declared),
            )
            self._set_fatal(exc)
            raise exc
        idx = self._wf_phase_map[title]
        if idx < self._wf_max_phase_idx:
            exc = _PhaseViolationError(
                f"phase({title!r}) cannot go backward from index "
                f"{self._wf_max_phase_idx} to {idx}",
                rule="phase_order",
                expected=list(self._wf_phases_declared),
            )
            self._set_fatal(exc)
            raise exc
        if idx == self._wf_max_phase_idx:
            return
        self._wf_max_phase_idx = idx
        self._wf_phases_entered.append(title)
        outer_runtime = (
            self._ptc_state.outer_runtime if self._ptc_state is not None else None
        )
        _emit_custom_event(
            outer_runtime,
            {
                "type": "workflow_phase",
                "workflow_name": self._wf_name,
                "phase": title,
                "index": idx,
                "total_phases": len(self._wf_phases_declared),
            },
        )

    @override
    async def _aprepare_for_eval(
        self,
        tools: Sequence[BaseTool] | _PTCBindings | None,
        fs: BackendProtocol | None,
    ) -> None:
        # Never bind PTC tools or fs in workflows, regardless of caller arguments.
        await super()._aprepare_for_eval(None, None)
        ctx = self._require_context()
        ctx.register("__wf_phase", self._enter_phase)
        bootstrap = (
            "globalThis.console = Object.freeze(globalThis.console);"
            "Object.defineProperty(globalThis, 'phase', {"
            " value: Object.freeze(function phase(title) { __wf_phase(title); }),"
            " writable: false, configurable: false"
            "});"
            "Object.defineProperty(globalThis, 'log', {"
            " value: Object.freeze(function log(...args) { console.log(...args); }),"
            " writable: false, configurable: false"
            "});"
            "Object.defineProperty(globalThis, 'input', {"
            f" value: {_deep_freeze_js(self._wf_inputs)},"
            " writable: false, configurable: false"
            "});"
            "Object.defineProperty(globalThis, 'eval', {"
            " value: undefined, writable: false, configurable: false"
            "});"
            "Object.defineProperty(globalThis, 'Function', {"
            " value: undefined, writable: false, configurable: false"
            "}); undefined"
        )
        ctx.eval(bootstrap)

    def _resolve_allowed_roster(self, state: PTCState) -> frozenset[str] | None:
        if self._wf_allowed_subagents is not None:
            return self._wf_allowed_subagents
        if self._wf_roster_cache is not None:
            return self._wf_roster_cache
        runtime = state.outer_runtime
        task_tool = find_subagent_task_tool(getattr(runtime, "tools", ()) or ())
        if task_tool is None:
            return None
        names = _TASK_DESC_LINE_RE.findall(getattr(task_tool, "description", "") or "")
        self._wf_roster_cache = frozenset(names) if names else None
        return self._wf_roster_cache

    @override
    async def _ainvoke_task_on_outer_loop(
        self,
        payload: dict[str, Any],
        *,
        state: PTCState,
        dispatch_ordinal: int,
    ) -> Any:
        if self._wf_fatal is not None:
            raise self._wf_fatal
        self._wf_task_calls += 1
        if self._wf_task_calls > self._wf_budget.max_tasks:
            exc = _TaskBudgetError(
                f"Workflow exceeded max_tasks budget of {self._wf_budget.max_tasks}",
                rule="max_tasks",
                expected=self._wf_budget.max_tasks,
            )
            self._set_fatal(exc)
            raise exc

        subagent_type = payload.get("subagentType")
        allowed = self._resolve_allowed_roster(state)
        if allowed is not None and subagent_type not in allowed:
            exc = _SubagentRosterError(
                f"subagentType {subagent_type!r} is not registered; "
                f"allowed: {sorted(allowed)}",
                rule="unregistered_subagent",
                expected=sorted(allowed),
            )
            self._set_fatal(exc)
            raise exc

        if self._wf_dry_run:
            return {"ok": True}

        self._wf_dispatches += 1
        try:
            result = await super()._ainvoke_task_on_outer_loop(
                payload, state=state, dispatch_ordinal=dispatch_ordinal
            )
        except GraphBubbleUp as exc:
            self._wf_fatal = exc
            raise
        if (
            isinstance(result, str)
            and result.startswith(_SUBAGENT_REFUSAL_PREFIX)
            and _SUBAGENT_REFUSAL_MISSING in result
        ):
            exc = _SubagentRosterError(
                result,
                rule="unregistered_subagent",
            )
            self._set_fatal(exc)
            raise exc
        return result


def _wrap_script(script: str) -> str:
    # eval_handle_async runs in script-mode top-level-await; a single async IIFE
    # enables top-level `return` inside the script while JSON.stringify yields
    # a lossless string result. Keeping `const meta` inside the IIFE scopes it
    # locally without touching runtime const transforms.
    return f'JSON.stringify(await (async () => {{\n"use strict";\n{script}\n}})())'


def _error_envelope(
    *,
    name: str | None,
    start: float,
    error: WorkflowErrorInfo,
    phases: list[str] | None = None,
    task_count: int = 0,
    stdout: str = "",
) -> WorkflowResult:
    return {
        "result": None,
        "phases": list(phases or []),
        "cost": None,
        "error": error,
        "outcome": "error",
        "task_count": task_count,
        "duration_ms": int((time.monotonic() - start) * 1000),
        "workflow_name": name,
        "result_truncated": False,
        "stdout": stdout,
    }


def _validation_error_envelope(exc: Exception, *, start: float) -> WorkflowResult:
    info: WorkflowErrorInfo
    if isinstance(exc, WorkflowValidationError):
        info = {
            "type": type(exc).__name__,
            "message": str(exc),
            "rule": exc.rule,
            "line": exc.line,
        }
        if exc.expected is not None:
            info["expected"] = exc.expected
    else:
        info = {"type": type(exc).__name__, "message": str(exc)}
    return _error_envelope(name=None, start=start, error=info)


def _exception_to_error_info(exc: Exception) -> WorkflowErrorInfo:
    if isinstance(exc, _GovernanceError):
        info: WorkflowErrorInfo = {
            "type": exc.error_type,
            "message": str(exc),
            "rule": exc.rule,
        }
        if exc.expected is not None:
            info["expected"] = exc.expected
        return info
    return {"type": type(exc).__name__, "message": str(exc)}


def _parse_return_value(outcome: EvalOutcome, max_chars: int) -> tuple[Any, bool]:
    raw = outcome.result
    if raw is None or raw == "undefined":
        return None, False
    if len(raw) > max_chars:
        return raw[:max_chars] + _RESULT_TRUNCATED_SUFFIX, True
    try:
        return json.loads(raw), False
    except json.JSONDecodeError:
        return raw, False


async def _close_slot_quietly(slot: _Slot) -> None:
    with suppress(Exception, asyncio.CancelledError):
        task = asyncio.create_task(slot.aclose())
        await asyncio.wait_for(asyncio.shield(task), timeout=_CLOSE_TIMEOUT_SECONDS)


def _prepare_validated(
    script: str,
    budget: Mapping[str, Any] | WorkflowBudget | None,
    expected_name: str | None,
    allowed_subagents: Collection[str] | None,
) -> tuple[WorkflowMeta, _BudgetConfig]:
    meta = validate_workflow_script(
        script, expected_name=expected_name, allowed_subagents=allowed_subagents
    )
    cfg = _BudgetConfig.from_mapping(budget)
    return meta, cfg


def _make_slot(
    meta: WorkflowMeta,
    cfg: _BudgetConfig,
    *,
    allowed_subagents: Collection[str] | None,
    dry_run: bool,
    inputs: Any,
) -> _WorkflowSlot:
    slot_cfg = _SlotConfig(
        timeout=cfg.vm_timeout,
        max_stdout_chars=cfg.max_stdout_chars,
        max_ptc_calls=None,
        subagents_enabled=True,
        max_subagent_concurrency=cfg.max_subagent_concurrency,
    )
    return _WorkflowSlot(
        f"workflow-{uuid.uuid4().hex[:12]}",
        slot_cfg,
        phases=meta["phases"],
        workflow_name=meta["name"],
        budget=cfg,
        allowed_subagents=allowed_subagents,
        dry_run=dry_run,
        inputs=inputs,
    )


def _result_from_outcome(
    outcome: EvalOutcome,
    slot: _WorkflowSlot,
    cfg: _BudgetConfig,
    meta: WorkflowMeta,
    start: float,
) -> WorkflowResult:
    fatal = slot.fatal_error
    if isinstance(fatal, GraphBubbleUp):
        raise fatal
    if isinstance(fatal, Exception):
        return _error_envelope(
            name=meta["name"],
            start=start,
            error=_exception_to_error_info(fatal),
            phases=slot.phases_entered,
            task_count=slot.dispatch_count,
            stdout=outcome.stdout,
        )
    if outcome.error_type is not None:
        return _error_envelope(
            name=meta["name"],
            start=start,
            error={"type": outcome.error_type, "message": outcome.error_message},
            phases=slot.phases_entered,
            task_count=slot.dispatch_count,
            stdout=outcome.stdout,
        )
    value, truncated = _parse_return_value(outcome, cfg.max_result_chars)
    return {
        "result": value,
        "phases": slot.phases_entered,
        "cost": None,
        "error": None,
        "outcome": "success",
        "task_count": slot.dispatch_count,
        "duration_ms": int((time.monotonic() - start) * 1000),
        "workflow_name": meta["name"],
        "result_truncated": truncated,
        "stdout": outcome.stdout,
    }


async def arun_workflow(
    script: str,
    runtime: ToolRuntime | None = None,
    budget: Mapping[str, Any] | WorkflowBudget | None = None,
    *,
    expected_name: str | None = None,
    allowed_subagents: Collection[str] | None = None,
    inputs: Any = None,
    dry_run: bool = False,
) -> WorkflowResult:
    """Validate and execute a workflow script asynchronously.

    !!! warning "Experimental"
        Opt-in workflow API; see module documentation.

    Must be called from within an asyncio event loop (subagent `task()` runs
    on this loop, matching `CodeInterpreterMiddleware`'s async `js_eval`).

    Args:
        script: JavaScript source starting with `const meta = { name, phases }`.
        runtime: Active `ToolRuntime` of the enclosing tool call. Required for
            real `task()` dispatches (not required for `dry_run=True`).
        budget: Optional `WorkflowBudget` dict overrides (e.g. `max_tasks`,
            `max_wall_clock`).
        expected_name: Optional filename stem that `meta.name` must match.
        allowed_subagents: Optional allowed `subagentType` roster. When
            omitted, best-effort extraction from the `task` tool description
            plus refusal detection is used.
        inputs: JSON-serializable value exposed to the script as frozen
            global `input` (defaults to `null` in JS).
        dry_run: When `True`, `task()` returns `{ok: true}` without dispatching
            subagents or incurring model cost, while `phase()`, budget, and
            subagent-roster checks still run.

    Returns:
        A `WorkflowResult` dict with `result`, `phases`, `cost`, `error`,
        `outcome`, `task_count`, `duration_ms`, `workflow_name`,
        `result_truncated`, and `stdout`.

    Raises:
        GraphBubbleUp: Propagated unchanged so interrupts bubble up to
            LangGraph, never swallowed into a string result.
        asyncio.CancelledError: Propagated on caller cancellation.
    """
    start = time.monotonic()
    try:
        meta, cfg = _prepare_validated(script, budget, expected_name, allowed_subagents)
        # Validate that inputs can round-trip through JSON before spawning a worker.
        json.loads(json.dumps(inputs, ensure_ascii=False, default=str))
    except (ValueError, TypeError) as exc:
        return _validation_error_envelope(exc, start=start)

    slot = _make_slot(
        meta,
        cfg,
        allowed_subagents=allowed_subagents,
        dry_run=dry_run,
        inputs=inputs,
    )
    outer_loop = asyncio.get_running_loop()
    code = _wrap_script(script)
    try:
        outcome = await asyncio.wait_for(
            slot.eval_async(
                code,
                outer_runtime=runtime,
                tools=None,
                outer_loop=outer_loop,
                fs=None,
                close_context_after=True,
            ),
            timeout=cfg.max_wall_clock,
        )
    except GraphBubbleUp:
        raise
    except asyncio.CancelledError:
        raise
    except TimeoutError:
        return _error_envelope(
            name=meta["name"],
            start=start,
            error={
                "type": "WorkflowTimeoutError",
                "message": f"Workflow exceeded max_wall_clock of {cfg.max_wall_clock}s",
            },
            phases=slot.phases_entered,
            task_count=slot.dispatch_count,
        )
    except (_GovernanceError, RuntimeError, ValueError) as exc:
        if isinstance(slot.fatal_error, GraphBubbleUp):
            raise slot.fatal_error from exc
        fatal = slot.fatal_error
        info = _exception_to_error_info(fatal if isinstance(fatal, Exception) else exc)
        return _error_envelope(
            name=meta["name"],
            start=start,
            error=info,
            phases=slot.phases_entered,
            task_count=slot.dispatch_count,
        )
    finally:
        await _close_slot_quietly(slot)

    return _result_from_outcome(outcome, slot, cfg, meta, start)


def run_workflow(
    script: str,
    runtime: ToolRuntime | None = None,
    budget: Mapping[str, Any] | WorkflowBudget | None = None,
    *,
    expected_name: str | None = None,
    allowed_subagents: Collection[str] | None = None,
    inputs: Any = None,
    dry_run: bool = False,
) -> WorkflowResult:
    """Synchronous wrapper around `arun_workflow`.

    !!! warning "Experimental"
        Opt-in workflow API; see module documentation.

    Safe to call from both plain synchronous code and inside a running event
    loop (execution runs on a dedicated worker thread with its own loop). For
    interactive/async graph execution, prefer `arun_workflow` directly.

    Args:
        script: JavaScript source starting with `const meta = { name, phases }`.
        runtime: Active `ToolRuntime` for real `task()` dispatches.
        budget: Optional `WorkflowBudget` dict overrides.
        expected_name: Optional filename stem that `meta.name` must match.
        allowed_subagents: Optional allowed `subagentType` roster.
        inputs: JSON-serializable value exposed to the script as global `input`.
        dry_run: When `True`, stub `task()` with `{ok: true}` (no subagents run).

    Returns:
        A `WorkflowResult` dict (same schema as `arun_workflow`).
    """
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="workflow-sync")
    try:
        future = executor.submit(
            lambda: asyncio.run(
                arun_workflow(
                    script,
                    runtime,
                    budget,
                    expected_name=expected_name,
                    allowed_subagents=allowed_subagents,
                    inputs=inputs,
                    dry_run=dry_run,
                )
            )
        )
        return future.result()
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
