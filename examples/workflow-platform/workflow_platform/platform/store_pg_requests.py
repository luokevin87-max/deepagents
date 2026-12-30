"""Idempotent run-request SQL helper for `PlatformStorePG`."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, LiteralString, Protocol, TypeVar, cast

from workflow_platform.platform.store_base import AgentStoreNotFoundError

if TYPE_CHECKING:
    from collections.abc import Callable

    import psycopg

T = TypeVar("T")


class _RequestPG(Protocol):
    async def _execute_tx(self, fn: Callable[[psycopg.Cursor[tuple[Any, ...]]], T]) -> T: ...
    def _fetch_one_sync(self, table: str, where: str, params: tuple[Any, ...]) -> dict[str, Any] | None: ...


async def insert_run_request_row(store: _RequestPG, *, request_id: str, run_id: str, thread_id: str, kind: str) -> dict[str, Any]:
    """Insert request mapping ignoring conflicts and return the stored row."""

    def _insert(cur: psycopg.Cursor[tuple[Any, ...]]) -> None:
        sql = cast(
            "LiteralString",
            "INSERT INTO agent_run_requests (request_id, run_id, thread_id, kind) VALUES (%s,%s,%s,%s) ON CONFLICT (request_id) DO NOTHING",
        )
        cur.execute(sql, (request_id, run_id, thread_id, kind))

    await store._execute_tx(_insert)
    row = await asyncio.to_thread(store._fetch_one_sync, "agent_run_requests", "WHERE request_id=%s", (request_id,))
    if row is None:
        raise AgentStoreNotFoundError
    return row
