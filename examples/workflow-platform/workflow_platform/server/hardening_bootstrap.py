"""Small lifespan assembly helpers for hardening without bloating `create_app`."""

from __future__ import annotations

from typing import TYPE_CHECKING

from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from workflow_platform.recovery import SingleInstanceLock, reconcile_runs_on_startup
from workflow_platform.storage import InMemoryStorage, PostgresStorage
from workflow_platform.storage.audit_store import AuditStore

if TYPE_CHECKING:
    from contextlib import AsyncExitStack

    from langgraph.checkpoint.base import BaseCheckpointSaver

    from workflow_platform.server.app import PlatformSettings
    from workflow_platform.storage.base import PlatformStorage


async def _resolve_saver(
    stack: AsyncExitStack,
    settings: PlatformSettings,
    checkpointer: BaseCheckpointSaver | None,
) -> BaseCheckpointSaver:
    if checkpointer is not None:
        return checkpointer
    if settings.checkpointer_mode == "postgres":
        if not settings.database_url:
            msg = "checkpointer_mode='postgres' 需要同时配置 database_url"
            raise ValueError(msg)
        pg_saver = await stack.enter_async_context(AsyncPostgresSaver.from_conn_string(settings.database_url))
        await pg_saver.setup()
        return pg_saver
    return MemorySaver()


def _enforce_single_instance(active_storage: PlatformStorage, settings: PlatformSettings) -> bool:
    return isinstance(active_storage, PostgresStorage) and settings.single_instance_lock


async def init_storage_and_saver(
    stack: AsyncExitStack,
    *,
    settings: PlatformSettings,
    storage: PlatformStorage | None,
    checkpointer: BaseCheckpointSaver | None,
    resume_lease_seconds: float,
) -> tuple[PlatformStorage, BaseCheckpointSaver]:
    """Initialize storage, checkpointer, and startup maintenance before serving.

    Only on `PostgresStorage` with `settings.single_instance_lock=True` do we acquire
    the single-instance advisory lock. Destructive orphan `running`/`pending` recovery
    runs only when `settings.single_instance_lock=True` (for production Postgres this
    coincides with holding the advisory lock). By default (`False`), multiple app
    instances may share one DB and only cross-instance-safe lease reaping runs.
    """
    active_storage: PlatformStorage = storage or (
        PostgresStorage(settings.database_url, use_pool=True) if settings.database_url else InMemoryStorage()
    )
    await active_storage.init()
    stack.push_async_callback(active_storage.close)
    enforce_lock = _enforce_single_instance(active_storage, settings)
    if enforce_lock and isinstance(active_storage, PostgresStorage):
        lock = await SingleInstanceLock(active_storage.database_url).acquire()
        stack.push_async_callback(lock.release)
    saver = await _resolve_saver(stack, settings, checkpointer)
    await active_storage.reap_stale_interrupts(lease_seconds=resume_lease_seconds)
    if settings.single_instance_lock:
        await reconcile_runs_on_startup(active_storage, saver)
    return active_storage, saver


async def init_audit_store(stack: AsyncExitStack, storage: PlatformStorage) -> AuditStore:
    """Initialize and register cleanup for the operation audit store."""
    audit_store = AuditStore(storage)
    await audit_store.init()
    stack.push_async_callback(audit_store.close)
    return audit_store
