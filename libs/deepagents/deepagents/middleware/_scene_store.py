"""Backend-backed storage for scene runs, plans, and experience receipts."""

from __future__ import annotations

import inspect
import json
import logging
import threading
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast
from uuid import uuid4

from langgraph.errors import GraphBubbleUp

from deepagents.middleware._scene_contracts import (
    DEFAULT_MEMORY_ROOT,
    DEFAULT_RECENT_RUNS,
    DEFAULT_STALE_AFTER_RUNS,
    DEFAULT_SUSPECT_FAILURE_THRESHOLD,
    LESSON_SECTION_KEYS,
    MAX_CONSOLIDATED_RUN_IDS,
    PLAYBOOK_SCHEMA_VERSION,
    PLAYBOOK_SECTION_KEYS,
    SCENE_CASE_SCHEMA_VERSION,
    ArchiveRecord,
    DistillInput,
    EntriesFile,
    EntryStatus,
    InboxEntry,
    InboxStats,
    IndexFile,
    PlaybookMatch,
    PlaybookState,
    RunCase,
    RunOutcome,
    RunSummary,
    SceneMemoryEntry,
    apply_receipts_to_ledger,
    archive_file_path,
    case_file_path,
    entries_file_path,
    inbox_entry_file_path,
    inbox_scene_dir,
    index_file_path,
    json_dicts,
    new_entry,
    normalize_memory_root,
    parse_case_markdown,
    playbook_file_path,
    playbook_state_file_path,
    render_case_markdown,
    validate_outcome,
    validate_segment,
    validate_tags,
)
from deepagents.middleware._scene_distill import (
    DEFAULT_MAX_ITEM_CHARS,
    DEFAULT_MAX_PLAYBOOK_BYTES,
    DEFAULT_MAX_SECTION_ITEMS,
    build_consolidated_sections,
    build_distill_evidence,
    build_inbox_entries,
    extract_light_items,
    llm_distill_messages,
    match_score,
    merge_llm_into_sections,
    parse_llm_sections,
    playbook_bullet_id,
    record_from_message,
    render_playbook_injection,
    render_playbook_markdown,
    sanitize_llm_sections,
    text_from_content,
)

if TYPE_CHECKING:
    from langchain.chat_models import BaseChatModel
    from langchain_core.messages import BaseMessage

    from deepagents.backends.protocol import BackendProtocol, FileDownloadResponse

logger = logging.getLogger(__name__)

Distiller = Callable[[DistillInput], Mapping[str, Sequence[str]] | Awaitable[Mapping[str, Sequence[str]]]]
"""Optional custom consolidation callable mapping `DistillInput` to section bullets."""


def _positive_int(name: str, value: int | None) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        msg = f"{name} must be a positive int or None, got {value!r}"
        raise ValueError(msg)
    return value


@dataclass(frozen=True)
class _ConsolidateLimits:
    """Validated positive limits for heavy consolidation."""

    recent_runs: int
    max_inbox_items: int
    max_section_items: int
    max_item_chars: int
    max_playbook_bytes: int
    transcript_char_budget: int


def _validate_consolidate_limits(
    recent_runs: int, max_inbox_items: int, max_section_items: int, max_item_chars: int, max_playbook_bytes: int, transcript_char_budget: int
) -> _ConsolidateLimits:
    values = {
        "recent_runs": recent_runs,
        "max_inbox_items": max_inbox_items,
        "max_section_items": max_section_items,
        "max_item_chars": max_item_chars,
        "max_playbook_bytes": max_playbook_bytes,
        "transcript_char_budget": transcript_char_budget,
    }
    checked = {k: cast("int", _positive_int(k, v)) for k, v in values.items()}
    return _ConsolidateLimits(**checked)


def _encode_json(payload: object) -> bytes:
    return (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _empty_index(scene_id: str) -> IndexFile:
    return {"schema_version": SCENE_CASE_SCHEMA_VERSION, "scene_id": scene_id, "runs": []}


def _empty_entries(scene_id: str) -> EntriesFile:
    return {"schema_version": SCENE_CASE_SCHEMA_VERSION, "scene_id": scene_id, "entries": []}


def _parse_index(text: str | None, scene_id: str) -> IndexFile:
    return _empty_index(scene_id) if text is None else cast("IndexFile", json.loads(text))


def _parse_entries(text: str | None, scene_id: str) -> EntriesFile:
    return _empty_entries(scene_id) if text is None else cast("EntriesFile", json.loads(text))


def _updated_index(index: IndexFile, summary: RunSummary) -> IndexFile:
    runs = list(index["runs"])
    for pos, item in enumerate(runs):
        if item["run_id"] == summary["run_id"]:
            summary = {**summary, "sequence": item["sequence"]}
            runs[pos] = summary
            break
    else:
        runs.append(summary)
    runs.sort(key=lambda item: item["sequence"])
    return {"schema_version": index["schema_version"], "scene_id": index["scene_id"], "runs": runs}


def _next_sequence(index: IndexFile) -> int:
    return max((item["sequence"] for item in index["runs"]), default=0) + 1


def _make_case(
    *,
    scene_id: str,
    run_id: str,
    outcome: RunOutcome,
    agent_id: str | None,
    cited_ids: Sequence[str] | None,
    evidence: Sequence[str] | None,
    evidence_chunk_ids: Sequence[str] | None,
    todos: Sequence[Mapping[str, object]] | None,
    tool_calls: Sequence[Mapping[str, object]] | None,
    previous: RunCase | None,
) -> RunCase:
    return {
        "schema_version": SCENE_CASE_SCHEMA_VERSION,
        "run_id": run_id,
        "scene_id": scene_id,
        "agent_id": agent_id if agent_id is not None else (previous["agent_id"] if previous else None),
        "outcome": outcome,
        "cited": list(cited_ids) if cited_ids is not None else (list(previous["cited"]) if previous else []),
        "evidence": list(evidence) if evidence is not None else (list(previous["evidence"]) if previous else []),
        "evidence_chunk_ids": list(evidence_chunk_ids)
        if evidence_chunk_ids is not None
        else (list(previous["evidence_chunk_ids"]) if previous else []),
        "todos": json_dicts(todos) if todos is not None else (previous["todos"] if previous else []),
        "tool_calls": json_dicts(tool_calls) if tool_calls is not None else (previous["tool_calls"] if previous else []),
    }


def _apply_run_update(
    index: IndexFile,
    ledger: EntriesFile,
    case: RunCase,
    case_path: str,
    suspect_failure_threshold: int,
    stale_after_runs: int | None,
) -> tuple[IndexFile, EntriesFile]:
    summary: RunSummary = {
        "run_id": case["run_id"],
        "outcome": case["outcome"],
        "case_path": case_path,
        "sequence": _next_sequence(index),
        "cited": case["cited"],
    }
    updated_index = _updated_index(index, summary)
    ledger["entries"] = apply_receipts_to_ledger(
        ledger["entries"],
        run_id=case["run_id"],
        outcome=case["outcome"],
        cited_ids=case["cited"],
        evidence_chunk_ids=case["evidence_chunk_ids"],
        suspect_failure_threshold=suspect_failure_threshold,
        stale_after_runs=stale_after_runs,
    )
    return updated_index, ledger


def _bundle_files(case: RunCase, case_path: str, root: str, index: IndexFile, ledger: EntriesFile) -> list[tuple[str, bytes]]:
    return [
        (case_path, render_case_markdown(case).encode("utf-8")),
        (index_file_path(root, case["scene_id"]), _encode_json(index)),
        (entries_file_path(root, case["scene_id"]), _encode_json(ledger)),
    ]


def _find_entry(entries: list[SceneMemoryEntry], memory_id: str) -> SceneMemoryEntry:
    for entry in entries:
        if entry["memory_id"] == memory_id:
            return entry
    msg = f"Unknown memory_id {memory_id!r} in this scene"
    raise KeyError(msg)


def _str_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and item]


def _empty_playbook_state(scene_id: str) -> PlaybookState:
    return {
        "schema_version": PLAYBOOK_SCHEMA_VERSION,
        "scene_id": scene_id,
        "tags": [],
        "sections": {key: [] for key in PLAYBOOK_SECTION_KEYS},
        "merged_inbox_entry_ids": [],
        "consolidated_run_ids": [],
    }


def _parse_playbook_state(text: str | None, scene_id: str) -> PlaybookState | None:
    if text is None:
        return None
    obj: object = json.loads(text)
    if not isinstance(obj, dict) or obj.get("scene_id") != scene_id:
        return None
    raw_sections = obj.get("sections")
    sections_in = cast("dict[str, object]", raw_sections) if isinstance(raw_sections, dict) else {}
    state = _empty_playbook_state(scene_id)
    state["tags"] = validate_tags(_str_list(obj.get("tags")))
    state["sections"] = {key: _str_list(sections_in.get(key)) for key in PLAYBOOK_SECTION_KEYS}
    state["merged_inbox_entry_ids"] = _str_list(obj.get("merged_inbox_entry_ids"))
    state["consolidated_run_ids"] = _str_list(obj.get("consolidated_run_ids"))
    return state


def _parse_inbox_downloads(
    responses: list[FileDownloadResponse],
    scene_id: str,
) -> list[InboxEntry]:
    found: list[InboxEntry] = []
    for response in responses:
        if response.error is not None or response.content is None:
            continue
        obj: object = json.loads(response.content.decode("utf-8"))
        if isinstance(obj, dict) and obj.get("scene_id") == scene_id and isinstance(obj.get("entry_id"), str):
            found.append(cast("InboxEntry", obj))
    found.sort(key=lambda item: item["entry_id"])
    return found


def _parse_archive_jsonl(text: str | None) -> list[ArchiveRecord]:
    if not text:
        return []
    records: list[ArchiveRecord] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        obj: object = json.loads(line)
        if isinstance(obj, dict) and isinstance(obj.get("key"), str):
            records.append(cast("ArchiveRecord", obj))
    return records


def _archive_jsonl(records: list[ArchiveRecord]) -> bytes:
    return ("\n".join(json.dumps(rec, ensure_ascii=False, default=str) for rec in records) + "\n").encode("utf-8")


def _merge_archive_records(existing: list[ArchiveRecord], incoming: list[ArchiveRecord]) -> tuple[list[ArchiveRecord], int]:
    merged = list(existing)
    seen = {rec["key"] for rec in merged}
    added = 0
    for rec in incoming:
        if rec["key"] not in seen:
            seen.add(rec["key"])
            merged.append(rec)
            added += 1
    return merged, added


def _build_consolidation_files(
    root: str,
    ledger: EntriesFile,
    state: PlaybookState,
    max_playbook_bytes: int,
) -> tuple[PlaybookState, list[tuple[str, bytes]]]:
    scene_id = state["scene_id"]
    status_by_id = {e["memory_id"]: e["status"] for e in ledger["entries"]}
    for key in LESSON_SECTION_KEYS:
        for text in state["sections"].get(key, []):
            bid = playbook_bullet_id(scene_id, key, text)
            if bid not in status_by_id:
                ledger["entries"].append(new_entry(bid, text))
                status_by_id[bid] = "active"
    active_sections: dict[str, list[str]] = {}
    for key in PLAYBOOK_SECTION_KEYS:
        if key in LESSON_SECTION_KEYS:
            active_sections[key] = [t for t in state["sections"].get(key, []) if status_by_id.get(playbook_bullet_id(scene_id, key, t)) == "active"]
        else:
            active_sections[key] = list(state["sections"].get(key, []))
    final_state: PlaybookState = {**state, "sections": active_sections}
    files = [
        (entries_file_path(root, scene_id), _encode_json(ledger)),
        (playbook_state_file_path(root, scene_id), _encode_json(final_state)),
        (playbook_file_path(root, scene_id), render_playbook_markdown(final_state, max_bytes=max_playbook_bytes).encode("utf-8")),
    ]
    return final_state, files


def _active_only_sections(scene_id: str, sections: Mapping[str, list[str]], entries_status: Mapping[str, str]) -> dict[str, list[str]]:
    filtered: dict[str, list[str]] = {}
    for key in PLAYBOOK_SECTION_KEYS:
        items = sections.get(key, [])
        if key in LESSON_SECTION_KEYS:
            filtered[key] = [t for t in items if entries_status.get(playbook_bullet_id(scene_id, key, t), "active") == "active"]
        else:
            filtered[key] = list(items)
    return filtered


def _build_match_result(
    *,
    scene_id: str,
    path: str,
    state: PlaybookState | None,
    entries_status: Mapping[str, str],
    query_tags: list[str],
    max_bytes: int,
    max_lines: int,
) -> list[PlaybookMatch]:
    if state is None:
        return []
    score = match_score(state["tags"], query_tags)
    if score is None:
        return []
    sections = _active_only_sections(scene_id, state["sections"], entries_status)
    content, ids = render_playbook_injection(scene_id, state["tags"], sections, max_bytes=max_bytes, max_lines=max_lines)
    if not content:
        return []
    return [
        {
            "scene_id": scene_id,
            "tags": list(state["tags"]),
            "score": score,
            "content": content,
            "path": path,
            "matched_tags": sorted(set(query_tags) & set(state["tags"])),
            "entry_ids": ids,
        }
    ]


@dataclass
class _ConsolidationInputs:
    """Loaded inputs for one scene consolidation pass."""

    previous: PlaybookState | None
    pending: list[InboxEntry]
    merged_ids: list[str]
    archive: list[ArchiveRecord]
    case: RunCase | None
    recent_cases: list[RunCase]
    tags: list[str]


class SceneMemoryStore:
    """Persist scene cases, run indexes, and memory-entry receipts via `BackendProtocol`.

    Layout under `memory_root` (default `/memory`):

    - `scenes/<scene_id>/cases/<run_id>.md`: human-readable trail plus canonical JSON.
    - `scenes/<scene_id>/index.json`: ordered run summaries (`sequence` starts at 1).
    - `scenes/<scene_id>/entries.json`: scene memory entries with `runs` receipts.
    - `inbox/<scene_id>/<entry_id>.json`: append-only light-tier raw inbox entries.
    - `scenes/<scene_id>/archive/<run_id>.jsonl`: raw transcript archive surviving compaction.
    - `scenes/<scene_id>/playbook.md` + `playbook.json`: written on demand by `consolidate`/`aconsolidate`.

    All methods have async counterparts using `aupload_files` / `adownload_files`.
    Writing the same `run_id` twice is idempotent for the index and entry counters.
    """

    def __init__(
        self,
        *,
        backend: BackendProtocol,
        memory_root: str = DEFAULT_MEMORY_ROOT,
        suspect_failure_threshold: int = DEFAULT_SUSPECT_FAILURE_THRESHOLD,
        stale_after_runs: int | None = DEFAULT_STALE_AFTER_RUNS,
    ) -> None:
        """Initialize the store.

        Args:
            backend: Backend used for file persistence. With `FilesystemBackend`,
                keep `virtual_mode=True` so `/memory/...` maps below `root_dir`.
            memory_root: Absolute virtual root directory for scene memory.
            suspect_failure_threshold: Consecutive cited failed runs required to
                move an active entry to `suspect`.
            stale_after_runs: Consecutive scene runs without citation required to
                move an active entry to `stale`, or `None` to disable staleness.

        Raises:
            ValueError: If paths or thresholds are invalid.
        """
        self.backend = backend
        self.memory_root = normalize_memory_root(memory_root)
        self.suspect_failure_threshold = cast("int", _positive_int("suspect_failure_threshold", suspect_failure_threshold))
        self.stale_after_runs = _positive_int("stale_after_runs", stale_after_runs)
        self._lock = threading.RLock()

    def _read_text(self, path: str) -> str | None:
        response = self.backend.download_files([path])[0]
        if response.error == "file_not_found":
            return None
        if response.error is not None or response.content is None:
            msg = f"Failed to read {path}: {response.error}"
            raise RuntimeError(msg)
        return response.content.decode("utf-8")

    async def _aread_text(self, path: str) -> str | None:
        response = (await self.backend.adownload_files([path]))[0]
        if response.error == "file_not_found":
            return None
        if response.error is not None or response.content is None:
            msg = f"Failed to read {path}: {response.error}"
            raise RuntimeError(msg)
        return response.content.decode("utf-8")

    def _write_files(self, files: list[tuple[str, bytes]]) -> None:
        for response in self.backend.upload_files(files):
            if response.error is not None:
                msg = f"Failed to write {response.path}: {response.error}"
                raise RuntimeError(msg)

    async def _awrite_files(self, files: list[tuple[str, bytes]]) -> None:
        for response in await self.backend.aupload_files(files):
            if response.error is not None:
                msg = f"Failed to write {response.path}: {response.error}"
                raise RuntimeError(msg)

    def _read_case(self, scene_id: str, run_id: str) -> RunCase | None:
        text = self._read_text(case_file_path(self.memory_root, scene_id, run_id))
        return parse_case_markdown(text) if text is not None else None

    async def _aread_case(self, scene_id: str, run_id: str) -> RunCase | None:
        text = await self._aread_text(case_file_path(self.memory_root, scene_id, run_id))
        return parse_case_markdown(text) if text is not None else None

    def upsert_entry(self, scene_id: str, content: str, memory_id: str | None = None) -> SceneMemoryEntry:
        """Create or update an entry's content, returning the stored entry."""
        validate_segment(scene_id, "scene_id")
        resolved_id = memory_id if memory_id is not None else uuid4().hex
        candidate = new_entry(resolved_id, content)
        with self._lock:
            ledger = _parse_entries(self._read_text(entries_file_path(self.memory_root, scene_id)), scene_id)
            for pos, entry in enumerate(ledger["entries"]):
                if entry["memory_id"] == candidate["memory_id"]:
                    ledger["entries"][pos] = {**entry, "content": candidate["content"]}
                    break
            else:
                ledger["entries"].append(candidate)
            self._write_files([(entries_file_path(self.memory_root, scene_id), _encode_json(ledger))])
        return next(e for e in ledger["entries"] if e["memory_id"] == candidate["memory_id"])

    def add_entry(self, scene_id: str, content: str, memory_id: str | None = None) -> SceneMemoryEntry:
        """Alias for `upsert_entry` for adding scene memory entries."""
        return self.upsert_entry(scene_id, content, memory_id)

    async def aupsert_entry(self, scene_id: str, content: str, memory_id: str | None = None) -> SceneMemoryEntry:
        """Async counterpart of `upsert_entry`."""
        validate_segment(scene_id, "scene_id")
        candidate = new_entry(memory_id if memory_id is not None else uuid4().hex, content)
        path = entries_file_path(self.memory_root, scene_id)
        with self._lock:
            ledger = _parse_entries(await self._aread_text(path), scene_id)
            for pos, entry in enumerate(ledger["entries"]):
                if entry["memory_id"] == candidate["memory_id"]:
                    ledger["entries"][pos] = {**entry, "content": candidate["content"]}
                    break
            else:
                ledger["entries"].append(candidate)
            await self._awrite_files([(path, _encode_json(ledger))])
        return next(e for e in ledger["entries"] if e["memory_id"] == candidate["memory_id"])

    async def aadd_entry(self, scene_id: str, content: str, memory_id: str | None = None) -> SceneMemoryEntry:
        """Async alias for `aupsert_entry`."""
        return await self.aupsert_entry(scene_id, content, memory_id)

    def list_entries(self, scene_id: str, *, status: EntryStatus | None = None) -> list[SceneMemoryEntry]:
        """Return entries in a scene, optionally filtered by `status`."""
        validate_segment(scene_id, "scene_id")
        ledger = _parse_entries(self._read_text(entries_file_path(self.memory_root, scene_id)), scene_id)
        return [entry for entry in ledger["entries"] if status is None or entry["status"] == status]

    async def alist_entries(self, scene_id: str, *, status: EntryStatus | None = None) -> list[SceneMemoryEntry]:
        """Async counterpart of `list_entries`."""
        validate_segment(scene_id, "scene_id")
        ledger = _parse_entries(await self._aread_text(entries_file_path(self.memory_root, scene_id)), scene_id)
        return [entry for entry in ledger["entries"] if status is None or entry["status"] == status]

    def list_pending_review(self, scene_id: str) -> list[SceneMemoryEntry]:
        """Return entries flagged for review (currently `suspect` entries)."""
        return self.list_entries(scene_id, status="suspect")

    async def alist_pending_review(self, scene_id: str) -> list[SceneMemoryEntry]:
        """Async counterpart of `list_pending_review`."""
        return await self.alist_entries(scene_id, status="suspect")

    def mark_suspect(self, scene_id: str, memory_id: str, *, reason: str = "Marked suspect by operator") -> SceneMemoryEntry:
        """Immediately mark an entry `suspect` and queue it for review."""
        validate_segment(scene_id, "scene_id")
        path = entries_file_path(self.memory_root, scene_id)
        with self._lock:
            ledger = _parse_entries(self._read_text(path), scene_id)
            entry = _find_entry(ledger["entries"], memory_id)
            entry.update(status="suspect", pending_review=True, suspect_reason=reason)
            self._write_files([(path, _encode_json(ledger))])
        return entry

    async def amark_suspect(self, scene_id: str, memory_id: str, *, reason: str = "Marked suspect by operator") -> SceneMemoryEntry:
        """Async counterpart of `mark_suspect`."""
        validate_segment(scene_id, "scene_id")
        path = entries_file_path(self.memory_root, scene_id)
        with self._lock:
            ledger = _parse_entries(await self._aread_text(path), scene_id)
            entry = _find_entry(ledger["entries"], memory_id)
            entry.update(status="suspect", pending_review=True, suspect_reason=reason)
            await self._awrite_files([(path, _encode_json(ledger))])
        return entry

    def revise_entry(self, scene_id: str, memory_id: str, content: str, *, reason: str = "Revised after run review") -> SceneMemoryEntry:
        """Replace an entry's content, reset counters, and restore status to `active`."""
        validate_segment(scene_id, "scene_id")
        new_entry_value = new_entry(memory_id, content)
        path = entries_file_path(self.memory_root, scene_id)
        with self._lock:
            ledger = _parse_entries(self._read_text(path), scene_id)
            entry = _find_entry(ledger["entries"], memory_id)
            entry["revision_history"].append({"previous_content": entry["content"], "reason": reason})
            entry.update(
                content=new_entry_value["content"],
                status="active",
                consecutive_failures=0,
                zero_citation_runs=0,
                pending_review=False,
                suspect_reason=None,
                receipt_offset=len(entry["runs"]),
            )
            self._write_files([(path, _encode_json(ledger))])
        return entry

    async def arevise_entry(self, scene_id: str, memory_id: str, content: str, *, reason: str = "Revised after run review") -> SceneMemoryEntry:
        """Async counterpart of `revise_entry`."""
        validate_segment(scene_id, "scene_id")
        new_entry_value = new_entry(memory_id, content)
        path = entries_file_path(self.memory_root, scene_id)
        with self._lock:
            ledger = _parse_entries(await self._aread_text(path), scene_id)
            entry = _find_entry(ledger["entries"], memory_id)
            entry["revision_history"].append({"previous_content": entry["content"], "reason": reason})
            entry.update(
                content=new_entry_value["content"],
                status="active",
                consecutive_failures=0,
                zero_citation_runs=0,
                pending_review=False,
                suspect_reason=None,
                receipt_offset=len(entry["runs"]),
            )
            await self._awrite_files([(path, _encode_json(ledger))])
        return entry

    def apply_correction(self, scene_id: str, memory_id: str, content: str, *, reason: str = "Corrected after failure review") -> SceneMemoryEntry:
        """Alias for `revise_entry`."""
        return self.revise_entry(scene_id, memory_id, content, reason=reason)

    async def aapply_correction(
        self, scene_id: str, memory_id: str, content: str, *, reason: str = "Corrected after failure review"
    ) -> SceneMemoryEntry:
        """Async alias for `revise_entry`."""
        return await self.arevise_entry(scene_id, memory_id, content, reason=reason)

    def record_run_receipt(
        self,
        scene_id: str,
        run_id: str,
        outcome: RunOutcome,
        *,
        cited_memory_ids: Sequence[str] | None = None,
        evidence_chunk_ids: Sequence[str] | None = None,
        evidence: Sequence[str] | None = None,
        todos: Sequence[Mapping[str, object]] | None = None,
        tool_calls: Sequence[Mapping[str, object]] | None = None,
        agent_id: str | None = None,
    ) -> RunCase:
        """Write a run case, update the scene index, and append entry receipts."""
        validate_segment(scene_id, "scene_id")
        validate_segment(run_id, "run_id")
        outcome = validate_outcome(outcome)
        case_path = case_file_path(self.memory_root, scene_id, run_id)
        index_path = index_file_path(self.memory_root, scene_id)
        entries_path = entries_file_path(self.memory_root, scene_id)
        with self._lock:
            case = _make_case(
                scene_id=scene_id,
                run_id=run_id,
                outcome=outcome,
                agent_id=agent_id,
                cited_ids=cited_memory_ids,
                evidence=evidence,
                evidence_chunk_ids=evidence_chunk_ids,
                todos=todos,
                tool_calls=tool_calls,
                previous=self._read_case(scene_id, run_id),
            )
            index = _parse_index(self._read_text(index_path), scene_id)
            ledger = _parse_entries(self._read_text(entries_path), scene_id)
            index, ledger = _apply_run_update(index, ledger, case, case_path, self.suspect_failure_threshold, self.stale_after_runs)
            self._write_files(_bundle_files(case, case_path, self.memory_root, index, ledger))
        return case

    async def arecord_run_receipt(
        self,
        scene_id: str,
        run_id: str,
        outcome: RunOutcome,
        *,
        cited_memory_ids: Sequence[str] | None = None,
        evidence_chunk_ids: Sequence[str] | None = None,
        evidence: Sequence[str] | None = None,
        todos: Sequence[Mapping[str, object]] | None = None,
        tool_calls: Sequence[Mapping[str, object]] | None = None,
        agent_id: str | None = None,
    ) -> RunCase:
        """Async counterpart of `record_run_receipt`."""
        validate_segment(scene_id, "scene_id")
        validate_segment(run_id, "run_id")
        outcome = validate_outcome(outcome)
        case_path = case_file_path(self.memory_root, scene_id, run_id)
        index_path = index_file_path(self.memory_root, scene_id)
        entries_path = entries_file_path(self.memory_root, scene_id)
        with self._lock:
            case = _make_case(
                scene_id=scene_id,
                run_id=run_id,
                outcome=outcome,
                agent_id=agent_id,
                cited_ids=cited_memory_ids,
                evidence=evidence,
                evidence_chunk_ids=evidence_chunk_ids,
                todos=todos,
                tool_calls=tool_calls,
                previous=await self._aread_case(scene_id, run_id),
            )
            index = _parse_index(await self._aread_text(index_path), scene_id)
            ledger = _parse_entries(await self._aread_text(entries_path), scene_id)
            index, ledger = _apply_run_update(index, ledger, case, case_path, self.suspect_failure_threshold, self.stale_after_runs)
            await self._awrite_files(_bundle_files(case, case_path, self.memory_root, index, ledger))
        return case

    def list_runs(self, scene_id: str) -> list[RunSummary]:
        """Return every recorded run for `scene_id` in deterministic sequence order."""
        validate_segment(scene_id, "scene_id")
        index = _parse_index(self._read_text(index_file_path(self.memory_root, scene_id)), scene_id)
        return sorted(index["runs"], key=lambda item: item["sequence"])

    async def alist_runs(self, scene_id: str) -> list[RunSummary]:
        """Async counterpart of `list_runs`."""
        validate_segment(scene_id, "scene_id")
        index = _parse_index(await self._aread_text(index_file_path(self.memory_root, scene_id)), scene_id)
        return sorted(index["runs"], key=lambda item: item["sequence"])

    def recall_runs(self, scene_id: str) -> list[RunSummary]:
        """Recall all historical runs for a scene (alias for `list_runs`)."""
        return self.list_runs(scene_id)

    async def arecall_runs(self, scene_id: str) -> list[RunSummary]:
        """Async counterpart of `recall_runs`."""
        return await self.alist_runs(scene_id)

    def replay_plan(self, scene_id: str, run_id: str) -> RunCase:
        """Replay a run's exact `todos` and ordered `tool_calls` (with receipt fields)."""
        validate_segment(scene_id, "scene_id")
        validate_segment(run_id, "run_id")
        case = self._read_case(scene_id, run_id)
        if case is None:
            msg = f"No run case found for scene {scene_id!r}, run {run_id!r}"
            raise KeyError(msg)
        return case

    async def areplay_plan(self, scene_id: str, run_id: str) -> RunCase:
        """Async counterpart of `replay_plan`."""
        validate_segment(scene_id, "scene_id")
        validate_segment(run_id, "run_id")
        case = await self._aread_case(scene_id, run_id)
        if case is None:
            msg = f"No run case found for scene {scene_id!r}, run {run_id!r}"
            raise KeyError(msg)
        return case

    def record_pre_compact(
        self,
        scene_id: str,
        run_id: str,
        messages: Sequence[BaseMessage],
        *,
        tags: Sequence[str] | None = None,
        source: str = "pre_compact",
    ) -> list[InboxEntry]:
        """Append raw pre-compaction details to `/memory/inbox/` and archive raw messages.

        Deterministic and network-free: performs no LLM judgment. Inbox entries
        are written once per deterministic `entry_id` (never overwritten), and
        raw messages are archived to `archive/<run_id>.jsonl` deduplicated by key.

        Args:
            scene_id: Validated scene path segment.
            run_id: Validated run path segment.
            messages: Raw pre-compaction messages about to be summarized away.
            tags: Optional scene tags recorded on new inbox entries.
            source: Origin label stored on new inbox entries.

        Returns:
            The newly written inbox entries (excluding deduplicated ones).

        Raises:
            ValueError: If `scene_id`, `run_id`, or `tags` are invalid.
        """
        validate_segment(scene_id, "scene_id")
        validate_segment(run_id, "run_id")
        resolved_tags = validate_tags(tags)
        items = extract_light_items(messages)
        written = self.append_inbox_entries(scene_id, items, run_id=run_id, tags=resolved_tags, source=source)
        self.archive_run_messages(scene_id, run_id, messages)
        return written

    async def arecord_pre_compact(
        self,
        scene_id: str,
        run_id: str,
        messages: Sequence[BaseMessage],
        *,
        tags: Sequence[str] | None = None,
        source: str = "pre_compact",
    ) -> list[InboxEntry]:
        """Async counterpart of `record_pre_compact` using async backend APIs."""
        validate_segment(scene_id, "scene_id")
        validate_segment(run_id, "run_id")
        resolved_tags = validate_tags(tags)
        items = extract_light_items(messages)
        written = await self.aappend_inbox_entries(scene_id, items, run_id=run_id, tags=resolved_tags, source=source)
        await self.aarchive_run_messages(scene_id, run_id, messages)
        return written

    def append_inbox_entries(
        self,
        scene_id: str,
        items: Sequence[Mapping[str, object]],
        *,
        run_id: str,
        tags: Sequence[str] | None = None,
        source: str = "pre_compact",
    ) -> list[InboxEntry]:
        """Append new inbox entry files, never overwriting existing inbox files."""
        validate_segment(scene_id, "scene_id")
        validate_segment(run_id, "run_id")
        resolved_tags = validate_tags(tags)
        candidates = build_inbox_entries(scene_id, run_id, items, resolved_tags, source)
        if not candidates:
            return []
        with self._lock:
            paths = [inbox_entry_file_path(self.memory_root, scene_id, c["entry_id"]) for c in candidates]
            responses = self.backend.download_files(paths)
            existing = {path for path, resp in zip(paths, responses, strict=True) if resp.error is None and resp.content is not None}
            fresh = [(p, _encode_json(c)) for p, c in zip(paths, candidates, strict=True) if p not in existing]
            self._write_files(fresh)
        return [c for p, c in zip(paths, candidates, strict=True) if p not in existing]

    async def aappend_inbox_entries(
        self,
        scene_id: str,
        items: Sequence[Mapping[str, object]],
        *,
        run_id: str,
        tags: Sequence[str] | None = None,
        source: str = "pre_compact",
    ) -> list[InboxEntry]:
        """Async counterpart of `append_inbox_entries`."""
        validate_segment(scene_id, "scene_id")
        validate_segment(run_id, "run_id")
        resolved_tags = validate_tags(tags)
        candidates = build_inbox_entries(scene_id, run_id, items, resolved_tags, source)
        if not candidates:
            return []
        with self._lock:
            paths = [inbox_entry_file_path(self.memory_root, scene_id, c["entry_id"]) for c in candidates]
            responses = await self.backend.adownload_files(paths)
            existing = {path for path, resp in zip(paths, responses, strict=True) if resp.error is None and resp.content is not None}
            fresh = [(p, _encode_json(c)) for p, c in zip(paths, candidates, strict=True) if p not in existing]
            await self._awrite_files(fresh)
        return [c for p, c in zip(paths, candidates, strict=True) if p not in existing]

    def list_inbox_entries(self, scene_id: str, *, limit: int | None = None) -> list[InboxEntry]:
        """List persisted inbox entries for `scene_id` in deterministic `entry_id` order."""
        validate_segment(scene_id, "scene_id")
        paths = self._inbox_paths(scene_id)
        if limit is not None:
            paths = paths[:limit]
        if not paths:
            return []
        return _parse_inbox_downloads(self.backend.download_files(paths), scene_id)

    async def alist_inbox_entries(self, scene_id: str, *, limit: int | None = None) -> list[InboxEntry]:
        """Async counterpart of `list_inbox_entries`."""
        validate_segment(scene_id, "scene_id")
        paths = await self._ainbox_paths(scene_id)
        if limit is not None:
            paths = paths[:limit]
        if not paths:
            return []
        return _parse_inbox_downloads(await self.backend.adownload_files(paths), scene_id)

    def _inbox_paths(self, scene_id: str) -> list[str]:
        listing = self.backend.ls(inbox_scene_dir(self.memory_root, scene_id))
        return sorted(e["path"] for e in (listing.entries or []) if not e.get("is_dir") and e["path"].endswith(".json"))

    async def _ainbox_paths(self, scene_id: str) -> list[str]:
        listing = await self.backend.als(inbox_scene_dir(self.memory_root, scene_id))
        return sorted(e["path"] for e in (listing.entries or []) if not e.get("is_dir") and e["path"].endswith(".json"))

    def archive_run_messages(self, scene_id: str, run_id: str, messages: Sequence[BaseMessage]) -> int:
        """Append previously unseen raw messages to `archive/<run_id>.jsonl`.

        Returns the number of newly archived messages. Summary messages are
        flagged `is_summary=True` so heavy distillation can exclude them.
        """
        validate_segment(scene_id, "scene_id")
        validate_segment(run_id, "run_id")
        if not messages:
            return 0
        incoming = [record_from_message(m) for m in messages]
        path = archive_file_path(self.memory_root, scene_id, run_id)
        with self._lock:
            merged, added = _merge_archive_records(_parse_archive_jsonl(self._read_text(path)), incoming)
            if added:
                self._write_files([(path, _archive_jsonl(merged))])
        return added

    async def aarchive_run_messages(self, scene_id: str, run_id: str, messages: Sequence[BaseMessage]) -> int:
        """Async counterpart of `archive_run_messages`."""
        validate_segment(scene_id, "scene_id")
        validate_segment(run_id, "run_id")
        if not messages:
            return 0
        incoming = [record_from_message(m) for m in messages]
        path = archive_file_path(self.memory_root, scene_id, run_id)
        with self._lock:
            merged, added = _merge_archive_records(_parse_archive_jsonl(await self._aread_text(path)), incoming)
            if added:
                await self._awrite_files([(path, _archive_jsonl(merged))])
        return added

    def read_run_archive(self, scene_id: str, run_id: str) -> list[ArchiveRecord]:
        """Read raw archived transcript records for a run (empty list if none)."""
        validate_segment(scene_id, "scene_id")
        validate_segment(run_id, "run_id")
        return _parse_archive_jsonl(self._read_text(archive_file_path(self.memory_root, scene_id, run_id)))

    async def aread_run_archive(self, scene_id: str, run_id: str) -> list[ArchiveRecord]:
        """Async counterpart of `read_run_archive`."""
        validate_segment(scene_id, "scene_id")
        validate_segment(run_id, "run_id")
        return _parse_archive_jsonl(await self._aread_text(archive_file_path(self.memory_root, scene_id, run_id)))

    def get_playbook(self, scene_id: str) -> PlaybookState | None:
        """Return structured playbook state for `scene_id`, or `None` if not consolidated."""
        validate_segment(scene_id, "scene_id")
        return _parse_playbook_state(self._read_text(playbook_state_file_path(self.memory_root, scene_id)), scene_id)

    async def aget_playbook(self, scene_id: str) -> PlaybookState | None:
        """Async counterpart of `get_playbook`."""
        validate_segment(scene_id, "scene_id")
        return _parse_playbook_state(await self._aread_text(playbook_state_file_path(self.memory_root, scene_id)), scene_id)

    def get_playbook_markdown(self, scene_id: str) -> str | None:
        """Return rendered `playbook.md` text for `scene_id`, or `None`."""
        validate_segment(scene_id, "scene_id")
        return self._read_text(playbook_file_path(self.memory_root, scene_id))

    async def aget_playbook_markdown(self, scene_id: str) -> str | None:
        """Async counterpart of `get_playbook_markdown`."""
        validate_segment(scene_id, "scene_id")
        return await self._aread_text(playbook_file_path(self.memory_root, scene_id))

    def _recent_cases(self, scene_id: str, recent_runs: int) -> list[RunCase]:
        runs = self.list_runs(scene_id)[-recent_runs:]
        return [case for r in runs if (case := self._read_case(scene_id, r["run_id"])) is not None]

    async def _arecent_cases(self, scene_id: str, recent_runs: int) -> list[RunCase]:
        runs = (await self.alist_runs(scene_id))[-recent_runs:]
        cases: list[RunCase] = []
        for r in runs:
            case = await self._aread_case(scene_id, r["run_id"])
            if case is not None:
                cases.append(case)
        return cases

    def _load_consolidation_inputs(
        self, scene_id: str, run_id: str | None, tags: list[str], recent_runs: int, max_inbox_items: int
    ) -> _ConsolidationInputs:
        previous = self.get_playbook(scene_id)
        inbox_all = self.list_inbox_entries(scene_id)
        merged_ids = list(previous["merged_inbox_entry_ids"]) if previous else []
        merged_set = set(merged_ids)
        pending = [e for e in inbox_all if e["entry_id"] not in merged_set][:max_inbox_items]
        archive = self.read_run_archive(scene_id, run_id) if run_id else []
        case = self._read_case(scene_id, run_id) if run_id else None
        inbox_tags = [t for e in pending for t in e["tags"]]
        combined = validate_tags([*(previous["tags"] if previous else []), *tags, *inbox_tags])
        return _ConsolidationInputs(previous, pending, merged_ids, archive, case, self._recent_cases(scene_id, recent_runs), combined)

    async def _aload_consolidation_inputs(
        self, scene_id: str, run_id: str | None, tags: list[str], recent_runs: int, max_inbox_items: int
    ) -> _ConsolidationInputs:
        previous = await self.aget_playbook(scene_id)
        inbox_all = await self.alist_inbox_entries(scene_id)
        merged_ids = list(previous["merged_inbox_entry_ids"]) if previous else []
        merged_set = set(merged_ids)
        pending = [e for e in inbox_all if e["entry_id"] not in merged_set][:max_inbox_items]
        archive = await self.aread_run_archive(scene_id, run_id) if run_id else []
        case = await self._aread_case(scene_id, run_id) if run_id else None
        inbox_tags = [t for e in pending for t in e["tags"]]
        combined = validate_tags([*(previous["tags"] if previous else []), *tags, *inbox_tags])
        recent_cases = await self._arecent_cases(scene_id, recent_runs)
        return _ConsolidationInputs(previous, pending, merged_ids, archive, case, recent_cases, combined)

    def consolidate(
        self,
        scene_id: str,
        *,
        run_id: str | None = None,
        tags: Sequence[str] | None = None,
        recent_runs: int = DEFAULT_RECENT_RUNS,
        max_inbox_items: int = 200,
        max_section_items: int = DEFAULT_MAX_SECTION_ITEMS,
        max_item_chars: int = DEFAULT_MAX_ITEM_CHARS,
        max_playbook_bytes: int = DEFAULT_MAX_PLAYBOOK_BYTES,
        transcript_char_budget: int = 24_000,
        model: BaseChatModel | None = None,
        distiller: Distiller | None = None,
    ) -> PlaybookState:
        """Heavy-tier consolidation of raw archive, inbox, todos, and receipts into `playbook.md`.

        Deterministic by default (network-free). Optional `model` or `distiller`
        refines the six lesson sections on top of deterministic sections; LLM
        failures fall back to deterministic output with a warning. Idempotent
        per `run_id` and per inbox `entry_id`: repeated calls on the same run do
        not duplicate bullets or double-count merged inbox entries.

        Args:
            scene_id: Target scene ID (validated path segment).
            run_id: Optional run ID whose raw archive and case receipt to merge.
            tags: Additional scene tags to associate with the playbook.
            recent_runs: Number of recent run outcomes to summarize (`最近 N 次结果摘要`).
            max_inbox_items: Maximum unmerged inbox entries processed per pass.
            max_section_items: Maximum bullets retained per lesson section.
            max_item_chars: Maximum characters per bullet.
            max_playbook_bytes: Maximum UTF-8 size of stored `playbook.md`.
            transcript_char_budget: Maximum evidence characters sent to optional `model`/`distiller`.
            model: Optional chat model for LLM-assisted section refinement.
            distiller: Optional custom callable returning section bullet mappings.

        Returns:
            The persisted active `PlaybookState`.

        Raises:
            ValueError: If path segments, tags, or positive limits are invalid.
        """
        limits = _validate_consolidate_limits(
            recent_runs, max_inbox_items, max_section_items, max_item_chars, max_playbook_bytes, transcript_char_budget
        )
        resolved_tags = validate_tags(tags)
        run_key = validate_segment(run_id, "run_id") if run_id is not None else None
        with self._lock:
            data = self._load_consolidation_inputs(scene_id, run_key, resolved_tags, limits.recent_runs, limits.max_inbox_items)
            state = self._assemble_state(data, scene_id, run_key, limits.max_section_items, limits.max_item_chars, limits.recent_runs)
            payload = self._distill_payload(state, data, scene_id, run_key, limits.transcript_char_budget)
            llm_sections = self._llm_sections_sync(payload, model, distiller, limits.max_section_items, limits.max_item_chars)
            if llm_sections:
                state["sections"] = merge_llm_into_sections(
                    state["sections"], llm_sections, max_items=limits.max_section_items, max_chars=limits.max_item_chars
                )
            return self._finalize_consolidation(state, limits.max_playbook_bytes, limits.recent_runs)

    async def aconsolidate(
        self,
        scene_id: str,
        *,
        run_id: str | None = None,
        tags: Sequence[str] | None = None,
        recent_runs: int = DEFAULT_RECENT_RUNS,
        max_inbox_items: int = 200,
        max_section_items: int = DEFAULT_MAX_SECTION_ITEMS,
        max_item_chars: int = DEFAULT_MAX_ITEM_CHARS,
        max_playbook_bytes: int = DEFAULT_MAX_PLAYBOOK_BYTES,
        transcript_char_budget: int = 24_000,
        model: BaseChatModel | None = None,
        distiller: Distiller | None = None,
    ) -> PlaybookState:
        """Async counterpart of `consolidate` using async backend and model APIs."""
        limits = _validate_consolidate_limits(
            recent_runs, max_inbox_items, max_section_items, max_item_chars, max_playbook_bytes, transcript_char_budget
        )
        resolved_tags = validate_tags(tags)
        run_key = validate_segment(run_id, "run_id") if run_id is not None else None
        with self._lock:
            data = await self._aload_consolidation_inputs(scene_id, run_key, resolved_tags, limits.recent_runs, limits.max_inbox_items)
            state = self._assemble_state(data, scene_id, run_key, limits.max_section_items, limits.max_item_chars, limits.recent_runs)
            payload = self._distill_payload(state, data, scene_id, run_key, limits.transcript_char_budget)
            llm_sections = await self._llm_sections_async(payload, model, distiller, limits.max_section_items, limits.max_item_chars)
            if llm_sections:
                state["sections"] = merge_llm_into_sections(
                    state["sections"], llm_sections, max_items=limits.max_section_items, max_chars=limits.max_item_chars
                )
            return await self._afinalize_consolidation(state, limits.max_playbook_bytes, limits.recent_runs)

    def _distill_payload(self, state: PlaybookState, data: _ConsolidationInputs, scene_id: str, run_id: str | None, budget: int) -> DistillInput:
        return {
            "scene_id": scene_id,
            "run_id": run_id,
            "tags": data.tags,
            "sections": {k: list(v) for k, v in state["sections"].items()},
            "evidence": build_distill_evidence(
                scene_id=scene_id, run_id=run_id, tags=data.tags, archive=data.archive, inbox=data.pending, case=data.case, char_budget=budget
            ),
        }

    def _assemble_state(
        self, data: _ConsolidationInputs, scene_id: str, run_id: str | None, max_items: int, max_chars: int, recent_limit: int
    ) -> PlaybookState:
        sections = build_consolidated_sections(
            existing=data.previous["sections"] if data.previous else None,
            inbox=data.pending,
            archive=data.archive,
            case=data.case,
            recent_cases=data.recent_cases,
            recent_limit=recent_limit,
            max_items=max_items,
            max_chars=max_chars,
        )
        merged_ids = list(dict.fromkeys([*data.merged_ids, *(e["entry_id"] for e in data.pending)]))
        prev_runs = data.previous["consolidated_run_ids"] if data.previous else []
        run_ids = list(dict.fromkeys([*prev_runs, *([run_id] if run_id else [])]))[-MAX_CONSOLIDATED_RUN_IDS:]
        return {
            "schema_version": PLAYBOOK_SCHEMA_VERSION,
            "scene_id": scene_id,
            "tags": data.tags,
            "sections": sections,
            "merged_inbox_entry_ids": merged_ids,
            "consolidated_run_ids": run_ids,
        }

    def _finalize_consolidation(self, state: PlaybookState, max_bytes: int, recent_limit: int) -> PlaybookState:
        state["sections"]["recent_results"] = state["sections"].get("recent_results", [])[-recent_limit:]
        ledger = _parse_entries(self._read_text(entries_file_path(self.memory_root, state["scene_id"])), state["scene_id"])
        final_state, files = _build_consolidation_files(self.memory_root, ledger, state, max_bytes)
        self._write_files(files)
        return final_state

    async def _afinalize_consolidation(self, state: PlaybookState, max_bytes: int, recent_limit: int) -> PlaybookState:
        state["sections"]["recent_results"] = state["sections"].get("recent_results", [])[-recent_limit:]
        ledger_path = entries_file_path(self.memory_root, state["scene_id"])
        ledger = _parse_entries(await self._aread_text(ledger_path), state["scene_id"])
        final_state, files = _build_consolidation_files(self.memory_root, ledger, state, max_bytes)
        await self._awrite_files(files)
        return final_state

    def _llm_sections_sync(
        self, payload: DistillInput, model: BaseChatModel | None, distiller: Distiller | None, max_items: int, max_chars: int
    ) -> dict[str, list[str]]:
        if model is None and distiller is None:
            return {}
        try:
            if distiller is not None:
                raw = distiller(payload)
                if inspect.iscoroutine(raw):
                    raw.close()
                    logger.warning("Async distiller callable requires aconsolidate; using deterministic sections")
                    return {}
                return sanitize_llm_sections(raw, max_items=max_items, max_chars=max_chars)
            if model is not None:
                response = model.invoke(llm_distill_messages(payload["evidence"]))
                return parse_llm_sections(text_from_content(response.content), max_items=max_items, max_chars=max_chars)
        except GraphBubbleUp:
            raise
        except Exception:  # noqa: BLE001  # LLM refinement is optional over deterministic sections.
            logger.warning("LLM scene distillation failed; using deterministic sections", exc_info=True)
        return {}

    async def _llm_sections_async(
        self, payload: DistillInput, model: BaseChatModel | None, distiller: Distiller | None, max_items: int, max_chars: int
    ) -> dict[str, list[str]]:
        if model is None and distiller is None:
            return {}
        try:
            if distiller is not None:
                raw = distiller(payload)
                resolved = await raw if inspect.isawaitable(raw) else raw
                return sanitize_llm_sections(resolved, max_items=max_items, max_chars=max_chars)
            if model is not None:
                response = await model.ainvoke(llm_distill_messages(payload["evidence"]))
                return parse_llm_sections(text_from_content(response.content), max_items=max_items, max_chars=max_chars)
        except GraphBubbleUp:
            raise
        except Exception:  # noqa: BLE001  # LLM refinement is optional over deterministic sections.
            logger.warning("LLM scene distillation failed; using deterministic sections", exc_info=True)
        return {}

    def match_playbooks(
        self,
        scene_id: str,
        *,
        tags: Sequence[str] | None = None,
        max_bytes: int = 4_096,
        max_lines: int = 80,
    ) -> list[PlaybookMatch]:
        """Match the playbook for exact `scene_id` filtered by tag overlap.

        Never traverses topic links or falls back to other scenes. When `tags`
        is non-empty, returns a match only if the playbook shares at least one
        tag (score is Jaccard overlap; `1.0` when no query tags are given).

        Args:
            scene_id: Validated scene ID; only this scene's directory is read.
            tags: Optional query tags for overlap filtering/ranking.
            max_bytes: Maximum UTF-8 bytes of returned `content`.
            max_lines: Maximum lines of returned `content`.

        Returns:
            Zero or one-element list of `PlaybookMatch` metadata and content.
        """
        validate_segment(scene_id, "scene_id")
        query_tags = validate_tags(tags)
        state = self.get_playbook(scene_id)
        statuses = {e["memory_id"]: e["status"] for e in self.list_entries(scene_id)} if state is not None else {}
        return _build_match_result(
            scene_id=scene_id,
            path=playbook_file_path(self.memory_root, scene_id),
            state=state,
            entries_status=statuses,
            query_tags=query_tags,
            max_bytes=max_bytes,
            max_lines=max_lines,
        )

    async def amatch_playbooks(
        self,
        scene_id: str,
        *,
        tags: Sequence[str] | None = None,
        max_bytes: int = 4_096,
        max_lines: int = 80,
    ) -> list[PlaybookMatch]:
        """Async counterpart of `match_playbooks`."""
        validate_segment(scene_id, "scene_id")
        query_tags = validate_tags(tags)
        state = await self.aget_playbook(scene_id)
        statuses = {e["memory_id"]: e["status"] for e in await self.alist_entries(scene_id)} if state is not None else {}
        return _build_match_result(
            scene_id=scene_id,
            path=playbook_file_path(self.memory_root, scene_id),
            state=state,
            entries_status=statuses,
            query_tags=query_tags,
            max_bytes=max_bytes,
            max_lines=max_lines,
        )

    def recall_playbook(
        self, scene_id: str, *, tags: Sequence[str] | None = None, max_bytes: int = 4_096, max_lines: int = 80
    ) -> PlaybookMatch | None:
        """Return the best matching playbook for `(scene_id, tags)` or `None`."""
        matches = self.match_playbooks(scene_id, tags=tags, max_bytes=max_bytes, max_lines=max_lines)
        return matches[0] if matches else None

    async def arecall_playbook(
        self, scene_id: str, *, tags: Sequence[str] | None = None, max_bytes: int = 4_096, max_lines: int = 80
    ) -> PlaybookMatch | None:
        """Async counterpart of `recall_playbook`."""
        matches = await self.amatch_playbooks(scene_id, tags=tags, max_bytes=max_bytes, max_lines=max_lines)
        return matches[0] if matches else None

    def inbox_stats(self, scene_id: str) -> InboxStats:
        """Return inbox merge metrics for `scene_id`.

        `merge_rate` = merged inbox entries divided by total persisted inbox
        entries for this scene (`0.0` when the inbox is empty). An inbox entry
        counts as merged once heavy consolidation has processed it into the
        scene playbook (deduplicated lessons still count as merged).

        Args:
            scene_id: Validated scene ID.

        Returns:
            `InboxStats` with `total_entries`, `merged_entries`, `unmerged_entries`, `merge_rate`.
        """
        inbox = self.list_inbox_entries(scene_id)
        playbook = self.get_playbook(scene_id)
        merged_ids = set(playbook["merged_inbox_entry_ids"]) if playbook else set()
        total = len(inbox)
        merged = sum(1 for entry in inbox if entry["entry_id"] in merged_ids)
        return {
            "total_entries": total,
            "merged_entries": merged,
            "unmerged_entries": total - merged,
            "merge_rate": (merged / total) if total else 0.0,
        }

    async def ainbox_stats(self, scene_id: str) -> InboxStats:
        """Async counterpart of `inbox_stats`."""
        inbox = await self.alist_inbox_entries(scene_id)
        playbook = await self.aget_playbook(scene_id)
        merged_ids = set(playbook["merged_inbox_entry_ids"]) if playbook else set()
        total = len(inbox)
        merged = sum(1 for entry in inbox if entry["entry_id"] in merged_ids)
        return {
            "total_entries": total,
            "merged_entries": merged,
            "unmerged_entries": total - merged,
            "merge_rate": (merged / total) if total else 0.0,
        }

    def inbox_merge_rate(self, scene_id: str) -> float:
        """Return `merged_inbox_entries / total_inbox_entries` for `scene_id`."""
        return self.inbox_stats(scene_id)["merge_rate"]

    async def ainbox_merge_rate(self, scene_id: str) -> float:
        """Async counterpart of `inbox_merge_rate`."""
        return (await self.ainbox_stats(scene_id))["merge_rate"]
