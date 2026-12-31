"""Stream decoder mapping DeepAgents graph stream triples to platform SSE events."""

from __future__ import annotations

import time
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage

from workflow_platform.platform.secrets_redact import extract_env_refs, redact_secret_text, redact_secret_values
from workflow_platform.redact import mask_sensitive

_PREVIEW_LIMIT = 2000
_PAIR_LEN = 2
_STATE_MESSAGE_LIMIT = 20000
_GENERIC_NODE_NAMES = frozenset({"model", "tools", "main", "subagent"})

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


def _safe_args(args: object, extra_refs: Iterable[str] = ()) -> dict[str, Any]:
    refs = (*extract_env_refs(args), *tuple(extra_refs))
    masked = redact_secret_values(mask_sensitive(args), refs)
    if isinstance(masked, Mapping):
        return dict(masked)
    return {"value": masked}


def _safe_preview(text: str, limit: int = _PREVIEW_LIMIT, extra_refs: Iterable[str] = ()) -> str:
    refs = (*extract_env_refs(text), *tuple(extra_refs))
    return redact_secret_text(text, refs)[:limit]


def _role_for(sub_id: str) -> str:
    return "subagent" if sub_id else "main"


def _sub_id_for_ns(ns: Sequence[str]) -> str:
    """Stable span id for a subgraph namespace: full path (equals `ns[0]` at depth 1)."""
    return "|".join(str(part) for part in ns) if ns else ""


def _parent_sub_id(sub_id: str) -> str:
    return sub_id.rsplit("|", 1)[0] if "|" in sub_id else ""


def _nonblank_str(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _metadata_agent_name(metadata: object) -> str | None:
    if isinstance(metadata, Mapping):
        return _nonblank_str(metadata.get("lc_agent_name"))
    return None


def _agent_name(metadata: object, sub_id: str) -> str:
    meta_name = _metadata_agent_name(metadata)
    if meta_name:
        return meta_name
    if sub_id:
        # Never fall back to literal namespace prefixes such as "tools".
        tail = sub_id.rsplit("|", 1)[-1]
        prefix = tail.split(":", 1)[0] if ":" in tail else ""
        return "" if prefix in {"tools", "subagent", "ns"} else tail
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
        self.buffer_meta: dict[str, tuple[str, str, str]] = {}
        self.completed_ids: set[str] = set()
        self.tool_started_mono: dict[str, float] = {}
        self.tool_finished_ids: set[str] = set()
        self.subagents: dict[str, dict[str, Any]] = {}
        self.subagent_finished_ids: set[str] = set()
        self.subagent_namespaces: dict[str, str] = {}
        self.task_calls: dict[str, dict[str, str]] = {}
        self.span_task_call: dict[str, str] = {}
        self.task_call_span: dict[str, str] = {}
        self.usage_seen_ids: set[str] = set()
        self._counted_ai_ids: set[str] = set()
        self.last_assistant_text = ""
        self.token_fallback = 0
        self.cost_fallback = 0.0

    def feed(self, ns: Sequence[str], mode: str, payload: object) -> list[MappedEvent]:
        """Decode one `(namespace, mode, payload)` tuple into mapped event pairs."""
        sub_id = _sub_id_for_ns(ns)
        events: list[MappedEvent] = []
        if mode == "messages" and isinstance(payload, tuple) and len(payload) == _PAIR_LEN:
            chunk, metadata = payload
            if isinstance(chunk, AIMessageChunk):
                events.extend(self._on_message_chunk(sub_id, chunk, metadata))
            elif isinstance(chunk, ToolMessage):
                events.extend(self._on_tool_message(chunk, sub_id))
        elif mode == "updates" and isinstance(payload, Mapping):
            self._collect_interrupts(payload.get("__interrupt__"))
            for key, value in payload.items():
                if key != "__interrupt__" and isinstance(value, Mapping) and isinstance(value.get("messages"), list):
                    events.extend(self._on_full_messages(value["messages"], sub_id))
        elif mode == "custom" and isinstance(payload, Mapping) and payload.get("type") == "memory_usage":
            events.append(("memory.usage", self._usage_payload_for(payload)))
        return events

    def _usage_payload_for(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        usage_data = _memory_usage_payload(payload)
        if self._counted_ai_ids:
            usage_data["model_calls_used"] = len(self._counted_ai_ids)
        if self.tool_started_mono:
            usage_data["tool_calls_used"] = len(self.tool_started_mono)
        return usage_data

    def _task_type_for_span(self, sub_id: str) -> str | None:
        tc_id = self.span_task_call.get(sub_id)
        if tc_id and tc_id in self.task_calls:
            return _nonblank_str(self.task_calls[tc_id].get("subagent_type"))
        return None

    def _resolve_member_name(self, sub_id: str, metadata: object = None, fallback: object = None) -> str:
        meta_name = _metadata_agent_name(metadata)
        if meta_name:
            return meta_name
        known = _nonblank_str(self.subagent_namespaces.get(sub_id))
        if known and known != "subagent":
            return known
        task_name = self._task_type_for_span(sub_id)
        if task_name:
            return task_name
        fb_name = _nonblank_str(fallback)
        if fb_name and fb_name not in _GENERIC_NODE_NAMES:
            return fb_name
        return known or _agent_name(None, sub_id) or "subagent"

    def _bind_span_task(self, sub_id: str, metadata: object = None) -> None:
        if sub_id in self.span_task_call:
            return
        if isinstance(metadata, Mapping):
            direct_tc = _nonblank_str(metadata.get("lc_subagent_tool_call_id"))
            if direct_tc:
                self.span_task_call[sub_id] = direct_tc
                self.task_call_span[direct_tc] = sub_id
                return
        parent_id = _parent_sub_id(sub_id)
        candidates = [
            (tc_id, info["subagent_type"])
            for tc_id, info in self.task_calls.items()
            if info.get("parent_id", "") == parent_id and tc_id not in self.task_call_span
        ]
        real_name = self.subagent_namespaces.get(sub_id)
        typed = [tc_id for tc_id, stype in candidates if stype and stype == real_name]
        if typed:
            chosen = typed[0]
        elif len(candidates) == 1 or (candidates and not real_name):
            chosen = candidates[0][0]
        else:
            return
        self.span_task_call[sub_id] = chosen
        self.task_call_span[chosen] = sub_id

    def _ensure_subagent(self, sub_id: str, metadata: object = None, fallback: object = None) -> list[MappedEvent]:
        if not sub_id:
            return []
        self._bind_span_task(sub_id, metadata)
        name = self._resolve_member_name(sub_id, metadata, fallback)
        self.subagent_namespaces[sub_id] = name
        if sub_id in self.subagents:
            prev = self.subagents[sub_id]
            was_fallback = prev["name"] == "subagent"
            upgraded = was_fallback and name != "subagent"
            prev["name"] = name
            if upgraded:
                return [("subagent.started", {"subagent_id": sub_id, "name": name, "status": "running"})]
            return []
        self.subagents[sub_id] = {"name": name, "started_mono": time.monotonic()}
        return [("subagent.started", {"subagent_id": sub_id, "name": name, "status": "running"})]

    def _register_task_calls(self, tool_calls: Iterable[Mapping[str, Any]], parent_sub_id: str) -> None:
        for tc in tool_calls:
            tc_id = _nonblank_str(tc.get("id"))
            name = _nonblank_str(tc.get("name"))
            args = tc.get("args") if isinstance(tc.get("args"), Mapping) else {}
            sub_type = _nonblank_str(args.get("subagent_type")) if isinstance(args, Mapping) else None
            if tc_id and name == "task" and sub_type and tc_id not in self.task_calls:
                self.task_calls[tc_id] = {"subagent_type": sub_type, "parent_id": parent_sub_id}

    def _on_message_chunk(self, sub_id: str, chunk: AIMessageChunk, metadata: object) -> list[MappedEvent]:
        if chunk.tool_calls:
            self._register_task_calls([tc for tc in chunk.tool_calls if isinstance(tc, Mapping)], sub_id)
        start_events = self._ensure_subagent(sub_id, metadata) if sub_id else []
        text = content_text(chunk.content)
        if not text:
            return start_events
        message_id = str(chunk.id or "msg")
        combined = self.buffers.get(message_id, "") + text
        self.buffers[message_id] = combined
        role = _role_for(sub_id)
        agent_name = self._resolve_member_name(sub_id, metadata) if sub_id else _agent_name(metadata, sub_id)
        self.buffer_meta[message_id] = (role, agent_name, sub_id)
        if role == "main":
            self.last_assistant_text = combined
        data: dict[str, Any] = {"text": text, "role": role, "agent_name": agent_name, "message_id": message_id}
        if sub_id:
            data["subagent_id"] = sub_id
        return [*start_events, ("message.delta", data)]

    def _collect_interrupts(self, raw: object) -> None:
        items = raw if isinstance(raw, (list, tuple)) else [raw]
        for intr in items:
            item = normalize_interrupt(intr)
            if item is not None:
                self.interrupts_map[item["id"]] = item

    def _on_full_messages(self, messages: list[Any], sub_id: str) -> list[MappedEvent]:
        events: list[MappedEvent] = []
        for msg in messages:
            if isinstance(msg, AIMessage):
                events.extend(self._on_ai_message(msg, sub_id))
            elif isinstance(msg, ToolMessage):
                events.extend(self._on_tool_message(msg, sub_id))
        return events

    def _tool_call_events(self, msg: AIMessage, sub_id: str) -> list[MappedEvent]:
        events: list[MappedEvent] = []
        raw_calls = [tc for tc in (msg.tool_calls or []) if isinstance(tc, Mapping)]
        self._register_task_calls(raw_calls, sub_id)
        owner_name = self._resolve_member_name(sub_id) if sub_id else "main"
        for tc in raw_calls:
            tc_id = str(tc.get("id") or "")
            if tc_id and tc_id not in self.tool_started_mono:
                self.tool_started_mono[tc_id] = time.monotonic()
                data: dict[str, Any] = {
                    "tool_call_id": tc_id,
                    "name": str(tc.get("name") or ""),
                    "args_redacted": _safe_args(tc.get("args") or {}, self.extra_env_refs),
                    "agent_name": owner_name,
                }
                if sub_id:
                    data["subagent_id"] = sub_id
                events.append(("tool.started", data))
        return events

    def _on_ai_message(self, msg: AIMessage, sub_id: str) -> list[MappedEvent]:
        events = self._ensure_subagent(sub_id, {"lc_agent_name": msg.name} if msg.name else None, msg.name) if sub_id else []
        events.extend(self._tool_call_events(msg, sub_id))
        usage = msg.usage_metadata
        msg_key = str(msg.id or f"seq-{len(self._counted_ai_ids)}")
        self._counted_ai_ids.add(msg_key)
        if usage and msg_key and msg_key not in self.usage_seen_ids:
            self.usage_seen_ids.add(msg_key)
            total = int(usage.get("total_tokens") or 0)
            self.token_fallback += total
            self.cost_fallback += total / 1000.0 * 0.002
        text = content_text(msg.content)
        if text and msg_key and msg_key not in self.completed_ids:
            self.completed_ids.add(msg_key)
            self.buffers.pop(msg_key, None)
            role = _role_for(sub_id)
            agent_name = self._resolve_member_name(sub_id, None, msg.name) if sub_id else _agent_name(None, sub_id)
            if role == "main":
                self.last_assistant_text = text
            data: dict[str, Any] = {
                "text": _safe_preview(text, _STATE_MESSAGE_LIMIT, self.extra_env_refs),
                "role": role,
                "agent_name": agent_name,
                "message_id": msg_key,
            }
            if sub_id:
                data["subagent_id"] = sub_id
            events.append(("message.completed", data))
        return events

    def _span_for_task_result(self, tc_id: str, tm: ToolMessage, parent_sub_id: str) -> str | None:
        bound = self.task_call_span.get(tc_id)
        if bound:
            return bound
        artifact = tm.artifact if isinstance(tm.artifact, Mapping) else {}
        cp_ns = _nonblank_str(artifact.get("checkpoint_ns")) if isinstance(artifact, Mapping) else None
        if cp_ns:
            if cp_ns in self.subagents:
                return cp_ns
            matches = [sid for sid in self.subagents if sid.endswith(f"|{cp_ns}")]
            if len(matches) == 1:
                return matches[0]
        open_for_parent = [
            sid
            for sid in self.subagents
            if sid not in self.subagent_finished_ids
            and _parent_sub_id(sid) == parent_sub_id
            and (tc_id in self.task_calls and self.subagents[sid]["name"] in {"subagent", self.task_calls[tc_id]["subagent_type"]})
        ]
        if tc_id in self.task_calls and len(open_for_parent) == 1:
            return open_for_parent[0]
        return None

    def _close_span(self, sub_id: str, status: str) -> list[MappedEvent]:
        if sub_id in self.subagent_finished_ids or sub_id not in self.subagents:
            return []
        self.subagent_finished_ids.add(sub_id)
        info = self.subagents[sub_id]
        duration = round((time.monotonic() - float(info["started_mono"])) * 1000, 2)
        name = self.subagent_namespaces.get(sub_id) or str(info.get("name") or sub_id)
        return [("subagent.finished", {"subagent_id": sub_id, "name": name, "status": status, "duration_ms": duration})]

    def _on_tool_message(self, tm: ToolMessage, ns_key: str = "") -> list[MappedEvent]:
        tc_id = str(tm.tool_call_id or "")
        sub_events: list[MappedEvent] = []
        is_task = (tc_id and tc_id in self.task_calls) or tm.name == "task"
        if is_task and tc_id:
            target = self._span_for_task_result(tc_id, tm, ns_key)
            if target:
                if target not in self.span_task_call:
                    self.span_task_call[target] = tc_id
                    self.task_call_span[tc_id] = target
                tm_status = str(getattr(tm, "status", None) or "success")
                sub_events = self._close_span(target, "failed" if tm_status == "error" else "succeeded")
        if not tc_id or tc_id in self.tool_finished_ids:
            return sub_events
        self.tool_finished_ids.add(tc_id)
        start = self.tool_started_mono.get(tc_id)
        duration = round((time.monotonic() - start) * 1000, 2) if start is not None else 0.0
        finished: MappedEvent = (
            "tool.finished",
            {
                "tool_call_id": tc_id,
                "name": str(tm.name or ""),
                "status": str(getattr(tm, "status", None) or "success"),
                "summary_redacted": _safe_preview(content_text(tm.content), _PREVIEW_LIMIT, self.extra_env_refs),
                "duration_ms": duration,
            },
        )
        return [*sub_events, finished]

    def flush_uncompleted(self) -> list[MappedEvent]:
        """Emit `message.completed` for streamed messages that had no final update message."""
        events: list[MappedEvent] = []
        for message_id, text in self.buffers.items():
            if message_id not in self.completed_ids and text:
                role, agent_name, sub_id = self.buffer_meta.get(message_id, ("main", "main", ""))
                data: dict[str, Any] = {
                    "text": _safe_preview(text, _STATE_MESSAGE_LIMIT, self.extra_env_refs),
                    "role": role,
                    "agent_name": agent_name,
                    "message_id": message_id,
                }
                if sub_id:
                    data["subagent_id"] = sub_id
                events.append(("message.completed", data))
        self.buffers.clear()
        return events

    def finish_subagents(self, *, interrupted: bool = False, status: str | None = None) -> list[MappedEvent]:
        """Close any still-open subagent spans (fallback for spans not closed by task results)."""
        target_status = status or ("interrupted" if interrupted else "succeeded")
        events: list[MappedEvent] = []
        for sub_id in list(self.subagents):
            events.extend(self._close_span(sub_id, target_status))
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
