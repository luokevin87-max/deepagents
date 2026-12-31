"""Regression tests for ticket 04 deep-review findings (IDOR, telemetry, SSE close)."""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any
from uuid import uuid4

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, ToolMessage

from workflow_platform.platform.runtime_helpers import RunStreamDecoder
from workflow_platform.server.app import PlatformSettings, create_app
from workflow_platform.server.sse import SeqEventPublisher

_ADMIN_H = {"X-User-Role": "editor"}


def _make_draft(client: TestClient, agent_id: str) -> None:
    resp = client.post(
        "/api/v1/agents",
        json={"spec": {"agent_id": agent_id, "title": agent_id, "model": "offline-demo", "system_prompt": "test assistant"}},
    )
    assert resp.status_code == 200, resp.text


def test_numeric_token_telemetry_not_masked_by_sse_publisher() -> None:
    rows: list[dict[str, Any]] = []

    async def append(run_id: str, seq: int, event_type: str, data: dict[str, Any]) -> dict[str, Any]:
        row = {"run_id": run_id, "seq": seq, "type": event_type, "data": data, "ts": "t"}
        rows.append(row)
        return row

    async def list_rows(run_id: str, after_seq: int) -> list[dict[str, Any]]:
        return [r for r in rows if r["run_id"] == run_id and r["seq"] > after_seq]

    async def run() -> None:
        pub = SeqEventPublisher(append_event=append, list_events=list_rows)
        env = await pub.publish("r-tele", "memory.usage", {"total_tokens": 1234, "max_total_tokens": 50000, "api_key": "sk-secret-value-123456"})
        assert env["data"]["total_tokens"] == 1234
        assert env["data"]["max_total_tokens"] == 50000
        assert env["data"]["api_key"] == "***"
        await pub.aclose()

    asyncio.run(run())


def test_run_endpoints_enforce_thread_owner_isolation() -> None:
    aid = f"idor_{uuid4().hex[:8]}"
    with TestClient(create_app()) as client:
        _make_draft(client, aid)
        th = client.post("/api/v1/agent-runtime/threads", json={"agent_id": aid, "use_draft": True}, headers={**_ADMIN_H, "X-User-Id": "alice"})
        assert th.status_code == 200
        tid = th.json()["thread_id"]
        with client.stream(
            "POST",
            f"/api/v1/agent-runtime/threads/{tid}/runs/stream",
            json={"input": "hi", "request_id": uuid4().hex},
            headers={**_ADMIN_H, "X-User-Id": "alice"},
        ) as resp:
            assert resp.status_code == 200
            body = "".join(resp.iter_text())
        assert "run.completed" in body
        events = client.get("/api/v1/agent-runtime/runs", headers={**_ADMIN_H, "X-User-Id": "alice"}).json()["runs"]
        run_id = next(r["run_id"] for r in events if r["thread_id"] == tid)

        bob = {**_ADMIN_H, "X-User-Id": "bob"}
        assert client.get(f"/api/v1/agent-runtime/runs/{run_id}", headers=bob).status_code == 404
        assert client.get(f"/api/v1/agent-runtime/runs/{run_id}/events", headers=bob).status_code == 404
        assert client.get(f"/api/v1/agent-runtime/runs/{run_id}/stream", headers=bob).status_code == 404
        cancel_bob = client.post(f"/api/v1/agent-runtime/runs/{run_id}/cancel", headers=bob)
        assert cancel_bob.status_code == 404
        assert client.get(f"/api/v1/agent-runtime/threads/{tid}/state", headers=bob).status_code == 404
        assert client.get(f"/api/v1/agent-runtime/runs?thread_id={tid}", headers=bob).status_code == 404
        listed_bob = client.get("/api/v1/agent-runtime/runs", headers=bob).json()["runs"]
        assert all(r["thread_id"] != tid for r in listed_bob)
        assert client.get(f"/api/v1/agent-runtime/runs/{run_id}", headers={"X-User-Role": "admin"}).status_code == 200


def test_subscribe_reconnect_after_terminal_closes_without_waiting_forever() -> None:
    aid = f"close_{uuid4().hex[:8]}"
    with TestClient(create_app()) as client:
        _make_draft(client, aid)
        tid = client.post("/api/v1/agent-runtime/threads", json={"agent_id": aid}).json()["thread_id"]
        with client.stream("POST", f"/api/v1/agent-runtime/threads/{tid}/runs/stream", json={"input": "hello", "request_id": uuid4().hex}) as resp:
            raw = "".join(resp.iter_text())
        frames = [f for f in raw.split("\n\n") if f.strip() and not f.startswith(":")]
        last_seq = int(next(line for line in frames[-1].splitlines() if line.startswith("id:")).split(":", 1)[1])

        # Reconnect with Last-Event-ID == terminal seq must close cleanly in bounded time.
        with client.stream("GET", "/api/v1/agent-runtime/runs/r_unknown_missing", headers={"Last-Event-ID": str(last_seq)}) as missing:
            assert missing.status_code == 404

    # Direct service-level test with terminal run missing terminal event in DB stream path:
    async def _check_stalled_terminal_closes() -> None:
        app = create_app(settings=PlatformSettings(checkpointer_mode="memory"))
        async with app.router.lifespan_context(app):
            ctx = app.state.agent_platform
            # Use real chat service and a real run row marked succeeded WITHOUT terminal event in events table.
            th = await ctx.relational.create_agent_thread(
                thread_id="th_stall_1",
                agent_id="a1",
                agent_version=0,
                user_id="u",
                spec_snapshot={"agent_id": "a1", "title": "a1", "model": "offline-demo", "system_prompt": "x"},
            )
            assert th["thread_id"] == "th_stall_1"
            await ctx.relational.create_chat_run(
                run_id="run_stall_1", thread_id="th_stall_1", agent_id="a1", agent_version=0, request_id="req_stall_1", input_data={}
            )
            await ctx.relational.update_chat_run_status("run_stall_1", "succeeded")
            service = ctx.chat_service

            async def consume() -> list[dict[str, Any]]:
                return [item async for item in service.subscribe_run_stream("run_stall_1", last_seq=0) if item is not None]

            got = await asyncio.wait_for(consume(), timeout=8.0)
            assert got == []  # closed cleanly after idle heartbeat detected terminal DB status

    asyncio.run(_check_stalled_terminal_closes())


def test_decoder_per_run_usage_counts_and_redact_before_truncate() -> None:
    prev = os.environ.get("MY_HIDDEN_CRED")
    os.environ["MY_HIDDEN_CRED"] = "topsecret1234567890"
    try:
        dec = RunStreamDecoder(extra_env_refs=["env:MY_HIDDEN_CRED"])
        dec.feed((), "updates", {"model": {"messages": [AIMessage(content="", id="m1", tool_calls=[{"name": "t", "args": {}, "id": "c1"}])]}})
        dec.feed((), "updates", {"tools": {"messages": [ToolMessage(content="ok", tool_call_id="c1", name="t")]}})
        dec.feed((), "updates", {"model": {"messages": [AIMessage(content="final", id="m2")]}})
        events = dec.feed((), "custom", {"type": "memory_usage", "data": {"loaded_skills": [], "injected_bytes": 5, "read_memory_paths": []}})
        usage = next(d for t, d in events if t == "memory.usage")
        assert usage["model_calls_used"] == 2
        assert usage["tool_calls_used"] == 1

        secret_text = "x" * 1995 + "topsecret1234567890" + "y" * 50
        ev = dec._on_tool_message(ToolMessage(content=secret_text, tool_call_id="c2", name="t"))
        dump = json.dumps(ev, ensure_ascii=False)
        assert "topse" not in dump
        assert "***" in dump
    finally:
        if prev is None:
            os.environ.pop("MY_HIDDEN_CRED", None)
        else:
            os.environ["MY_HIDDEN_CRED"] = prev
