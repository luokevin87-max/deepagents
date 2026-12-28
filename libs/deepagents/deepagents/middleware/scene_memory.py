"""Scene-scoped plan trails and result receipts (`scene_id`, `cases/`, `runs`).

`SceneMemoryMiddleware` mounts explicitly in `create_deep_agent(middleware=[...])`
and persists a run trail on run completion. It does not modify `MemoryMiddleware`
and does not generate `playbook.md` or run offline consolidation.

`scene_id` resolution order:
1. Invocation `state["scene_id"]` (validated as a safe path segment).
2. Constructor `default_scene_id`, then constructor `agent_id`.
3. Config metadata `lc_agent_name` (graph name), then `"default"`.

`run_id` resolution order: invocation `state["run_id"]`, runtime/config `run_id`,
then a fresh UUID hex string. `outcome` is `'success'` on normal completion unless
`state["outcome"]` or config metadata `outcome` says `'failure'` (for example via a
tool returning `Command(update={"outcome": "failure"})`). Unhandled model/tool
exceptions write a `'failure'` run before being re-raised; `GraphBubbleUp`
(including `GraphInterrupt`) is always re-raised immediately without recording.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, NotRequired, cast
from uuid import uuid4

from langchain.agents.middleware.types import AgentMiddleware, AgentState, ContextT, ResponseT, TracePolicy, omit_payload
from langchain_core.messages import BaseMessage
from langchain_core.runnables.config import ensure_config
from langgraph.errors import GraphBubbleUp

from deepagents.middleware._scene_contracts import (
    DEFAULT_MEMORY_ROOT,
    DEFAULT_SCENE_ID,
    DEFAULT_STALE_AFTER_RUNS,
    DEFAULT_SUSPECT_FAILURE_THRESHOLD,
    SCENE_CASE_SCHEMA_VERSION,
    EntryStatus,
    RunCase,
    RunOutcome,
    RunReceipt,
    RunSummary,
    SceneMemoryEntry,
    extract_todos,
    extract_tool_calls,
    validate_outcome,
    validate_segment,
)
from deepagents.middleware._scene_store import SceneMemoryStore

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence

    from langchain.agents.middleware.types import ModelRequest, ModelResponse, ToolCallRequest
    from langchain_core.messages import ToolMessage
    from langgraph.runtime import Runtime
    from langgraph.types import Command

    from deepagents.backends.protocol import BackendProtocol

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_SCENE_ID",
    "SCENE_CASE_SCHEMA_VERSION",
    "EntryStatus",
    "RunCase",
    "RunOutcome",
    "RunReceipt",
    "RunSummary",
    "SceneMemoryEntry",
    "SceneMemoryMiddleware",
    "SceneMemoryState",
    "SceneMemoryStore",
]


class SceneMemoryState(AgentState):
    """State fields added by `SceneMemoryMiddleware`.

    Attributes:
        scene_id: Business scene identifier; defaults to `default_scene_id` /
            `agent_id` / graph name / `'default'` when omitted.
        run_id: Run identifier supplied by caller or generated at run start.
        outcome: Optional run outcome hint (`'success'` or `'failure'`).
        cited_memory_ids: Scene memory entry IDs cited by this run.
    """

    scene_id: NotRequired[str]
    run_id: NotRequired[str]
    outcome: NotRequired[RunOutcome]
    cited_memory_ids: NotRequired[list[str]]


def _metadata() -> Mapping[str, object]:
    raw = ensure_config().get("metadata")
    return cast("Mapping[str, object]", raw) if isinstance(raw, dict) else {}


def _cited_ids(state: Mapping[str, object]) -> list[str]:
    raw = state.get("cited_memory_ids")
    if not isinstance(raw, (list, tuple)):
        raw = _metadata().get("cited_memory_ids")
    if not isinstance(raw, (list, tuple)):
        return []
    return [item for item in raw if isinstance(item, str) and item.strip()]


def _messages_from_state(state: Mapping[str, object]) -> list[BaseMessage]:
    raw = state.get("messages")
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, BaseMessage)]


class SceneMemoryMiddleware(AgentMiddleware[SceneMemoryState, ContextT, ResponseT]):
    """Persist scene run trails, plan snapshots, and memory result receipts.

    !!! warning "Experimental"

        Scene memory contracts are experimental and may evolve before stabilizing.

    Mount via `create_deep_agent(..., middleware=[SceneMemoryMiddleware(...)])`.
    The store is exposed as `middleware.store` for all sync and async entry,
    index, receipt, and revision operations.

    With `FilesystemBackend`, use `virtual_mode=True` (the default) so virtual
    paths such as `/memory/scenes/<scene_id>/cases/<run_id>.md` live under `root_dir`.

    Args (constructor):
        backend: `BackendProtocol` used for persistence when `store` is omitted.
        agent_id: Default scene ID fallback when invocation omits `scene_id`.
        default_scene_id: Explicit default scene ID; takes precedence over `agent_id`.
        memory_root: Virtual root path, default `/memory`.
        store: Optional preconfigured `SceneMemoryStore`; overrides store-level args.
        suspect_failure_threshold: Consecutive cited failures before `suspect`.
        stale_after_runs: Consecutive uncited runs before `stale`, or `None` to disable.
    """

    trace_policy = TracePolicy(process_inputs=omit_payload, process_outputs=omit_payload)
    state_schema = SceneMemoryState

    def __init__(
        self,
        *,
        backend: BackendProtocol | None = None,
        agent_id: str | None = None,
        default_scene_id: str | None = None,
        memory_root: str = DEFAULT_MEMORY_ROOT,
        store: SceneMemoryStore | None = None,
        suspect_failure_threshold: int = DEFAULT_SUSPECT_FAILURE_THRESHOLD,
        stale_after_runs: int | None = DEFAULT_STALE_AFTER_RUNS,
    ) -> None:
        """Initialize middleware with backend/store and scene receipt thresholds."""
        super().__init__()
        if store is None and backend is None:
            msg = "Either backend or store must be provided"
            raise ValueError(msg)
        self.agent_id = validate_segment(agent_id, "agent_id") if agent_id is not None else None
        self.default_scene_id = validate_segment(default_scene_id, "default_scene_id") if default_scene_id is not None else None
        self._store = (
            store
            if store is not None
            else SceneMemoryStore(
                backend=cast("BackendProtocol", backend),
                memory_root=memory_root,
                suspect_failure_threshold=suspect_failure_threshold,
                stale_after_runs=stale_after_runs,
            )
        )

    @property
    def store(self) -> SceneMemoryStore:
        """Return the underlying scene memory store."""
        return self._store

    def _resolve_scene_id(self, state: Mapping[str, object]) -> str:
        state_scene = state.get("scene_id")
        if state_scene is not None:
            return validate_segment(cast("str", state_scene), "scene_id")
        explicit = self.default_scene_id or self.agent_id
        if explicit is not None:
            return explicit
        graph_name = _metadata().get("lc_agent_name")
        if isinstance(graph_name, str):
            try:
                return validate_segment(graph_name, "lc_agent_name")
            except ValueError:
                pass
        return DEFAULT_SCENE_ID

    def _resolve_run_id(self, state: Mapping[str, object], runtime: object | None = None) -> str:
        state_run = state.get("run_id")
        if state_run is not None:
            return validate_segment(cast("str", state_run), "run_id")
        execution_info = getattr(runtime, "execution_info", None)
        runtime_run_id = getattr(execution_info, "run_id", None)
        resolved = runtime_run_id or _metadata().get("run_id")
        if resolved is not None and str(resolved) != "None":
            return validate_segment(str(resolved), "run_id")
        return uuid4().hex

    def _outcome_for_run(self, state: Mapping[str, object]) -> RunOutcome:
        candidate = state.get("outcome")
        if candidate is None:
            candidate = _metadata().get("outcome")
        return validate_outcome(cast("str", candidate)) if candidate is not None else "success"

    def _agent_id_for_run(self) -> str | None:
        if self.agent_id is not None:
            return self.agent_id
        graph_name = _metadata().get("lc_agent_name")
        return graph_name if isinstance(graph_name, str) else None

    def before_agent(self, state: SceneMemoryState, runtime: Runtime[ContextT]) -> dict[str, str] | None:
        """Resolve and persist `scene_id` and `run_id` at invocation start."""
        return {"scene_id": self._resolve_scene_id(state), "run_id": self._resolve_run_id(state, runtime)}

    async def abefore_agent(self, state: SceneMemoryState, runtime: Runtime[ContextT]) -> dict[str, str] | None:
        """Async counterpart of `before_agent`."""
        return self.before_agent(state, runtime)

    def _sync_receipt_from_state(self, state: Mapping[str, object], runtime: object | None, outcome: RunOutcome) -> None:
        self._store.record_run_receipt(
            self._resolve_scene_id(state),
            self._resolve_run_id(state, runtime),
            outcome,
            cited_memory_ids=_cited_ids(state),
            todos=extract_todos(state),
            tool_calls=extract_tool_calls(_messages_from_state(state)),
            agent_id=self._agent_id_for_run(),
        )

    async def _async_receipt_from_state(self, state: Mapping[str, object], runtime: object | None, outcome: RunOutcome) -> None:
        await self._store.arecord_run_receipt(
            self._resolve_scene_id(state),
            self._resolve_run_id(state, runtime),
            outcome,
            cited_memory_ids=_cited_ids(state),
            todos=extract_todos(state),
            tool_calls=extract_tool_calls(_messages_from_state(state)),
            agent_id=self._agent_id_for_run(),
        )

    def after_agent(self, state: SceneMemoryState, runtime: Runtime[ContextT]) -> None:
        """Write the run case and update entry receipts on normal run completion."""
        self._sync_receipt_from_state(state, runtime, self._outcome_for_run(state))

    async def aafter_agent(self, state: SceneMemoryState, runtime: Runtime[ContextT]) -> None:
        """Async counterpart of `after_agent`."""
        await self._async_receipt_from_state(state, runtime, self._outcome_for_run(state))

    def _safe_record_failure_sync(self, state: Mapping[str, object], runtime: object | None = None) -> None:
        try:
            self._sync_receipt_from_state(state, runtime, "failure")
        except Exception:  # noqa: BLE001  # Never mask the original model/tool exception.
            logger.warning("Failed to persist scene failure receipt", exc_info=True)

    async def _safe_record_failure_async(self, state: Mapping[str, object], runtime: object | None = None) -> None:
        try:
            await self._async_receipt_from_state(state, runtime, "failure")
        except Exception:  # noqa: BLE001  # Never mask the original model/tool exception.
            logger.warning("Failed to persist async scene failure receipt", exc_info=True)

    def wrap_model_call(
        self,
        request: ModelRequest[ContextT],
        handler: Callable[[ModelRequest[ContextT]], ModelResponse[ResponseT]],
    ) -> ModelResponse[ResponseT]:
        """Record an unhandled model failure and re-raise without touching control flow."""
        try:
            return handler(request)
        except GraphBubbleUp:
            raise
        except Exception:
            self._safe_record_failure_sync(cast("Mapping[str, object]", request.state), request.runtime)
            raise

    async def awrap_model_call(
        self,
        request: ModelRequest[ContextT],
        handler: Callable[[ModelRequest[ContextT]], Awaitable[ModelResponse[ResponseT]]],
    ) -> ModelResponse[ResponseT]:
        """Async counterpart of `wrap_model_call`."""
        try:
            return await handler(request)
        except GraphBubbleUp:
            raise
        except Exception:
            await self._safe_record_failure_async(cast("Mapping[str, object]", request.state), request.runtime)
            raise

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command],
    ) -> ToolMessage | Command:
        """Record an unhandled tool failure and re-raise, preserving interrupts."""
        try:
            return handler(request)
        except GraphBubbleUp:
            raise
        except Exception:
            self._safe_record_failure_sync(cast("Mapping[str, object]", request.state), request.runtime)
            raise

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        """Async counterpart of `wrap_tool_call`."""
        try:
            return await handler(request)
        except GraphBubbleUp:
            raise
        except Exception:
            await self._safe_record_failure_async(cast("Mapping[str, object]", request.state), request.runtime)
            raise

    def record_run_receipt(
        self,
        *,
        run_id: str,
        outcome: RunOutcome,
        scene_id: str | None = None,
        cited_memory_ids: Sequence[str] | None = None,
        evidence_chunk_ids: Sequence[str] | None = None,
        evidence: Sequence[str] | None = None,
        todos: Sequence[Mapping[str, object]] | None = None,
        tool_calls: Sequence[Mapping[str, object]] | None = None,
        agent_id: str | None = None,
    ) -> RunCase:
        """Manually record a run receipt (works outside open agent graphs)."""
        resolved_scene = scene_id or self.default_scene_id or self.agent_id or DEFAULT_SCENE_ID
        return self._store.record_run_receipt(
            resolved_scene,
            run_id,
            outcome,
            cited_memory_ids=cited_memory_ids,
            evidence_chunk_ids=evidence_chunk_ids,
            evidence=evidence,
            todos=todos,
            tool_calls=tool_calls,
            agent_id=agent_id or self._agent_id_for_run(),
        )

    async def arecord_run_receipt(
        self,
        *,
        run_id: str,
        outcome: RunOutcome,
        scene_id: str | None = None,
        cited_memory_ids: Sequence[str] | None = None,
        evidence_chunk_ids: Sequence[str] | None = None,
        evidence: Sequence[str] | None = None,
        todos: Sequence[Mapping[str, object]] | None = None,
        tool_calls: Sequence[Mapping[str, object]] | None = None,
        agent_id: str | None = None,
    ) -> RunCase:
        """Async counterpart of `record_run_receipt`."""
        resolved_scene = scene_id or self.default_scene_id or self.agent_id or DEFAULT_SCENE_ID
        return await self._store.arecord_run_receipt(
            resolved_scene,
            run_id,
            outcome,
            cited_memory_ids=cited_memory_ids,
            evidence_chunk_ids=evidence_chunk_ids,
            evidence=evidence,
            todos=todos,
            tool_calls=tool_calls,
            agent_id=agent_id or self._agent_id_for_run(),
        )

    def list_runs(self, scene_id: str) -> list[RunSummary]:
        """List all historical runs for `scene_id` in order."""
        return self._store.list_runs(scene_id)

    async def alist_runs(self, scene_id: str) -> list[RunSummary]:
        """Async counterpart of `list_runs`."""
        return await self._store.alist_runs(scene_id)

    def replay_plan(self, scene_id: str, run_id: str) -> RunCase:
        """Replay the exact todos and ordered tool calls of a run."""
        return self._store.replay_plan(scene_id, run_id)

    async def areplay_plan(self, scene_id: str, run_id: str) -> RunCase:
        """Async counterpart of `replay_plan`."""
        return await self._store.areplay_plan(scene_id, run_id)

    def mark_suspect(self, scene_id: str, memory_id: str, *, reason: str = "Marked suspect by operator") -> SceneMemoryEntry:
        """Manually mark an entry `suspect`."""
        return self._store.mark_suspect(scene_id, memory_id, reason=reason)

    def revise_entry(self, scene_id: str, memory_id: str, content: str, *, reason: str = "Revised after run review") -> SceneMemoryEntry:
        """Revise an entry's content and restore it to `active`."""
        return self._store.revise_entry(scene_id, memory_id, content, reason=reason)
