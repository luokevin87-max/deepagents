"""Stream unpacking, secret redaction, SSE routes, cancel, and recovery tests."""

from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from typing import TYPE_CHECKING, Any

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage

from workflow_platform.platform.chat_service import ChatService
from workflow_platform.platform.contracts import AGENT_EVENT_TYPES
from workflow_platform.platform.runtime_helpers import (
    RunStreamDecoder,
    map_stream_items,
    reconcile_interrupts,
    recover_orphan_chat_runs,
)
from workflow_platform.server.app import create_app

if TYPE_CHECKING:
    import pytest


def _tool_calls_of(events: list[tuple[str, dict[str, Any]]], kind: str) -> list[dict[str, Any]]:
    return [data for etype, data in events if etype == kind]


def test_pure_stream_mapping_covers_event_types_and_dedupe() -> None:
    ns_sub = ("subagent:member1",)
    triples: list[tuple[tuple[str, ...], str, Any]] = [
        ((), "messages", (AIMessageChunk(content="你好", id="m1"), {})),
        ((), "messages", (AIMessageChunk(content="世界", id="m1"), {})),
        (
            (),
            "updates",
            {"model": {"messages": [AIMessage(content="你好世界", id="m1", tool_calls=[{"name": "t1", "args": {"amount": 1}, "id": "tc1"}])]}},
        ),
        ((), "updates", {"tools": {"messages": [ToolMessage(content="ok", tool_call_id="tc1", name="t1")]}}),
        (ns_sub, "messages", (AIMessageChunk(content="子代理片段", id="m-sub"), {})),
        ((), "custom", {"type": "memory_usage", "data": {"loaded_skills": ["s1"], "injected_bytes": 12, "read_memory_paths": ["/memories/A.md"]}}),
        ((), "updates", {"__interrupt__": [{"id": "i-1", "value": {"action_requests": [{"name": "t1"}], "review_configs": []}}]}),
        (("tools:sub",), "updates", {"__interrupt__": [{"id": "i-1", "value": {"action_requests": [{"name": "t1"}], "review_configs": []}}]}),
    ]
    events = map_stream_items(triples)
    types = {etype for etype, _ in events}
    assert {
        "message.delta",
        "message.completed",
        "tool.started",
        "tool.finished",
        "subagent.started",
        "subagent.finished",
        "memory.usage",
        "run.interrupted",
    } <= types
    interrupted = _tool_calls_of(events, "run.interrupted")
    assert len(interrupted) == 1 and len(interrupted[0]["interrupts"]) == 1
    completed = _tool_calls_of(events, "message.completed")
    main_completed = [c for c in completed if c["message_id"] == "m1"]
    assert len(main_completed) == 1 and main_completed[0]["text"] == "你好世界"

    # Simulate authoritative checkpoint pending set reconciliation: drop stale 'ghost', add missing 'i-2'.
    decoder = RunStreamDecoder()
    for ns, mode, payload in triples:
        decoder.feed(ns, mode, payload)
    reconciled = reconcile_interrupts(
        {**decoder.interrupts_map, "ghost": {"id": "ghost"}},
        [{"id": "i-1", "action_requests": [], "review_configs": []}, {"id": "i-2", "action_requests": [], "review_configs": []}],
    )
    assert {item["id"] for item in reconciled} == {"i-1", "i-2"}
    assert len({e["message_id"] for e in _tool_calls_of(events, "message.delta")}) == 2
    assert (
        "run.started" in AGENT_EVENT_TYPES
        and "run.completed" in AGENT_EVENT_TYPES
        and "run.failed" in AGENT_EVENT_TYPES
        and "run.cancelled" in AGENT_EVENT_TYPES
    )


def test_mapping_redacts_secrets_masks_keys_and_truncates(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "super-secret-token-value-98765"  # noqa: S105 - synthetic test marker
    monkeypatch.setenv("T04_TEST_SECRET", secret)
    decoder = RunStreamDecoder()
    events = decoder.feed(
        (),
        "updates",
        {
            "model": {
                "messages": [
                    AIMessage(
                        content="",
                        id="m-sec",
                        tool_calls=[{"name": "http_x", "args": {"password": "plain-password", "note": secret}, "id": "tc-sec"}],
                    )
                ]
            }
        },
    )
    events.extend(
        decoder.feed((), "updates", {"tools": {"messages": [ToolMessage(content=secret + "x" * 3000, tool_call_id="tc-sec", name="http_x")]}})
    )
    encoded = json.dumps(events, ensure_ascii=False)
    assert secret not in encoded and "plain-password" not in encoded
    finished = _tool_calls_of(events, "tool.finished")[0]
    assert len(finished["summary_redacted"]) <= 2000 and "***" in finished["summary_redacted"]
    sub_events = decoder.feed((), "messages", (AIMessageChunk(content="x", id="s1"), {}))
    sub_ns = decoder.feed(("ns:child",), "messages", (AIMessageChunk(content="y", id="s2"), {}))
    assert _tool_calls_of(sub_events, "message.delta")[0]["role"] == "main"
    assert _tool_calls_of(sub_ns, "message.delta")[0]["role"] == "subagent"


def _parse_sse_frames(raw: str) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    for block in raw.replace("\r\n", "\n").split("\n\n"):
        if not block.strip() or block.startswith(":"):
            continue
        frame: dict[str, Any] = {}
        for line in block.split("\n"):
            if line.startswith("id: "):
                frame["id"] = int(line[4:].strip())
            elif line.startswith("event: "):
                frame["event"] = line[7:].strip()
            elif line.startswith("data: "):
                frame["data"] = json.loads(line[6:])
        if frame:
            frames.append(frame)
    return frames


def _create_agent(client: TestClient, agent_id: str, **extra: Any) -> dict[str, Any]:
    spec = {"agent_id": agent_id, "title": f"标题 {agent_id}", "model": "offline-demo", "system_prompt": "你是助手", **extra}
    resp = client.post("/api/v1/agents", json={"spec": spec})
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_http_routes_validation_rbac_stream_idempotency_and_state() -> None:
    with TestClient(create_app()) as client:
        _create_agent(client, "rt_agent_a", tools=[{"tool_id": "contract_risk_check", "tool_version": 1}])
        draft_t = client.post("/api/v1/agent-runtime/threads", json={"agent_id": "rt_agent_a", "use_draft": True})
        assert draft_t.status_code == 200 and draft_t.json()["agent_version"] == 0 and draft_t.json()["meta"]["draft_revision"] == 1
        assert client.post("/api/v1/agent-runtime/threads", json={"agent_id": "missing_agent_xx"}).status_code == 404

        viewer = {"X-User-Role": "viewer"}
        tid = draft_t.json()["thread_id"]
        assert client.post("/api/v1/agent-runtime/threads", json={"agent_id": "rt_agent_a"}, headers=viewer).status_code == 403
        assert client.post(f"/api/v1/agent-runtime/threads/{tid}/runs/stream", json={}, headers=viewer).status_code == 403
        assert client.post("/api/v1/agent-runtime/runs/r_x/cancel", headers=viewer).status_code == 403

        base_url = f"/api/v1/agent-runtime/threads/{tid}/runs/stream"
        assert client.post(base_url, json={"input": "hi", "resume_decisions": {"x": []}, "request_id": "v1"}).status_code == 400
        assert client.post(base_url, json={"request_id": "v2"}).status_code == 400
        assert client.post(base_url, json={"input": "hi"}).status_code == 400
        resume_only = client.post(base_url, json={"resume_decisions": {"i1": [{"type": "approve"}]}, "request_id": "v3"})
        assert resume_only.status_code == 404 and resume_only.headers["content-type"].startswith("application/json")
        assert "审批中断记录不存在" in resume_only.json()["detail"]

        # Normal stream + idempotent repeat.
        r1 = client.post(base_url, json={"input": "你好流式", "request_id": "same-req"})
        assert r1.status_code == 200
        frames = _parse_sse_frames(r1.text)
        seqs = [f["id"] for f in frames]
        assert seqs == list(range(1, len(frames) + 1))
        assert frames[0]["event"] == "run.started" and frames[-1]["event"] == "run.completed"
        run_id = frames[0]["data"]["run_id"]
        deltas = [f["data"]["text"] for f in frames if f["event"] == "message.delta"]
        completed = [f["data"]["text"] for f in frames if f["event"] == "message.completed"]
        assert "".join(deltas) in completed

        r2 = client.post(base_url, json={"input": "你好流式", "request_id": "same-req"})
        frames2 = _parse_sse_frames(r2.text)
        assert frames2[0]["data"]["run_id"] == run_id and len(frames2) == len(frames)
        runs_list = client.get("/api/v1/agent-runtime/runs", params={"thread_id": tid}).json()["runs"]
        assert len(runs_list) == 1 and runs_list[0]["status"] == "succeeded"

        after = client.get(f"/api/v1/agent-runtime/runs/{run_id}/events", params={"after_seq": 2}).json()["events"]
        assert all(e["seq"] > 2 for e in after)
        replay = client.get(f"/api/v1/agent-runtime/runs/{run_id}/stream", headers={"Last-Event-ID": "3"})
        replay_frames = _parse_sse_frames(replay.text)
        assert [f["id"] for f in replay_frames] == list(range(4, len(frames) + 1))
        assert client.get("/api/v1/agent-runtime/runs/nonexistent/stream").status_code == 404

        # State whitelist with todos and user-isolated memory.
        _create_agent(client, "rt_agent_plan")
        t_plan = client.post("/api/v1/agent-runtime/threads", json={"agent_id": "rt_agent_plan"}).json()["thread_id"]
        client.post(f"/api/v1/agent-runtime/threads/{t_plan}/runs/stream", json={"input": "制定计划", "request_id": "p1"})
        st_resp = client.get(f"/api/v1/agent-runtime/threads/{t_plan}/state")
        st = st_resp.json()
        assert set(st) <= {"thread_id", "messages", "todos", "interrupts", "summary"}
        assert st["todos"] and all(set(item) <= {"content", "status", "id"} for item in st["todos"])
        assert st["messages"] and "channel_values" not in st_resp.text and "additional_kwargs" not in st_resp.text

        ctx = client.app.state.agent_platform
        assert ctx.budget_registry.get(t_plan) is None
        assert client.get("/api/v1/agent-runtime/models").json()["models"][0]["id"] == "offline-demo"
        assert client.get("/api/v1/agent-runtime/model-gateway/status").json()["configured"] is False


def test_memory_user_isolation_via_chat_service() -> None:
    with TestClient(create_app()) as client:
        _create_agent(client, "mem_iso_agent")
        ctx = client.app.state.agent_platform

        async def _go() -> None:
            service = ChatService(ctx)
            await ctx.relational.create_agent_thread(thread_id="th_iso_u1", agent_id="mem_iso_agent", agent_version=0, user_id="u1")
            await ctx.relational.create_agent_thread(thread_id="th_iso_u2", agent_id="mem_iso_agent", agent_version=0, user_id="u2")
            await service.start_run(thread_id="th_iso_u1", input_text="记住:偏好蓝色", request_id="m1", user_id="u1")
            await service.start_run(thread_id="th_iso_u2", input_text="你好", request_id="m2", user_id="u2")
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                r1 = await ctx.relational.get_chat_run_by_request("th_iso_u1", "m1")
                r2 = await ctx.relational.get_chat_run_by_request("th_iso_u2", "m2")
                if r1 and r2 and r1["status"] in ("succeeded", "failed") and r2["status"] in ("succeeded", "failed"):
                    break
                await asyncio.sleep(0.05)
            item1 = await ctx.store.aget(("agent_platform", "user_mem", "u1"), "/AGENTS.md")
            item2 = await ctx.store.aget(("agent_platform", "user_mem", "u2"), "/AGENTS.md")
            assert item1 is not None and item2 is None

        client.portal.call(_go)


def test_cancel_idempotency_terminal_conflict_and_fast_running_cancel() -> None:
    with TestClient(create_app()) as client:
        _create_agent(client, "cancel_agent_x")
        tid = client.post("/api/v1/agent-runtime/threads", json={"agent_id": "cancel_agent_x"}).json()["thread_id"]
        ok_run = client.post(f"/api/v1/agent-runtime/threads/{tid}/runs/stream", json={"input": "hi", "request_id": "ok1"})
        rid = _parse_sse_frames(ok_run.text)[0]["data"]["run_id"]
        t0 = time.monotonic()
        conflict = client.post(f"/api/v1/agent-runtime/runs/{rid}/cancel")
        assert conflict.status_code == 409 and time.monotonic() - t0 < 5
        assert "无法取消" in str(conflict.json())

        # Pending row cancel idempotent.
        ctx = client.app.state.agent_platform
        pending_row = client.portal.call(
            lambda: ctx.relational.create_chat_run(
                run_id="arun_pending_cancel", thread_id=tid, agent_id="cancel_agent_x", agent_version=0, request_id="pc1"
            )
        )
        assert pending_row["status"] == "pending"
        c1 = client.post("/api/v1/agent-runtime/runs/arun_pending_cancel/cancel")
        c2 = client.post("/api/v1/agent-runtime/runs/arun_pending_cancel/cancel")
        assert c1.status_code == 200 and c1.json()["idempotent"] is False
        assert c2.status_code == 200 and c2.json()["idempotent"] is True

        # Running slow run cancelled from another thread within 5 seconds.
        result_box: list[Any] = []

        def _reader() -> None:
            result_box.append(client.post(f"/api/v1/agent-runtime/threads/{tid}/runs/stream", json={"input": "慢速", "request_id": "slow-1"}))

        th = threading.Thread(target=_reader)
        th.start()
        deadline = time.monotonic() + 10
        slow_run_id = ""
        while time.monotonic() < deadline:
            runs = client.get("/api/v1/agent-runtime/runs", params={"thread_id": tid}).json()["runs"]
            active = next((r for r in runs if r["status"] == "running" and r["request_id"] == "slow-1"), None)
            if active:
                slow_run_id = active["run_id"]
                evs = client.get(f"/api/v1/agent-runtime/runs/{slow_run_id}/events").json()["events"]
                if any(e["type"] == "message.delta" for e in evs):
                    break
            time.sleep(0.03)
        assert slow_run_id
        t_cancel = time.monotonic()
        resp_cancel = client.post(f"/api/v1/agent-runtime/runs/{slow_run_id}/cancel")
        assert resp_cancel.status_code == 200 and time.monotonic() - t_cancel < 5
        th.join(timeout=5)
        assert not th.is_alive()
        final_row = client.get(f"/api/v1/agent-runtime/runs/{slow_run_id}").json()
        evs = client.get(f"/api/v1/agent-runtime/runs/{slow_run_id}/events").json()["events"]
        assert final_row["status"] == "cancelled"
        assert sum(1 for e in evs if e["type"] == "run.cancelled") == 1
        assert ctx.budget_registry.get(tid) is None


def test_orphan_recovery_only_destructive_under_lock() -> None:
    with TestClient(create_app()) as client:
        _create_agent(client, "orphan_agent_x")
        ctx = client.app.state.agent_platform
        pub = ctx.extras["sse_publisher"]

        async def _prep() -> None:
            for tid, rid in (("th_orphan_1", "arun_orphan_1"), ("th_orphan_2", "arun_orphan_2")):
                await ctx.relational.create_agent_thread(thread_id=tid, agent_id="orphan_agent_x", agent_version=0)
                await ctx.relational.create_chat_run(run_id=rid, thread_id=tid, agent_id="orphan_agent_x", agent_version=0, request_id=rid)
            await ctx.relational.update_chat_run_status("arun_orphan_2", "running", expected_status="pending")

        client.portal.call(_prep)
        client.portal.call(lambda: recover_orphan_chat_runs(ctx, pub, single_instance_lock=False))
        assert client.get("/api/v1/agent-runtime/runs/arun_orphan_1").json()["status"] == "pending"
        assert client.get("/api/v1/agent-runtime/runs/arun_orphan_2").json()["status"] == "running"

        client.portal.call(lambda: recover_orphan_chat_runs(ctx, pub, single_instance_lock=True))
        r1 = client.get("/api/v1/agent-runtime/runs/arun_orphan_1").json()
        assert r1["status"] == "failed" and r1["error"] == "interrupted_by_restart"
        evs = client.get("/api/v1/agent-runtime/runs/arun_orphan_1/events").json()["events"]
        assert any(e["type"] == "run.failed" for e in evs)

        # Interrupted row without checkpoint is failed; next new chat succeeds on same thread.
        async def _mk_int() -> None:
            await ctx.relational.create_agent_thread(thread_id="th_orphan_3", agent_id="orphan_agent_x", agent_version=0)
            await ctx.relational.create_chat_run(
                run_id="arun_orphan_3", thread_id="th_orphan_3", agent_id="orphan_agent_x", agent_version=0, request_id="x3"
            )
            await ctx.relational.update_chat_run_status("arun_orphan_3", "interrupted", expected_status="pending")

        client.portal.call(_mk_int)
        client.portal.call(lambda: recover_orphan_chat_runs(ctx, pub, single_instance_lock=True))
        assert client.get("/api/v1/agent-runtime/runs/arun_orphan_3").json()["status"] == "failed"
        ok = client.post("/api/v1/agent-runtime/threads/th_orphan_3/runs/stream", json={"input": "恢复后新对话", "request_id": uuid.uuid4().hex})
        assert "run.completed" in ok.text
