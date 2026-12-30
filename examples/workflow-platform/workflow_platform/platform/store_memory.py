"""In-memory implementation of the platform store protocol with deep-copy isolation."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping

from workflow_platform.platform.store_base import (
    AgentDraftConflictError,
    AgentRunConflictError,
    AgentStoreNotFoundError,
    ThreadBusyError,
)
from workflow_platform.platform.store_memory_atomic import MemoryAtomicMixin

_TERMINAL_STATUSES = frozenset({"succeeded", "failed", "cancelled"})


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _sha_of(spec: dict[str, Any]) -> str:
    raw = json.dumps(spec, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class InMemoryPlatformStore(MemoryAtomicMixin):
    """Coroutine-safe in-memory relational store used for offline tests and local mode."""

    def __init__(self) -> None:
        """Allocate per-table dictionaries and the shared mutation lock."""
        self._drafts: dict[str, dict[str, Any]] = {}
        self._versions: dict[tuple[str, int], dict[str, Any]] = {}
        self._assistants: dict[str, dict[str, Any]] = {}
        self._threads: dict[str, dict[str, Any]] = {}
        self._runs: dict[str, dict[str, Any]] = {}
        self._events: dict[str, list[dict[str, Any]]] = {}
        self._requests: dict[str, dict[str, Any]] = {}
        self._approvals: dict[str, dict[str, Any]] = {}
        self._lock = asyncio.Lock()

    async def init(self) -> None:
        """Memory storage needs no schema initialization."""

    async def close(self) -> None:
        """Memory storage holds no external resources."""

    async def create_draft(self, *, agent_id: str, spec: dict[str, Any], updated_by: str = "") -> dict[str, Any]:
        """Create revision 1 draft or raise `AgentDraftConflictError`."""
        async with self._lock:
            if agent_id in self._drafts:
                raise AgentDraftConflictError
            now = _now_iso()
            row = {
                "agent_id": agent_id,
                "revision": 1,
                "spec": copy.deepcopy(spec),
                "spec_sha256": _sha_of(spec),
                "updated_by": updated_by,
                "created_at": now,
                "updated_at": now,
            }
            self._drafts[agent_id] = row
            return copy.deepcopy(row)

    async def get_draft(self, agent_id: str) -> dict[str, Any] | None:
        """Fetch a draft copy by id."""
        row = self._drafts.get(agent_id)
        return copy.deepcopy(row) if row is not None else None

    async def save_draft(self, *, agent_id: str, spec: dict[str, Any], expected_revision: int, updated_by: str = "") -> dict[str, Any]:
        """Atomically compare expected revision and bump it by one."""
        async with self._lock:
            current = self._drafts.get(agent_id)
            if current is None:
                raise AgentStoreNotFoundError
            if int(current["revision"]) != expected_revision:
                raise AgentDraftConflictError
            current.update(
                {
                    "spec": copy.deepcopy(spec),
                    "spec_sha256": _sha_of(spec),
                    "revision": expected_revision + 1,
                    "updated_by": updated_by,
                    "updated_at": _now_iso(),
                }
            )
            return copy.deepcopy(current)

    async def list_drafts(self) -> list[dict[str, Any]]:
        """List drafts sorted by agent id."""
        return [copy.deepcopy(self._drafts[key]) for key in sorted(self._drafts)]

    async def delete_draft(self, agent_id: str) -> None:
        """Delete draft by id."""
        async with self._lock:
            self._drafts.pop(agent_id, None)

    async def insert_agent_version(
        self,
        *,
        agent_id: str,
        version: int,
        spec: dict[str, Any],
        status: str = "staging",
        owner: str = "",
        risk_level: str = "low",
        change_note: str = "",
        published_by: str = "",
        yaml_commit_sha: str = "",
    ) -> dict[str, Any]:
        """Insert immutable version or return existing row with identical sha."""
        sha = _sha_of(spec)
        async with self._lock:
            for (aid, _ver), row in self._versions.items():
                if aid == agent_id and row["spec_sha256"] == sha:
                    return copy.deepcopy(row)
            key = (agent_id, version)
            if key in self._versions:
                raise AgentDraftConflictError
            row = {
                "agent_id": agent_id,
                "version": version,
                "spec": copy.deepcopy(spec),
                "spec_sha256": sha,
                "status": status,
                "owner": owner,
                "risk_level": risk_level,
                "change_note": change_note,
                "published_by": published_by,
                "yaml_commit_sha": yaml_commit_sha,
                "deprecated": False,
                "created_at": _now_iso(),
            }
            self._versions[key] = row
            return copy.deepcopy(row)

    async def get_agent_version(self, agent_id: str, version: int) -> dict[str, Any] | None:
        """Fetch immutable version by key."""
        row = self._versions.get((agent_id, version))
        return copy.deepcopy(row) if row is not None else None

    async def get_latest_agent_version(self, agent_id: str, *, include_deprecated: bool = False) -> dict[str, Any] | None:
        """Fetch newest version optionally including deprecated rows."""
        rows = await self.list_agent_versions(agent_id, include_deprecated=include_deprecated)
        return rows[0] if rows else None

    async def list_agent_versions(self, agent_id: str, *, include_deprecated: bool = True) -> list[dict[str, Any]]:
        """List versions descending by version number."""
        rows = [r for (aid, _), r in self._versions.items() if aid == agent_id and (include_deprecated or not r["deprecated"])]
        return [copy.deepcopy(r) for r in sorted(rows, key=lambda item: int(item["version"]), reverse=True)]

    async def update_agent_version_status(self, agent_id: str, version: int, status: str) -> dict[str, Any]:
        """Update status/deprecated without touching spec."""
        async with self._lock:
            row = self._versions.get((agent_id, version))
            if row is None:
                raise AgentStoreNotFoundError
            row["status"] = status
            row["deprecated"] = status in ("deprecated", "offline")
            return copy.deepcopy(row)

    async def upsert_runtime_assistant(self, *, assistant_id: str, graph_id: str = "agent_factory", config: dict[str, Any]) -> dict[str, Any]:
        """Insert or replace runtime assistant projection."""
        async with self._lock:
            existing = self._assistants.get(assistant_id)
            created = existing["created_at"] if existing else _now_iso()
            row = {"assistant_id": assistant_id, "graph_id": graph_id, "config": copy.deepcopy(config), "created_at": created}
            self._assistants[assistant_id] = row
            return copy.deepcopy(row)

    async def get_runtime_assistant(self, assistant_id: str) -> dict[str, Any] | None:
        """Fetch assistant projection."""
        row = self._assistants.get(assistant_id)
        return copy.deepcopy(row) if row is not None else None

    async def list_runtime_assistants(self) -> list[dict[str, Any]]:
        """List assistant projections sorted by id."""
        return [copy.deepcopy(self._assistants[k]) for k in sorted(self._assistants)]

    async def delete_runtime_assistant(self, assistant_id: str) -> None:
        """Delete assistant projection."""
        async with self._lock:
            self._assistants.pop(assistant_id, None)

    async def create_agent_thread(
        self,
        *,
        thread_id: str,
        agent_id: str,
        agent_version: int,
        user_id: str = "",
        scene_id: str = "",
        title: str = "",
        meta: dict[str, Any] | None = None,
        spec_snapshot: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create or return an existing thread."""
        async with self._lock:
            existing = self._threads.get(thread_id)
            if existing is not None:
                return copy.deepcopy(existing)
            now = _now_iso()
            row = {
                "thread_id": thread_id,
                "agent_id": agent_id,
                "agent_version": agent_version,
                "user_id": user_id,
                "scene_id": scene_id,
                "title": title,
                "status": "active",
                "meta": copy.deepcopy(meta or {}),
                "spec_snapshot": copy.deepcopy(spec_snapshot or {}),
                "created_at": now,
                "updated_at": now,
            }
            self._threads[thread_id] = row
            return copy.deepcopy(row)

    async def get_agent_thread(self, thread_id: str) -> dict[str, Any] | None:
        """Fetch a thread by id."""
        row = self._threads.get(thread_id)
        return copy.deepcopy(row) if row is not None else None

    async def list_agent_threads(self, *, user_id: str | None = None, agent_id: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        """List threads matching optional filters newest first."""
        rows = [r for r in self._threads.values() if (user_id is None or r["user_id"] == user_id) and (agent_id is None or r["agent_id"] == agent_id)]
        rows.sort(key=lambda item: str(item["updated_at"]), reverse=True)
        return copy.deepcopy(rows[:limit])

    async def touch_agent_thread(self, thread_id: str) -> None:
        """Refresh thread updated_at if present."""
        _ = thread_id
        row = self._threads.get(thread_id)
        if row is not None:
            row["updated_at"] = _now_iso()

    async def create_chat_run(
        self,
        *,
        run_id: str,
        thread_id: str,
        agent_id: str,
        agent_version: int,
        request_id: str,
        input_data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create pending run enforcing thread active uniqueness and request idempotency."""
        async with self._lock:
            if run_id in self._runs:
                raise AgentRunConflictError
            for row in self._runs.values():
                if row["thread_id"] == thread_id and row["request_id"] == request_id:
                    return copy.deepcopy(row)
            for row in self._runs.values():
                if row["thread_id"] == thread_id and row["status"] in ("pending", "running"):
                    raise ThreadBusyError
            now = _now_iso()
            row = {
                "run_id": run_id,
                "thread_id": thread_id,
                "agent_id": agent_id,
                "agent_version": agent_version,
                "status": "pending",
                "request_id": request_id,
                "input": copy.deepcopy(input_data or {}),
                "error": "",
                "total_tokens": 0,
                "cost_usd": 0.0,
                "started_at": None,
                "finished_at": None,
                "created_at": now,
            }
            self._runs[run_id] = row
            return copy.deepcopy(row)

    async def get_chat_run(self, run_id: str) -> dict[str, Any] | None:
        """Fetch chat run by id."""
        row = self._runs.get(run_id)
        return copy.deepcopy(row) if row is not None else None

    async def get_chat_run_by_request(self, thread_id: str, request_id: str) -> dict[str, Any] | None:
        """Fetch chat run by thread and idempotency key."""
        for row in self._runs.values():
            if row["thread_id"] == thread_id and row["request_id"] == request_id:
                return copy.deepcopy(row)
        return None

    async def list_chat_runs(self, *, thread_id: str | None = None, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """List chat runs matching optional filters."""
        rows = [r for r in self._runs.values() if (thread_id is None or r["thread_id"] == thread_id) and (status is None or r["status"] == status)]
        rows.sort(key=lambda item: str(item["created_at"]), reverse=True)
        return copy.deepcopy(rows[:limit])

    async def update_chat_run_status(
        self,
        run_id: str,
        status: str,
        *,
        error: str | None = None,
        expected_status: str | None = None,
        total_tokens: int | None = None,
        cost_usd: float | None = None,
    ) -> bool:
        """Conditionally update run status and terminal timestamps."""
        async with self._lock:
            row = self._runs.get(run_id)
            if row is None or (expected_status is not None and row["status"] != expected_status):
                return False
            row["status"] = status
            if error is not None:
                row["error"] = error
            if total_tokens is not None:
                row["total_tokens"] = total_tokens
            if cost_usd is not None:
                row["cost_usd"] = cost_usd
            if status == "running" and row["started_at"] is None:
                row["started_at"] = _now_iso()
            if status in _TERMINAL_STATUSES and row["finished_at"] is None:
                row["finished_at"] = _now_iso()
            return True

    async def append_chat_event(self, *, run_id: str, seq: int, thread_id: str, event_type: str, data: dict[str, Any]) -> dict[str, Any]:
        """Append `(run_id, seq)` event, rejecting duplicate sequence numbers."""
        _ = thread_id
        async with self._lock:
            rows = self._events.setdefault(run_id, [])
            if any(int(item["seq"]) == seq for item in rows):
                raise AgentDraftConflictError
            envelope = {"run_id": run_id, "seq": seq, "type": event_type, "data": copy.deepcopy(data), "ts": _now_iso()}
            rows.append(envelope)
            rows.sort(key=lambda item: int(item["seq"]))
            return copy.deepcopy(envelope)

    async def list_chat_events(self, run_id: str, after_seq: int = 0, limit: int | None = None) -> list[dict[str, Any]]:
        """Return ascending events after `after_seq`."""
        rows = [item for item in self._events.get(run_id, []) if int(item["seq"]) > after_seq]
        rows.sort(key=lambda item: int(item["seq"]))
        sliced = rows if limit is None else rows[:limit]
        return copy.deepcopy(sliced)

    async def insert_agent_run_request(self, *, request_id: str, run_id: str, thread_id: str, kind: str) -> dict[str, Any]:
        """Insert idempotent request mapping and return stored row."""
        async with self._lock:
            existing = self._requests.get(request_id)
            if existing is not None:
                return copy.deepcopy(existing)
            row = {"request_id": request_id, "run_id": run_id, "thread_id": thread_id, "kind": kind, "created_at": _now_iso()}
            self._requests[request_id] = row
            return copy.deepcopy(row)

    async def get_agent_run_request(self, request_id: str) -> dict[str, Any] | None:
        """Fetch request mapping."""
        row = self._requests.get(request_id)
        return copy.deepcopy(row) if row is not None else None

    async def insert_agent_approval(self, record: Mapping[str, Any]) -> dict[str, Any]:
        """Insert a complete approval record or return the existing PK row."""
        iid = str(record["lg_interrupt_id"])
        req_id = record.get("request_id")
        row: dict[str, Any] = {
            "lg_interrupt_id": iid,
            "run_id": str(record["run_id"]),
            "thread_id": str(record["thread_id"]),
            "agent_id": str(record["agent_id"]),
            "approver_role": str(record.get("approver_role") or "dept_manager"),
            "action_requests": copy.deepcopy(record.get("action_requests") or []),
            "review_configs": copy.deepcopy(record.get("review_configs") or []),
            "payload": copy.deepcopy(record.get("payload") or {}),
            "status": str(record.get("status") or "pending"),
            "decisions": copy.deepcopy(record.get("decisions")),
            "request_id": req_id,
            "lease_until": lease_value.isoformat() if isinstance(lease_value := record.get("lease_until"), datetime) else lease_value,
            "resolved_by": str(record.get("resolved_by") or ""),
            "created_at": _now_iso(),
            "resolved_at": res_value.isoformat() if isinstance(res_value := record.get("resolved_at"), datetime) else res_value,
        }
        async with self._lock:
            existing = self._approvals.get(iid)
            if existing is not None:
                return copy.deepcopy(existing)
            self._approvals[iid] = row
            return copy.deepcopy(row)

    async def get_agent_approval(self, lg_interrupt_id: str) -> dict[str, Any] | None:
        """Fetch approval by interrupt id."""
        row = self._approvals.get(lg_interrupt_id)
        return copy.deepcopy(row) if row is not None else None

    async def list_agent_approvals(
        self,
        *,
        status: str | None = None,
        run_id: str | None = None,
        thread_id: str | None = None,
        agent_id: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """List approvals with optional filters."""
        rows = [
            r
            for r in self._approvals.values()
            if (status is None or r["status"] == status)
            and (run_id is None or r["run_id"] == run_id)
            and (thread_id is None or r["thread_id"] == thread_id)
            and (agent_id is None or r["agent_id"] == agent_id)
        ]
        rows.sort(key=lambda item: str(item["created_at"]), reverse=True)
        return copy.deepcopy(rows[:limit])

    async def update_agent_approval(
        self,
        lg_interrupt_id: str,
        *,
        status: str,
        expected_status: str | None = None,
        decisions: list[dict[str, Any]] | None = None,
        request_id: str | None = None,
        lease_until: datetime | None = None,
        resolved_by: str | None = None,
    ) -> bool:
        """Conditionally update approval fields, clearing lease when not resuming."""
        async with self._lock:
            row = self._approvals.get(lg_interrupt_id)
            if row is None or (expected_status is not None and row["status"] != expected_status):
                return False
            row["status"] = status
            if decisions is not None:
                row["decisions"] = copy.deepcopy(decisions)
            if request_id is not None:
                row["request_id"] = request_id
            if status == "resuming":
                if lease_until is not None:
                    row["lease_until"] = lease_until.isoformat()
            else:
                row["lease_until"] = lease_until.isoformat() if lease_until is not None else None
            if resolved_by is not None:
                row["resolved_by"] = resolved_by
            if status in ("approved", "rejected", "cancelled") and row["resolved_at"] is None:
                row["resolved_at"] = _now_iso()
            return True
