"""Deterministic tests for SeqEventPublisher ordering, replay, and SSE framing."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

from workflow_platform.server.sse import SeqEventPublisher, format_sse_frame, parse_last_event_id


class MemoryBus:
    def __init__(self) -> None:
        self.rows: dict[str, list[dict]] = {}
        self.active: dict[str, bool] = {}

    async def append(self, run_id: str, seq: int, event_type: str, data: dict) -> dict:
        await asyncio.sleep(0.001)
        row = {"run_id": run_id, "seq": seq, "type": event_type, "data": data, "ts": "2026-12-30T00:00:00+00:00"}
        self.rows.setdefault(run_id, []).append(row)
        self.rows[run_id].sort(key=lambda item: item["seq"])
        return row

    async def list_events(self, run_id: str, after_seq: int) -> list[dict]:
        return [r for r in self.rows.get(run_id, []) if r["seq"] > after_seq]

    async def is_active(self, run_id: str) -> bool:
        return self.active.get(run_id, True)


async def _collect(publisher: SeqEventPublisher, run_id: str, last_seq: int = 0, hb: float = 0.05) -> list[dict]:
    out: list[dict] = []
    async with asyncio.timeout(4):
        async for item in publisher.subscribe(run_id, last_seq=last_seq, heartbeat_interval=hb):
            out.extend([item] if item is not None else [])
    return out


async def test_concurrent_publish_serializes_db_and_live_queue() -> None:
    bus = MemoryBus()
    publisher = SeqEventPublisher(append_event=bus.append, list_events=bus.list_events)
    collector = asyncio.create_task(_collect(publisher, "run1"))
    await asyncio.sleep(0.01)
    envelopes = await asyncio.gather(*(publisher.publish("run1", "message.delta", {"text": f"m{i}"}) for i in range(20)))
    await publisher.publish("run1", "run.completed", {"output_summary_redacted": "ok"})
    received = await collector

    stored = bus.rows["run1"]
    assert [r["seq"] for r in stored] == list(range(1, 22))
    assert [r["seq"] for r in envelopes[:20]] == list(range(1, 21))
    assert [r["seq"] for r in received] == list(range(1, 22))


async def test_subscribe_last_seq_replay_and_one_disconnect_does_not_affect_other() -> None:
    bus = MemoryBus()
    publisher = SeqEventPublisher(append_event=bus.append, list_events=bus.list_events)
    for i in range(3):
        await publisher.publish("run1", "message.delta", {"i": i})

    c1: list[int] = []
    c2: list[int] = []

    async def consume(target: list[int], stop_at: int) -> None:
        async with asyncio.timeout(3):
            async for item in publisher.subscribe("run1", last_seq=1, heartbeat_interval=0.02):
                if item is None:
                    continue
                target.append(int(item["seq"]))
                if target and target[-1] == stop_at:
                    break

    t1 = asyncio.create_task(consume(c1, 4))
    t2 = asyncio.create_task(consume(c2, 8))
    await asyncio.sleep(0.02)
    for i in range(3, 8):
        await publisher.publish("run1", "message.delta", {"i": i})
    await asyncio.gather(t1, t2)
    assert c1 == [2, 3, 4]
    assert c2 == [2, 3, 4, 5, 6, 7, 8]
    await publisher.aclose()


async def test_interrupted_keeps_stream_open_until_completed_and_isolates_subscribers() -> None:
    bus = MemoryBus()
    publisher = SeqEventPublisher(append_event=bus.append, list_events=bus.list_events)

    async def worker() -> list[str]:
        types: list[str] = []
        async with asyncio.timeout(3):
            async for item in publisher.subscribe("r", heartbeat_interval=0.02):
                types.extend(str(item["type"]) for _ in range(1) if item is not None)
        return types

    task = asyncio.create_task(worker())
    await asyncio.sleep(0.01)
    await publisher.publish("r", "run.interrupted", {"interrupts": [{"id": "x", "action_requests": [], "review_configs": []}]})
    await asyncio.sleep(0.05)
    assert not task.done()
    await publisher.publish("r", "run.completed", {"output_summary_redacted": "done"})
    assert await task == ["run.interrupted", "run.completed"]


async def test_idle_heartbeat_does_not_consume_seq_and_inactive_closes_after_missed() -> None:
    bus = MemoryBus()
    publisher = SeqEventPublisher(append_event=bus.append, list_events=bus.list_events, is_run_active=bus.is_active, heartbeat_interval=0.01)
    gen = publisher.subscribe("r1", heartbeat_interval=0.01)
    first = await asyncio.wait_for(anext(gen), timeout=1)
    assert first is None
    await publisher.publish("r1", "message.delta", {"text": "one"})
    second = await asyncio.wait_for(anext(gen), timeout=1)
    assert second is not None and second["seq"] == 1
    third = await asyncio.wait_for(anext(gen), timeout=1)
    assert third is None
    await gen.aclose()

    bus.active["r2"] = False
    gen2 = publisher.subscribe("r2", heartbeat_interval=0.01)
    with_timeout = asyncio.wait_for(_drain_until_close(gen2), timeout=1)
    assert await with_timeout == []


async def _drain_until_close(gen: AsyncIterator[dict | None]) -> list[dict]:
    out = []
    async for item in gen:
        out.extend([item] if item is not None else [])
    return out


async def test_secret_values_and_mask_sensitive_applied_before_db_and_sse(monkeypatch) -> None:
    monkeypatch.setenv("TEST_SECRET_KEY", "sk-live-super-secret-9999")
    bus = MemoryBus()
    publisher = SeqEventPublisher(append_event=bus.append, list_events=bus.list_events)
    original = {"token": "field-masked", "text": "prefix sk-live-super-secret-9999 suffix", "nested": [{"password": "pw"}]}
    env = await publisher.publish("r", "tool.finished", original)
    assert "sk-live-super-secret-9999" not in str(bus.rows["r"])
    assert "sk-live-super-secret-9999" not in format_sse_frame(env)
    assert original["text"] == "prefix sk-live-super-secret-9999 suffix"
    assert original["token"] == "field-masked"  # noqa: S105 - verifying input unmutated


def test_format_frame_and_last_event_id_parsing() -> None:
    env = {"run_id": "r", "seq": 7, "type": "message.delta", "data": {"text": "第一行\n第二行"}, "ts": "now"}
    frame = format_sse_frame(env)
    lines = frame.strip().split("\n")
    assert len(lines) == 3
    assert lines[0] == "id: 7" and lines[1] == "event: message.delta"
    assert "第一行\\n第二行" in lines[2]
    assert format_sse_frame(None) == ": heartbeat\n\n"
    assert parse_last_event_id("5", "9") == 5
    assert parse_last_event_id("", "9") == 9
    assert parse_last_event_id(None, None) == 0
    assert parse_last_event_id("-3", None) == 0
    assert parse_last_event_id("abc", None) == 0


async def test_inactive_mid_run_still_waits_for_terminal_event() -> None:
    bus = MemoryBus()
    bus.rows["r-inactive"] = [{"run_id": "r-inactive", "seq": 1, "type": "message.delta", "data": {"text": "start"}, "ts": "t"}]
    bus.active["r-inactive"] = False
    publisher = SeqEventPublisher(append_event=bus.append, list_events=bus.list_events, is_run_active=bus.is_active)
    received: list[str] = []

    async def consume() -> None:
        async for item in publisher.subscribe("r-inactive", heartbeat_interval=0.01):
            received.extend(str(item["type"]) for _ in range(1) if item is not None)

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.06)
    assert not task.done(), "non-empty run must not close merely because is_run_active is False"
    bus.active["r-inactive"] = True
    await publisher.publish("r-inactive", "run.completed", {"output_summary_redacted": "done"})
    async with asyncio.timeout(1):
        await task
    assert received == ["message.delta", "run.completed"]


async def test_aclose_wakes_subscribers_keeps_locks_and_blocks_publish() -> None:
    bus = MemoryBus()
    publisher = SeqEventPublisher(append_event=bus.append, list_events=bus.list_events, heartbeat_interval=0.01)
    done = asyncio.Event()

    async def consume() -> None:
        async for _item in publisher.subscribe("r-close", heartbeat_interval=0.01):
            pass
        done.set()

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.02)
    assert not task.done()
    locks_before = len(publisher._pub_locks)
    await publisher.aclose()
    async with asyncio.timeout(1):
        await task
    assert done.is_set() and locks_before >= 1 and len(publisher._pub_locks) == locks_before
    with pytest.raises(RuntimeError, match="已关闭"):
        await publisher.publish("r-close", "message.delta", {"text": "after"})


async def test_cleanup_run_clears_idle_entries_but_not_held_lock() -> None:
    bus = MemoryBus()
    original_append = bus.append

    async def slow_append(run_id: str, seq: int, event_type: str, data: dict) -> dict:
        await asyncio.sleep(0.05)
        return await original_append(run_id, seq, event_type, data)

    publisher = SeqEventPublisher(append_event=slow_append, list_events=bus.list_events)
    task = asyncio.create_task(publisher.publish("busy-run", "message.delta", {"a": 1}))
    await asyncio.sleep(0.01)
    await publisher.cleanup_run("busy-run")
    assert "busy-run" in publisher._pub_locks
    await task
    assert "busy-run" in publisher._last_seq
    await publisher.cleanup_run("busy-run")
    assert "busy-run" not in publisher._pub_locks and "busy-run" not in publisher._last_seq


async def test_publish_redacts_extra_and_extracted_env_refs(monkeypatch) -> None:
    monkeypatch.setenv("SHORT_S3_CREDS", "ab1")
    bus = MemoryBus()
    publisher = SeqEventPublisher(append_event=bus.append, list_events=bus.list_events)
    env = await publisher.publish("r-sec", "tool.started", {"args_redacted": {"ref": "env:SHORT_S3_CREDS", "msg": "code=ab1"}})
    assert "ab1" not in str(env["data"]) and "ab1" not in str(bus.rows["r-sec"])
    env2 = await publisher.publish("r-sec", "tool.started", {"args_redacted": {"msg": "plain-short-value"}}, extra_env_refs=["SHORT_S3_CREDS"])
    assert env2["seq"] == 2
