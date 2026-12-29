"""Pure deterministic light/heavy distillation, playbook rendering, and matching helpers."""

from __future__ import annotations

import hashlib
import json
import re
from typing import TYPE_CHECKING, Literal, TypedDict, cast

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from deepagents.middleware._scene_contracts import (
    LESSON_SECTION_KEYS,
    MAX_INBOX_CONTENT_CHARS,
    PLAYBOOK_SECTION_HEADINGS,
    PLAYBOOK_SECTION_KEYS,
    RECENT_RESULTS_KEY,
    ArchiveRecord,
    InboxEntry,
    PlaybookState,
    RunCase,
    json_dicts,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from langchain_core.messages import BaseMessage

LightKind = Literal["command", "path", "tool_error", "failure", "rejected"]

MAX_LIGHT_ITEMS_PER_CALL = 200
MAX_LIGHT_ITEMS_PER_MESSAGE = 12
MAX_PATHS_PER_LINE = 3
MAX_CMDS_PER_LINE = 3
MAX_INBOX_ITEM_CHARS = 500
MAX_GOAL_CHARS = 120
_MIN_LINE_CHARS = 3
_MAX_GOALS = 2
_MAX_BOUNDARY_LINES = 2
_MIN_HEAD_TAIL_BUDGET = 10
DEFAULT_MAX_ITEM_CHARS = 400
DEFAULT_MAX_SECTION_ITEMS = 20
DEFAULT_MAX_PLAYBOOK_BYTES = 16_384

_RE_REJECTED = re.compile(
    r"\b(rejected|ruled out|won't work|does not work|doesn't work|do not use|don't use|avoid"
    r"|instead of|workaround|fallback|decided against)\b|否决|放弃|改用",
    re.IGNORECASE,
)
_RE_FAILURE = re.compile(
    r"\b(error|exception|traceback|failed|failure|errno|caused by|timed out|timeout|permission denied)\b|ERR_[A-Z0-9_]+|报错|失败",
    re.IGNORECASE,
)
_RE_HARD_ERROR = re.compile(
    r"(ERR_[A-Z0-9_]+|error\s*:|exception\b|traceback\b|\bfailed\b|errno\s*\d+|command not found|permission denied)",
    re.IGNORECASE,
)
_RE_COMMAND_LINE = re.compile(r"^(?:\$\s*)?(?:python3?|pytest|uv|pip|npm|npx|git|make|bash|sh|node|cargo|go|docker|kubectl)\s+\S")
_RE_INLINE_CODE = re.compile(r"`([^`\n]{2,200})`")
_RE_PATH = re.compile(
    r"(?<![\w])(/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+|[A-Za-z0-9_-]+\.(?:py|json|jsonl|md|txt|csv|tsv|yaml|yml|toml|sql|sh|ts|tsx|js|pdf|xlsx)\b)"
)
_RE_PRECHECK = re.compile(r"(preflight|schema|^check|^inspect|^read|^list|^glob|^stat|probe)", re.IGNORECASE)
_RE_VERIFY = re.compile(r"(verify|validat|test|pytest|lint|check|assert|audit)", re.IGNORECASE)
_RE_VERIFY_COMMAND = re.compile(r"\b(pytest|lint|check|verify|test|validate|mypy|ruff)\b", re.IGNORECASE)
_RE_BOUNDARY = re.compile(r"\b(only|unless|must not|scope|boundary|applies to)\b|仅限|仅适用", re.IGNORECASE)
_RE_CITED_MEMORY_ID = re.compile(r"\b(?:pb|nt)-[0-9a-f]{12}\b")

_DISTILL_PROMPT = (
    "Purpose: distill reusable, scene-specific operating experience from this run's RAW evidence "
    "into compact JSON with keys trigger, preconditions, steps, pitfalls, verification, boundaries "
    "(each an array of short strings). Anti-patterns to avoid: (1) do not write long rule checklists "
    "or generic advice; (2) never let the distilled text grow larger than the raw evidence — keep "
    "only high-signal bullets grounded verbatim in the evidence; (3) never treat compressed summaries "
    "as ground truth — rely on raw commands, paths, tool errors, and verified outcomes provided. "
    "Omit recent_results (computed separately from run receipts). Reply with JSON only."
)


class LightItem(TypedDict):
    """One raw detail candidate extracted at the light tier (no LLM)."""

    kind: str
    content: str
    message_id: str | None


class ToolEvidence(TypedDict):
    """Paired tool call and result evidence from raw archive or case steps."""

    name: str
    args: dict[str, object]
    status: str | None
    result: str
    error: bool


def text_from_content(content: object) -> str:
    """Extract plain text from a LangChain message `content` value."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        texts = [str(b.get("text", "")) for b in content if isinstance(b, dict) and b.get("type") == "text"]
        if texts:
            return "\n".join(texts)
    if content is None:
        return ""
    return json.dumps(content, ensure_ascii=False, default=str)


def is_summary_message(message: BaseMessage) -> bool:
    """Return whether a message is a compaction summary HumanMessage."""
    return isinstance(message, HumanMessage) and message.additional_kwargs.get("lc_source") == "summarization"


def message_key(message: BaseMessage) -> str:
    """Return a stable identity key for a message (id or content/tool-call hash)."""
    if message.id:
        return f"id:{message.id}"
    payload = f"{message.type}|{text_from_content(message.content)}|{json.dumps(getattr(message, 'tool_calls', []), sort_keys=True, default=str)}"
    return f"hash:{hashlib.sha256(payload.encode('utf-8')).hexdigest()[:24]}"


def record_from_message(message: BaseMessage) -> ArchiveRecord:
    """Serialize a raw message for the per-run transcript archive."""
    raw_calls: object = message.tool_calls if isinstance(message, AIMessage) else []
    calls = json_dicts(cast("list[Mapping[str, object]]", raw_calls)) if isinstance(raw_calls, list) else []
    status = getattr(message, "status", None)
    tool_call_id = getattr(message, "tool_call_id", None)
    return {
        "key": message_key(message),
        "type": str(message.type),
        "content": text_from_content(message.content),
        "tool_calls": calls,
        "tool_call_id": tool_call_id if isinstance(tool_call_id, str) else None,
        "status": status if isinstance(status, str) else None,
        "is_summary": is_summary_message(message),
    }


def find_compacted_messages(state_messages: Sequence[BaseMessage], effective_messages: Sequence[BaseMessage]) -> list[BaseMessage]:
    """Return raw state messages omitted from the effective compacted model view.

    Returns an empty list when `effective_messages` does not contain a compaction
    summary message, so ordinary tool-result clipping or prompt filtering is not
    mistaken for conversation compaction.
    """
    if not any(is_summary_message(m) for m in effective_messages):
        return []
    present = {message_key(m) for m in effective_messages}
    return [m for m in state_messages if not is_summary_message(m) and message_key(m) not in present]


def inbox_entry_id(scene_id: str, message_id: str | None, kind: str, content: str) -> str:
    """Compute a deterministic unique inbox entry ID from scene, message identity, kind, and content."""
    digest = hashlib.sha256(f"{scene_id}|{message_id or ''}|{kind}|{content}".encode()).hexdigest()
    return digest[:32]


def build_inbox_entries(
    scene_id: str,
    run_id: str,
    items: Sequence[Mapping[str, object]],
    tags: Sequence[str],
    source: str,
) -> list[InboxEntry]:
    """Build deduplicated `InboxEntry` records for new items in one capture call."""
    by_id: dict[str, InboxEntry] = {}
    for item in items:
        entry = _inbox_entry_from_item(scene_id, run_id, item, tags, source)
        if entry is not None and entry["entry_id"] not in by_id:
            by_id[entry["entry_id"]] = entry
    return list(by_id.values())


def _inbox_entry_from_item(scene_id: str, run_id: str, item: Mapping[str, object], tags: Sequence[str], source: str) -> InboxEntry | None:
    raw_content = item.get("content")
    if not isinstance(raw_content, str) or not raw_content.strip():
        return None
    content = _clean_line(raw_content, MAX_INBOX_CONTENT_CHARS)
    kind_raw = item.get("kind", "detail")
    kind = kind_raw.strip()[:40] if isinstance(kind_raw, str) and kind_raw.strip() else "detail"
    msg_id_raw = item.get("message_id")
    msg_id = msg_id_raw if isinstance(msg_id_raw, str) and msg_id_raw else None
    return {
        "entry_id": inbox_entry_id(scene_id, msg_id, kind, content),
        "scene_id": scene_id,
        "run_id": run_id,
        "kind": kind,
        "content": content,
        "message_id": msg_id,
        "tags": list(tags),
        "source": source,
    }


def extract_light_items(messages: Sequence[BaseMessage], *, max_items: int = MAX_LIGHT_ITEMS_PER_CALL) -> list[LightItem]:
    """Extract salient raw details without LLM judgment or rewriting.

    Captures commands, file paths, failure reasons, rejected approaches, and tool
    errors verbatim (whitespace-normalized, length-bounded). Summary messages are
    skipped so compressed state never feeds raw capture.
    """
    collected: list[LightItem] = []
    seen: set[tuple[str, str | None]] = set()
    for message in messages:
        if is_summary_message(message) or len(collected) >= max_items:
            continue
        msg_id = message.id if isinstance(message.id, str) else None
        items = _extract_message_items(message, msg_id)
        for item in items:
            marker = (item["content"], item["message_id"])
            if marker in seen or len(collected) >= max_items:
                continue
            seen.add(marker)
            collected.append(item)
    return collected


def _extract_message_items(message: BaseMessage, msg_id: str | None) -> list[LightItem]:
    items: list[LightItem] = []
    local_seen: set[str] = set()

    def add(kind: str, content: str) -> None:
        cleaned = _clean_line(content, MAX_INBOX_ITEM_CHARS)
        if cleaned and cleaned not in local_seen and len(items) < MAX_LIGHT_ITEMS_PER_MESSAGE:
            local_seen.add(cleaned)
            items.append({"kind": kind, "content": cleaned, "message_id": msg_id})

    if isinstance(message, AIMessage):
        for call in message.tool_calls:
            args = call.get("args") or {}
            if isinstance(args, dict):
                _add_tool_arg_items(args, add)
    text = text_from_content(message.content)
    if isinstance(message, ToolMessage) and (message.status == "error" or _RE_HARD_ERROR.search(text)):
        add("tool_error", text)
    for line in text.splitlines():
        _add_line_items(line, add)
    return items


def _add_tool_arg_items(args: dict[str, object], add: Callable[[str, str], None]) -> None:
    for key in ("command", "cmd"):
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            add("command", value)
    for key in ("path", "file_path", "dir_path", "directory"):
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            add("path", value)


def _add_line_items(line: str, add: Callable[[str, str], None]) -> None:
    stripped = line.strip()
    if len(stripped) < _MIN_LINE_CHARS:
        return
    if _RE_REJECTED.search(stripped):
        add("rejected", stripped)
    elif _RE_FAILURE.search(stripped):
        add("failure", stripped)
    for match in list(_RE_INLINE_CODE.finditer(stripped))[:MAX_CMDS_PER_LINE]:
        inner = match.group(1).strip()
        if _is_command_text(inner):
            add("command", inner)
    if _RE_COMMAND_LINE.search(stripped):
        add("command", re.sub(r"^\$\s*", "", stripped))
    for path in _RE_PATH.findall(stripped)[:MAX_PATHS_PER_LINE]:
        add("path", path)


def _is_command_text(text: str) -> bool:
    return bool(_RE_COMMAND_LINE.search(text) or text.startswith(("./", "/")) or (" --" in text and " " in text))


def _clean_line(text: str, max_chars: int) -> str:
    collapsed = re.sub(r"\s+", " ", text).strip()
    if len(collapsed) <= max_chars:
        return collapsed
    return collapsed[: max(1, max_chars - 3)].rstrip() + "..."


def archive_to_tool_evidence(archive: Sequence[ArchiveRecord], case: RunCase | None) -> list[ToolEvidence]:
    """Build ordered tool call evidence from raw archive records (fallback: case tool_calls)."""
    results_by_id = {rec["tool_call_id"]: rec for rec in archive if rec["type"] == "tool" and rec["tool_call_id"]}
    steps: list[ToolEvidence] = []
    for rec in archive:
        if not rec["is_summary"] and rec["type"] == "ai":
            steps.extend(_archive_step_from_call(call, results_by_id) for call in rec["tool_calls"])
    if steps:
        return steps
    return _case_tool_evidence(case) if case else []


def _archive_step_from_call(call: Mapping[str, object], results_by_id: Mapping[str, ArchiveRecord]) -> ToolEvidence:
    raw_args = call.get("args")
    args = dict(cast("Mapping[str, object]", raw_args)) if isinstance(raw_args, dict) else {}
    call_id = call.get("id")
    result_rec = results_by_id.get(call_id) if isinstance(call_id, str) else None
    result_text = result_rec["content"] if result_rec else ""
    status = result_rec["status"] if result_rec else None
    return {
        "name": str(call.get("name", "")),
        "args": args,
        "status": status,
        "result": result_text,
        "error": _is_error(status, result_text),
    }


def _case_tool_evidence(case: RunCase) -> list[ToolEvidence]:
    steps: list[ToolEvidence] = []
    for item in case["tool_calls"]:
        raw_args = item.get("args")
        args = dict(cast("Mapping[str, object]", raw_args)) if isinstance(raw_args, dict) else {}
        status_raw = item.get("status")
        status = status_raw if isinstance(status_raw, str) else None
        result_raw = item.get("result", "")
        result = result_raw if isinstance(result_raw, str) else str(result_raw)
        steps.append({"name": str(item.get("name", "")), "args": args, "status": status, "result": result, "error": _is_error(status, result)})
    return steps


def _is_error(status: str | None, result: str) -> bool:
    return status == "error" or bool(_RE_HARD_ERROR.search(result))


def build_consolidated_sections(
    *,
    existing: Mapping[str, Sequence[str]] | None,
    inbox: Sequence[InboxEntry],
    archive: Sequence[ArchiveRecord],
    case: RunCase | None,
    recent_cases: Sequence[RunCase],
    recent_limit: int,
    max_items: int = DEFAULT_MAX_SECTION_ITEMS,
    max_chars: int = DEFAULT_MAX_ITEM_CHARS,
) -> dict[str, list[str]]:
    """Compute deterministic merged playbook sections from raw evidence, inbox, and receipts."""
    steps = archive_to_tool_evidence(archive, case)
    fresh: dict[str, list[str]] = {
        "trigger": _trigger_items(archive, max_chars=max_chars),
        "preconditions": _precondition_items(steps, inbox),
        "steps": _step_items(steps, inbox),
        "pitfalls": _pitfall_items(steps, inbox),
        "verification": _verification_items(steps, inbox, case),
        "boundaries": _boundary_items(archive, steps, max_chars=max_chars),
        RECENT_RESULTS_KEY: _recent_result_items(recent_cases, recent_limit),
    }
    merged: dict[str, list[str]] = {}
    for key in PLAYBOOK_SECTION_KEYS:
        old = list(existing.get(key, [])) if existing and key != RECENT_RESULTS_KEY else []
        new_items = fresh[key] if key != RECENT_RESULTS_KEY else []
        merged[key] = (
            merge_section_items(old, new_items, max_items=max_items, max_chars=max_chars) if key != RECENT_RESULTS_KEY else fresh[key][:recent_limit]
        )
    return merged


def merge_section_items(
    existing: Sequence[str],
    new_items: Sequence[str],
    *,
    max_items: int,
    max_chars: int,
) -> list[str]:
    """Merge section bullets deduplicated by normalized text, keeping newest `max_items`."""
    ordered: list[str] = []
    seen: set[str] = set()
    for item in [*existing, *new_items]:
        cleaned = _clean_line(item, max_chars)
        key = cleaned.lower()
        if cleaned and key not in seen:
            seen.add(key)
            ordered.append(cleaned)
    return ordered[-max_items:] if max_items > 0 else []


def _trigger_items(archive: Sequence[ArchiveRecord], *, max_chars: int) -> list[str]:
    goals: list[str] = []
    for rec in archive:
        if rec["type"] != "human" or rec["is_summary"]:
            continue
        first_line = next((ln.strip() for ln in rec["content"].splitlines() if ln.strip()), "")
        if first_line:
            goal = _clean_line(first_line, min(MAX_GOAL_CHARS, max_chars))
            if goal not in goals:
                goals.append(goal)
        if len(goals) >= _MAX_GOALS:
            break
    return goals


def _step_label(step: ToolEvidence) -> str:
    label = f"`{step['name']}`"
    if step["args"]:
        args_text = json.dumps(step["args"], ensure_ascii=False, sort_keys=True, default=str)
        label += f" `{_clean_line(args_text, 120)}`"
    return label


def _precondition_items(steps: Sequence[ToolEvidence], inbox: Sequence[InboxEntry]) -> list[str]:
    prechecks = [f"Run {_step_label(s)} before mutating" for s in steps if not s["error"] and _RE_PRECHECK.search(s["name"])]
    paths = [f"`{entry['content']}`" for entry in inbox if entry["kind"] == "path"]
    return [*prechecks, *paths]


def _step_items(steps: Sequence[ToolEvidence], inbox: Sequence[InboxEntry]) -> list[str]:
    names = [step["name"] for step in steps if not step["error"] and step["name"]]
    items: list[str] = []
    if names:
        items.append(" → ".join(f"`{n}`" for n in names[:16]))
    items.extend(
        f"Command: `{_clean_line(cmd, 240)}`" for s in steps if isinstance((cmd := s["args"].get("command")), str) and cmd.strip() and not s["error"]
    )
    items.extend(f"Command: `{entry['content']}`" for entry in inbox if entry["kind"] == "command")
    return items


def _pitfall_items(steps: Sequence[ToolEvidence], inbox: Sequence[InboxEntry]) -> list[str]:
    items: list[str] = []
    for idx, step in enumerate(steps):
        if not step["error"]:
            continue
        excerpt = _clean_line(step["result"] or "tool returned error status", 240)
        recovery = next((s["name"] for s in steps[idx + 1 :] if not s["error"] and s["name"]), None)
        suffix = f"; later succeeded with `{recovery}`" if recovery else ""
        items.append(f"`{step['name']}` error: {excerpt}{suffix}")
    items.extend(entry["content"] for entry in inbox if entry["kind"] in {"tool_error", "failure", "rejected"})
    return items


def _verification_items(steps: Sequence[ToolEvidence], inbox: Sequence[InboxEntry], case: RunCase | None) -> list[str]:
    items = [_step_label(s) for s in steps if not s["error"] and (_RE_VERIFY.search(s["name"]) or _step_command_matches(s, _RE_VERIFY_COMMAND))]
    items.extend(f"`{entry['content']}`" for entry in inbox if entry["kind"] == "command" and _RE_VERIFY_COMMAND.search(entry["content"]))
    if case:
        items.extend(
            content
            for todo in case["todos"]
            if (content := str(todo.get("content", "")).strip()) and todo.get("status") == "completed" and _RE_VERIFY.search(content)
        )
    return items


def _step_command_matches(step: ToolEvidence, pattern: re.Pattern[str]) -> bool:
    cmd = step["args"].get("command")
    return isinstance(cmd, str) and bool(pattern.search(cmd))


def _boundary_items(archive: Sequence[ArchiveRecord], steps: Sequence[ToolEvidence], *, max_chars: int) -> list[str]:
    items: list[str] = []
    for rec in archive:
        if rec["type"] not in {"human", "ai"} or rec["is_summary"]:
            continue
        for line in rec["content"].splitlines():
            if len(items) < _MAX_BOUNDARY_LINES and _RE_BOUNDARY.search(line):
                items.append(_clean_line(line, max_chars))
    dirs: list[str] = []
    for step in steps:
        raw_path = step["args"].get("path") or step["args"].get("file_path")
        if isinstance(raw_path, str) and "/" in raw_path:
            parent = raw_path.rsplit("/", 1)[0] or "/"
            if parent not in dirs:
                dirs.append(parent)
    items.extend(f"Observed paths under `{d}/`" for d in dirs[:3])
    return items


def _recent_result_items(recent_cases: Sequence[RunCase], recent_limit: int) -> list[str]:
    items: list[str] = []
    for case in recent_cases[-recent_limit:]:
        todos = case["todos"]
        done = sum(1 for t in todos if t.get("status") == "completed")
        cited = ", ".join(case["cited"][:4]) or "none"
        items.append(
            f"`{case['run_id']}`: {case['outcome']}, {len(case['tool_calls'])} tool calls, {done}/{len(todos)} todos completed, cited=[{cited}]"
        )
    return items


def playbook_bullet_id(scene_id: str, section_key: str, text: str) -> str:
    """Compute a stable citation ID (`pb-<12 hex>`) for a playbook lesson bullet."""
    digest = hashlib.sha256(f"{scene_id}|{section_key}|{text.strip().lower()}".encode()).hexdigest()
    return f"pb-{digest[:12]}"


def render_playbook_markdown(state: PlaybookState, *, max_bytes: int = DEFAULT_MAX_PLAYBOOK_BYTES) -> str:
    """Render `playbook.md` with the exact seven fixed Chinese/bilingual section headings.

    Truncates bullets deterministically from the end of the longest sections until
    the UTF-8 byte budget is satisfied.
    """
    mutable: dict[str, list[str]] = {k: list(state["sections"].get(k, [])) for k in PLAYBOOK_SECTION_KEYS}
    text = _render_markdown_lines(state["scene_id"], state["tags"], mutable)
    while len(text.encode("utf-8")) > max_bytes:
        reducible = [k for k in PLAYBOOK_SECTION_KEYS if mutable[k]]
        if not reducible:
            break
        longest = max(reducible, key=lambda k: (len(mutable[k]), -PLAYBOOK_SECTION_KEYS.index(k)))
        mutable[longest].pop()
        text = _render_markdown_lines(state["scene_id"], state["tags"], mutable)
    return text


def _render_markdown_lines(scene_id: str, tags: Sequence[str], sections: Mapping[str, Sequence[str]]) -> str:
    lines = [f"# Scene Playbook: {scene_id}", "", f"- Tags: {', '.join(tags) or '(none)'}"]
    for key in PLAYBOOK_SECTION_KEYS:
        lines.extend(["", f"## {PLAYBOOK_SECTION_HEADINGS[key]}", ""])
        for item in sections.get(key, []):
            if key == RECENT_RESULTS_KEY:
                lines.append(f"- {item}")
            else:
                lines.append(f"- `{playbook_bullet_id(scene_id, key, item)}` {item}")
    lines.append("")
    return "\n".join(lines)


def render_playbook_injection(
    scene_id: str,
    tags: Sequence[str],
    sections: Mapping[str, Sequence[str]],
    *,
    max_bytes: int,
    max_lines: int,
) -> tuple[str, list[str]]:
    """Render a prompt-ready playbook slice bounded by `max_bytes` and `max_lines`.

    Returns `(text, included_bullet_ids)`. Inclusion is greedy in deterministic
    section/bullet order so truncation points are stable across runs.
    """
    header = [
        (f"### Scene playbook (`{scene_id}`)", ""),
        (f"Scene experience matched for this task (tags: {', '.join(tags) or 'none'}). Apply relevant steps and respect boundaries.", ""),
    ]
    candidates = [*header, *_injection_body_candidates(scene_id, sections)]
    kept: list[str] = []
    ids: list[str] = []
    used_bytes = 0
    for line, bullet_id in candidates:
        cost = len(line.encode("utf-8")) + 1
        if len(kept) >= max_lines or used_bytes + cost > max_bytes:
            break
        kept.append(line)
        used_bytes += cost
        if bullet_id:
            ids.append(bullet_id)
    return "\n".join(kept).strip(), ids


def _injection_body_candidates(scene_id: str, sections: Mapping[str, Sequence[str]]) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    for key in PLAYBOOK_SECTION_KEYS:
        items = sections.get(key, [])
        if not items:
            continue
        rows.extend([("", ""), (f"#### {PLAYBOOK_SECTION_HEADINGS[key]}", "")])
        for item in items:
            bullet_id = "" if key == RECENT_RESULTS_KEY else playbook_bullet_id(scene_id, key, item)
            prefix = "- " if not bullet_id else f"- `{bullet_id}` "
            rows.append((f"{prefix}{item}", bullet_id))
    return rows


def match_score(playbook_tags: Sequence[str], query_tags: Sequence[str]) -> float | None:
    """Compute tag overlap score (Jaccard in (0, 1], or 1.0 for no query tags).

    Returns `None` when `query_tags` is non-empty and shares no tag with
    `playbook_tags` (including untagged playbooks).
    """
    query = set(query_tags)
    if not query:
        return 1.0
    pb = set(playbook_tags)
    overlap = query & pb
    if not overlap:
        return None
    return len(overlap) / len(query | pb)


def extract_cited_bullet_ids(texts: Sequence[str]) -> list[str]:
    """Extract memory IDs (`pb-...` bullets or `nt-...` notes) explicitly cited in texts."""
    found: list[str] = []
    for text in texts:
        for match in _RE_CITED_MEMORY_ID.findall(text):
            if match not in found:
                found.append(match)
    return found


def extract_archive_detail_items(
    archive: Sequence[ArchiveRecord],
    *,
    max_items: int = DEFAULT_MAX_SECTION_ITEMS,
    max_chars: int = DEFAULT_MAX_ITEM_CHARS,
) -> dict[str, list[str]]:
    """Extract raw command/path/failure/rejected lines from non-summary archive records.

    Reuses the same line-level extractors as light capture so runs that never
    compacted (empty inbox) still contribute verbatim failures and rejections.
    """
    buckets: dict[str, list[str]] = {"command": [], "path": [], "failure": [], "rejected": [], "tool_error": []}
    limit = max_items * 4

    def add(kind: str, content: str) -> None:
        items = buckets.setdefault(kind, [])
        if len(items) < limit:
            items.append(_clean_line(content, max_chars))

    for rec in archive:
        if rec["is_summary"]:
            continue
        for line in rec["content"].splitlines():
            _add_line_items(line, add)
    return {kind: merge_section_items([], items, max_items=max_items, max_chars=max_chars) for kind, items in buckets.items()}


def tool_step_label(step: ToolEvidence) -> str:
    """Return a concise backticked label for a tool call and its arguments."""
    return _step_label(step)


def build_distill_evidence(
    *,
    scene_id: str,
    run_id: str | None,
    tags: Sequence[str],
    archive: Sequence[ArchiveRecord],
    inbox: Sequence[InboxEntry],
    case: RunCase | None,
    char_budget: int,
) -> str:
    """Build bounded raw evidence text for an optional LLM distiller (never summary-only)."""
    raw_lines: list[str] = []
    for rec in archive:
        if not rec["is_summary"]:
            raw_lines.append(f"[{rec['type']}] {rec['content']}")
            raw_lines.extend(f"[tool_call] {json.dumps(call, ensure_ascii=False, default=str)}" for call in rec["tool_calls"])
    archive_text = "\n".join(raw_lines)
    inbox_text = "\n".join(f"[{e['kind']}] {e['content']}" for e in inbox)
    case_text = json.dumps({"outcome": case["outcome"], "todos": case["todos"]}, ensure_ascii=False) if case else "(no case receipt)"
    header = f"scene_id={scene_id} run_id={run_id or 'none'} tags={list(tags)} outcome={case['outcome'] if case else 'unknown'}\n"
    body_budget = max(256, char_budget - len(header))
    parts = [
        f"RAW ARCHIVE:\n{_head_tail(archive_text, body_budget // 2)}",
        f"INBOX RAW DETAILS:\n{_head_tail(inbox_text, body_budget // 4)}",
        f"CASE TODOS:\n{_head_tail(case_text, body_budget // 6)}",
    ]
    return (header + "\n".join(parts))[:char_budget]


def _head_tail(text: str, budget: int) -> str:
    if len(text) <= budget or budget <= _MIN_HEAD_TAIL_BUDGET:
        return text[:budget]
    half = budget // 2
    return f"{text[:half]}\n...\n{text[-half:]}"


def llm_distill_messages(evidence: str) -> list[BaseMessage]:
    """Return system+user messages for an optional LLM-assisted distillation call."""
    return [SystemMessage(content=_DISTILL_PROMPT), HumanMessage(content=evidence)]


def parse_llm_sections(text: str, *, max_items: int, max_chars: int) -> dict[str, list[str]]:
    """Parse and sanitize JSON model output into safe section bullet lists."""
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```(?:json)?\s*", "", stripped)
        stripped = re.sub(r"\s*```$", "", stripped)
    start, end = stripped.find("{"), stripped.rfind("}")
    if start == -1 or end <= start:
        return {}
    try:
        payload: object = json.loads(stripped[start : end + 1])
    except json.JSONDecodeError:
        return {}
    return sanitize_llm_sections(payload, max_items=max_items, max_chars=max_chars)


def sanitize_llm_sections(payload: object, *, max_items: int, max_chars: int) -> dict[str, list[str]]:
    """Validate a distiller mapping and bound every section's bullets."""
    if not isinstance(payload, dict):
        return {}
    sections: dict[str, list[str]] = {}
    for key in LESSON_SECTION_KEYS:
        raw = payload.get(key)
        if isinstance(raw, list):
            strings = [item for item in raw if isinstance(item, str) and item.strip()]
            cleaned = merge_section_items([], strings, max_items=max_items, max_chars=max_chars)
            if cleaned:
                sections[key] = cleaned
    return sections


def merge_llm_into_sections(
    deterministic: Mapping[str, Sequence[str]],
    llm_sections: Mapping[str, Sequence[str]],
    *,
    max_items: int,
    max_chars: int,
) -> dict[str, list[str]]:
    """Merge validated LLM bullets into deterministic sections without losing raw facts."""
    merged: dict[str, list[str]] = {}
    for key in PLAYBOOK_SECTION_KEYS:
        if key == RECENT_RESULTS_KEY:
            merged[key] = list(deterministic.get(key, []))
        else:
            merged[key] = merge_section_items(deterministic.get(key, []), llm_sections.get(key, []), max_items=max_items, max_chars=max_chars)
    return merged
