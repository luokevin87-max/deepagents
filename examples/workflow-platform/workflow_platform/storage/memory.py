"""In-memory storage backend (default for local runs and offline tests)."""

from __future__ import annotations

import asyncio
import copy
from typing import Any

from workflow_platform.storage.base import DraftConflictError, utc_now_iso


class InMemoryStorage:
    """Process-local storage equivalent of `workflow_drafts`/`runs`/`run_events`."""

    def __init__(self) -> None:
        """Initialize empty tables and per-run sequence counters."""
        self._drafts: dict[str, dict[str, Any]] = {}
        self._runs: dict[str, dict[str, Any]] = {}
        self._events: dict[str, list[dict[str, Any]]] = {}
        self._lock = asyncio.Lock()

    async def init(self) -> None:
        """No-op schema init for in-memory backend."""

    async def close(self) -> None:
        """No-op close for in-memory backend."""

    async def create_draft(self, *, workflow_id: str, title: str, draft_ir: dict[str, Any]) -> dict[str, Any]:
        """Create draft at revision 1 (overwrites only via `save_draft`)."""
        record = {
            "workflow_id": workflow_id,
            "title": title,
            "draft_ir": copy.deepcopy(draft_ir),
            "revision": 1,
            "updated_at": utc_now_iso(),
        }
        async with self._lock:
            self._drafts[workflow_id] = record
        return copy.deepcopy(record)

    async def list_drafts(self) -> list[dict[str, Any]]:
        """Return deep-copied drafts ordered by workflow id."""
        async with self._lock:
            items = [self._drafts[k] for k in sorted(self._drafts)]
            return copy.deepcopy(items)

    async def get_draft(self, workflow_id: str) -> dict[str, Any] | None:
        """Fetch draft by id."""
        async with self._lock:
            record = self._drafts.get(workflow_id)
            return copy.deepcopy(record) if record is not None else None

    async def save_draft(
        self,
        *,
        workflow_id: str,
        title: str | None,
        draft_ir: dict[str, Any],
        expected_revision: int | None,
    ) -> dict[str, Any]:
        """Save draft with optional optimistic-lock revision check."""
        async with self._lock:
            existing = self._drafts.get(workflow_id)
            if expected_revision is not None and existing is not None and existing["revision"] != expected_revision:
                msg = f"草稿已被他人修改 (当前 revision={existing['revision']}, 期望 {expected_revision}), 请刷新后合并修改"
                raise DraftConflictError(msg)
            revision = (existing["revision"] + 1) if existing is not None else 1
            record = {
                "workflow_id": workflow_id,
                "title": title if title is not None else (existing["title"] if existing else workflow_id),
                "draft_ir": copy.deepcopy(draft_ir),
                "revision": revision,
                "updated_at": utc_now_iso(),
            }
            self._drafts[workflow_id] = record
            return copy.deepcopy(record)

    async def create_run(self, record: dict[str, Any]) -> None:
        """Persist a new run record."""
        async with self._lock:
            self._runs[record["run_id"]] = copy.deepcopy(record)
            self._events.setdefault(record["run_id"], [])

    async def get_run(self, run_id: str) -> dict[str, Any] | None:
        """Fetch run record by id."""
        async with self._lock:
            record = self._runs.get(run_id)
            return copy.deepcopy(record) if record is not None else None

    async def update_run(
        self,
        run_id: str,
        *,
        status: str | None = None,
        output_json: dict[str, Any] | None = None,
        error: str | None = None,
        node_states: dict[str, Any] | None = None,
        finished_at: str | None = None,
    ) -> None:
        """Update non-null fields of a stored run."""
        async with self._lock:
            record = self._runs.get(run_id)
            if record is None:
                return
            if status is not None:
                record["status"] = status
            if output_json is not None:
                record["output_json"] = copy.deepcopy(output_json)
            if error is not None:
                record["error"] = error
            if node_states is not None:
                record["node_states"] = copy.deepcopy(node_states)
            if finished_at is not None:
                record["finished_at"] = finished_at

    async def append_event(self, run_id: str, *, event_type: str, ts: str, data: dict[str, Any]) -> dict[str, Any]:
        """Assign monotonically increasing `seq` and store the envelope."""
        async with self._lock:
            events = self._events.setdefault(run_id, [])
            seq = len(events) + 1
            envelope = {
                "seq": seq,
                "run_id": run_id,
                "ts": ts,
                "type": event_type,
                "data": copy.deepcopy(data),
            }
            events.append(envelope)
            return copy.deepcopy(envelope)

    async def list_events(self, run_id: str, *, after_seq: int = 0) -> list[dict[str, Any]]:
        """Return stored events with `seq > after_seq` in ascending order."""
        async with self._lock:
            items = [e for e in self._events.get(run_id, []) if e["seq"] > after_seq]
            return copy.deepcopy(items)
