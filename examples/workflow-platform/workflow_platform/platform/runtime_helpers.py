"""State whitelisting, publisher factory, and recovery helpers (stream decoder re-exported)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from workflow_platform.platform.secrets_redact import extract_env_refs, redact_secret_text, redact_secret_values
from workflow_platform.platform.spec import AgentSpec, validate_agent_spec
from workflow_platform.platform.store_paths import ANONYMOUS_USER_ID
from workflow_platform.platform.stream_decoder import (
    MappedEvent,
    RunStreamDecoder,
    content_text,
    map_stream_items,
    normalize_interrupt,
)
from workflow_platform.redact import mask_sensitive

if TYPE_CHECKING:
    from workflow_platform.platform.bootstrap import AgentPlatformContext
    from workflow_platform.platform.store_base import PlatformStore
    from workflow_platform.server.sse import SeqEventPublisher

RUN_STATUSES_ACTIVE = ("pending", "running")
RUN_STATUSES_RESUMABLE = ("pending", "running", "interrupted")
RUN_TERMINAL_STATUSES = ("succeeded", "failed", "cancelled")
_STATE_MESSAGE_LIMIT = 20000
_ORPHAN_SCAN_LIMIT = 1000
_PUBLISHER_HEARTBEAT = 3.0
_RESTART_ERROR = "interrupted_by_restart"
CHECKPOINT_CONFIG_KEY = "configurable"
CHECKPOINT_THREAD_KEY = "thread_id"

__all__ = [
    "CHECKPOINT_CONFIG_KEY",
    "CHECKPOINT_THREAD_KEY",
    "RUN_STATUSES_ACTIVE",
    "RUN_STATUSES_RESUMABLE",
    "RUN_TERMINAL_STATUSES",
    "MappedEvent",
    "RunStreamDecoder",
    "build_whitelisted_state",
    "checkpoint_interrupts",
    "content_text",
    "default_user_id",
    "get_chat_publisher",
    "map_stream_items",
    "normalize_interrupt",
    "reconcile_interrupts",
    "recover_orphan_chat_runs",
    "require_relational",
    "resolve_thread_spec",
]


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
