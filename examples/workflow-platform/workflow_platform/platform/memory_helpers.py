"""Pure serialization, whitelist, scene path, and distill config helpers for memory center."""

from __future__ import annotations

import os
from collections.abc import Awaitable, Mapping
from dataclasses import asdict, is_dataclass
from typing import TYPE_CHECKING, Any, Protocol, cast

from langchain.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage

from workflow_platform.platform.chat_service import ChatService
from workflow_platform.platform.model_resolver import ModelResolutionError, resolve_chat_model
from workflow_platform.platform.secrets_redact import extract_env_refs, redact_secret_text, redact_secret_values
from workflow_platform.redact import mask_sensitive

if TYPE_CHECKING:
    from langgraph.store.base import BaseStore

    from workflow_platform.platform.bootstrap import AgentPlatformContext

USER_MEM_NS_PREFIX = ("agent_platform", "user_mem")
DEFAULT_MEMORY_ROOT = "/memory"
DEFAULT_INDEX_BUDGET_BYTES = 4096
INDEX_MAX_LINES = 80
INBOX_FETCH_LIMIT = 200
USER_FILE_LIMIT = 200
USER_SEARCH_LIMIT = 1000
OVERVIEW_THREAD_LIMIT = 200
SCENE_THREAD_SCAN_LIMIT = 200
SCENE_CONSOLIDATE_THREADS = 5
SUMMARY_PREVIEW_CHARS = 200
INTERRUPT_SUMMARY_LIMIT = 200
NS_USER_PARTS = 3

_SESSION_KEYS = ("thread_id", "agent_id", "scene_id", "title", "user_id", "agent_version", "status", "updated_at")


class DistillNotConfiguredError(ValueError):
    """Raised when heavy consolidation is requested without a distill model."""


class DistillConfigError(ValueError):
    """Raised when a configured distill model or distiller is invalid."""


class ConsolidationFailedError(RuntimeError):
    """Raised when a configured distill model fails during consolidation."""


class _ListBackend(Protocol):
    def als(self, path: str) -> Awaitable[object]:
        """List direct children of a backend directory."""
        ...


def plain_value(value: object) -> object:
    """Convert mappings, sequences, dataclasses, and simple objects to JSON-safe data."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Mapping):
        return {str(k): plain_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [plain_value(item) for item in value]
    if is_dataclass(value) and not isinstance(value, type):
        return plain_value(asdict(value))
    raw_vars = getattr(value, "__dict__", None)
    if isinstance(raw_vars, dict):
        return {str(k): plain_value(v) for k, v in raw_vars.items() if not str(k).startswith("_")}
    return str(value)


def plain_dict(value: object) -> dict[str, Any]:
    """Return a plain dict from an arbitrary kernel result."""
    plain = plain_value(value)
    return dict(plain) if isinstance(plain, dict) else {}


def plain_list(value: object) -> list[object]:
    """Return a plain list from a sequence-like kernel result."""
    plain = plain_value(value)
    return list(plain) if isinstance(plain, list) else []


def entry_dict(value: object) -> dict[str, Any]:
    """Normalize a scene memory entry to a JSON-safe dict with list fields."""
    item = plain_dict(value)
    item.setdefault("memory_id", str(item.get("entry_id") or ""))
    item.setdefault("content", "")
    item.setdefault("status", "active")
    item["runs"] = plain_list(item.get("runs"))
    item["revision_history"] = plain_list(item.get("revision_history"))
    return item


async def collect_scene_ids(backend: _ListBackend, memory_root: str = DEFAULT_MEMORY_ROOT) -> list[str]:
    """List raw direct child directory names under scenes/ and inbox/ on the bare backend.

    `StoreBackend` paths store scene segments literally without URL encoding, so
    names are returned verbatim (never `unquote`d). Only trailing-slash directory
    entries with a single non-empty segment and no path separator are collected.
    """
    root = memory_root.rstrip("/") or DEFAULT_MEMORY_ROOT
    prefixes = (f"{root}/scenes/", f"{root}/inbox/")
    scene_ids: set[str] = set()
    for prefix in prefixes:
        result = await backend.als(prefix.rstrip("/"))
        entries = result.get("entries") if isinstance(result, Mapping) else getattr(result, "entries", None)
        for entry in entries if isinstance(entries, (list, tuple)) else []:
            raw_path = entry.get("path") if isinstance(entry, Mapping) else getattr(entry, "path", None)
            if not isinstance(raw_path, str) or not raw_path.startswith(prefix) or not raw_path.endswith("/"):
                continue
            seg = raw_path[len(prefix) : -1]
            if seg and "/" not in seg and "\\" not in seg and seg not in {".", ".."}:
                scene_ids.add(seg)
    return sorted(scene_ids)


def session_summary(row: Mapping[str, Any]) -> dict[str, Any]:
    """Project a relational thread row to overview session fields."""
    return {key: row.get(key) for key in _SESSION_KEYS}


def _safe_args(args: object) -> dict[str, Any]:
    raw = dict(args) if isinstance(args, Mapping) else {"value": str(args)}
    refs = extract_env_refs(raw)
    masked = redact_secret_values(mask_sensitive(raw), refs)
    return dict(masked) if isinstance(masked, Mapping) else {"value": str(masked)}


def _text_content(raw: object) -> str:
    if isinstance(raw, str):
        text = raw
    elif isinstance(raw, (list, tuple)):
        parts: list[str] = []
        for block in raw:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, Mapping) and isinstance(block.get("text"), str):
                parts.append(str(block["text"]))
        text = "\n".join(parts)
    else:
        text = str(raw or "")
    return redact_secret_text(text, extract_env_refs(text))


def _clean_message(msg: object) -> dict[str, Any]:
    if isinstance(msg, Mapping):
        raw_role = msg.get("role") or msg.get("type") or ""
        msg_id = msg.get("id")
        content = msg.get("content", "")
        raw_calls = msg.get("tool_calls")
    else:
        raw_role = getattr(msg, "role", None) or getattr(msg, "type", "") or ""
        msg_id = getattr(msg, "id", None)
        content = getattr(msg, "content", "")
        raw_calls = getattr(msg, "tool_calls", None)
    role_text = str(raw_role)
    role = {"human": "user", "ai": "assistant"}.get(role_text, role_text)
    calls = [
        {"name": str(tc.get("name") or ""), "id": str(tc.get("id") or ""), "args": _safe_args(tc.get("args"))}
        for tc in (raw_calls if isinstance(raw_calls, (list, tuple)) else [])
        if isinstance(tc, Mapping)
    ]
    return {"id": str(msg_id or ""), "role": role, "content": _text_content(content), "tool_calls": calls}


def _clean_todo(item: object) -> dict[str, Any] | None:
    if not isinstance(item, Mapping):
        return None
    return {"content": str(item.get("content") or ""), "status": str(item.get("status") or "pending"), "id": str(item.get("id") or "")}


def _clean_interrupt(item: object) -> dict[str, Any] | None:
    if not isinstance(item, Mapping):
        return None
    iid = str(item.get("id") or "")
    if not iid:
        return None
    raw_actions = item.get("action_requests") if isinstance(item.get("action_requests"), list) else item.get("actions")
    actions = [a for a in (raw_actions if isinstance(raw_actions, list) else []) if isinstance(a, Mapping)]
    names = [str(a.get("name") or a.get("tool") or a.get("action") or "") for a in actions]
    names = [n for n in names if n]
    extra_names = item.get("action_names")
    if isinstance(extra_names, list):
        names.extend(str(n) for n in extra_names if str(n))
    unique_names = list(dict.fromkeys(names))
    summaries = list(unique_names)
    for a in actions:
        desc = a.get("summary") or a.get("description")
        if isinstance(desc, str) and desc.strip():
            summaries.append(redact_secret_text(desc.strip(), extract_env_refs(desc))[:SUMMARY_PREVIEW_CHARS])
    raw_reviews = item.get("review_configs")
    reviews: list[dict[str, Any]] = []
    for rev in raw_reviews if isinstance(raw_reviews, list) else []:
        if isinstance(rev, Mapping):
            allowed = rev.get("allowed_decisions")
            decisions = [str(d) for d in allowed] if isinstance(allowed, list) else []
            reviews.append({"action_name": str(rev.get("action_name") or rev.get("name") or ""), "allowed_decisions": decisions})
    return {
        "id": iid,
        "action_names": unique_names,
        "action_summaries": summaries[:INTERRUPT_SUMMARY_LIMIT],
        "review_configs": reviews,
    }


def _list_of(value: object) -> list[object]:
    return list(value) if isinstance(value, list) else []


def whitelist_session_state(thread_id: str, thread: Mapping[str, Any], state: object) -> dict[str, Any]:
    """Whitelist session state so internal channels, checkpoints, and extras never leak."""
    data: Mapping[str, Any] = state if isinstance(state, Mapping) else {}
    summary = data.get("summary")
    return {
        "thread_id": thread_id,
        "title": str(thread.get("title") or ""),
        "agent_id": str(thread.get("agent_id") or ""),
        "scene_id": str(thread.get("scene_id") or ""),
        "user_id": str(thread.get("user_id") or ""),
        "messages": [_clean_message(m) for m in _list_of(data.get("messages"))],
        "todos": [t for t in (_clean_todo(x) for x in _list_of(data.get("todos"))) if t is not None],
        "interrupts": [i for i in (_clean_interrupt(x) for x in _list_of(data.get("interrupts"))) if i is not None],
        "summary": summary if isinstance(summary, str) else "",
    }


async def user_mem_files(store: BaseStore, namespace: tuple[str, ...]) -> list[dict[str, Any]]:
    """List user memory Store items mapped back to `/memories/` virtual paths."""
    items = await store.asearch(namespace, limit=USER_FILE_LIMIT)
    files: list[dict[str, Any]] = []
    for item in items:
        key = str(item.key)
        if not key.startswith("/"):
            key = f"/{key}"
        value = item.value if isinstance(item.value, Mapping) else {}
        content = value.get("content") if isinstance(value, Mapping) else None
        text = content if isinstance(content, str) else str(value)
        files.append({"path": f"/memories{key}", "key": key, "content": text, "lines": len(text.splitlines()), "chars": len(text)})
    files.sort(key=lambda f: str(f["path"]))
    return files


def budget_bytes(ctx: AgentPlatformContext) -> int:
    """Resolve injection index byte budget preview ceiling."""
    configured = ctx.extras.get("scene_injection_max_bytes")
    return configured if isinstance(configured, int) and configured > 0 else DEFAULT_INDEX_BUDGET_BYTES


def state_to_lc_messages(state: object) -> list[BaseMessage]:
    """Convert whitelisted message dicts into LangChain chat messages."""
    data: Mapping[str, Any] = state if isinstance(state, Mapping) else {}
    messages: list[BaseMessage] = []
    for msg in _list_of(data.get("messages")):
        cleaned = _clean_message(msg)
        if not cleaned["content"]:
            continue
        if cleaned["role"] == "user":
            messages.append(HumanMessage(content=cleaned["content"]))
        elif cleaned["role"] in {"assistant", "ai"}:
            messages.append(AIMessage(content=cleaned["content"]))
    return messages


async def scene_thread_messages(ctx: AgentPlatformContext, scene_id: str) -> tuple[list[BaseMessage], int]:
    """Collect real conversation messages from threads bound to `scene_id`."""
    if ctx.relational is None:
        return [], 0
    rows = await ctx.relational.list_agent_threads(limit=SCENE_THREAD_SCAN_LIMIT)
    matching = [r for r in rows if str(r.get("scene_id") or "") == scene_id]
    matching.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
    chosen = matching[:SCENE_CONSOLIDATE_THREADS]
    svc = ctx.chat_service if isinstance(ctx.chat_service, ChatService) else ChatService(ctx)
    collected: list[BaseMessage] = []
    for row in chosen:
        state = await svc.get_thread_state(str(row["thread_id"]))
        collected.extend(state_to_lc_messages(state))
    return collected, len(chosen)


def resolve_heavy_distill_args(ctx: AgentPlatformContext) -> tuple[BaseChatModel | None, object]:
    """Resolve `(model, distiller)` from extras or PLATFORM_DISTILL_MODEL in priority order."""
    raw = ctx.extras.get("distill_model")
    if raw is None:
        raw = ctx.extras.get("scene_distiller")
    if raw is not None:
        if isinstance(raw, BaseChatModel):
            return raw, None
        if callable(raw):
            return None, raw
        msg = "蒸馏模型配置无效: extras 中需为 BaseChatModel 实例或可调用 distiller"
        raise DistillConfigError(msg)

    env_id = os.environ.get("PLATFORM_DISTILL_MODEL", "").strip()
    if env_id:
        factory = ctx.extras.get("chat_model_factory")
        try:
            model = resolve_chat_model(env_id, model_factory=cast("Any", factory) if callable(factory) else None)
        except ModelResolutionError as exc:
            msg = f"蒸馏模型配置无效, 无法解析 PLATFORM_DISTILL_MODEL={env_id}: {str(exc)[:200]}"
            raise DistillConfigError(msg) from exc
        return model, None

    msg = "未配置 distill_model（蒸馏模型）, 无法执行重档巩固; 请先配置蒸馏模型或改用轻档巩固"  # noqa: RUF001 - exact contract
    raise DistillNotConfiguredError(msg)


def playbook_format_option(ctx: AgentPlatformContext) -> str:
    """Resolve playbook format matching scene middleware default `index`."""
    raw = str(ctx.extras.get("scene_playbook_format") or "index")
    return raw if raw in {"index", "sections"} else "index"
