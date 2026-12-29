"""Contracts, deterministic drafting, and index rendering for scene topic notes."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import cast

import yaml
from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage

from deepagents.middleware._scene_contracts import (
    DEFAULT_INDEX_MAX_BYTES,
    DEFAULT_INDEX_MAX_LINES,
    DEFAULT_MAX_NOTE_CHARS,
    MAX_NOTE_SOURCE_RUNS,
    MAX_NOTE_SUMMARY_CHARS,
    ArchiveRecord,
    DistillInput,
    InboxEntry,
    RunCase,
    validate_segment,
    validate_tags,
)
from deepagents.middleware._scene_distill import (
    DEFAULT_MAX_ITEM_CHARS,
    DEFAULT_MAX_SECTION_ITEMS,
    archive_to_tool_evidence,
    build_consolidated_sections,
    extract_archive_detail_items,
    sanitize_llm_sections,
    tool_step_label,
)

logger = logging.getLogger(__name__)

NOTE_TYPES = frozenset({"user", "feedback", "project", "reference", "procedure"})
"""Built-in Claude-style note categories plus scene procedure experience."""

INDEX_PURPOSE_HINT = (
    "Prior experience for this scene is indexed below. Read relevant notes with "
    "read_scene_note(path) when useful, and treat them as experience to verify against the current task."
)

_RE_NOTE_ID = re.compile(r"nt-[0-9a-f]{12}")
_RE_NOTE_FILE = re.compile(r"(nt-[0-9a-f]{12})\.md")
_RE_REL_NOTE_FILE = re.compile(r"notes/(nt-[0-9a-f]{12})\.md")
_RE_NOTE_TYPE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_RE_CONTROL_EXCEPT_NL_TAB = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_RE_CONTROL_ALL = re.compile(r"[\x00-\x1f\x7f]")
_RE_TAG_TOKEN = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
_HEADING_RE = re.compile(r"^#{1,6}\s+\S")
_FRONTMATTER_OPEN = "---\n"
_FRONTMATTER_CLOSE = "\n---\n"
_INTRO_BLOCK_KEY = "\x00intro"
_CONTROL_CODE_MAX = 31
_DELETE_CODE = 127
_SUMMARY_HIGHLIGHT_CHARS = 64
_TITLE_MAX_CHARS = 120

_SECTION_NOTE_LAYOUT: dict[str, tuple[str, str, str]] = {
    "trigger": ("project", "Trigger context", "section-trigger"),
    "preconditions": ("procedure", "Preconditions and inputs", "section-preconditions"),
    "steps": ("procedure", "Effective steps", "section-steps"),
    "pitfalls": ("feedback", "Pitfalls and avoidances", "section-pitfalls"),
    "verification": ("procedure", "Verification checks", "section-verification"),
    "boundaries": ("project", "Boundaries and scope", "section-boundaries"),
}

_NOTE_DISTILL_PROMPT = (
    "Purpose: distill reusable, scene-specific memory notes from RAW run evidence into JSON "
    '{"notes": [{"type": ..., "summary": ..., "tags": [...], "body": ...}]}. '
    "Use type values such as procedure, feedback, project, user, reference (or a short lowercase token). "
    "Summaries must be a single concise line for an index. Bodies are free-form Markdown with natural "
    "headings and concise bullets (never force fixed sections); keep only evidence-grounded lessons, "
    "commands, paths, and pitfalls. Omit categories with no evidence. Reply with JSON only."
)

NoteDistiller = Callable[[DistillInput], object | Awaitable[object]]
"""Custom note-mode distiller returning note specs, a `notes` mapping, or section mappings."""


@dataclass(frozen=True)
class SceneNote:
    """A parsed scene topic note with YAML frontmatter and free-form Markdown body.

    !!! warning "Experimental"

        Scene topic notes and their frontmatter are experimental and may evolve.

    Attributes:
        id: Note identifier (`nt-` followed by 12 lowercase hex characters).
        type: Validated lowercase note type (for example `procedure` or `feedback`).
        tags: Validated lowercase tags.
        summary: Single-line summary displayed in `MEMORY.md` and prompt index.
        source_run_ids: Run IDs that contributed to this note, in first-seen order.
        body: Markdown body following the frontmatter block.
        content: Full note Markdown text including frontmatter.
    """

    id: str
    type: str
    tags: list[str]
    summary: str
    source_run_ids: list[str]
    body: str
    content: str


@dataclass(frozen=True)
class NoteDraft:
    """Validated candidate note before merging with any on-disk version."""

    note_id: str
    type: str
    summary: str
    tags: list[str]
    body: str


def is_note_id(value: object) -> bool:
    """Return whether `value` has the exact `nt-<12 lowercase hex>` format."""
    return isinstance(value, str) and _RE_NOTE_ID.fullmatch(value) is not None


def validate_note_id(value: object) -> str:
    """Validate and return a note ID (`nt-` plus 12 lowercase hex characters)."""
    if not is_note_id(value):
        msg = f"note_id must match nt-<12 lowercase hex>, got {value!r}"
        raise ValueError(msg)
    return validate_segment(cast("str", value), "note_id")


def validate_note_type(value: object) -> str:
    """Validate a lowercase token note type (`^[a-z][a-z0-9_-]{0,31}$`)."""
    if not isinstance(value, str) or _RE_NOTE_TYPE.fullmatch(value) is None:
        msg = f"note type must match ^[a-z][a-z0-9_-]{{0,31}}$, got {value!r}"
        raise ValueError(msg)
    return value


def note_id_for(scene_id: str, note_type: str, topic_key: str) -> str:
    """Compute a deterministic note ID from scene, type, and normalized topic key."""
    scene = validate_segment(scene_id, "scene_id")
    kind = validate_note_type(note_type)
    topic = " ".join(str(topic_key).split()).strip().lower()[:200] or "general"
    digest = hashlib.sha256(f"{scene}|{kind}|{topic}".encode()).hexdigest()
    return f"nt-{digest[:12]}"


def sanitize_summary(value: object, *, max_chars: int = MAX_NOTE_SUMMARY_CHARS) -> str:
    """Collapse a summary into a single non-empty bounded line."""
    if not isinstance(value, str):
        msg = f"summary must be a string, got {type(value).__name__}"
        raise TypeError(msg)
    collapsed = " ".join(_RE_CONTROL_ALL.sub(" ", value).split()).strip()
    cleaned = collapsed[:max_chars].rstrip()
    if not cleaned:
        msg = f"summary must be non-empty after sanitization, got {value!r}"
        raise ValueError(msg)
    return cleaned


def sanitize_note_body(body: object, *, max_chars: int = DEFAULT_MAX_NOTE_CHARS) -> str:
    """Strip control characters (keeping newlines/tabs) and bound note body length."""
    if not isinstance(body, str):
        msg = f"note body must be a string, got {type(body).__name__}"
        raise TypeError(msg)
    normalized = body.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _RE_CONTROL_EXCEPT_NL_TAB.sub("", normalized)
    cleaned = "\n".join(line.rstrip() for line in cleaned.split("\n")).strip("\n")
    if not cleaned.strip():
        msg = "note body must be non-empty after sanitization"
        raise ValueError(msg)
    if len(cleaned) > max_chars:
        cut = cleaned[:max_chars]
        last_nl = cut.rfind("\n")
        if last_nl >= max_chars // 2:
            cut = cut[:last_nl]
        cleaned = cut.rstrip() or cleaned[:max_chars].rstrip()
    return cleaned


def render_note_markdown(
    *,
    note_id: str,
    note_type: str,
    tags: Sequence[str],
    summary: str,
    source_run_ids: Sequence[str],
    body: str,
    max_note_chars: int = DEFAULT_MAX_NOTE_CHARS,
) -> str:
    """Serialize note frontmatter (fixed key order) and Markdown body deterministically.

    Raises:
        ValueError: If any field fails validation or body is empty.
    """
    clean_id = validate_note_id(note_id)
    clean_type = validate_note_type(note_type)
    clean_tags = validate_tags(tags)
    clean_summary = sanitize_summary(summary)
    run_ids = _clean_run_ids(source_run_ids)
    clean_body = sanitize_note_body(body, max_chars=max_note_chars)
    meta = {
        "id": clean_id,
        "type": clean_type,
        "tags": clean_tags,
        "summary": clean_summary,
        "source_run_ids": run_ids,
    }
    yaml_text = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True, default_flow_style=False, width=10_000)
    if not yaml_text.endswith("\n"):
        yaml_text += "\n"
    if any(line == "---" for line in yaml_text.splitlines()):
        msg = "serialized note frontmatter must not contain a bare '---' line"
        raise ValueError(msg)
    return f"---\n{yaml_text}---\n\n{clean_body}\n"


def _clean_run_ids(source_run_ids: Sequence[str] | object) -> list[str]:
    if source_run_ids is None:
        return []
    if isinstance(source_run_ids, (str, bytes)) or not isinstance(source_run_ids, Sequence):
        msg = "source_run_ids must be a sequence of run ID strings"
        raise TypeError(msg)
    cleaned: list[str] = []
    for item in source_run_ids:
        run_id = validate_segment(item, "source_run_ids") if isinstance(item, str) else ""
        if not run_id:
            msg = f"source_run_ids entries must be non-empty strings, got {item!r}"
            raise ValueError(msg)
        if run_id not in cleaned:
            cleaned.append(run_id)
    return cleaned[-MAX_NOTE_SOURCE_RUNS:]


def parse_note_markdown(text: str, *, max_note_chars: int | None = None) -> SceneNote:
    """Parse a note's first YAML frontmatter block with `yaml.safe_load` and its body.

    Args:
        text: Full note Markdown text.
        max_note_chars: Optional body character cap on read (default: no read cap).

    Returns:
        Validated `SceneNote` whose `content` is the original `text`.

    Raises:
        ValueError: If frontmatter delimiters or field values are invalid.
        TypeError: If frontmatter or a field value has the wrong container type.
    """
    if not isinstance(text, str) or not text.startswith(_FRONTMATTER_OPEN):
        msg = "note markdown must start with '---\\n' frontmatter delimiter"
        raise ValueError(msg)
    rest = text[len(_FRONTMATTER_OPEN) :]
    sep = rest.find(_FRONTMATTER_CLOSE)
    if sep == -1:
        msg = "note markdown is missing closing frontmatter delimiter"
        raise ValueError(msg)
    meta: object = yaml.safe_load(rest[:sep])
    if not isinstance(meta, dict):
        msg = "note frontmatter must be a YAML mapping"
        raise TypeError(msg)
    body_raw = rest[sep + len(_FRONTMATTER_CLOSE) :]
    body = _RE_CONTROL_EXCEPT_NL_TAB.sub("", body_raw).strip()
    if not body.strip():
        msg = "note body must be non-empty"
        raise ValueError(msg)
    if max_note_chars is not None and len(body) > max_note_chars:
        body = body[:max_note_chars].rstrip()
    meta_map = cast("Mapping[str, object]", meta)
    tags_raw = meta_map.get("tags")
    runs_raw = meta_map.get("source_run_ids")
    tags = validate_tags(cast("Sequence[str]", tags_raw)) if tags_raw is not None else []
    runs = _clean_run_ids(runs_raw)
    return SceneNote(
        id=validate_note_id(meta.get("id")),
        type=validate_note_type(meta.get("type")),
        tags=tags,
        summary=sanitize_summary(meta.get("summary")),
        source_run_ids=runs,
        body=body,
        content=text,
    )


def _validate_index_budget(max_bytes: int, max_lines: int) -> None:
    for name, value in (("max_bytes", max_bytes), ("max_lines", max_lines)):
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            msg = f"{name} must be a positive int, got {value!r}"
            raise ValueError(msg)


def index_entry_line(note: SceneNote) -> str:
    """Render one single-line index entry pointing to a note file."""
    tags_part = f" | tags: {', '.join(note.tags)}" if note.tags else ""
    return f"- [{note.summary}](notes/{note.id}.md) — {note.type}{tags_part}"


def render_memory_index_markdown(
    scene_id: str,
    active_notes: Sequence[SceneNote],
    *,
    max_bytes: int = DEFAULT_INDEX_MAX_BYTES,
    max_lines: int = DEFAULT_INDEX_MAX_LINES,
) -> str:
    """Render `MEMORY.md` as a derived, bounded view of active notes (sorted by ID)."""
    _validate_index_budget(max_bytes, max_lines)
    scene = validate_segment(scene_id, "scene_id")
    header = f"# Scene Memory Index: {scene}"
    used_bytes = len(header.encode()) + 2
    kept: list[str] = []
    for note in sorted(active_notes, key=lambda item: item.id):
        line = index_entry_line(note)
        cost = len(line.encode()) + 1
        if len(kept) + 2 > max_lines or used_bytes + cost > max_bytes:
            break
        kept.append(line)
        used_bytes += cost
    if not kept:
        text = f"{header}\n"
        return text if len(text.encode()) <= max_bytes else ""
    return f"{header}\n\n" + "\n".join(kept) + "\n"


def render_index_injection(
    scene_id: str,
    ranked_notes: Sequence[SceneNote],
    *,
    max_bytes: int,
    max_lines: int,
) -> tuple[str, list[str]]:
    """Render prompt-ready index text bounded strictly by `max_bytes` and `max_lines`.

    Returns `(text, note_ids)`; returns `("", [])` when no note entry line fits.
    """
    _validate_index_budget(max_bytes, max_lines)
    scene = validate_segment(scene_id, "scene_id")
    candidates = [
        (f"### Scene memory index (`{scene}`)", ""),
        (INDEX_PURPOSE_HINT, ""),
        *((index_entry_line(note), note.id) for note in ranked_notes),
    ]
    kept: list[str] = []
    ids: list[str] = []
    used_bytes = 0
    for line, note_id in candidates:
        cost = len(line.encode()) + 1
        if len(kept) >= max_lines or used_bytes + cost > max_bytes:
            break
        kept.append(line)
        used_bytes += cost
        if note_id:
            ids.append(note_id)
    if not ids:
        return "", []
    return "\n".join(kept), ids


def _dedup_bullets(items: Sequence[str], *, max_items: int, max_chars: int) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    for item in items:
        cleaned = " ".join(str(item).split()).strip()
        if len(cleaned) > max_chars:
            cleaned = cleaned[: max(1, max_chars - 3)].rstrip() + "..."
        key = cleaned.lower()
        if cleaned and key not in seen:
            seen.add(key)
            ordered.append(cleaned)
    return ordered[-max_items:] if ordered else []


def _bullet_lines(items: Sequence[str]) -> list[str]:
    return [item if item.startswith("- ") else f"- {item}" for item in items]


def _compose_body(title: str, intro: str | None, blocks: Sequence[tuple[str, Sequence[str]]], *, max_chars: int) -> str:
    parts = [f"# {title}"]
    if intro:
        parts.append(intro)
    for heading, items in blocks:
        lines = [line for line in items if line.strip()]
        if lines:
            parts.append(f"## {heading}\n\n" + "\n".join(lines))
    return sanitize_note_body("\n\n".join(parts), max_chars=max_chars)


def _priority_tool_names(steps: Sequence[Mapping[str, object]]) -> list[str]:
    names: list[str] = []
    for step in steps:
        name = str(step.get("name", ""))
        if name and not step.get("error") and name not in names:
            names.append(name)
    indexed = sorted(enumerate(names), key=lambda pair: (pair[1] == "execute", pair[0]))
    return [name for _, name in indexed]


def _keyword_tags(tool_names: Sequence[str]) -> list[str]:
    tags: list[str] = []
    for name in tool_names:
        token = re.sub(r"[^a-z0-9_-]", "_", name.lower())[:32]
        if _RE_TAG_TOKEN.fullmatch(token) and token not in tags:
            tags.append(token)
    return tags[:6]


def build_deterministic_note_drafts(
    *,
    scene_id: str,
    tags: Sequence[str],
    inbox: Sequence[InboxEntry],
    archive: Sequence[ArchiveRecord],
    case: RunCase | None,
    max_items: int = DEFAULT_MAX_SECTION_ITEMS,
    max_item_chars: int = DEFAULT_MAX_ITEM_CHARS,
    max_note_chars: int = DEFAULT_MAX_NOTE_CHARS,
) -> list[NoteDraft]:
    """Build cohesive free-form `procedure` and (when evidenced) `feedback` drafts."""
    sections = build_consolidated_sections(
        existing=None,
        inbox=inbox,
        archive=archive,
        case=case,
        recent_cases=[],
        recent_limit=1,
        max_items=max_items,
        max_chars=max_item_chars,
    )
    details = extract_archive_detail_items(archive, max_items=max_items, max_chars=max_item_chars)
    steps = archive_to_tool_evidence(archive, case)
    tool_names = _priority_tool_names(steps)
    note_tags = validate_tags([*tags, *_keyword_tags(tool_names)])

    prechecks = [i for i in sections["preconditions"] if i.startswith("Run ")]
    paths = [i for i in sections["preconditions"] if not i.startswith("Run ")]
    commands = [i for i in sections["steps"] if i.startswith("Command:")]
    chains = [i for i in sections["steps"] if not i.startswith("Command:")]
    step_calls = [f"Call {tool_step_label(s)}" for s in steps if not s["error"] and s["name"]]

    seq_bullets = _dedup_bullets([*chains, *prechecks, *step_calls], max_items=max_items, max_chars=max_item_chars)
    cmd_bullets = _dedup_bullets([*commands, *[f"Command: `{c}`" for c in details["command"]]], max_items=max_items, max_chars=max_item_chars)
    path_bullets = _dedup_bullets([*paths, *[f"Path: `{p}`" for p in details["path"]]], max_items=max_items, max_chars=max_item_chars)
    ver_bullets = _dedup_bullets(sections["verification"], max_items=max_items, max_chars=max_item_chars)
    bound_bullets = _dedup_bullets(sections["boundaries"], max_items=max_items, max_chars=max_item_chars)

    drafts: list[NoteDraft] = []
    if seq_bullets or cmd_bullets or ver_bullets:
        intro = f"Distilled from scene `{scene_id}` runs; verify against the current task."
        body = _compose_body(
            "Operating procedure and verified workflow",
            intro,
            [
                ("Working sequence", _bullet_lines(seq_bullets)),
                ("Commands and paths", _bullet_lines([*cmd_bullets, *path_bullets])),
                ("Checks that worked", _bullet_lines(ver_bullets)),
                ("Scope and boundaries", _bullet_lines(bound_bullets)),
            ],
            max_chars=max_note_chars,
        )
        names_label = ", ".join(tool_names[:4]) or "scene tools"
        tag_label = ", ".join(tags[:3]) or scene_id
        summary = sanitize_summary(f"Procedure using {names_label} ({tag_label})")
        drafts.append(
            NoteDraft(
                note_id=note_id_for(scene_id, "procedure", "workflow"),
                type="procedure",
                summary=summary,
                tags=note_tags,
                body=body,
            )
        )

    rejected = _dedup_bullets(
        [*details["rejected"], *[e["content"] for e in inbox if e["kind"] == "rejected"]],
        max_items=max_items,
        max_chars=max_item_chars,
    )
    failures = _dedup_bullets(
        [*sections["pitfalls"], *details["failure"], *[e["content"] for e in inbox if e["kind"] in {"tool_error", "failure"}]],
        max_items=max_items,
        max_chars=max_item_chars,
    )
    if rejected or failures:
        avoid = _dedup_bullets([*prechecks, *[f"Verify with: {v}" for v in ver_bullets]], max_items=max_items, max_chars=max_item_chars)
        body = _compose_body(
            "Pitfalls, rejected approaches, and recovery",
            "Failure modes and rejected paths observed in scene runs, with avoidances.",
            [
                ("Failure modes observed", _bullet_lines(failures)),
                ("Approaches to avoid", _bullet_lines(rejected)),
                ("Avoidance and verification", _bullet_lines(avoid)),
            ],
            max_chars=max_note_chars,
        )
        pool = [*(failures[:1]), *(rejected[:1])] if rejected else failures[:2]
        highlights = [h[:_SUMMARY_HIGHLIGHT_CHARS].rstrip() for h in pool[:2] if h]
        summary = sanitize_summary("Pitfalls to avoid: " + "; ".join(highlights))
        drafts.append(
            NoteDraft(
                note_id=note_id_for(scene_id, "feedback", "pitfalls"),
                type="feedback",
                summary=summary,
                tags=note_tags,
                body=body,
            )
        )
    return drafts


def _parse_blocks(body: str) -> list[tuple[str, str | None, list[str]]]:
    blocks: list[tuple[str, str | None, list[str]]] = []
    for raw_line in body.split("\n"):
        line = _RE_CONTROL_EXCEPT_NL_TAB.sub("", raw_line).strip()
        if not line:
            continue
        if _HEADING_RE.match(line):
            blocks.append((line.lower(), line, []))
        elif not blocks:
            blocks.append((_INTRO_BLOCK_KEY, None, [line]))
        else:
            blocks[-1][2].append(line)
    return blocks


def _serialize_blocks(blocks: Sequence[tuple[str, str | None, list[str]]]) -> str:
    parts: list[str] = []
    for _, heading, lines in blocks:
        if heading is None:
            if lines:
                parts.append("\n".join(lines))
        elif lines:
            parts.append(heading + "\n\n" + "\n".join(lines))
        else:
            parts.append(heading)
    return "\n\n".join(parts).strip()


def merge_note_bodies(
    existing_body: str,
    new_body: str,
    *,
    max_items: int,
    max_note_chars: int,
) -> str:
    """Merge Markdown bodies by heading block, deduplicating lines case-insensitively.

    Output is canonical and fixed-point idempotent: merging a merged body with the
    same new body produces byte-identical output.
    """
    merged: list[tuple[str, str | None, list[str]]] = []
    index_by_key: dict[str, int] = {}
    for key, heading, lines in [*_parse_blocks(existing_body), *_parse_blocks(new_body)]:
        pos = index_by_key.get(key)
        if pos is None:
            index_by_key[key] = len(merged)
            merged.append((key, heading, _dedup_lines(lines, max_items)))
        else:
            _, existing_heading, existing_lines = merged[pos]
            merged[pos] = (key, existing_heading, _dedup_lines([*existing_lines, *lines], max_items))
    text = _serialize_blocks(merged)
    return sanitize_note_body(text, max_chars=max_note_chars)


def _dedup_lines(lines: Sequence[str], max_items: int) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    for line in lines:
        key = line.lower()
        if line and key not in seen:
            seen.add(key)
            ordered.append(line)
    return ordered[-max_items:] if ordered else []


def merge_note_with_existing(
    draft: NoteDraft,
    existing: SceneNote | None,
    *,
    run_id: str | None,
    max_items: int,
    max_note_chars: int,
) -> SceneNote:
    """Merge a note draft into an existing on-disk note (or create it), deterministically."""
    body = draft.body if existing is None else merge_note_bodies(existing.body, draft.body, max_items=max_items, max_note_chars=max_note_chars)
    body = sanitize_note_body(body, max_chars=max_note_chars)
    summary = draft.summary if existing is None else existing.summary
    tags = draft.tags if existing is None else validate_tags([*existing.tags, *draft.tags])
    base_runs = list(existing.source_run_ids) if existing else []
    run_ids = list(dict.fromkeys([*base_runs, *([run_id] if run_id else [])]))[-MAX_NOTE_SOURCE_RUNS:]
    content = render_note_markdown(
        note_id=draft.note_id,
        note_type=draft.type,
        tags=tags,
        summary=summary,
        source_run_ids=run_ids,
        body=body,
        max_note_chars=max_note_chars,
    )
    return SceneNote(
        id=draft.note_id,
        type=draft.type,
        tags=tags,
        summary=summary,
        source_run_ids=run_ids,
        body=body,
        content=content,
    )


def _safe_tags(value: object, fallback: Sequence[str]) -> list[str]:
    if value is None:
        return list(fallback)
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        logger.warning("Note spec tags must be a sequence; using fallback tags")
        return list(fallback)
    valid: list[str] = []
    for item in value:
        if not isinstance(item, str):
            logger.warning("Skipping non-string note tag %r", item)
            continue
        try:
            valid.extend(validate_tags([item]))
        except (ValueError, TypeError):
            logger.warning("Skipping invalid note tag %r", item)
    return validate_tags(valid)


def _draft_from_spec(
    spec: object,
    *,
    scene_id: str,
    fallback_tags: Sequence[str],
    max_note_chars: int,
) -> NoteDraft:
    if not isinstance(spec, Mapping):
        msg = f"note spec must be a mapping, got {type(spec).__name__}"
        raise TypeError(msg)
    note_type = validate_note_type(spec.get("type"))
    summary = sanitize_summary(spec.get("summary"))
    raw_body = sanitize_note_body(spec.get("body"), max_chars=max_note_chars)
    title_raw = spec.get("title")
    if isinstance(title_raw, str) and title_raw.strip():
        title_line = "# " + sanitize_summary(title_raw, max_chars=_TITLE_MAX_CHARS)
        body_source = raw_body if raw_body.lstrip().startswith(title_line) else f"{title_line}\n\n{raw_body}"
    else:
        body_source = raw_body if raw_body.lstrip().startswith("# ") else f"# {summary}\n\n{raw_body}"
    body = sanitize_note_body(body_source, max_chars=max_note_chars)
    tags = _safe_tags(spec.get("tags"), fallback_tags)
    topic_raw = spec.get("topic")
    topic = topic_raw.strip() if isinstance(topic_raw, str) and topic_raw.strip() else summary.lower()
    return NoteDraft(
        note_id=note_id_for(scene_id, note_type, topic),
        type=note_type,
        summary=summary,
        tags=tags,
        body=body,
    )


def _drafts_from_sections(
    raw: Mapping[str, object],
    *,
    scene_id: str,
    fallback_tags: Sequence[str],
    max_items: int,
    max_item_chars: int,
    max_note_chars: int,
) -> list[NoteDraft]:
    sections = sanitize_llm_sections(raw, max_items=max_items, max_chars=max_item_chars)
    drafts: list[NoteDraft] = []
    for key, items in sections.items():
        note_type, heading, topic_key = _SECTION_NOTE_LAYOUT[key]
        title = heading[:1].upper() + heading[1:]
        body = _compose_body(title, None, [("Notes", _bullet_lines(items))], max_chars=max_note_chars)
        summary = sanitize_summary(f"{title}: {items[0][:120]}")
        drafts.append(
            NoteDraft(
                note_id=note_id_for(scene_id, note_type, topic_key),
                type=note_type,
                summary=summary,
                tags=list(fallback_tags),
                body=body,
            )
        )
    return drafts


def note_drafts_from_distiller_output(
    raw: object,
    *,
    scene_id: str,
    fallback_tags: Sequence[str],
    max_items: int,
    max_item_chars: int,
    max_note_chars: int,
) -> list[NoteDraft]:
    """Validate custom distiller/model output into note drafts (skipping invalid items).

    Accepts a sequence of note spec mappings, a `{"notes": [...]}` mapping, or a
    legacy section-bullet mapping (converted into natural notes per section).
    """
    specs: list[object] | None = None
    if isinstance(raw, Mapping):
        mapping = cast("Mapping[str, object]", raw)
        notes_val = mapping.get("notes")
        if isinstance(notes_val, Sequence) and not isinstance(notes_val, (str, bytes)):
            specs = list(notes_val)
        else:
            drafts = _drafts_from_sections(
                mapping,
                scene_id=scene_id,
                fallback_tags=fallback_tags,
                max_items=max_items,
                max_item_chars=max_item_chars,
                max_note_chars=max_note_chars,
            )
            return _coalesce_drafts(drafts, max_items=max_items, max_note_chars=max_note_chars)
    elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        specs = list(raw)

    by_id: dict[str, NoteDraft] = {}
    for spec in specs or []:
        try:
            draft = _draft_from_spec(
                spec,
                scene_id=scene_id,
                fallback_tags=fallback_tags,
                max_note_chars=max_note_chars,
            )
        except (ValueError, TypeError) as exc:
            logger.warning("Skipping invalid note spec from distiller: %s", exc)
            continue
        if draft.note_id not in by_id:
            by_id[draft.note_id] = draft
        else:
            by_id[draft.note_id] = _merge_two_drafts(by_id[draft.note_id], draft, max_items, max_note_chars)
    return _coalesce_drafts(list(by_id.values()), max_items=max_items, max_note_chars=max_note_chars)


def _merge_two_drafts(first: NoteDraft, second: NoteDraft, max_items: int, max_note_chars: int) -> NoteDraft:
    body = merge_note_bodies(first.body, second.body, max_items=max_items, max_note_chars=max_note_chars)
    return NoteDraft(note_id=first.note_id, type=first.type, summary=first.summary, tags=validate_tags([*first.tags, *second.tags]), body=body)


def _coalesce_drafts(drafts: list[NoteDraft], *, max_items: int, max_note_chars: int) -> list[NoteDraft]:
    by_id: dict[str, NoteDraft] = {}
    for draft in drafts:
        if draft.note_id in by_id:
            by_id[draft.note_id] = _merge_two_drafts(by_id[draft.note_id], draft, max_items, max_note_chars)
        else:
            by_id[draft.note_id] = draft
    return list(by_id.values())


def render_note_with_summary(note: SceneNote, summary: str, *, max_note_chars: int = DEFAULT_MAX_NOTE_CHARS) -> str:
    """Re-render an existing note with a revised single-line summary."""
    clean_summary = sanitize_summary(summary)
    return render_note_markdown(
        note_id=note.id,
        note_type=note.type,
        tags=note.tags,
        summary=clean_summary,
        source_run_ids=note.source_run_ids,
        body=note.body,
        max_note_chars=max(max_note_chars, len(note.body)),
    )


def resolve_note_drafts(
    *,
    raw_custom: object | None,
    custom_requested: bool,
    scene_id: str,
    tags: Sequence[str],
    inbox: Sequence[InboxEntry],
    archive: Sequence[ArchiveRecord],
    case: RunCase | None,
    max_items: int,
    max_item_chars: int,
    max_note_chars: int,
) -> list[NoteDraft]:
    """Return sorted custom/LLM note drafts when usable, else deterministic drafts."""
    if custom_requested:
        custom = note_drafts_from_distiller_output(
            raw_custom,
            scene_id=scene_id,
            fallback_tags=tags,
            max_items=max_items,
            max_item_chars=max_item_chars,
            max_note_chars=max_note_chars,
        )
        if custom:
            return sorted(custom, key=lambda draft: draft.note_id)
        logger.warning("Custom scene note distiller returned no usable note output; using deterministic notes")
    drafts = build_deterministic_note_drafts(
        scene_id=scene_id,
        tags=tags,
        inbox=inbox,
        archive=archive,
        case=case,
        max_items=max_items,
        max_item_chars=max_item_chars,
        max_note_chars=max_note_chars,
    )
    return sorted(drafts, key=lambda draft: draft.note_id)


def note_llm_messages(evidence: str) -> list[BaseMessage]:
    """Return system+user messages asking a model for JSON scene note specs."""
    return [SystemMessage(content=_NOTE_DISTILL_PROMPT), HumanMessage(content=evidence)]


def parse_llm_note_output(text: str) -> object | None:
    """Parse JSON note list or object from model text (fences tolerated)."""
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```(?:json)?\s*", "", stripped)
        stripped = re.sub(r"\s*```$", "", stripped)
    for opener, closer in (("{", "}"), ("[", "]")):
        start, end = stripped.find(opener), stripped.rfind(closer)
        if start != -1 and end > start:
            try:
                return json.loads(stripped[start : end + 1])
            except json.JSONDecodeError:
                continue
    return None


def resolve_scene_note_id(path: object, *, scene_id: str, memory_root: str) -> str:
    """Resolve a tool `path` argument strictly to a note ID inside the current scene.

    Accepts `nt-...`, `nt-....md`, `notes/nt-....md`, or the exact full virtual
    path under `<memory_root>/scenes/<scene_id>/notes/`. Everything else raises.

    Raises:
        ValueError: If `path` traverses outside the current scene's `notes/` dir.
    """
    scene = validate_segment(scene_id, "scene_id")
    if not isinstance(path, str) or not path.strip():
        msg = f"note path must be a non-empty string, got {path!r}"
        raise ValueError(msg)
    if "\\" in path or any(ord(char) <= _CONTROL_CODE_MAX or ord(char) == _DELETE_CODE for char in path):
        msg = f"note path must not contain backslashes or control characters: {path!r}"
        raise ValueError(msg)
    candidate = path.strip()
    if ".." in candidate.split("/") or ".." in candidate:
        msg = f"note path must not contain '..': {path!r}"
        raise ValueError(msg)

    if _RE_NOTE_ID.fullmatch(candidate):
        return validate_note_id(candidate)
    match = _RE_NOTE_FILE.fullmatch(candidate) or _RE_REL_NOTE_FILE.fullmatch(candidate)
    if match is not None:
        return validate_note_id(match.group(1))

    expected_dir = f"{memory_root.rstrip('/')}/scenes/{scene}/notes/"
    if candidate.startswith(expected_dir):
        file_match = _RE_NOTE_FILE.fullmatch(candidate[len(expected_dir) :])
        if file_match is not None:
            return validate_note_id(file_match.group(1))
    msg = f"path {path!r} is not a note in the current scene {scene!r}; expected 'notes/nt-<12hex>.md', 'nt-<12hex>', or 'nt-<12hex>.md'"
    raise ValueError(msg)
