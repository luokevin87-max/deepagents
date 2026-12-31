"""Per-run serialized SSE publisher with commit-before-push and gapless replay."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Any

from workflow_platform.platform.contracts import AGENT_TERMINAL_EVENT_TYPES
from workflow_platform.platform.secrets_redact import extract_env_refs, redact_secret_values
from workflow_platform.redact import mask_sensitive

if TYPE_CHECKING:
    from collections.abc import Iterable

AppendEventFn = Callable[[str, int, str, dict[str, Any]], Awaitable[dict[str, Any]]]
ListEventsFn = Callable[[str, int], Awaitable[list[dict[str, Any]]]]
IsRunActiveFn = Callable[[str], Awaitable[bool]]
_CLOSE_SENTINEL = object()
_NUMERIC_TELEMETRY_KEYS = ("total_tokens", "max_total_tokens")


class SeqEventPublisher:
    """Assign per-run sequence numbers, persist first, then fan out under one lock."""

    def __init__(
        self,
        *,
        append_event: AppendEventFn,
        list_events: ListEventsFn,
        is_run_active: IsRunActiveFn | None = None,
        terminal_event_types: frozenset[str] = AGENT_TERMINAL_EVENT_TYPES,
        heartbeat_interval: float = 15.0,
    ) -> None:
        """Initialize publisher with persistence callbacks and heartbeat policy."""
        self._append_event = append_event
        self._list_events = list_events
        self._is_run_active = is_run_active
        self._terminal_types = terminal_event_types
        self._heartbeat_interval = heartbeat_interval
        self._pub_locks: dict[str, asyncio.Lock] = {}
        self._locks_guard = asyncio.Lock()
        self._last_seq: dict[str, int] = {}
        self._subscribers: dict[str, set[asyncio.Queue[object]]] = {}
        self._closed = False

    def _ensure_open(self) -> None:
        if self._closed:
            msg = "SeqEventPublisher 已关闭, 不能继续发布或订阅新事件"
            raise RuntimeError(msg)

    async def _lock_for(self, run_id: str) -> asyncio.Lock:
        async with self._locks_guard:
            lock = self._pub_locks.get(run_id)
            if lock is None:
                lock = asyncio.Lock()
                self._pub_locks[run_id] = lock
            return lock

    async def publish(
        self,
        run_id: str,
        event_type: str,
        data: Mapping[str, Any],
        *,
        extra_env_refs: Iterable[str] = (),
    ) -> dict[str, Any]:
        """Persist redacted data and enqueue the committed envelope before releasing lock."""
        self._ensure_open()
        refs = (*tuple(extra_env_refs), *extract_env_refs(data))
        raw_copy = dict(data)
        masked = mask_sensitive(raw_copy)
        safe_data = redact_secret_values(masked, refs)
        payload = dict(safe_data) if isinstance(safe_data, dict) else {}
        for key in _NUMERIC_TELEMETRY_KEYS:
            value = raw_copy.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
                payload[key] = value
        lock = await self._lock_for(run_id)
        async with lock:
            self._ensure_open()
            if run_id not in self._last_seq:
                existing = await self._unseen(run_id, 0)
                self._last_seq[run_id] = max((int(item["seq"]) for item in existing), default=0)
            seq = self._last_seq[run_id] + 1
            envelope = await self._append_event(run_id, seq, event_type, payload)
            self._last_seq[run_id] = seq
            for queue in list(self._subscribers.get(run_id, ())):
                queue.put_nowait(envelope)
            return envelope

    async def _unseen(self, run_id: str, after_seq: int) -> list[dict[str, Any]]:
        rows = await self._list_events(run_id, after_seq)
        return sorted((row for row in rows if int(row["seq"]) > after_seq), key=lambda item: int(item["seq"]))

    def _is_terminal(self, envelopes: list[dict[str, Any]]) -> bool:
        return any(str(item["type"]) in self._terminal_types for item in envelopes)

    async def _drain(self, run_id: str, last_sent: int, lock: asyncio.Lock | None = None) -> tuple[list[dict[str, Any]], int, bool]:
        if lock is None:
            rows = await self._unseen(run_id, last_sent)
        else:
            async with lock:
                rows = await self._unseen(run_id, last_sent)
        fresh = [item for item in rows if int(item["seq"]) > last_sent]
        next_seq = max((int(item["seq"]) for item in fresh), default=last_sent)
        return fresh, next_seq, self._is_terminal(fresh)

    async def _initial_batch(self, run_id: str, last_seq: int) -> tuple[list[dict[str, Any]], int, bool, bool]:
        initial, current, terminal = await self._drain(run_id, last_seq)
        if not initial and last_seq == 0 and self._is_run_active is not None:
            all_rows = await self._list_events(run_id, 0)
            if not all_rows and not await self._is_run_active(run_id):
                return [], current, False, True
        return initial, current, terminal, False

    def _live_step(self, raw: object, current: int) -> tuple[int, dict[str, Any] | None, bool]:
        if isinstance(raw, dict):
            seq = int(raw["seq"])
            if seq > current:
                return seq, raw, str(raw["type"]) in self._terminal_types
        return current, None, False

    async def _consume_loop(
        self, run_id: str, queue: asyncio.Queue[object], lock: asyncio.Lock, current: int, interval: float
    ) -> AsyncIterator[dict[str, Any] | None]:
        terminal = False
        while not terminal:
            try:
                raw = await asyncio.wait_for(queue.get(), timeout=interval)
            except TimeoutError:
                missed, current, terminal = await self._drain(run_id, current, lock)
                for missed_item in missed:
                    yield missed_item
                if terminal:
                    break
                yield None
                continue
            if raw is _CLOSE_SENTINEL:
                break
            current, envelope, terminal = self._live_step(raw, current)
            if envelope is not None:
                yield envelope

    async def subscribe(
        self,
        run_id: str,
        *,
        last_seq: int = 0,
        heartbeat_interval: float | None = None,
    ) -> AsyncIterator[dict[str, Any] | None]:
        """Subscribe before replay and close only on terminal events or publisher aclose."""
        if self._closed:
            return
        interval = heartbeat_interval if heartbeat_interval is not None else self._heartbeat_interval
        queue: asyncio.Queue[object] = asyncio.Queue()
        lock = await self._lock_for(run_id)
        async with lock:
            if self._closed:
                return
            self._subscribers.setdefault(run_id, set()).add(queue)
        try:
            initial, current, _terminal, close_now = await self._initial_batch(run_id, last_seq)
            for envelope in initial:
                yield envelope
            if close_now:
                return
            async for item in self._consume_loop(run_id, queue, lock, current, interval):
                yield item
        finally:
            async with lock:
                subs = self._subscribers.get(run_id)
                if subs is not None:
                    subs.discard(queue)
                    if not subs:
                        self._subscribers.pop(run_id, None)

    async def aclose(self) -> None:
        """Mark publisher closed, wake all subscribers, and preserve per-run locks."""
        self._closed = True
        async with self._locks_guard:
            for subs in self._subscribers.values():
                for queue in subs:
                    queue.put_nowait(_CLOSE_SENTINEL)
            self._subscribers.clear()

    async def cleanup_run(self, run_id: str) -> None:
        """Drop idle per-run sequence and lock entries without splitting held locks."""
        async with self._locks_guard:
            lock = self._pub_locks.get(run_id)
            if self._subscribers.get(run_id) or (lock is not None and lock.locked()):
                return
            self._last_seq.pop(run_id, None)
            self._pub_locks.pop(run_id, None)


def format_sse_frame(envelope: Mapping[str, Any] | None) -> str:
    """Format a stored envelope or heartbeat sentinel as one SSE wire frame."""
    if envelope is None:
        return ": heartbeat\n\n"
    data_json = json.dumps(envelope["data"], ensure_ascii=False, separators=(",", ":"))
    return f"id: {envelope['seq']}\nevent: {envelope['type']}\ndata: {data_json}\n\n"


def parse_last_event_id(header_value: str | None, query_value: str | None = None) -> int:
    """Parse non-negative resume sequence from header first, then query parameter."""
    raw = header_value if header_value is not None and header_value.strip() else query_value
    if raw is None or not raw.strip().isdigit():
        return 0
    return int(raw.strip())
