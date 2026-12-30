"""Storage protocol and shared errors for workflow platform persistence."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from collections.abc import Sequence


def utc_now_iso() -> str:
    """Return current UTC timestamp as ISO-8601 string."""
    return datetime.now(UTC).isoformat()


def parse_timestamp(value: object) -> datetime | None:
    """Parse a datetime or ISO-8601 string into a timezone-aware UTC datetime."""
    parsed: datetime | None = None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip())
        except ValueError:
            return None
    if parsed is None:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def lease_expired(resume_started_at: object, *, lease_seconds: float) -> bool:
    """Return True when a `resuming` lease is missing or older than `lease_seconds`."""
    started = parse_timestamp(resume_started_at)
    if started is None:
        return True
    cutoff = datetime.now(UTC) - timedelta(seconds=lease_seconds)
    return started <= cutoff


def assert_interrupt_claimable(record: dict[str, Any], *, request_id: str | None, lease_seconds: float) -> bool:
    """Validate interrupt claim state; return True if already idempotently resolved.

    Raises:
        InterruptConflictError: On conflicting request_id, fresh resuming lease, or cancelled status.
    """
    status = record.get("status")
    if status == "resolved":
        if request_id and record.get("request_id") == request_id:
            return True
        msg = "该审批待办已处理, 不能重复提交不同请求"
        raise InterruptConflictError(msg)
    if status == "cancelled":
        msg = "该审批待办已取消, 不能恢复执行"
        raise InterruptConflictError(msg)
    if status == "resuming" and not lease_expired(record.get("resume_started_at"), lease_seconds=lease_seconds):
        msg = "该审批待办正在恢复执行中, 请稍后再试"
        raise InterruptConflictError(msg)
    return False


class DraftConflictError(RuntimeError):
    """Raised when a draft update carries a stale `expected_revision`."""


class InterruptConflictError(RuntimeError):
    """Raised when an approval interrupt cannot be resumed in its current state."""


class RunConflictError(RuntimeError):
    """Raised when a run state transition (such as cancel) conflicts with status."""


class PlatformStorage(Protocol):
    """Async persistence contract for drafts, runs, and run events."""

    async def init(self) -> None:
        """Initialize backing tables/indexes if required."""
        ...

    async def close(self) -> None:
        """Release storage resources."""
        ...

    async def create_draft(self, *, workflow_id: str, title: str, draft_ir: dict[str, Any]) -> dict[str, Any]:
        """Create a draft record at revision 1 and return it."""
        ...

    async def list_drafts(self) -> list[dict[str, Any]]:
        """Return all draft records sorted by workflow_id."""
        ...

    async def get_draft(self, workflow_id: str) -> dict[str, Any] | None:
        """Fetch one draft by workflow id."""
        ...

    async def save_draft(
        self,
        *,
        workflow_id: str,
        title: str | None,
        draft_ir: dict[str, Any],
        expected_revision: int | None,
        updated_by: str | None = None,
    ) -> dict[str, Any]:
        """Create or update a draft, raising `DraftConflictError` on revision mismatch."""
        ...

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
        """Insert a new immutable version with next monotonic integer `version` (1, 2, ...).

        Snapshots are never updated or physically deleted afterwards; only the
        `deprecated` flag can be changed via `deprecate_version`.
        """
        ...

    async def get_version(self, workflow_id: str, version: int) -> dict[str, Any] | None:
        """Fetch a specific published version (including deprecated ones)."""
        ...

    async def get_latest_version(self, workflow_id: str, *, include_deprecated: bool = False) -> dict[str, Any] | None:
        """Fetch highest-numbered published version, excluding deprecated by default."""
        ...

    async def list_versions(self, workflow_id: str, *, include_deprecated: bool = True) -> list[dict[str, Any]]:
        """List published versions sorted newest-first by `version` descending."""
        ...

    async def deprecate_version(self, workflow_id: str, version: int, *, deprecated: bool = True) -> dict[str, Any] | None:
        """Toggle only the `deprecated` flag on an existing version snapshot."""
        ...

    async def create_run(self, record: dict[str, Any]) -> None:
        """Persist a new run record."""
        ...

    async def get_run(self, run_id: str) -> dict[str, Any] | None:
        """Fetch run record by run id."""
        ...

    async def list_runs(self, *, statuses: Sequence[str] | None = None) -> list[dict[str, Any]]:
        """List run records optionally filtered by status, newest started first."""
        ...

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
        """Update non-null fields of a run record."""
        ...

    async def append_event(self, run_id: str, *, event_type: str, ts: str, data: dict[str, Any]) -> dict[str, Any]:
        """Atomically assign next `seq` and persist an event envelope."""
        ...

    async def list_events(self, run_id: str, *, after_seq: int = 0) -> list[dict[str, Any]]:
        """Return persisted event envelopes with `seq > after_seq` in order."""
        ...

    async def create_interrupt(self, record: dict[str, Any]) -> dict[str, Any]:
        """Persist a new pending approval interrupt record."""
        ...

    async def get_interrupt(self, interrupt_id: str) -> dict[str, Any] | None:
        """Fetch one interrupt record by primary key."""
        ...

    async def list_interrupts(
        self,
        *,
        status: str | None = None,
        run_id: str | None = None,
        approver_role: str | None = None,
    ) -> list[dict[str, Any]]:
        """List interrupts filtered by optional status, run id, and role."""
        ...

    async def claim_interrupt(
        self,
        interrupt_id: str,
        *,
        decision: str,
        comment: str,
        request_id: str | None,
        lease_seconds: float = 60.0,
    ) -> tuple[dict[str, Any] | None, bool]:
        """Atomically transition `pending` (or expired `resuming`) -> `resuming`.

        Idempotent `(record, False)` on same non-null `request_id` once `resolved`;
        raises `InterruptConflictError` on fresh `resuming` lease, `cancelled`, or
        `resolved` with a different `request_id`.
        """
        ...

    async def complete_interrupt(
        self,
        interrupt_id: str,
        *,
        decision: str,
        comment: str,
        resolved_by: str | None = None,
    ) -> dict[str, Any] | None:
        """Mark a claimed interrupt `resolved` and record first non-null `resolved_by`."""
        ...

    async def release_interrupt(self, interrupt_id: str, *, error: str) -> None:
        """Roll back a failed resume claim back to `pending` with error note."""
        ...

    async def reap_stale_interrupts(self, *, lease_seconds: float = 60.0) -> int:
        """Reset `resuming` interrupts with expired leases back to `pending`; return count."""
        ...

    async def cancel_pending_interrupts(self, run_id: str) -> list[dict[str, Any]]:
        """Mark a run's `pending`/`resuming` interrupts `cancelled` and return them."""
        ...
