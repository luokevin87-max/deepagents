"""In-memory storage backend (default for local runs and offline tests)."""

from __future__ import annotations

import asyncio
import copy
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence

from workflow_platform.storage.base import (
    DraftConflictError,
    assert_interrupt_claimable,
    lease_expired,
    utc_now_iso,
)


class InMemoryStorage:
    """Process-local storage equivalent of `workflow_drafts`/`runs`/`run_events`."""

    def __init__(self) -> None:
        """Initialize empty tables and per-run sequence counters."""
        self._drafts: dict[str, dict[str, Any]] = {}
        self._versions: dict[str, dict[int, dict[str, Any]]] = {}
        self._runs: dict[str, dict[str, Any]] = {}
        self._events: dict[str, list[dict[str, Any]]] = {}
        self._interrupts: dict[str, dict[str, Any]] = {}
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
            "updated_by": "local-user",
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
        updated_by: str | None = None,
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
                "updated_by": updated_by or "local-user",
                "updated_at": utc_now_iso(),
            }
            self._drafts[workflow_id] = record
            return copy.deepcopy(record)

    async def create_version(
        self,
        *,
        workflow_id: str,
        ir_snapshot: dict[str, Any],
        ir_sha256: str,
        published_by: str,
        change_note: str | None = None,
        validation_report: dict[str, Any] | None = None,
        title: str | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        """Insert a new immutable version with next integer version (1, 2, ...)."""
        async with self._lock:
            self._check_expected_revision_locked(workflow_id, expected_revision)
            versions = self._versions.setdefault(workflow_id, {})
            next_version = max(versions, default=0) + 1
            record = {
                "workflow_id": workflow_id,
                "version": next_version,
                "version_label": f"v{next_version}",
                "title": title if title is not None else str(ir_snapshot.get("title") or workflow_id),
                "ir_snapshot": copy.deepcopy(ir_snapshot),
                "ir_sha256": ir_sha256,
                "published_by": published_by,
                "published_at": utc_now_iso(),
                "change_note": change_note,
                "validation_report": copy.deepcopy(validation_report),
                "deprecated": False,
            }
            versions[next_version] = record
            return copy.deepcopy(record)

    def _check_expected_revision_locked(self, workflow_id: str, expected_revision: int | None) -> None:
        if expected_revision is None:
            return
        draft = self._drafts.get(workflow_id)
        current = draft["revision"] if draft is not None else None
        if current != expected_revision:
            msg = f"草稿已被他人修改 (当前 revision={current}, 期望 {expected_revision}), 请刷新后合并修改"
            raise DraftConflictError(msg)

    async def get_version(self, workflow_id: str, version: int) -> dict[str, Any] | None:
        """Fetch immutable version snapshot by `(workflow_id, version)`."""
        async with self._lock:
            record = self._versions.get(workflow_id, {}).get(version)
            return copy.deepcopy(record) if record is not None else None

    async def get_latest_version(self, workflow_id: str, *, include_deprecated: bool = False) -> dict[str, Any] | None:
        """Fetch latest published version (non-deprecated unless requested)."""
        async with self._lock:
            candidates = [v for v in self._versions.get(workflow_id, {}).values() if include_deprecated or not v["deprecated"]]
            if not candidates:
                return None
            latest = max(candidates, key=lambda v: int(v["version"]))
            return copy.deepcopy(latest)

    async def list_versions(self, workflow_id: str, *, include_deprecated: bool = True) -> list[dict[str, Any]]:
        """List versions newest-first, optionally excluding deprecated ones."""
        async with self._lock:
            rows = [v for v in self._versions.get(workflow_id, {}).values() if include_deprecated or not v["deprecated"]]
            rows.sort(key=lambda v: int(v["version"]), reverse=True)
            return copy.deepcopy(rows)

    async def deprecate_version(self, workflow_id: str, version: int, *, deprecated: bool = True) -> dict[str, Any] | None:
        """Toggle only `deprecated` without touching snapshot or hash."""
        async with self._lock:
            record = self._versions.get(workflow_id, {}).get(version)
            if record is None:
                return None
            record["deprecated"] = deprecated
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

    async def list_runs(self, *, statuses: Sequence[str] | None = None) -> list[dict[str, Any]]:
        """List run records optionally filtered by status, newest started first."""
        wanted = set(statuses) if statuses is not None else None
        async with self._lock:
            rows = [r for r in self._runs.values() if wanted is None or r.get("status") in wanted]
        rows.sort(key=lambda r: (str(r.get("started_at") or ""), str(r["run_id"])), reverse=True)
        return copy.deepcopy(rows)

    async def update_run(
        self,
        run_id: str,
        *,
        status: str | None = None,
        output_json: dict[str, Any] | None = None,
        error: str | None = None,
        node_states: dict[str, Any] | None = None,
        finished_at: str | None = None,
        interrupt_id: str | None = None,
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
            if interrupt_id is not None:
                record["interrupt_id"] = interrupt_id
            record["updated_at"] = utc_now_iso()

    async def append_event(self, run_id: str, *, event_type: str, ts: str, data: dict[str, Any]) -> dict[str, Any]:
        """Assign monotonically increasing `seq` and store the envelope."""
        async with self._lock:
            events = self._events.setdefault(run_id, [])
            seq = max((int(e["seq"]) for e in events), default=0) + 1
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
            items.sort(key=lambda e: int(e["seq"]))
            return copy.deepcopy(items)

    async def create_interrupt(self, record: dict[str, Any]) -> dict[str, Any]:
        """Insert a new interrupt record preserving `kind`, `created_by`, and defaults."""
        async with self._lock:
            item = copy.deepcopy(record)
            meta = item.get("interrupt_meta")
            if isinstance(meta, dict):
                for key, value in meta.items():
                    item.setdefault(key, value)
            item.setdefault("status", "pending")
            item.setdefault("kind", "approval")
            item.setdefault("created_by", record.get("created_by"))
            item.setdefault("resolved_by", None)
            item.setdefault("resume_started_at", None)
            item.setdefault("resume_error", None)
            item.setdefault("resolved_at", None)
            item.setdefault("request_id", None)
            self._interrupts[record["interrupt_id"]] = item
            return copy.deepcopy(item)

    async def get_interrupt(self, interrupt_id: str) -> dict[str, Any] | None:
        """Fetch one interrupt record by primary key."""
        async with self._lock:
            record = self._interrupts.get(interrupt_id)
            return copy.deepcopy(record) if record is not None else None

    async def list_interrupts(
        self,
        *,
        status: str | None = None,
        run_id: str | None = None,
        approver_role: str | None = None,
    ) -> list[dict[str, Any]]:
        """List interrupts filtered by optional status, run id, and role."""
        async with self._lock:
            rows = [
                r
                for r in self._interrupts.values()
                if (status is None or r.get("status") == status)
                and (run_id is None or r.get("run_id") == run_id)
                and (approver_role is None or r.get("approver_role") == approver_role)
            ]
            rows.sort(key=lambda r: (str(r.get("created_at") or ""), str(r["interrupt_id"])))
            return copy.deepcopy(rows)

    async def claim_interrupt(
        self,
        interrupt_id: str,
        *,
        decision: str,
        comment: str,
        request_id: str | None,
        lease_seconds: float = 60.0,
    ) -> tuple[dict[str, Any] | None, bool]:
        """Atomically claim `pending` or lease-expired `resuming` with idempotency."""
        async with self._lock:
            record = self._interrupts.get(interrupt_id)
            if record is None:
                return None, False
            if assert_interrupt_claimable(record, request_id=request_id, lease_seconds=lease_seconds):
                return copy.deepcopy(record), False
            record.update(
                status="resuming",
                decision=decision,
                comment=comment,
                request_id=request_id,
                resume_started_at=utc_now_iso(),
                resume_error=None,
            )
            return copy.deepcopy(record), True

    async def complete_interrupt(
        self,
        interrupt_id: str,
        *,
        decision: str,
        comment: str,
        resolved_by: str | None = None,
    ) -> dict[str, Any] | None:
        """Mark interrupt `resolved` and keep first non-null `resolved_by`."""
        async with self._lock:
            record = self._interrupts.get(interrupt_id)
            if record is None:
                return None
            record.update(status="resolved", decision=decision, comment=comment, resolved_at=utc_now_iso())
            if resolved_by is not None and not record.get("resolved_by"):
                record["resolved_by"] = resolved_by
            return copy.deepcopy(record)

    async def release_interrupt(self, interrupt_id: str, *, error: str) -> None:
        """Revert failed resume back to `pending` with `resume_error`."""
        async with self._lock:
            record = self._interrupts.get(interrupt_id)
            if record is not None and record["status"] == "resuming":
                record.update(status="pending", resume_started_at=None, resume_error=error)

    async def reap_stale_interrupts(self, *, lease_seconds: float = 60.0) -> int:
        """Reap expired `resuming` records back to `pending` and return reaped count."""
        async with self._lock:
            reaped = 0
            for record in self._interrupts.values():
                if record.get("status") == "resuming" and lease_expired(record.get("resume_started_at"), lease_seconds=lease_seconds):
                    record["status"] = "pending"
                    record["resume_started_at"] = None
                    record["resume_error"] = record.get("resume_error") or "恢复租约超时, 已自动回收为待审批"
                    reaped += 1
            return reaped

    async def cancel_pending_interrupts(self, run_id: str) -> list[dict[str, Any]]:
        """Mark `pending`/`resuming` interrupts of `run_id` as `cancelled` atomically."""
        async with self._lock:
            cancelled: list[dict[str, Any]] = []
            for record in self._interrupts.values():
                if record["run_id"] == run_id and record["status"] in ("pending", "resuming"):
                    record.update(status="cancelled", resolved_at=utc_now_iso())
                    cancelled.append(copy.deepcopy(record))
            return cancelled
