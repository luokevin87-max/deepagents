"""Backend-backed storage for scene runs, plans, and experience receipts."""

from __future__ import annotations

import json
import threading
from typing import TYPE_CHECKING, cast
from uuid import uuid4

from deepagents.middleware._scene_contracts import (
    DEFAULT_MEMORY_ROOT,
    DEFAULT_STALE_AFTER_RUNS,
    DEFAULT_SUSPECT_FAILURE_THRESHOLD,
    SCENE_CASE_SCHEMA_VERSION,
    EntriesFile,
    EntryStatus,
    IndexFile,
    RunCase,
    RunOutcome,
    RunSummary,
    SceneMemoryEntry,
    apply_receipts_to_ledger,
    case_file_path,
    entries_file_path,
    index_file_path,
    json_dicts,
    new_entry,
    normalize_memory_root,
    parse_case_markdown,
    render_case_markdown,
    validate_outcome,
    validate_segment,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from deepagents.backends.protocol import BackendProtocol


def _positive_int(name: str, value: int | None) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        msg = f"{name} must be a positive int or None, got {value!r}"
        raise ValueError(msg)
    return value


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


class SceneMemoryStore:
    """Persist scene cases, run indexes, and memory-entry receipts via `BackendProtocol`.

    Layout under `memory_root` (default `/memory`):

    - `scenes/<scene_id>/cases/<run_id>.md`: human-readable trail plus canonical JSON.
    - `scenes/<scene_id>/index.json`: ordered run summaries (`sequence` starts at 1).
    - `scenes/<scene_id>/entries.json`: scene memory entries with `runs` receipts.
    - `scenes/<scene_id>/playbook.md` is intentionally not generated by this store.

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
