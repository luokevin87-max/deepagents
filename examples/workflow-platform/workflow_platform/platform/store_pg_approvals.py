"""Approval SQL helpers shared by the Postgres platform store."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, LiteralString, Protocol, TypeVar, cast

from psycopg import errors as _errors
from psycopg.types.json import Jsonb

from workflow_platform.platform.store_base import AgentDraftConflictError, AgentStoreNotFoundError
from workflow_platform.platform.store_schema import row_to_dict

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    import psycopg

T = TypeVar("T")


class _ApprovalPG(Protocol):
    async def _execute_tx(self, fn: Callable[[psycopg.Cursor[tuple[Any, ...]]], T]) -> T: ...
    async def get_agent_approval(self, lg_interrupt_id: str) -> dict[str, Any] | None: ...
    async def _query_approvals(self, where: str, params: tuple[Any, ...], order: str, limit: int) -> list[dict[str, Any]]: ...


def _run(cur: psycopg.Cursor[tuple[Any, ...]], sql: str, params: tuple[Any, ...]) -> None:
    cur.execute(cast("LiteralString", sql), params)


def _dt_param(value: object) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, str) and value:
        return datetime.fromisoformat(value)
    return None


async def insert_agent_approval_row(executor: _ApprovalPG, record: Mapping[str, Any]) -> dict[str, Any]:
    """Insert an approval row, returning existing row on interrupt PK conflict (`request_id` is non-unique)."""
    vals = (
        str(record["lg_interrupt_id"]),
        str(record["run_id"]),
        str(record["thread_id"]),
        str(record["agent_id"]),
        str(record.get("approver_role") or "dept_manager"),
        Jsonb(record.get("action_requests") or []),
        Jsonb(record.get("review_configs") or []),
        Jsonb(record.get("payload") or {}),
        str(record.get("status") or "pending"),
        Jsonb(record.get("decisions")) if record.get("decisions") is not None else None,
        record.get("request_id"),
        _dt_param(record.get("lease_until")),
        str(record.get("resolved_by") or ""),
        _dt_param(record.get("resolved_at")),
    )

    def _insert(cur: psycopg.Cursor[tuple[Any, ...]]) -> dict[str, Any] | None:
        _run(
            cur,
            "INSERT INTO agent_approvals (lg_interrupt_id, run_id, thread_id, agent_id, approver_role, action_requests, "
            "review_configs, payload, status, decisions, request_id, lease_until, resolved_by, resolved_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (lg_interrupt_id) DO NOTHING "
            "RETURNING lg_interrupt_id, run_id, thread_id, agent_id, approver_role, action_requests, review_configs, "
            "payload, status, decisions, request_id, lease_until, resolved_by, created_at, resolved_at",
            vals,
        )
        return row_to_dict("agent_approvals", cur.fetchone())

    try:
        inserted = await executor._execute_tx(_insert)
    except _errors.UniqueViolation as exc:
        raise AgentDraftConflictError from exc
    if inserted is not None:
        return inserted
    row = await executor.get_agent_approval(str(record["lg_interrupt_id"]))
    if row is None:
        raise AgentStoreNotFoundError
    return row


async def list_agent_approval_rows(
    executor: _ApprovalPG,
    *,
    status: str | None,
    run_id: str | None,
    thread_id: str | None,
    agent_id: str | None,
    limit: int,
) -> list[dict[str, Any]]:
    """Query approvals using the parent store's explicit-column reader."""
    clauses, params = ["TRUE"], []
    for col, val in (("status", status), ("run_id", run_id), ("thread_id", thread_id), ("agent_id", agent_id)):
        if val is not None:
            clauses.append(f"{col}=%s")
            params.append(val)
    return await executor._query_approvals("WHERE " + " AND ".join(clauses), tuple(params), "ORDER BY created_at DESC", limit)


async def update_agent_approval_row(
    executor: _ApprovalPG,
    lg_interrupt_id: str,
    *,
    status: str,
    expected_status: str | None,
    decisions: list[dict[str, Any]] | None,
    request_id: str | None,
    lease_until: datetime | None,
    resolved_by: str | None,
) -> bool:
    """Conditionally update an approval row, clearing lease whenever status is not resuming."""

    def _update(cur: psycopg.Cursor[tuple[Any, ...]]) -> int:
        _run(
            cur,
            "UPDATE agent_approvals SET status=%s, decisions=COALESCE(%s,decisions), request_id=COALESCE(%s,request_id), "
            "lease_until=CASE WHEN %s='resuming' THEN COALESCE(%s,lease_until) ELSE %s END, "
            "resolved_by=COALESCE(%s,resolved_by), "
            "resolved_at=CASE WHEN %s THEN COALESCE(resolved_at, now()) ELSE resolved_at END "
            "WHERE lg_interrupt_id=%s AND (%s::text IS NULL OR status=%s)",
            (
                status,
                Jsonb(decisions) if decisions is not None else None,
                request_id,
                status,
                lease_until,
                lease_until,
                resolved_by,
                status in ("approved", "rejected", "cancelled"),
                lg_interrupt_id,
                expected_status,
                expected_status,
            ),
        )
        return cur.rowcount

    try:
        return await executor._execute_tx(_update) == 1
    except _errors.UniqueViolation as exc:
        raise AgentDraftConflictError from exc
