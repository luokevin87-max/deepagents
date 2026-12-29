"""Storage protocol and shared errors for workflow platform persistence."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Protocol


def utc_now_iso() -> str:
    """Return current UTC timestamp as ISO-8601 string."""
    return datetime.now(UTC).isoformat()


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
    ) -> dict[str, Any]:
        """Create or update a draft, raising `DraftConflictError` on revision mismatch."""
        ...

    async def create_run(self, record: dict[str, Any]) -> None:
        """Persist a new run record."""
        ...

    async def get_run(self, run_id: str) -> dict[str, Any] | None:
        """Fetch run record by run id."""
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
    ) -> tuple[dict[str, Any] | None, bool]:
        """Atomically transition `pending` -> `resuming`; idempotent for same `request_id`."""
        ...

    async def complete_interrupt(self, interrupt_id: str, *, decision: str, comment: str) -> dict[str, Any] | None:
        """Mark a claimed interrupt `resolved` with its decision and comment."""
        ...

    async def release_interrupt(self, interrupt_id: str, *, error: str) -> None:
        """Roll back a failed resume claim back to `pending` with error note."""
        ...

    async def cancel_pending_interrupts(self, run_id: str) -> list[dict[str, Any]]:
        """Mark a run's `pending`/`resuming` interrupts `cancelled` and return them."""
        ...
