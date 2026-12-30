"""Startup reconciliation for runs orphaned by a process restart plus single-instance lock."""

from __future__ import annotations

import asyncio
import copy
from typing import TYPE_CHECKING, Any, Self, cast

import psycopg
from psycopg.conninfo import conninfo_to_dict

from workflow_platform.storage.base import utc_now_iso

if TYPE_CHECKING:
    from types import TracebackType

    from langchain_core.runnables import RunnableConfig
    from langgraph.checkpoint.base import BaseCheckpointSaver

    from workflow_platform.storage.base import PlatformStorage

_INTERRUPTED_BY_RESTART = "interrupted_by_restart: 服务重启导致运行中断, 无未完成审批可恢复"
_CHECKPOINT_MISSING = "checkpoint_missing: 重启后未找到 LangGraph checkpoint, 运行不可安全恢复"
_RESUME_LEASE_NOTE = "服务重启回收未完成的审批恢复租约"
_ADVISORY_LOCK_PREFIX = "workflow_platform:single_instance:"


def _open_interrupts(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    opened = [item for item in items if item.get("status") in ("pending", "resuming")]
    opened.sort(key=lambda item: (str(item.get("created_at") or ""), str(item.get("interrupt_id") or "")))
    return opened


def _is_launch_interrupt(item: dict[str, Any]) -> bool:
    payload = item.get("payload")
    if isinstance(payload, dict) and payload.get("approval_kind") == "workflow_launch":
        return True
    meta = item.get("interrupt_meta")
    return isinstance(meta, dict) and meta.get("approval_kind") == "workflow_launch"


async def _has_checkpoint(checkpointer: BaseCheckpointSaver, thread_id: str) -> bool:
    config = cast("RunnableConfig", {"configurable": {"thread_id": thread_id}})
    tuple_ = await checkpointer.aget_tuple(config)
    return tuple_ is not None


async def _checkpoint_present(checkpointer: BaseCheckpointSaver, run: dict[str, Any], opened: list[dict[str, Any]]) -> bool:
    if opened and all(_is_launch_interrupt(item) for item in opened):
        return True
    return await _has_checkpoint(checkpointer, str(run["thread_id"]))


def _restored_node_states(run: dict[str, Any], open_interrupts: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    states: dict[str, dict[str, Any]] = copy.deepcopy(run.get("node_states") or {})
    approval_node_ids = {str(item.get("node_id") or "") for item in open_interrupts}
    first_by_node: dict[str, str] = {}
    for item in open_interrupts:
        nid = str(item.get("node_id") or "")
        if nid in states:
            first_by_node.setdefault(nid, str(item["interrupt_id"]))
    for nid, entry in states.items():
        if not isinstance(entry, dict):
            continue
        if nid in first_by_node:
            entry.update(status="waiting", interrupt_id=first_by_node[nid])
        elif nid in approval_node_ids:
            entry["status"] = "waiting"
        elif entry.get("status") == "running":
            entry["status"] = "pending"
    return states


async def _restore_resumable_run(storage: PlatformStorage, run: dict[str, Any], open_interrupts: list[dict[str, Any]]) -> None:
    for item in open_interrupts:
        if item.get("status") == "resuming":
            await storage.release_interrupt(str(item["interrupt_id"]), error=_RESUME_LEASE_NOTE)
    run_id = str(run["run_id"])
    states = _restored_node_states(run, open_interrupts)
    await storage.update_run(
        run_id,
        status="interrupted",
        node_states=states,
        interrupt_id=str(open_interrupts[0]["interrupt_id"]),
    )
    await storage.append_event(
        run_id,
        event_type="run.status_synced",
        ts=utc_now_iso(),
        data={"status": "interrupted", "reason": "service_restart_recovery"},
    )


async def _fail_orphan_run(storage: PlatformStorage, run: dict[str, Any], *, missing_checkpoint: bool) -> None:
    states: dict[str, dict[str, Any]] = copy.deepcopy(run.get("node_states") or {})
    for entry in states.values():
        if isinstance(entry, dict) and entry.get("status") in ("running", "pending", "waiting"):
            entry["status"] = "failed"
    reason = _CHECKPOINT_MISSING if missing_checkpoint else _INTERRUPTED_BY_RESTART
    run_id = str(run["run_id"])
    await storage.cancel_pending_interrupts(run_id)
    now = utc_now_iso()
    await storage.update_run(run_id, status="failed", error=reason, node_states=states, finished_at=now)
    await storage.append_event(run_id, event_type="run.failed", ts=now, data={"error": reason, "recovered": True})


async def reconcile_runs_on_startup(
    storage: PlatformStorage,
    checkpointer: BaseCheckpointSaver,
    *,
    app_state: object | None = None,
) -> dict[str, int]:
    """Reconcile orphan `running`/`pending` runs and stale `resuming` leases on startup.

    Must only run after acquiring the single-instance advisory lock (Postgres
    deployments) and before new runs are scheduled on this instance. Runs are only
    restored to `interrupted` when an open interrupt and a real checkpoint exist
    (launch-approval interrupts are external and checkpoint-exempt); otherwise
    they are marked `failed` with a replayable `run.failed` event.

    Args:
        storage: Platform persistence backend.
        checkpointer: LangGraph checkpointer used by the runner.
        app_state: Optional application state container (unused hook).

    Returns:
        Dict with counts `running_failed` and `resumable_restored`.
    """
    del app_state
    result = {"running_failed": 0, "resumable_restored": 0}
    candidates = await storage.list_runs(statuses=("running", "pending", "interrupted"))
    for run in candidates:
        opened = _open_interrupts(await storage.list_interrupts(run_id=str(run["run_id"])))
        if run.get("status") == "interrupted" and not opened:
            continue
        if not opened and run.get("status") not in ("running", "pending"):
            continue
        needs_restore = run.get("status") != "interrupted" or any(item.get("status") == "resuming" for item in opened)
        if opened and await _checkpoint_present(checkpointer, run, opened):
            if needs_restore:
                await _restore_resumable_run(storage, run, opened)
                result["resumable_restored"] += 1
        else:
            await _fail_orphan_run(storage, run, missing_checkpoint=bool(opened))
            result["running_failed"] += 1
    return result


class SingleInstanceLock:
    """Postgres session-level advisory lock held on one dedicated connection."""

    def __init__(self, database_url: str) -> None:
        """Bind to a Postgres DSN; lock key is derived from the target database name."""
        dbname = str(conninfo_to_dict(database_url).get("dbname") or database_url)
        self._database_url = database_url
        self._key = f"{_ADVISORY_LOCK_PREFIX}{dbname}"
        self._conn: psycopg.Connection[tuple[Any, ...]] | None = None

    def _acquire_sync(self) -> None:
        conn = psycopg.connect(self._database_url, autocommit=True)
        try:
            row = conn.execute("SELECT pg_try_advisory_lock(hashtextextended(%s, 0))", (self._key,)).fetchone()
            ok = bool(row and row[0])
        except BaseException:
            conn.close()
            raise
        if not ok:
            conn.close()
            msg = f"单实例 advisory lock 获取失败 ({self._key}): 已有其他实例持有该数据库的运行锁, 拒绝多开"
            raise RuntimeError(msg)
        self._conn = conn

    async def acquire(self) -> Self:
        """Acquire the advisory lock without blocking the event loop.

        Raises:
            RuntimeError: When another instance already holds the database lock.
        """
        await asyncio.to_thread(self._acquire_sync)
        return self

    def _release_sync(self) -> None:
        conn = self._conn
        self._conn = None
        if conn is None or conn.closed:
            return
        try:
            conn.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (self._key,))
        finally:
            conn.close()

    async def release(self) -> None:
        """Release the advisory lock and close its dedicated connection."""
        await asyncio.to_thread(self._release_sync)

    async def __aenter__(self) -> Self:
        """Enter context and acquire the lock."""
        return await self.acquire()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Exit context and release the lock."""
        del exc_type, exc, tb
        await self.release()
