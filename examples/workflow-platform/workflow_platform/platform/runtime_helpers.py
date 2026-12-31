"""Pure stream decoding, state whitelisting, publisher factory, and recovery helpers."""

from __future__ import annotations

import time
from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage

from workflow_platform.platform.secrets_redact import extract_env_refs, redact_secret_text, redact_secret_values
from workflow_platform.platform.spec import AgentSpec, validate_agent_spec
from workflow_platform.platform.store_paths import ANONYMOUS_USER_ID
from workflow_platform.redact import mask_sensitive

if TYPE_CHECKING:
    from workflow_platform.platform.bootstrap import AgentPlatformContext
    from workflow_platform.platform.store_base import PlatformStore
    from workflow_platform.server.sse import SeqEventPublisher

RUN_STATUSES_ACTIVE = ("pending", "running")
RUN_STATUSES_RESUMABLE = ("pending", "running", "interrupted")
RUN_TERMINAL_STATUSES = ("succeeded", "failed", "cancelled")
_PREVIEW_LIMIT = 2000
_PAIR_LEN = 2
_STATE_MESSAGE_LIMIT = 20000
_PUBLISHER_HEARTBEAT = 3.0
_ORPHAN_SCAN_LIMIT = 1000
_RESTART_ERROR = "interrupted_by_restart"
CHECKPOINT_CONFIG_KEY = "configurable"
CHECKPOINT_THREAD_KEY = "thread_id"

MappedEvent = tuple[str, dict[str, Any]]


def content_text(content: object) -> str:
    """Extract plain text from LangChain string or content-block list content."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, Mapping) and isinstance(block.get("text"), str):
                parts.append(str(block["text"]))
        return "".join(parts)
    return str(content or "")


def normalize_interrupt(intr: object) -> dict[str, Any] | None:
    """Convert a LangGraph `Interrupt` or dict into the public interrupt item shape."""
    iid = intr.get("id") if isinstance(intr, Mapping) else getattr(intr, "id", None)
    val = intr.get("value") if isinstance(intr, Mapping) else getattr(intr, "value", None)
    if not iid:
        return None
    value = val if isinstance(val, Mapping) else {}
    actions = value.get("action_requests")
    reviews = value.get("review_configs")
    return {
        "id": str(iid),
        "action_requests": list(actions) if isinstance(actions, (list, tuple)) else [],
        "review_configs": list(reviews) if isinstance(reviews, list) else [],
    }


def checkpoint_interrupts(source: object | None) -> list[dict[str, Any]]:
    """Collect deduplicated pending interrupts from snapshot or checkpoint tasks."""
    if source is None:
        return []
    tasks = getattr(source, "tasks", None)
    found: dict[str, dict[str, Any]] = {}
    for task in tasks or []:
        for intr in getattr(task, "interrupts", None) or []:
            item = normalize_interrupt(intr)
            if item is not None:
                found[item["id"]] = item
    return list(found.values())


def reconcile_interrupts(
    mapped: Mapping[str, dict[str, Any]],
    checkpoint_items: list[dict[str, Any]],
    *,
    checkpoint_available: bool = True,
) -> list[dict[str, Any]]:
    """Reconcile stream-observed interrupts against authoritative checkpoint pending set."""
    if not checkpoint_available:
        return list(mapped.values())
    valid_ids = {item["id"] for item in checkpoint_items}
    merged = {iid: item for iid, item in mapped.items() if iid in valid_ids}
    for item in checkpoint_items:
        merged[item["id"]] = {**merged.get(item["id"], {}), **item}
    return list(merged.values())


def _safe_args(args: object, extra_refs: Iterable[str] = ()) -> dict[str, Any]:
    refs = (*extract_env_refs(args), *tuple(extra_refs))
    masked = redact_secret_values(mask_sensitive(args), refs)
    if isinstance(masked, Mapping):
        return dict(masked)
    return {"value": masked}


def _safe_preview(text: str, limit: int = _PREVIEW_LIMIT, extra_refs: Iterable[str] = ()) -> str:
    refs = (*extract_env_refs(text), *tuple(extra_refs))
    return redact_secret_text(text, refs)[:limit]


def _role_for(ns_key: str) -> str:
    return "subagent" if ns_key else "main"


def _agent_name(metadata: object, ns_key: str) -> str:
    if isinstance(metadata, Mapping) and isinstance(metadata.get("lc_agent_name"), str):
        return str(metadata["lc_agent_name"])
    if ns_key:
        tail = ns_key.split("|", 1)[-1].split(":", 1)[0]
        return tail or ns_key
    return "main"


def _memory_usage_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    inner = payload.get("data")
    raw = inner if isinstance(inner, Mapping) else payload
    loaded = raw.get("loaded_skills")
    read_paths = raw.get("read_memory_paths")
    data: dict[str, Any] = {
        "loaded_skills": [str(x) for x in loaded] if isinstance(loaded, list) else [],
        "injected_bytes": int(raw.get("injected_bytes") or 0),
        "read_memory_paths": [str(x) for x in read_paths] if isinstance(read_paths, list) else [],
    }
    for key in (
        "total_tokens",
        "cost_usd",
        "model_call_run_limit",
        "model_calls_used",
        "tool_call_run_limit",
        "tool_calls_used",
        "max_total_tokens",
        "max_cost_usd",
    ):
        value = raw.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            data[key] = value
    return data


class RunStreamDecoder:
    """Stateful decoder mapping `graph.astream` triples into platform SSE event tuples."""

    def __init__(self, *, extra_env_refs: Iterable[str] = ()) -> None:
        """Initialize per-run deduplication and accumulation buffers."""
        self.extra_env_refs = tuple(extra_env_refs)
        self.interrupts_map: dict[str, dict[str, Any]] = {}
        self.buffers: dict[str, str] = {}
        self.buffer_meta: dict[str, tuple[str, str]] = {}
        self.completed_ids: set[str] = set()
        self.tool_started_mono: dict[str, float] = {}
        self.tool_finished_ids: set[str] = set()
        self.subagents: dict[str, dict[str, Any]] = {}
        self.subagent_finished_ids: set[str] = set()
        self.usage_seen_ids: set[str] = set()
        self._counted_ai_ids: set[str] = set()
        self.last_assistant_text = ""
        self.token_fallback = 0
        self.cost_fallback = 0.0

    def feed(self, ns: Sequence[str], mode: str, payload: object) -> list[MappedEvent]:
        """Decode one `(namespace, mode, payload)` tuple into mapped event pairs."""
        ns_key = str(ns[0]) if ns else ""
        events: list[MappedEvent] = []
        if ns_key and ns_key not in self.subagents:
            name = _agent_name(None, ns_key)
            self.subagents[ns_key] = {"name": name, "started_mono": time.monotonic()}
            events.append(("subagent.started", {"subagent_id": ns_key, "name": name, "status": "running"}))
        if mode == "messages" and isinstance(payload, tuple) and len(payload) == _PAIR_LEN:
            events.extend(self._on_message_chunk(ns_key, payload[0], payload[1]))
        elif mode == "updates" and isinstance(payload, Mapping):
            self._collect_interrupts(payload.get("__interrupt__"))
            for key, value in payload.items():
                if key != "__interrupt__" and isinstance(value, Mapping) and isinstance(value.get("messages"), list):
                    events.extend(self._on_full_messages(value["messages"], ns_key))
        elif mode == "custom" and isinstance(payload, Mapping) and payload.get("type") == "memory_usage":
            usage_data = _memory_usage_payload(payload)
            if self._counted_ai_ids:
                usage_data["model_calls_used"] = len(self._counted_ai_ids)
            if self.tool_started_mono:
                usage_data["tool_calls_used"] = len(self.tool_started_mono)
            events.append(("memory.usage", usage_data))
        return events

    def _on_message_chunk(self, ns_key: str, chunk: object, metadata: object) -> list[MappedEvent]:
        if not isinstance(chunk, AIMessageChunk):
            return []
        text = content_text(chunk.content)
        if not text:
            return []
        message_id = str(chunk.id or "msg")
        combined = self.buffers.get(message_id, "") + text
        self.buffers[message_id] = combined
        role = _role_for(ns_key)
        agent_name = _agent_name(metadata, ns_key)
        self.buffer_meta[message_id] = (role, agent_name)
        self.last_assistant_text = combined
        return [("message.delta", {"text": text, "role": role, "agent_name": agent_name, "message_id": message_id})]

    def _collect_interrupts(self, raw: object) -> None:
        items = raw if isinstance(raw, (list, tuple)) else [raw]
        for intr in items:
            item = normalize_interrupt(intr)
            if item is not None:
                self.interrupts_map[item["id"]] = item

    def _on_full_messages(self, messages: list[Any], ns_key: str) -> list[MappedEvent]:
        events: list[MappedEvent] = []
        for msg in messages:
            if isinstance(msg, AIMessage):
                events.extend(self._on_ai_message(msg, ns_key))
            elif isinstance(msg, ToolMessage):
                events.extend(self._on_tool_message(msg))
        return events

    def _on_ai_message(self, msg: AIMessage, ns_key: str) -> list[MappedEvent]:
        events: list[MappedEvent] = []
        for tc in msg.tool_calls or []:
            tc_id = str(tc.get("id") or "")
            if tc_id and tc_id not in self.tool_started_mono:
                self.tool_started_mono[tc_id] = time.monotonic()
                events.append(
                    (
                        "tool.started",
                        {
                            "tool_call_id": tc_id,
                            "name": str(tc.get("name") or ""),
                            "args_redacted": _safe_args(tc.get("args") or {}, self.extra_env_refs),
                        },
                    )
                )
        usage = msg.usage_metadata
        msg_key = str(msg.id or f"seq-{len(self._counted_ai_ids)}")
        self._counted_ai_ids.add(msg_key)
        if usage and msg_key and msg_key not in self.usage_seen_ids:
            self.usage_seen_ids.add(msg_key)
            total = int(usage.get("total_tokens") or 0)
            self.token_fallback += total
            self.cost_fallback += total / 1000.0 * 0.002
        text = content_text(msg.content)
        message_id = msg_key
        if text and message_id and message_id not in self.completed_ids:
            self.completed_ids.add(message_id)
            self.buffers.pop(message_id, None)
            self.last_assistant_text = text
            events.append(
                (
                    "message.completed",
                    {
                        "text": _safe_preview(text, _STATE_MESSAGE_LIMIT, self.extra_env_refs),
                        "role": _role_for(ns_key),
                        "agent_name": _agent_name(None, ns_key),
                        "message_id": message_id,
                    },
                )
            )
        return events

    def _on_tool_message(self, tm: ToolMessage) -> list[MappedEvent]:
        tc_id = str(tm.tool_call_id or "")
        if not tc_id or tc_id in self.tool_finished_ids:
            return []
        self.tool_finished_ids.add(tc_id)
        start = self.tool_started_mono.get(tc_id)
        duration = round((time.monotonic() - start) * 1000, 2) if start is not None else 0.0
        return [
            (
                "tool.finished",
                {
                    "tool_call_id": tc_id,
                    "name": str(tm.name or ""),
                    "status": str(getattr(tm, "status", None) or "success"),
                    "summary_redacted": _safe_preview(content_text(tm.content), _PREVIEW_LIMIT, self.extra_env_refs),
                    "duration_ms": duration,
                },
            )
        ]

    def flush_uncompleted(self) -> list[MappedEvent]:
        """Emit `message.completed` for streamed messages that had no final update message."""
        events: list[MappedEvent] = []
        for message_id, text in self.buffers.items():
            if message_id not in self.completed_ids and text:
                role, agent_name = self.buffer_meta.get(message_id, ("main", "main"))
                events.append(
                    (
                        "message.completed",
                        {
                            "text": _safe_preview(text, _STATE_MESSAGE_LIMIT, self.extra_env_refs),
                            "role": role,
                            "agent_name": agent_name,
                            "message_id": message_id,
                        },
                    )
                )
        self.buffers.clear()
        return events

    def finish_subagents(self, *, interrupted: bool = False) -> list[MappedEvent]:
        """Close any observed subagent spans with succeeded or interrupted status."""
        events: list[MappedEvent] = []
        for sub_id, info in self.subagents.items():
            if sub_id not in self.subagent_finished_ids:
                self.subagent_finished_ids.add(sub_id)
                duration = round((time.monotonic() - float(info["started_mono"])) * 1000, 2)
                events.append(
                    (
                        "subagent.finished",
                        {
                            "subagent_id": sub_id,
                            "name": str(info.get("name") or ""),
                            "status": "interrupted" if interrupted else "succeeded",
                            "duration_ms": duration,
                        },
                    )
                )
        return events


def map_stream_items(items: Iterable[tuple[Sequence[str], str, object]]) -> list[MappedEvent]:
    """Pure helper mapping an iterable of stream triples into deduplicated event tuples."""
    decoder = RunStreamDecoder()
    events: list[MappedEvent] = []
    for ns, mode, payload in items:
        events.extend(decoder.feed(ns, mode, payload))
    events.extend(decoder.flush_uncompleted())
    events.extend(decoder.finish_subagents(interrupted=bool(decoder.interrupts_map)))
    if decoder.interrupts_map:
        events.append(("run.interrupted", {"interrupts": list(decoder.interrupts_map.values())}))
    return events


def _whitelist_one_message(msg: object) -> dict[str, Any]:
    mtype = getattr(msg, "type", None)
    role = "user" if mtype == "human" else "assistant" if mtype == "ai" else "tool"
    tool_calls = [
        {"name": str(tc.get("name") or ""), "args": _safe_args(tc.get("args") or {}), "id": str(tc.get("id") or "")}
        for tc in (getattr(msg, "tool_calls", None) or [])
        if isinstance(tc, Mapping)
    ]
    raw_content = getattr(msg, "content", "")
    return {
        "id": str(getattr(msg, "id", "") or ""),
        "role": role,
        "content": redact_secret_text(content_text(raw_content), extract_env_refs(raw_content))[:_STATE_MESSAGE_LIMIT],
        "tool_calls": tool_calls,
    }


def _whitelist_messages(raw: object) -> list[dict[str, Any]]:
    items = raw if isinstance(raw, list) else []
    return [_whitelist_one_message(msg) for msg in items]


def _whitelist_todos(raw: object) -> list[dict[str, Any]]:
    items = raw if isinstance(raw, list) else []
    return [{k: item[k] for k in ("content", "status", "id") if k in item} for item in items if isinstance(item, Mapping)]


def build_whitelisted_state(
    thread_id: str,
    tup: object | None,
    *,
    channel_values: Mapping[str, Any] | None = None,
    tasks: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """Project checkpoint state values to the public thread state whitelist."""
    checkpoint = getattr(tup, "checkpoint", None) if tup is not None else None
    raw_cv = checkpoint.get("channel_values") if isinstance(checkpoint, Mapping) else None
    cv = channel_values if channel_values is not None else (raw_cv if isinstance(raw_cv, Mapping) else {})
    summary = cv.get("summary")
    interrupts: list[dict[str, Any]] = []
    task_list = tasks if tasks is not None else (getattr(tup, "tasks", None) or [] if tup is not None else [])
    for task in task_list:
        for intr in getattr(task, "interrupts", None) or []:
            item = normalize_interrupt(intr)
            if item is not None and item["id"] not in {i["id"] for i in interrupts}:
                interrupts.append(item)
    return {
        "thread_id": thread_id,
        "messages": _whitelist_messages(cv.get("messages")),
        "todos": _whitelist_todos(cv.get("todos")),
        "interrupts": interrupts,
        "summary": summary if isinstance(summary, str) else "",
    }


def require_relational(ctx: AgentPlatformContext) -> PlatformStore:
    """Return initialized relational store or raise a Chinese RuntimeError."""
    relational = ctx.relational
    if relational is None:
        msg = "平台关系存储未初始化"
        raise RuntimeError(msg)
    return relational


def get_chat_publisher(ctx: AgentPlatformContext, *, heartbeat_interval: float = _PUBLISHER_HEARTBEAT) -> SeqEventPublisher:
    """Return context-cached per-process `SeqEventPublisher` backed by relational store."""
    from workflow_platform.server.sse import SeqEventPublisher  # noqa: PLC0415 - lazy load avoids server package import cycle

    existing = ctx.extras.get("sse_publisher")
    if isinstance(existing, SeqEventPublisher):
        return existing
    relational = require_relational(ctx)
    thread_ids: dict[str, str] = {}

    async def _append(run_id: str, seq: int, event_type: str, data: dict[str, Any]) -> dict[str, Any]:
        thread_id = thread_ids.get(run_id)
        if thread_id is None:
            row = await relational.get_chat_run(run_id)
            thread_id = str(row["thread_id"]) if row else ""
            thread_ids[run_id] = thread_id
        return await relational.append_chat_event(run_id=run_id, seq=seq, thread_id=thread_id, event_type=event_type, data=data)

    async def _list(run_id: str, after_seq: int) -> list[dict[str, Any]]:
        return await relational.list_chat_events(run_id, after_seq)

    async def _active(run_id: str) -> bool:
        row = await relational.get_chat_run(run_id)
        return bool(row is not None and row.get("status") in RUN_STATUSES_RESUMABLE)

    publisher = SeqEventPublisher(append_event=_append, list_events=_list, is_run_active=_active, heartbeat_interval=heartbeat_interval)
    ctx.extras["sse_publisher"] = publisher
    return publisher


async def _fail_orphan_active(ctx: AgentPlatformContext, publisher: SeqEventPublisher, row: Mapping[str, Any]) -> None:
    relational = require_relational(ctx)
    run_id = str(row["run_id"])
    changed = await relational.update_chat_run_status(run_id, "failed", error=_RESTART_ERROR, expected_status=str(row["status"]))
    if changed:
        await publisher.publish(run_id, "run.failed", {"error": _RESTART_ERROR, "error_code": _RESTART_ERROR})
        ctx.budget_registry.remove(str(row["thread_id"]))


async def _recover_interrupted_row(ctx: AgentPlatformContext, publisher: SeqEventPublisher, row: Mapping[str, Any]) -> None:
    relational = require_relational(ctx)
    tup = await ctx.checkpointer.aget_tuple({CHECKPOINT_CONFIG_KEY: {CHECKPOINT_THREAD_KEY: row["thread_id"]}})
    if tup is not None:
        return
    run_id = str(row["run_id"])
    changed = await relational.update_chat_run_status(run_id, "failed", error="checkpoint_missing", expected_status="interrupted")
    if changed:
        await relational.cancel_pending_agent_approvals(run_id, resolved_by="system")
        await publisher.publish(run_id, "run.failed", {"error": "checkpoint_missing", "error_code": "checkpoint_missing"})
        ctx.budget_registry.remove(str(row["thread_id"]))


async def recover_orphan_chat_runs(
    ctx: AgentPlatformContext,
    publisher: SeqEventPublisher,
    *,
    single_instance_lock: bool | None = None,
) -> None:
    """Reap expired approval leases and clean orphan chat runs only under single-instance lock."""
    relational = require_relational(ctx)
    await relational.reap_expired_agent_approval_leases()
    destructive = bool(ctx.settings.single_instance_lock and ctx.pg_dsn) if single_instance_lock is None else single_instance_lock
    if not destructive:
        return
    for status in ("pending", "running"):
        rows = await relational.list_chat_runs(status=status, limit=_ORPHAN_SCAN_LIMIT)
        for row in rows:
            await _fail_orphan_active(ctx, publisher, row)
    interrupted = await relational.list_chat_runs(status="interrupted", limit=_ORPHAN_SCAN_LIMIT)
    for row in interrupted:
        await _recover_interrupted_row(ctx, publisher, row)


def default_user_id(user_id: str) -> str:
    """Normalize empty user IDs to the shared anonymous identifier."""
    return user_id.strip() if user_id and user_id.strip() else ANONYMOUS_USER_ID


async def resolve_thread_spec(ctx: AgentPlatformContext, thread_row: Mapping[str, Any]) -> AgentSpec:
    """Resolve pinned `AgentSpec` snapshot for a thread row, falling back to draft/version lookup."""
    snapshot = thread_row.get("spec_snapshot")
    if isinstance(snapshot, Mapping) and snapshot:
        return validate_agent_spec(dict(snapshot))
    relational = require_relational(ctx)
    agent_id = str(thread_row.get("agent_id") or "")
    version = int(thread_row.get("agent_version") or 0)
    row = await relational.get_draft(agent_id) if version == 0 else await relational.get_agent_version(agent_id, version)
    if row is None or not isinstance(row.get("spec"), Mapping):
        msg = f"会话绑定的智能体配置不存在: {agent_id} 版本 {version}"
        raise ValueError(msg)
    return validate_agent_spec(dict(row["spec"]))
