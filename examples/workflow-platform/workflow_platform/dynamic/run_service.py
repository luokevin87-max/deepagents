"""Bounded-concurrency in-process RunService queue for dynamic workflow runs."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable


class DynamicRunService:
    """Semaphore-bounded task scheduler; runs are persisted before submission."""

    def __init__(self, max_concurrency: int = 4) -> None:
        """Create service with maximum concurrent graph executions."""
        if max_concurrency < 1:
            msg = f"max_concurrency 必须 >= 1, 收到 {max_concurrency}"
            raise ValueError(msg)
        self.max_concurrency = max_concurrency
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._tasks: set[asyncio.Task[object]] = set()
        self._closed = False

    @asynccontextmanager
    async def gate(self) -> AsyncGenerator[None]:
        """Acquire a concurrency slot for one graph invocation."""
        async with self._semaphore:
            yield

    def submit(self, coro_factory: Callable[[], Awaitable[object]], *, name: str) -> asyncio.Task[object]:
        """Submit a coroutine factory to run under the bounded queue slot."""
        if self._closed:
            msg = "DynamicRunService 已关闭, 不能提交新任务"
            raise RuntimeError(msg)

        async def _runner() -> None:
            async with self.gate():
                await coro_factory()

        task: asyncio.Task[object] = asyncio.create_task(_runner(), name=name)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def aclose(self) -> None:
        """Cancel and await all tracked tasks on shutdown."""
        self._closed = True
        tasks = [t for t in self._tasks if not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
