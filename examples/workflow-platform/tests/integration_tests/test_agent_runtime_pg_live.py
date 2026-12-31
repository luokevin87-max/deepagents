"""Live Postgres cross-instance persistence, store isolation, and orphan recovery tests."""

from __future__ import annotations

import asyncio
import os
import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient
from langgraph.store.postgres.aio import AsyncPostgresStore

from workflow_platform.server.app import PlatformSettings, create_app

DSN = os.environ.get("WORKFLOW_PLATFORM_TEST_PG_DSN", "")


def _pg_available() -> bool:
    if not DSN:
        return False
    try:
        with psycopg.connect(DSN, connect_timeout=3) as conn:
            dbname = str(conn.execute("SELECT current_database()").fetchone()[0])
    except (psycopg.Error, OSError):
        return False
    return dbname == "workflow_t22" or dbname.startswith("workflow_agent_")


_PG_AVAILABLE = _pg_available()
pytestmark = pytest.mark.skipif(not _PG_AVAILABLE, reason="需要可达的 workflow_t22 或 workflow_agent_* Postgres 测试库")


def _settings(*, lock: bool) -> PlatformSettings:
    return PlatformSettings(checkpointer_mode="postgres", database_url=DSN, single_instance_lock=lock)


def _cleanup_rows(agent_ids: list[str]) -> None:
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute(
            "DELETE FROM agent_chat_events WHERE run_id IN (SELECT run_id FROM agent_chat_runs WHERE agent_id = ANY(%s)) "
            "OR thread_id IN (SELECT thread_id FROM agent_threads WHERE agent_id = ANY(%s))",
            (agent_ids, agent_ids),
        )
        conn.execute("DELETE FROM agent_run_requests WHERE run_id IN (SELECT run_id FROM agent_chat_runs WHERE agent_id = ANY(%s))", (agent_ids,))
        conn.execute("DELETE FROM agent_approvals WHERE agent_id = ANY(%s)", (agent_ids,))
        conn.execute("DELETE FROM agent_chat_runs WHERE agent_id = ANY(%s)", (agent_ids,))
        conn.execute("DELETE FROM agent_threads WHERE agent_id = ANY(%s)", (agent_ids,))
        conn.execute("DELETE FROM agent_drafts WHERE agent_id = ANY(%s)", (agent_ids,))


async def _cleanup_store_ns(dsn: str, namespaces: list[tuple[str, ...]]) -> None:
    async with AsyncPostgresStore.from_conn_string(dsn) as store:
        for ns in namespaces:
            items = await store.asearch(ns, limit=100)
            for item in items:
                await store.adelete(ns, item.key)


def _create_draft(client: TestClient, agent_id: str, model: str = "offline-demo") -> None:
    spec = {
        "agent_id": agent_id,
        "title": "PG 跨重启演示",
        "model": model,
        "system_prompt": "你是持久化测试助手",
        "no_progress_threshold": 0,
    }
    resp = client.post("/api/v1/agents", json={"spec": spec})
    assert resp.status_code == 200, resp.text


def _seed_and_run_first_instance(agent_id: str, headers: dict[str, str]) -> str:
    with TestClient(create_app(settings=_settings(lock=True))) as client1:
        _create_draft(client1, agent_id)
        created = client1.post("/api/v1/agent-runtime/threads", json={"agent_id": agent_id, "use_draft": True}, headers=headers)
        assert created.status_code == 200
        thread_id = str(created.json()["thread_id"])
        r1 = client1.post(
            f"/api/v1/agent-runtime/threads/{thread_id}/runs/stream",
            json={"input": "制定计划", "request_id": "pg-plan-" + uuid.uuid4().hex},
            headers=headers,
        )
        assert "run.completed" in r1.text, r1.text[-2000:]
        r2 = client1.post(
            f"/api/v1/agent-runtime/threads/{thread_id}/runs/stream",
            json={"input": "记住: 偏好蓝色", "request_id": "pg-mem-" + uuid.uuid4().hex},
            headers=headers,
        )
        assert "run.completed" in r2.text
        state1 = client1.get(f"/api/v1/agent-runtime/threads/{thread_id}/state", headers=headers).json()
        assert state1["todos"] and state1["messages"]
        return thread_id


def _verify_second_and_inject_orphans(agent_id: str, thread_id: str, uid: str, headers: dict[str, str]) -> tuple[str, str]:
    namespace = ("agent_platform", "user_mem", uid)
    with TestClient(create_app(settings=_settings(lock=True))) as client2:
        state2 = client2.get(f"/api/v1/agent-runtime/threads/{thread_id}/state", headers=headers)
        assert state2.status_code == 200, state2.text
        body2 = state2.json()
        assert len(body2["messages"]) >= 4 and body2["todos"]
        assert "计划已生成" in str(body2["messages"])
        assert client2.get("/api/v1/agent-runtime/assistants").status_code == 200
        ctx2 = client2.app.state.agent_platform
        mem_item = client2.portal.call(lambda: ctx2.store.aget(namespace, "/AGENTS.md"))
        assert mem_item is not None and "偏好蓝色" in str(mem_item.value)

        orphan_run_id = f"arun_orphan_{uuid.uuid4().hex[:10]}"
        int_run_id = f"arun_intmiss_{uuid.uuid4().hex[:10]}"
        orphan_thread = f"th_orphan_{uuid.uuid4().hex[:10]}"

        async def _insert_orphans() -> None:
            await ctx2.relational.create_agent_thread(thread_id=orphan_thread, agent_id=agent_id, agent_version=0, user_id=uid)
            await ctx2.relational.create_chat_run(
                run_id=orphan_run_id, thread_id=thread_id, agent_id=agent_id, agent_version=0, request_id="orphan-req-1"
            )
            await ctx2.relational.update_chat_run_status(orphan_run_id, "running", expected_status="pending")
            await ctx2.relational.create_chat_run(
                run_id=int_run_id, thread_id=orphan_thread, agent_id=agent_id, agent_version=0, request_id="orphan-req-2"
            )
            await ctx2.relational.update_chat_run_status(int_run_id, "interrupted", expected_status="pending")

        client2.portal.call(_insert_orphans)
        return orphan_run_id, int_run_id


def test_agent_runtime_pg_live_cross_restart_persistence_and_orphan_recovery() -> None:
    agent_id = f"t04_pg_restart_{uuid.uuid4().hex[:10]}"
    uid = f"u_t04_{uuid.uuid4().hex[:8]}"
    headers = {"X-User-Id": uid}
    namespace = ("agent_platform", "user_mem", uid)
    try:
        thread_id = _seed_and_run_first_instance(agent_id, headers)
        orphan_run_id, int_run_id = _verify_second_and_inject_orphans(agent_id, thread_id, uid, headers)

        with TestClient(create_app(settings=_settings(lock=False))) as client_nolock:
            assert client_nolock.get(f"/api/v1/agent-runtime/runs/{orphan_run_id}").json()["status"] == "running"

        with TestClient(create_app(settings=_settings(lock=True))) as client3:
            recovered = client3.get(f"/api/v1/agent-runtime/runs/{orphan_run_id}").json()
            assert recovered["status"] == "failed" and recovered["error"] == "interrupted_by_restart"
            events = client3.get(f"/api/v1/agent-runtime/runs/{orphan_run_id}/events").json()["events"]
            assert any(e["type"] == "run.failed" for e in events)
            assert client3.get(f"/api/v1/agent-runtime/runs/{int_run_id}").json()["status"] == "failed"

            new_stream = client3.post(
                f"/api/v1/agent-runtime/threads/{thread_id}/runs/stream",
                json={"input": "重启后再次对话", "request_id": "after-restart-" + uuid.uuid4().hex},
                headers=headers,
            )
            assert new_stream.status_code == 200 and "run.completed" in new_stream.text
            assert "重启后再次对话" in new_stream.text
    finally:
        _cleanup_rows([agent_id])
        if DSN:
            asyncio.run(_cleanup_store_ns(DSN, [namespace]))
