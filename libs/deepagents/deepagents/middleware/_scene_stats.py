"""Pure assembly of scene memory per-entry observability statistics."""

from __future__ import annotations

from typing import TYPE_CHECKING

from deepagents.middleware._scene_contracts import LESSON_SECTION_KEYS, PLAYBOOK_SECTION_KEYS
from deepagents.middleware._scene_distill import playbook_bullet_id, render_playbook_injection
from deepagents.middleware._scene_notes import render_index_injection

if TYPE_CHECKING:
    from collections.abc import Sequence

    from deepagents.middleware._scene_contracts import (
        EntriesFile,
        EntryStatus,
        MemoryEntryStats,
        PlaybookState,
        RunReceipt,
        SceneMemoryEntry,
    )
    from deepagents.middleware._scene_notes import SceneNote

_PREVIEW_CHARS = 120


def _preview(text: str) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= _PREVIEW_CHARS else f"{flat[: _PREVIEW_CHARS - 3].rstrip()}..."


def _entry_kind(memory_id: str) -> str:
    if memory_id.startswith("pb-"):
        return "playbook"
    if memory_id.startswith("nt-"):
        return "note"
    return "entry"


def _default_provenance(memory_id: str) -> str:
    if memory_id.startswith("pb-"):
        return "playbook"
    if memory_id.startswith("nt-"):
        return "consolidate"
    return "upsert"


def _active_playbook_sections(scene_id: str, sections: dict[str, list[str]], status_by_id: dict[str, EntryStatus]) -> dict[str, list[str]]:
    filtered: dict[str, list[str]] = {}
    for key in PLAYBOOK_SECTION_KEYS:
        items = sections.get(key, [])
        if key in LESSON_SECTION_KEYS:
            filtered[key] = [t for t in items if status_by_id.get(playbook_bullet_id(scene_id, key, t), "active") == "active"]
        else:
            filtered[key] = list(items)
    return filtered


def _stats_row(
    *,
    memory_id: str,
    scene_id: str,
    content: str,
    status: EntryStatus,
    receipts: Sequence[RunReceipt],
    last_modified_by: str,
    section: str | None,
    injected: bool,
) -> MemoryEntryStats:
    citations = sum(1 for r in receipts if r["cited"])
    cited_outcomes = [r["outcome"] for r in receipts if r["cited"]]
    return {
        "memory_id": memory_id,
        "entry_id": memory_id,
        "scene_id": scene_id,
        "kind": _entry_kind(memory_id),
        "section": section,
        "content": content,
        "preview": _preview(content),
        "char_count": len(content),
        "status": status,
        "suspect": status == "suspect",
        "citation_count": citations,
        "run_count": len(receipts),
        "last_outcome": receipts[-1]["outcome"] if receipts else None,
        "last_cited_outcome": cited_outcomes[-1] if cited_outcomes else None,
        "last_modified_by": last_modified_by,
        "injected": injected,
        "zero_hit": injected and citations == 0,
    }


def _from_ledger_entry(entry: SceneMemoryEntry, scene_id: str, injected_ids: set[str], sections: dict[str, str]) -> MemoryEntryStats:
    source = entry.get("last_modified_by") or _default_provenance(entry["memory_id"])
    return _stats_row(
        memory_id=entry["memory_id"],
        scene_id=scene_id,
        content=entry["content"],
        status=entry["status"],
        receipts=entry["runs"],
        last_modified_by=source,
        section=sections.get(entry["memory_id"]),
        injected=entry["memory_id"] in injected_ids,
    )


def build_entry_stats(
    *,
    scene_id: str,
    ledger: EntriesFile,
    playbook: PlaybookState | None,
    active_notes: Sequence[SceneNote],
    max_bytes: int,
    max_lines: int,
) -> list[MemoryEntryStats]:
    """Build stats rows for ledger entries and any active playbook bullets."""
    status_by_id = {e["memory_id"]: e["status"] for e in ledger["entries"]}
    injected_ids: set[str] = set()
    bullet_sections: dict[str, tuple[str, str]] = {}
    if playbook is not None:
        active_sections = _active_playbook_sections(scene_id, playbook["sections"], status_by_id)
        _, bullet_ids = render_playbook_injection(scene_id, playbook["tags"], active_sections, max_bytes=max_bytes, max_lines=max_lines)
        injected_ids.update(bullet_ids)
        for key in LESSON_SECTION_KEYS:
            for text in playbook["sections"].get(key, []):
                bullet_sections[playbook_bullet_id(scene_id, key, text)] = (key, text)
    ranked_notes = sorted(active_notes, key=lambda note: note.id)
    _, note_ids = render_index_injection(scene_id, ranked_notes, max_bytes=max_bytes, max_lines=max_lines)
    injected_ids.update(note_ids)

    section_by_id = {bid: key for bid, (key, _) in bullet_sections.items()}
    rows = [_from_ledger_entry(entry, scene_id, injected_ids, section_by_id) for entry in ledger["entries"]]
    seen_ids = {entry["memory_id"] for entry in ledger["entries"]}
    for bid, (key, text) in bullet_sections.items():
        if bid not in seen_ids and status_by_id.get(bid, "active") == "active":
            rows.append(
                _stats_row(
                    memory_id=bid,
                    scene_id=scene_id,
                    content=text,
                    status="active",
                    receipts=[],
                    last_modified_by="playbook",
                    section=key,
                    injected=bid in injected_ids,
                )
            )
    return rows
