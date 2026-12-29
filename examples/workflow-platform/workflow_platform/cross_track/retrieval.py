"""Scene playbook retrieval with byte-budgeted context assembly.

Retrieval order follows the 01 contract: matched playbooks (`match_playbooks`)
first, then the memory index (`get_memory_index`) and active note bodies as
fallback / supplement for `playbook_format="index"`, whose index summary alone
does not embed note bodies.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal, Protocol

if TYPE_CHECKING:
    from collections.abc import Sequence

    from deepagents import SceneMemoryStore

PlaybookFormatOption = Literal["index", "sections"]
_DEFAULT_MAX_BYTES = 4000


class _NoteLike(Protocol):
    """Structural type matching public `SceneNote` fields used for serialization."""

    @property
    def id(self) -> str: ...
    @property
    def type(self) -> str: ...
    @property
    def summary(self) -> str: ...
    @property
    def tags(self) -> Sequence[str]: ...
    @property
    def body(self) -> str: ...


def truncate_utf8(text: str, max_bytes: int) -> str:
    """Truncate `text` to at most `max_bytes` UTF-8 bytes without split codepoints."""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[: max(0, max_bytes)].decode("utf-8", errors="ignore")


def _dedupe(items: list[str]) -> list[str]:
    """Return unique non-empty strings preserving first-seen order."""
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _assemble(parts: list[str], cited: list[str], max_bytes: int) -> tuple[str, list[str]]:
    """Join non-empty parts, deduplicate cited IDs, and apply the byte budget."""
    unique_parts: list[str] = []
    seen_parts: set[str] = set()
    for part in parts:
        stripped = part.strip()
        if stripped and stripped not in seen_parts:
            seen_parts.add(stripped)
            unique_parts.append(stripped)
    joined = "\n\n".join(unique_parts)
    return truncate_utf8(joined, max_bytes), _dedupe(cited)


def _note_dict(note: _NoteLike) -> dict[str, object]:
    """Serialize a `SceneNote` into JSON-safe API fields."""
    return {
        "id": str(note.id),
        "type": str(note.type),
        "summary": str(note.summary),
        "tags": list(note.tags),
        "body": str(note.body),
    }


async def fetch_playbook_context(
    store: SceneMemoryStore,
    scene_id: str,
    *,
    playbook_format: PlaybookFormatOption = "index",
    injection_max_bytes: int = _DEFAULT_MAX_BYTES,
) -> tuple[str, list[str]]:
    """Fetch injection-ready context and cited IDs for one `scene_id`.

    Args:
        store: Scene memory store to query.
        scene_id: Target scene segment (validated by `SceneMemoryStore`).
        playbook_format: Preferred playbook layout (`"index"` or `"sections"`).
        injection_max_bytes: Maximum UTF-8 byte size of returned context.

    Returns:
        Tuple of `(context_text, cited_memory_ids)`; `context_text` is `""` when
        the scene has no playbook, index, or notes yet.
    """
    matches = await store.amatch_playbooks(scene_id, max_bytes=injection_max_bytes)
    parts: list[str] = [str(m["content"]) for m in matches if m.get("content")]
    cited: list[str] = [str(cid) for m in matches for cid in (m.get("entry_ids") or ())]
    if playbook_format == "index" or not parts:
        index_match = await store.aget_memory_index(scene_id, max_bytes=injection_max_bytes)
        if index_match.get("content"):
            parts.append(str(index_match["content"]))
        cited.extend(str(nid) for nid in (index_match.get("note_ids") or ()))
        notes = await store.alist_notes(scene_id)
        parts.extend(note.body for note in notes[:8] if note.body)
        cited.extend(note.id for note in notes[:8])
    return _assemble(parts, cited, injection_max_bytes)


def fetch_playbook_context_sync(
    store: SceneMemoryStore,
    scene_id: str,
    *,
    playbook_format: PlaybookFormatOption = "index",
    injection_max_bytes: int = _DEFAULT_MAX_BYTES,
) -> tuple[str, list[str]]:
    """Synchronous counterpart of `fetch_playbook_context`."""
    matches = store.match_playbooks(scene_id, max_bytes=injection_max_bytes)
    parts: list[str] = [str(m["content"]) for m in matches if m.get("content")]
    cited: list[str] = [str(cid) for m in matches for cid in (m.get("entry_ids") or ())]
    if playbook_format == "index" or not parts:
        index_match = store.get_memory_index(scene_id, max_bytes=injection_max_bytes)
        if index_match.get("content"):
            parts.append(str(index_match["content"]))
        cited.extend(str(nid) for nid in (index_match.get("note_ids") or ()))
        notes = store.list_notes(scene_id)
        parts.extend(note.body for note in notes[:8] if note.body)
        cited.extend(note.id for note in notes[:8])
    return _assemble(parts, cited, injection_max_bytes)


async def fetch_playbook_bundle(
    store: SceneMemoryStore,
    scene_id: str,
    *,
    playbook_format: PlaybookFormatOption = "index",
    injection_max_bytes: int = _DEFAULT_MAX_BYTES,
) -> dict[str, Any]:
    """Return full scene playbook view for the read-only inspection API."""
    playbook_md = await store.aget_playbook_markdown(scene_id)
    index_match = await store.aget_memory_index(scene_id, max_bytes=injection_max_bytes)
    matches = await store.amatch_playbooks(scene_id, max_bytes=injection_max_bytes)
    notes = await store.alist_notes(scene_id)
    context, cited = await fetch_playbook_context(
        store,
        scene_id,
        playbook_format=playbook_format,
        injection_max_bytes=injection_max_bytes,
    )
    return {
        "scene_id": scene_id,
        "playbook_format": playbook_format,
        "playbook": playbook_md,
        "index": index_match.get("content"),
        "index_note_ids": list(index_match.get("note_ids") or []),
        "notes": [_note_dict(note) for note in notes],
        "matches": [dict(match) for match in matches],
        "context": context,
        "cited_memory_ids": cited,
    }


__all__ = [
    "PlaybookFormatOption",
    "fetch_playbook_bundle",
    "fetch_playbook_context",
    "fetch_playbook_context_sync",
    "truncate_utf8",
]
