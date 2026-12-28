"""Durable per-stage `task()` result cache for workflow stage-level resume.

Uses the thread's `BaseCheckpointSaver` (`__pregel_checkpointer`) with the same
checkpoint-receipt pattern as `_js_cost`: entries are stored under distinct
`checkpoint_ns` values tagged with an owner digest of the script text, so they
survive across runs on the same background thread. Only results belonging to
explicitly completed phases on resume are returned.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, TypeVar, cast

from langgraph.checkpoint.base import (
    BaseCheckpointSaver,
    CheckpointMetadata,
    empty_checkpoint,
)

from deepagents_code.thread_ownership import OWNER_KEY

if TYPE_CHECKING:
    from collections.abc import Coroutine

    from langchain_core.runnables import RunnableConfig

logger = logging.getLogger(__name__)

T = TypeVar("T")


class _CacheMetadata(CheckpointMetadata):
    workflow_cache_owner: str


class WorkflowStageCache:
    """Checkpointer-backed cache of completed real `task()` results."""

    def __init__(self, config: Mapping[str, object], *, script: str) -> None:
        """Bind cache to the current thread's checkpointer and script digest.

        Args:
            config: Runnable config carrying `__pregel_checkpointer`,
                `thread_id`, and `__deepagents_js_cost_loop` in `configurable`.
            script: Exact JavaScript source text (never shares across scripts).
        """
        conf = config.get("configurable")
        conf_map = conf if isinstance(conf, Mapping) else {}
        raw_saver = conf_map.get("__pregel_checkpointer")
        self._saver = raw_saver if isinstance(raw_saver, BaseCheckpointSaver) else None
        raw_loop = conf_map.get("__deepagents_js_cost_loop")
        self._loop = (
            raw_loop if isinstance(raw_loop, asyncio.AbstractEventLoop) else None
        )
        self._thread_id = str(conf_map.get("thread_id") or "")
        raw_owner = conf_map.get(OWNER_KEY)
        self._owner_token = raw_owner if isinstance(raw_owner, str) else None
        self._owner = hashlib.sha256(script.encode("utf-8")).hexdigest()

    @property
    def enabled(self) -> bool:
        """Whether a persistent checkpointer and thread id are available."""
        return self._saver is not None and bool(self._thread_id)

    async def _on_loop(self, coro: Coroutine[Any, Any, T]) -> T:
        """Run saver coroutine on its bound loop safely from any thread.

        Returns:
            The coroutine's result value.
        """
        loop = self._loop
        running = asyncio.get_running_loop()
        if loop is None or loop.is_closed() or loop is running:
            return await coro
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        return await asyncio.wrap_future(future)

    def _task_config(self, namespace: str) -> RunnableConfig:
        conf: dict[str, object] = {
            "thread_id": self._thread_id,
            "checkpoint_ns": namespace,
        }
        if self._owner_token:
            conf[OWNER_KEY] = self._owner_token
        return cast("RunnableConfig", {"configurable": conf})

    async def load_completed_results(
        self, completed_phases: Sequence[str] | None
    ) -> dict[str, object]:
        """Load cached task results belonging to completed phases.

        Args:
            completed_phases: Phase titles completed before the failed stage.

        Returns:
            Mapping of task cache key to cached `task()` result.
        """
        if not self.enabled or not completed_phases:
            return {}
        completed = set(completed_phases)
        saver = self._saver
        if saver is None:
            return {}

        async def _fetch() -> dict[str, object]:
            seen: set[str] = set()
            results: dict[str, object] = {}
            async for item in saver.alist(
                {"configurable": {"thread_id": self._thread_id}},
                filter={"workflow_cache_owner": self._owner},
            ):
                ns = item.config["configurable"].get("checkpoint_ns")
                if ns in seen:
                    continue
                seen.add(str(ns))
                values = item.checkpoint.get("channel_values", {})
                if values.get("phase") in completed and "cache_key" in values:
                    results[str(values["cache_key"])] = values.get("result")
            return results

        try:
            return await self._on_loop(_fetch())
        except Exception:
            logger.debug(
                "Workflow task cache load failed; running fresh", exc_info=True
            )
            return {}

    async def on_task_complete(
        self,
        cache_key: str,
        phase_title: str | None,
        result: object,
    ) -> None:
        """Persist one real `task()` result and its stage label once.

        Args:
            cache_key: Deterministic key from `workflow_task_cache_key`.
            phase_title: Workflow phase active when the task was dispatched.
            result: Result returned by `task()` to the script.
        """
        if not self.enabled:
            return
        saver = self._saver
        if saver is None:
            return
        safe_value = json.loads(json.dumps(result, ensure_ascii=False, default=str))
        namespace = f"wf_task_cache|{self._owner[:24]}|{cache_key[:32]}"
        cfg = self._task_config(namespace)

        async def _put() -> None:
            if await saver.aget_tuple(cfg) is not None:
                return
            checkpoint = empty_checkpoint()
            checkpoint["channel_values"] = {
                "cache_key": cache_key,
                "phase": phase_title,
                "result": safe_value,
            }
            checkpoint["channel_versions"] = dict.fromkeys(
                checkpoint["channel_values"], checkpoint["id"]
            )
            metadata: _CacheMetadata = {"workflow_cache_owner": self._owner}
            await saver.aput(
                cfg,
                checkpoint,
                metadata,
                checkpoint["channel_versions"],
            )

        try:
            await self._on_loop(_put())
        except Exception:
            logger.debug("Workflow task cache write failed", exc_info=True)
