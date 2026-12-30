"""Lock-guarded in-memory implementations of atomic chat resume and approval operations."""

from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from workflow_platform.platform.store_base import (
    AgentDraftConflictError,
    AgentStoreNotFoundError,
    ThreadBusyError,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from workflow_platform.platform.store_memory import InMemoryPlatformStore


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _as_dt(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, str) and value:
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    return None


def _check_claim_rows(rows: list[dict[str, Any]], ids: list[str]) -> None:
    row_ids = {str(r["lg_interrupt_id"]) for r in rows}
    if not ids or len(set(ids)) != len(ids) or row_ids != set(ids):
        raise AgentDraftConflictError
    now = datetime.now(UTC)
    for row in rows:
        if row["status"] == "resuming":
            lease = _as_dt(row.get("lease_until"))
            if lease is None or lease > now:
                raise ThreadBusyError


def _approvals_sorted(approvals: dict[str, dict[str, Any]], run_id: str) -> list[dict[str, Any]]:
    rows = [r for r in approvals.values() if r["run_id"] == run_id]
    rows.sort(key=lambda item: str(item["created_at"]))
    return copy.deepcopy(rows)


class MemoryAtomicMixin:
    """Mixin implementing atomic claim/release/lease methods under `self._lock`."""

    async def claim_chat_resume(
        self: InMemoryPlatformStore,
        *,
        run_id: str,
        thread_id: str,
        request_id: str,
        lg_interrupt_ids: Sequence[str],
        lease_seconds: float = 60.0,
    ) -> dict[str, Any]:
        """Atomically validate and claim interrupted approvals; zero partial writes on failure."""
        ids = list(lg_interrupt_ids)
        async with self._lock:
            runs = copy.deepcopy(self._runs)
            approvals = copy.deepcopy(self._approvals)
            requests = copy.deepcopy(self._requests)
            req_row = requests.get(request_id)
            if req_row is not None:
                if req_row["run_id"] != run_id or req_row["thread_id"] != thread_id or req_row["kind"] != "resume":
                    raise AgentDraftConflictError
                run = runs.get(run_id)
                if run is None:
                    raise AgentStoreNotFoundError
                return {"idempotent": True, "run_id": run_id, "run": copy.deepcopy(run), "approvals": _approvals_sorted(approvals, run_id)}
            run = runs.get(run_id)
            if run is None or run["thread_id"] != thread_id:
                raise AgentStoreNotFoundError
            if run["status"] != "interrupted":
                raise ThreadBusyError
            active = [a for a in approvals.values() if a["run_id"] == run_id and a["status"] in ("pending", "resuming")]
            _check_claim_rows(active, ids)
            lease_iso = (datetime.now(UTC) + timedelta(seconds=lease_seconds)).isoformat()
            for iid in ids:
                approvals[iid].update({"status": "resuming", "request_id": request_id, "lease_until": lease_iso, "resolved_at": None})
            run.update({"status": "running", "finished_at": None})
            requests[request_id] = {
                "request_id": request_id,
                "run_id": run_id,
                "thread_id": thread_id,
                "kind": "resume",
                "created_at": _now_iso(),
            }
            self._runs, self._approvals, self._requests = runs, approvals, requests
            claimed = [approvals[iid] for iid in sorted(ids)]
            return {"idempotent": False, "run_id": run_id, "run": copy.deepcopy(run), "approvals": copy.deepcopy(claimed)}

    async def release_chat_resume_claim(self: InMemoryPlatformStore, run_id: str, request_id: str, *, restore_interrupted: bool = True) -> int:
        """Atomically release claim rows back to pending and remove request mapping."""
        async with self._lock:
            approvals = copy.deepcopy(self._approvals)
            released = 0
            for row in approvals.values():
                if row["run_id"] == run_id and row["status"] == "resuming" and row["request_id"] == request_id:
                    row.update({"status": "pending", "lease_until": None, "resolved_at": None, "request_id": None})
                    released += 1
            runs = copy.deepcopy(self._runs)
            run = runs.get(run_id)
            if restore_interrupted and run is not None and run["status"] == "running":
                run.update({"status": "interrupted", "finished_at": None})
            requests = {k: v for k, v in self._requests.items() if not (k == request_id and v["run_id"] == run_id)}
            self._approvals, self._runs, self._requests = approvals, runs, requests
            return released

    async def reap_expired_agent_approval_leases(self: InMemoryPlatformStore, *, now: datetime | None = None) -> int:
        """Reset expired `resuming` leases and restore stalled `running` runs to `interrupted`."""
        now_dt = now or datetime.now(UTC)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=UTC)
        async with self._lock:
            approvals = copy.deepcopy(self._approvals)
            runs = copy.deepcopy(self._runs)
            requests = copy.deepcopy(self._requests)
            expired_req_by_run: dict[str, set[str]] = {}
            count = 0
            for row in approvals.values():
                lease = _as_dt(row.get("lease_until"))
                if row["status"] == "resuming" and lease is not None and lease < now_dt:
                    rid = str(row["run_id"])
                    expired_req_by_run.setdefault(rid, set())
                    if row.get("request_id"):
                        expired_req_by_run[rid].add(str(row["request_id"]))
                    row.update({"status": "pending", "lease_until": None, "request_id": None})
                    count += 1
            for rid, req_ids in expired_req_by_run.items():
                if any(a["run_id"] == rid and a["status"] == "resuming" for a in approvals.values()):
                    continue
                run = runs.get(rid)
                if run is not None and run["status"] == "running":
                    run["status"] = "interrupted"
                for key in [k for k, v in requests.items() if k in req_ids and v["run_id"] == rid and v["kind"] == "resume"]:
                    requests.pop(key, None)
            self._approvals, self._runs, self._requests = approvals, runs, requests
            return count

    async def cancel_pending_agent_approvals(self: InMemoryPlatformStore, run_id: str, *, resolved_by: str = "") -> int:
        """Cancel pending approvals of a run atomically under the store lock."""
        now_iso = _now_iso()
        async with self._lock:
            approvals = copy.deepcopy(self._approvals)
            count = 0
            for row in approvals.values():
                if row["run_id"] == run_id and row["status"] == "pending":
                    row.update({"status": "cancelled", "resolved_at": now_iso, "resolved_by": resolved_by, "lease_until": None})
                    count += 1
            self._approvals = approvals
            return count
