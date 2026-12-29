"""Scene-scoped plan trails, result receipts, and opt-in playbook distillation.

`SceneMemoryMiddleware` mounts explicitly in `create_deep_agent(middleware=[...])`
and persists a run trail on run completion. It does not modify `MemoryMiddleware`.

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

Opt-in extensions (all default off so existing behavior is unchanged):
- `enable_distill=True`: light PreCompact capture into append-only `/memory/inbox/`
  plus raw transcript archive per run, and heavy run-end consolidation (after case
  and receipt persistence) into `/memory/scenes/<scene_id>/playbook.md` with the
  seven fixed sections. PreCompact capture hooks into deepagents'
  `SummarizationMiddleware` (both automatic summarization and `compact_conversation`
  via `summarization=...` registration) and auto-detects compaction in
  `wrap_model_call` so default `create_deep_agent` summarization is also covered.
- `enable_playbook=True`: matches the current `scene_id` playbook by exact scene
  isolation plus optional tag overlap (`scene_tags` in state or constructor) and
  injects a budget-bounded slice into the model system prompt. Explicitly cited
  playbook bullet IDs (`pb-...`) or note IDs (`nt-...`) flow into run receipts and
  `entries.json` ledgers; injected IDs are tracked separately in state
  `injected_playbook_ids`.

`playbook_format` selects the consolidation and injection shape when either
extension is enabled (default `'index'` on middleware):
- `'index'` (default): heavy consolidation writes free-form topic notes at
  `/memory/scenes/<scene_id>/notes/<note_id>.md` plus a derived short index
  `MEMORY.md` (only `active` ledger notes listed). Runs inject ONLY a budgeted
  short index with a purpose hint, and `read_scene_note` is mounted on `self.tools`
  to read note bodies on demand through the store's backend. Notes read via
  `read_scene_note` are added to `cited_memory_ids` and counted as cited in receipts.
- `'sections'`: legacy seven-section `playbook.md` behavior (`pb-` bullet IDs,
  fixed sections, no extra tools) — 100% backward compatible.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING, NotRequired, cast
from uuid import uuid4

from langchain.agents.middleware.types import AgentMiddleware, AgentState, ContextT, ResponseT, TracePolicy, omit_payload
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.runnables.config import ensure_config
from langgraph.errors import GraphBubbleUp

from deepagents.middleware._scene_contracts import (
    DEFAULT_MAX_NOTE_CHARS,
    DEFAULT_MEMORY_ROOT,
    DEFAULT_NOTE_READ_MAX_CHARS,
    DEFAULT_RECENT_RUNS,
    DEFAULT_SCENE_ID,
    DEFAULT_STALE_AFTER_RUNS,
    DEFAULT_SUSPECT_FAILURE_THRESHOLD,
    PLAYBOOK_SECTION_HEADINGS,
    SCENE_CASE_SCHEMA_VERSION,
    EntryStatus,
    InboxEntry,
    InboxStats,
    MemoryEntryStats,
    MemoryIndexMatch,
    PlaybookFormat,
    PlaybookMatch,
    PlaybookState,
    RunCase,
    RunOutcome,
    RunReceipt,
    RunSummary,
    SceneMemoryEntry,
    extract_todos,
    extract_tool_calls,
    validate_outcome,
    validate_playbook_format,
    validate_segment,
    validate_tags,
)
from deepagents.middleware._scene_distill import extract_cited_bullet_ids, find_compacted_messages, text_from_content
from deepagents.middleware._scene_guard import guard_machine_async, guard_machine_sync
from deepagents.middleware._scene_note_tool import build_read_scene_note_tool
from deepagents.middleware._scene_notes import NoteDistiller, SceneNote
from deepagents.middleware._scene_store import Distiller, SceneMemoryStore
from deepagents.middleware._utils import append_to_system_message

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from langchain.agents.middleware.types import ModelRequest, ModelResponse, ToolCallRequest
    from langchain.chat_models import BaseChatModel
    from langchain_core.messages import ToolMessage
    from langchain_core.tools import BaseTool
    from langgraph.runtime import Runtime
    from langgraph.types import Command

    from deepagents.backends.protocol import BackendProtocol
    from deepagents.middleware.summarization import (
        PreCompactContext,
        SummarizationMiddleware,
        SummarizationToolMiddleware,
    )

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_RECENT_RUNS",
    "DEFAULT_SCENE_ID",
    "PLAYBOOK_SECTION_HEADINGS",
    "SCENE_CASE_SCHEMA_VERSION",
    "Distiller",
    "EntryStatus",
    "InboxEntry",
    "InboxStats",
    "MemoryEntryStats",
    "MemoryIndexMatch",
    "NoteDistiller",
    "PlaybookFormat",
    "PlaybookMatch",
    "PlaybookState",
    "RunCase",
    "RunOutcome",
    "RunReceipt",
    "RunSummary",
    "SceneMemoryEntry",
    "SceneMemoryMiddleware",
    "SceneMemoryState",
    "SceneMemoryStore",
    "SceneNote",
]

_DEFAULT_INJECTION_BYTES = 4_000
_DEFAULT_INJECTION_LINES = 80


class SceneMemoryState(AgentState):
    """State fields added by `SceneMemoryMiddleware`.

    Attributes:
        scene_id: Business scene identifier; defaults to `default_scene_id` /
            `agent_id` / graph name / `'default'` when omitted.
        run_id: Run identifier supplied by caller or generated at run start.
        outcome: Optional run outcome hint (`'success'` or `'failure'`).
        cited_memory_ids: Scene memory entry IDs (`pb-` or `nt-`) cited or read by this run.
        scene_tags: Optional tags used for playbook tag-overlap matching.
        playbook_context: Budget-bounded playbook slice (`sections`) or short scene
            memory index (`index`) loaded at run start.
        injected_playbook_ids: `pb-` bullet IDs included in `playbook_context` in
            `sections` mode, or `nt-` note IDs listed in the index in `index` mode.
    """

    scene_id: NotRequired[str]
    run_id: NotRequired[str]
    outcome: NotRequired[RunOutcome]
    cited_memory_ids: NotRequired[list[str]]
    scene_tags: NotRequired[list[str]]
    playbook_context: NotRequired[str]
    injected_playbook_ids: NotRequired[list[str]]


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


def _positive_limit(name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        msg = f"{name} must be a positive int, got {value!r}"
        raise ValueError(msg)
    return value


def _receipt_cited_ids(state: Mapping[str, object], *, enabled: bool, include_injected: bool) -> list[str]:
    ids = list(_cited_ids(state))
    if enabled:
        if include_injected:
            injected = state.get("injected_playbook_ids")
            if isinstance(injected, list):
                ids.extend(item for item in injected if isinstance(item, str) and item.strip())
        ai_texts = [text_from_content(m.content) for m in _messages_from_state(state) if isinstance(m, AIMessage)]
        ids.extend(extract_cited_bullet_ids(ai_texts))
    return list(dict.fromkeys(ids))


class SceneMemoryMiddleware(AgentMiddleware[SceneMemoryState, ContextT, ResponseT]):
    """Persist scene run trails, receipts, and optional playbooks and distillation.

    !!! warning "Experimental"

        Scene memory contracts and distillation are experimental and may evolve before stabilizing.

    Mount via `create_deep_agent(..., middleware=[SceneMemoryMiddleware(...)])`.
    The store is exposed as `middleware.store` for all sync and async entry,
    index, receipt, inbox, archive, playbook, and consolidation operations.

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
        enable_distill: Enable light PreCompact inbox capture, raw transcript
            archiving, and heavy run-end playbook consolidation.
        enable_playbook: Enable matched playbook prompt injection and playbook
            citation tracking on receipts.
        summarization: Optional `SummarizationMiddleware` or `SummarizationToolMiddleware`
            instance (or sequence of them) to attach PreCompact listeners to when
            `enable_distill=True`. Even when omitted, `wrap_model_call` detects
            compaction performed by the default `SummarizationMiddleware`.
        scene_tags: Default tags for playbook tag matching and inbox/playbook metadata.
        recent_runs: Number of recent run results summarized in `最近 N 次结果摘要`.
        injection_max_bytes: Maximum UTF-8 bytes of playbook text injected into prompts.
        injection_max_lines: Maximum lines of playbook text injected into prompts.
        distill_model: Optional chat model for LLM-assisted heavy consolidation.
        distiller: Optional custom consolidation callable for heavy consolidation.
        count_injected_as_cited: When `enable_playbook=True`, count merely injected
            playbook bullets or index notes as cited in run receipts. Defaults to
            `False` so only explicit citations (or `read_scene_note` reads) drive
            suspect/stale receipt transitions.
        playbook_format: `'index'` (default) for Claude-style `MEMORY.md` index +
            free-form notes with `read_scene_note`, or `'sections'` for the legacy
            seven-section `playbook.md` behavior.
        max_note_chars: Maximum characters of a distilled note body (index mode).
        max_note_read_chars: Maximum characters returned by `read_scene_note`.
        protect_machine_files: When `True` (default), revert agent `write_file`/`edit_file`
            changes to machine-managed scene files (`playbook.md`, `playbook.json`,
            `entries.json`, `index.json`, `notes.json`, `MEMORY.md`, `revision.json`,
            `notes/`, `cases/`, `archive/`) and return an error `ToolMessage`, and reject
            `delete` calls targeting them before execution. Inbox paths and user
            `AGENTS.md` files are not guarded.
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
        enable_distill: bool = False,
        enable_playbook: bool = False,
        summarization: SummarizationMiddleware
        | SummarizationToolMiddleware
        | Sequence[SummarizationMiddleware | SummarizationToolMiddleware]
        | None = None,
        scene_tags: Sequence[str] | None = None,
        recent_runs: int = DEFAULT_RECENT_RUNS,
        injection_max_bytes: int = _DEFAULT_INJECTION_BYTES,
        injection_max_lines: int = _DEFAULT_INJECTION_LINES,
        distill_model: BaseChatModel | None = None,
        distiller: Distiller | NoteDistiller | None = None,
        count_injected_as_cited: bool = False,
        playbook_format: PlaybookFormat = "index",
        max_note_chars: int = DEFAULT_MAX_NOTE_CHARS,
        max_note_read_chars: int = DEFAULT_NOTE_READ_MAX_CHARS,
        protect_machine_files: bool = True,
    ) -> None:
        """Initialize middleware with backend/store, receipt thresholds, and opt-in flags."""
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
        self._enable_distill = enable_distill
        self._enable_playbook = enable_playbook
        self._playbook_format = validate_playbook_format(playbook_format)
        self._max_note_chars = _positive_limit("max_note_chars", max_note_chars)
        self._max_note_read_chars = _positive_limit("max_note_read_chars", max_note_read_chars)
        self._scene_tags = validate_tags(scene_tags)
        self._recent_runs = _positive_limit("recent_runs", recent_runs)
        self._injection_max_bytes = _positive_limit("injection_max_bytes", injection_max_bytes)
        self._injection_max_lines = _positive_limit("injection_max_lines", injection_max_lines)
        self._distill_model = distill_model
        self._distiller = distiller
        self._count_injected_as_cited = count_injected_as_cited
        self._protect_machine_files = protect_machine_files
        self.tools: list[BaseTool] = []
        if self._enable_playbook and self._playbook_format == "index":
            self.tools = [
                build_read_scene_note_tool(
                    store=self._store,
                    memory_root=self._store.memory_root,
                    resolve_scene_id=self._resolve_scene_id,
                    max_read_chars=self._max_note_read_chars,
                )
            ]
        if self._enable_distill and summarization is not None:
            self._register_summarization_hooks(summarization)

    @property
    def store(self) -> SceneMemoryStore:
        """Return the underlying scene memory store."""
        return self._store

    def _register_summarization_hooks(
        self, summarization: SummarizationMiddleware | SummarizationToolMiddleware | Sequence[SummarizationMiddleware | SummarizationToolMiddleware]
    ) -> None:
        targets: list[object] = list(summarization) if isinstance(summarization, Sequence) else [summarization]
        for target in targets:
            typed = cast("SummarizationMiddleware | SummarizationToolMiddleware", target)
            typed.register_pre_compact_hook(self._on_pre_compact_context, run_in_async=False)
            typed.register_async_pre_compact_hook(self._aon_pre_compact_context)

    def _on_pre_compact_context(self, context: PreCompactContext) -> None:
        self._safe_record_pre_compact(context["messages"], state=context["state"])

    async def _aon_pre_compact_context(self, context: PreCompactContext) -> None:
        await self._asafe_record_pre_compact(context["messages"], state=context["state"])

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

    def _resolve_tags(self, state: Mapping[str, object]) -> list[str]:
        raw = state.get("scene_tags")
        if raw is not None:
            return validate_tags(cast("Sequence[str] | None", raw))
        return list(self._scene_tags)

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

    def _base_agent_update(self, state: Mapping[str, object], runtime: object | None) -> dict[str, object]:
        scene_id = self._resolve_scene_id(state)
        run_id = self._resolve_run_id(state, runtime)
        tags = self._resolve_tags(state)
        updates: dict[str, object] = {"scene_id": scene_id, "run_id": run_id}
        if tags:
            updates["scene_tags"] = tags
        return updates

    def _playbook_state_updates(self, matches: list[PlaybookMatch]) -> dict[str, object]:
        return {
            "playbook_context": matches[0]["content"] if matches else "",
            "injected_playbook_ids": list(matches[0]["entry_ids"]) if matches else [],
        }

    def _index_state_updates(self, match: MemoryIndexMatch) -> dict[str, object]:
        return {"playbook_context": match["content"], "injected_playbook_ids": list(match["note_ids"])}

    def before_agent(self, state: SceneMemoryState, runtime: Runtime[ContextT]) -> dict[str, object] | None:
        """Resolve `scene_id`/`run_id` and optionally load matched playbook or index context."""
        mapping = cast("Mapping[str, object]", state)
        updates = self._base_agent_update(mapping, runtime)
        if self._enable_playbook:
            scene_id = cast("str", updates["scene_id"])
            tags = self._resolve_tags(mapping)
            if self._playbook_format == "index":
                match = self._store.get_memory_index(scene_id, tags=tags, max_bytes=self._injection_max_bytes, max_lines=self._injection_max_lines)
                updates.update(self._index_state_updates(match))
            else:
                matches = self._store.match_playbooks(scene_id, tags=tags, max_bytes=self._injection_max_bytes, max_lines=self._injection_max_lines)
                updates.update(self._playbook_state_updates(matches))
        return updates

    async def abefore_agent(self, state: SceneMemoryState, runtime: Runtime[ContextT]) -> dict[str, object] | None:
        """Async counterpart of `before_agent`."""
        mapping = cast("Mapping[str, object]", state)
        updates = self._base_agent_update(mapping, runtime)
        if self._enable_playbook:
            scene_id = cast("str", updates["scene_id"])
            tags = self._resolve_tags(mapping)
            if self._playbook_format == "index":
                match = await self._store.aget_memory_index(
                    scene_id, tags=tags, max_bytes=self._injection_max_bytes, max_lines=self._injection_max_lines
                )
                updates.update(self._index_state_updates(match))
            else:
                matches = await self._store.amatch_playbooks(
                    scene_id, tags=tags, max_bytes=self._injection_max_bytes, max_lines=self._injection_max_lines
                )
                updates.update(self._playbook_state_updates(matches))
        return updates

    def _sync_receipt_from_state(self, state: Mapping[str, object], runtime: object | None, outcome: RunOutcome) -> None:
        cited = _receipt_cited_ids(state, enabled=self._enable_playbook, include_injected=self._count_injected_as_cited)
        self._store.record_run_receipt(
            self._resolve_scene_id(state),
            self._resolve_run_id(state, runtime),
            outcome,
            cited_memory_ids=cited,
            todos=extract_todos(state),
            tool_calls=extract_tool_calls(_messages_from_state(state)),
            agent_id=self._agent_id_for_run(),
        )

    async def _async_receipt_from_state(self, state: Mapping[str, object], runtime: object | None, outcome: RunOutcome) -> None:
        cited = _receipt_cited_ids(state, enabled=self._enable_playbook, include_injected=self._count_injected_as_cited)
        await self._store.arecord_run_receipt(
            self._resolve_scene_id(state),
            self._resolve_run_id(state, runtime),
            outcome,
            cited_memory_ids=cited,
            todos=extract_todos(state),
            tool_calls=extract_tool_calls(_messages_from_state(state)),
            agent_id=self._agent_id_for_run(),
        )

    def after_agent(self, state: SceneMemoryState, runtime: Runtime[ContextT]) -> None:
        """Write the run case and update entry receipts, then optionally consolidate."""
        mapping = cast("Mapping[str, object]", state)
        outcome = self._outcome_for_run(mapping)
        self._sync_receipt_from_state(mapping, runtime, outcome)
        if self._enable_distill:
            self._safe_distill_after_run_sync(mapping, runtime)

    async def aafter_agent(self, state: SceneMemoryState, runtime: Runtime[ContextT]) -> None:
        """Async counterpart of `after_agent`."""
        mapping = cast("Mapping[str, object]", state)
        outcome = self._outcome_for_run(mapping)
        await self._async_receipt_from_state(mapping, runtime, outcome)
        if self._enable_distill:
            await self._safe_distill_after_run_async(mapping, runtime)

    def _safe_distill_after_run_sync(self, state: Mapping[str, object], runtime: object | None) -> None:
        scene_id = self._resolve_scene_id(state)
        run_id = self._resolve_run_id(state, runtime)
        try:
            self._store.archive_run_messages(scene_id, run_id, _messages_from_state(state))
            self.consolidate(scene_id, run_id=run_id, tags=self._resolve_tags(state))
        except GraphBubbleUp:
            raise
        except Exception:  # noqa: BLE001  # Heavy consolidation must never crash a completed run.
            logger.warning("Heavy scene distillation failed for run %s; run result is unaffected", run_id, exc_info=True)

    async def _safe_distill_after_run_async(self, state: Mapping[str, object], runtime: object | None) -> None:
        scene_id = self._resolve_scene_id(state)
        run_id = self._resolve_run_id(state, runtime)
        try:
            await self._store.aarchive_run_messages(scene_id, run_id, _messages_from_state(state))
            await self.aconsolidate(scene_id, run_id=run_id, tags=self._resolve_tags(state))
        except GraphBubbleUp:
            raise
        except Exception:  # noqa: BLE001  # Heavy consolidation must never crash a completed run.
            logger.warning("Heavy scene distillation failed for run %s; run result is unaffected", run_id, exc_info=True)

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

    def _inject_playbook_request(self, request: ModelRequest[ContextT]) -> ModelRequest[ContextT]:
        if not self._enable_playbook:
            return request
        context = request.state.get("playbook_context")
        if not isinstance(context, str) or not context.strip():
            return request
        return request.override(system_message=append_to_system_message(request.system_message, context))

    def _safe_record_pre_compact(self, messages: Sequence[BaseMessage], *, state: Mapping[str, object]) -> None:
        try:
            self.record_pre_compact(messages, state=state)
        except GraphBubbleUp:
            raise
        except Exception:  # noqa: BLE001  # Inbox write failure must never block compaction.
            logger.warning("Light pre-compact inbox capture failed; compaction will continue", exc_info=True)

    async def _asafe_record_pre_compact(self, messages: Sequence[BaseMessage], *, state: Mapping[str, object]) -> None:
        try:
            await self.arecord_pre_compact(messages, state=state)
        except GraphBubbleUp:
            raise
        except Exception:  # noqa: BLE001  # Inbox write failure must never block compaction.
            logger.warning("Async light pre-compact inbox capture failed; compaction will continue", exc_info=True)

    def _capture_auto_compact_sync(self, request: ModelRequest[ContextT]) -> None:
        if not self._enable_distill:
            return
        state_mapping = cast("Mapping[str, object]", request.state)
        compacted = find_compacted_messages(_messages_from_state(state_mapping), list(request.messages))
        if compacted:
            self._safe_record_pre_compact(compacted, state=state_mapping)

    async def _capture_auto_compact_async(self, request: ModelRequest[ContextT]) -> None:
        if not self._enable_distill:
            return
        state_mapping = cast("Mapping[str, object]", request.state)
        compacted = find_compacted_messages(_messages_from_state(state_mapping), list(request.messages))
        if compacted:
            await self._asafe_record_pre_compact(compacted, state=state_mapping)

    def wrap_model_call(
        self,
        request: ModelRequest[ContextT],
        handler: Callable[[ModelRequest[ContextT]], ModelResponse[ResponseT]],
    ) -> ModelResponse[ResponseT]:
        """Inject matched playbook if enabled, guard compaction, and record model failures."""
        self._capture_auto_compact_sync(request)
        try:
            return handler(self._inject_playbook_request(request))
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
        await self._capture_auto_compact_async(request)
        try:
            return await handler(self._inject_playbook_request(request))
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
        """Guard machine-managed files and record unhandled tool failures (re-raised)."""
        try:
            if self._protect_machine_files:
                guarded = guard_machine_sync(self._store.backend, self._store.memory_root, request, handler)
                if guarded is not None:
                    return guarded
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
            if self._protect_machine_files:
                guarded = await guard_machine_async(self._store.backend, self._store.memory_root, request, handler)
                if guarded is not None:
                    return guarded
            return await handler(request)
        except GraphBubbleUp:
            raise
        except Exception:
            await self._safe_record_failure_async(cast("Mapping[str, object]", request.state), request.runtime)
            raise

    def record_pre_compact(
        self,
        messages: Sequence[BaseMessage],
        *,
        scene_id: str | None = None,
        run_id: str | None = None,
        state: Mapping[str, object] | None = None,
        tags: Sequence[str] | None = None,
    ) -> list[InboxEntry]:
        """Public `PreCompact` entry point: append raw details to `/memory/inbox/` and archive.

        Suitable for external `PreCompact` hook scripts as well as internal
        listeners. Deterministic, append-only, and performs no LLM judgment.

        Args:
            messages: Raw pre-compaction messages about to be compacted away.
            scene_id: Explicit scene ID; falls back to `state["scene_id"]` then defaults.
            run_id: Explicit run ID; falls back to `state["run_id"]`/config run_id.
            state: Optional agent state mapping for `scene_id`/`run_id`/tags lookup.
            tags: Optional tags recorded on new inbox entries.

        Returns:
            Newly written inbox entries (deduplicated ones are excluded).

        Raises:
            ValueError: If `scene_id`, `run_id`, or `tags` contain unsafe values.
        """
        mapping = state or {}
        resolved_scene = validate_segment(scene_id, "scene_id") if scene_id is not None else self._resolve_scene_id(mapping)
        resolved_run = validate_segment(run_id, "run_id") if run_id is not None else self._resolve_run_id(mapping)
        resolved_tags = validate_tags(tags) if tags is not None else self._resolve_tags(mapping)
        return self._store.record_pre_compact(resolved_scene, resolved_run, messages, tags=resolved_tags)

    async def arecord_pre_compact(
        self,
        messages: Sequence[BaseMessage],
        *,
        scene_id: str | None = None,
        run_id: str | None = None,
        state: Mapping[str, object] | None = None,
        tags: Sequence[str] | None = None,
    ) -> list[InboxEntry]:
        """Async counterpart of `record_pre_compact` using async backend APIs."""
        mapping = state or {}
        resolved_scene = validate_segment(scene_id, "scene_id") if scene_id is not None else self._resolve_scene_id(mapping)
        resolved_run = validate_segment(run_id, "run_id") if run_id is not None else self._resolve_run_id(mapping)
        resolved_tags = validate_tags(tags) if tags is not None else self._resolve_tags(mapping)
        return await self._store.arecord_pre_compact(resolved_scene, resolved_run, messages, tags=resolved_tags)

    def light_distill(
        self,
        messages: Sequence[BaseMessage],
        *,
        scene_id: str | None = None,
        run_id: str | None = None,
        state: Mapping[str, object] | None = None,
        tags: Sequence[str] | None = None,
    ) -> list[InboxEntry]:
        """Alias for `record_pre_compact`."""
        return self.record_pre_compact(messages, scene_id=scene_id, run_id=run_id, state=state, tags=tags)

    async def alight_distill(
        self,
        messages: Sequence[BaseMessage],
        *,
        scene_id: str | None = None,
        run_id: str | None = None,
        state: Mapping[str, object] | None = None,
        tags: Sequence[str] | None = None,
    ) -> list[InboxEntry]:
        """Async counterpart of `light_distill`."""
        return await self.arecord_pre_compact(messages, scene_id=scene_id, run_id=run_id, state=state, tags=tags)

    def consolidate(
        self,
        scene_id: str | None = None,
        *,
        run_id: str | None = None,
        tags: Sequence[str] | None = None,
        model: BaseChatModel | None = None,
        distiller: Distiller | NoteDistiller | None = None,
        playbook_format: PlaybookFormat | None = None,
        max_note_chars: int | None = None,
    ) -> PlaybookState:
        """Run heavy-tier consolidation into notes + `MEMORY.md` or `playbook.md` for `scene_id`.

        Args:
            scene_id: Target scene ID (defaults to configured default scene).
            run_id: Optional run ID whose raw archive and case receipt to merge.
            tags: Optional additional tags for matching and playbook/note metadata.
            model: Optional LLM override (falls back to constructor `distill_model`).
            distiller: Optional custom callable override (falls back to constructor `distiller`).
            playbook_format: Format override (defaults to constructor `playbook_format`, `'index'` by default).
            max_note_chars: Note body character budget override (defaults to constructor `max_note_chars`).

        Returns:
            Persisted `PlaybookState` (`sections` lists are empty in `index` mode).

        Raises:
            ValueError: If `scene_id`, `run_id`, `tags`, or format are invalid.
        """
        resolved = validate_segment(scene_id, "scene_id") if scene_id is not None else (self.default_scene_id or self.agent_id or DEFAULT_SCENE_ID)
        return self._store.consolidate(
            resolved,
            run_id=run_id,
            tags=tags if tags is not None else self._scene_tags,
            recent_runs=self._recent_runs,
            model=model if model is not None else self._distill_model,
            distiller=distiller if distiller is not None else self._distiller,
            playbook_format=playbook_format if playbook_format is not None else self._playbook_format,
            max_note_chars=max_note_chars if max_note_chars is not None else self._max_note_chars,
        )

    async def aconsolidate(
        self,
        scene_id: str | None = None,
        *,
        run_id: str | None = None,
        tags: Sequence[str] | None = None,
        model: BaseChatModel | None = None,
        distiller: Distiller | NoteDistiller | None = None,
        playbook_format: PlaybookFormat | None = None,
        max_note_chars: int | None = None,
    ) -> PlaybookState:
        """Async counterpart of `consolidate`."""
        resolved = validate_segment(scene_id, "scene_id") if scene_id is not None else (self.default_scene_id or self.agent_id or DEFAULT_SCENE_ID)
        return await self._store.aconsolidate(
            resolved,
            run_id=run_id,
            tags=tags if tags is not None else self._scene_tags,
            recent_runs=self._recent_runs,
            model=model if model is not None else self._distill_model,
            distiller=distiller if distiller is not None else self._distiller,
            playbook_format=playbook_format if playbook_format is not None else self._playbook_format,
            max_note_chars=max_note_chars if max_note_chars is not None else self._max_note_chars,
        )

    def get_memory_index(
        self,
        scene_id: str,
        *,
        tags: Sequence[str] | None = None,
        max_bytes: int | None = None,
        max_lines: int | None = None,
    ) -> MemoryIndexMatch:
        """Return the budgeted scene memory index (`index` mode) for `scene_id`."""
        return self._store.get_memory_index(
            scene_id,
            tags=tags,
            max_bytes=self._injection_max_bytes if max_bytes is None else max_bytes,
            max_lines=self._injection_max_lines if max_lines is None else max_lines,
        )

    async def aget_memory_index(
        self,
        scene_id: str,
        *,
        tags: Sequence[str] | None = None,
        max_bytes: int | None = None,
        max_lines: int | None = None,
    ) -> MemoryIndexMatch:
        """Async counterpart of `get_memory_index`."""
        return await self._store.aget_memory_index(
            scene_id,
            tags=tags,
            max_bytes=self._injection_max_bytes if max_bytes is None else max_bytes,
            max_lines=self._injection_max_lines if max_lines is None else max_lines,
        )

    def match_playbooks(
        self, scene_id: str, *, tags: Sequence[str] | None = None, max_bytes: int | None = None, max_lines: int | None = None
    ) -> list[PlaybookMatch]:
        """Match playbooks by exact `scene_id` plus tag overlap (never cross-scene)."""
        return self._store.match_playbooks(
            scene_id,
            tags=tags,
            max_bytes=self._injection_max_bytes if max_bytes is None else max_bytes,
            max_lines=self._injection_max_lines if max_lines is None else max_lines,
        )

    async def amatch_playbooks(
        self, scene_id: str, *, tags: Sequence[str] | None = None, max_bytes: int | None = None, max_lines: int | None = None
    ) -> list[PlaybookMatch]:
        """Async counterpart of `match_playbooks`."""
        return await self._store.amatch_playbooks(
            scene_id,
            tags=tags,
            max_bytes=self._injection_max_bytes if max_bytes is None else max_bytes,
            max_lines=self._injection_max_lines if max_lines is None else max_lines,
        )

    def inbox_stats(self, scene_id: str) -> InboxStats:
        """Return inbox merge statistics for `scene_id`."""
        return self._store.inbox_stats(scene_id)

    async def ainbox_stats(self, scene_id: str) -> InboxStats:
        """Async counterpart of `inbox_stats`."""
        return await self._store.ainbox_stats(scene_id)

    def inbox_merge_rate(self, scene_id: str) -> float:
        """Return merged inbox entry ratio (`merged / total`) for `scene_id`."""
        return self._store.inbox_merge_rate(scene_id)

    async def ainbox_merge_rate(self, scene_id: str) -> float:
        """Async counterpart of `inbox_merge_rate`."""
        return await self._store.ainbox_merge_rate(scene_id)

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

    def entry_stats(self, scene_id: str, *, max_bytes: int = 4_096, max_lines: int = 80) -> list[MemoryEntryStats]:
        """Return per-entry citation, outcome, suspect, provenance, and zero-hit stats."""
        return self._store.entry_stats(scene_id, max_bytes=max_bytes, max_lines=max_lines)

    async def aentry_stats(self, scene_id: str, *, max_bytes: int = 4_096, max_lines: int = 80) -> list[MemoryEntryStats]:
        """Async counterpart of `entry_stats`."""
        return await self._store.aentry_stats(scene_id, max_bytes=max_bytes, max_lines=max_lines)
