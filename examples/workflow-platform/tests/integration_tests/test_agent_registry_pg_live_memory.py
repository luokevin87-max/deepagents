"""Live Postgres three-tier memory center cross-instance persistence tests."""

from __future__ import annotations

import asyncio
import os
import uuid
from typing import Any

import psycopg
import pytest
from deepagents.backends.utils import create_file_data
from fastapi.testclient import TestClient
from langgraph.store.postgres.aio import AsyncPostgresStore

from workflow_platform.platform.store_paths import NS_SCENES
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


def _settings() -> PlatformSettings:
    return PlatformSettings(checkpointer_mode="postgres", database_url=DSN, single_instance_lock=False)


def _spec(agent_id: str) -> dict[str, Any]:
    return {
        "agent_id": agent_id,
        "title": "PG记忆中心助手",
        "model": "offline-demo",
        "system_prompt": "你是记忆持久化测试助手",
        "memory_enabled": True,
        "scene_memory": {"enabled": True},
        "no_progress_threshold": 0,
    }


async def _cleanup_store(dsn: str, uids: list[str], scene_ids: list[str]) -> None:
    async with AsyncPostgresStore.from_conn_string(dsn) as store:
        for uid in uids:
            ns = ("agent_platform", "user_mem", uid)
            for item in await store.asearch(ns, limit=1000):
                await store.adelete(ns, item.key)
        for item in await store.asearch(NS_SCENES, limit=10000):
            key = str(item.key)
            if any(f"/{sid}/" in key or key.rstrip("/").endswith(f"/{sid}") for sid in scene_ids):
                await store.adelete(NS_SCENES, item.key)


def _cleanup_sql(agent_id: str, thread_ids: list[str], dsn: str) -> None:
    with psycopg.connect(dsn, autocommit=True, connect_timeout=5) as conn:
        conn.execute(
            "DELETE FROM agent_chat_events WHERE thread_id = ANY(%s) OR run_id IN (SELECT run_id FROM agent_chat_runs WHERE agent_id = %s)",
            (thread_ids, agent_id),
        )
        conn.execute("DELETE FROM agent_run_requests WHERE run_id IN (SELECT run_id FROM agent_chat_runs WHERE agent_id = %s)", (agent_id,))
        conn.execute("DELETE FROM agent_approvals WHERE agent_id = %s", (agent_id,))
        conn.execute("DELETE FROM agent_chat_runs WHERE agent_id = %s", (agent_id,))
        conn.execute("DELETE FROM agent_threads WHERE agent_id = %s", (agent_id,))
        conn.execute("DELETE FROM agent_drafts WHERE agent_id = %s", (agent_id,))
        for table in ("checkpoints", "checkpoint_writes", "checkpoint_blobs"):
            row = conn.execute("SELECT to_regclass(%s)", (table,)).fetchone()
            if row is not None and row[0] is not None:
                conn.execute(f"DELETE FROM {table} WHERE thread_id = ANY(%s)", (thread_ids,))  # noqa: S608 - fixed literal table names


def _create_draft(client: TestClient, agent_id: str) -> None:
    resp = client.post("/api/v1/agents", json={"spec": _spec(agent_id)})
    assert resp.status_code == 200, resp.text


def _run_chat(client: TestClient, agent_id: str, scene_id: str, headers: dict[str, str], prompt: str) -> str:
    created = client.post(
        "/api/v1/agent-runtime/threads",
        json={"agent_id": agent_id, "use_draft": True, "scene_id": scene_id, "title": f"{headers['X-User-Id']}记忆会话"},
        headers=headers,
    )
    assert created.status_code == 200, created.text
    tid = str(created.json()["thread_id"])
    plan = client.post(
        f"/api/v1/agent-runtime/threads/{tid}/runs/stream",
        json={"input": "制定计划", "request_id": f"pgm-plan-{uuid.uuid4().hex}"},
        headers=headers,
    )
    assert "run.completed" in plan.text, plan.text[-1000:]
    mem = client.post(
        f"/api/v1/agent-runtime/threads/{tid}/runs/stream",
        json={"input": prompt, "request_id": f"pgm-mem-{uuid.uuid4().hex}"},
        headers=headers,
    )
    assert "run.completed" in mem.text, mem.text[-1000:]
    return tid


def _seed_first_instance(
    agent_id: str, scene_id: str, cn_scene_id: str, u1: str, h1: dict[str, str], h2: dict[str, str], run_id: str
) -> tuple[list[str], str, str]:
    with TestClient(create_app(settings=_settings())) as client1:
        assert client1.app.state.memory_bridge.store is client1.app.state.agent_platform.scene_memory_store
        _create_draft(client1, agent_id)
        tid1 = _run_chat(client1, agent_id, scene_id, h1, "记住: 偏好蓝色")
        tid2 = _run_chat(client1, agent_id, scene_id, h2, "记住: 偏好绿色")
        ctx1 = client1.app.state.agent_platform
        sm1 = ctx1.scene_memory_store

        async def _seed_scene() -> tuple[str, str]:
            e_rev = await sm1.aadd_entry(scene_id, "PG原始团队经验")
            await sm1.arevise_entry(scene_id, e_rev["memory_id"], "PG修订后团队经验", reason="PG复核修订")
            e_sus = await sm1.aadd_entry(scene_id, "PG待复核团队经验")
            await sm1.amark_suspect(scene_id, e_sus["memory_id"], reason="PG误伤标存疑")
            await sm1.aadd_entry(cn_scene_id, "中文场景团队经验")
            await sm1.arecord_run_receipt(
                scene_id,
                run_id,
                "success",
                cited_memory_ids=[e_rev["memory_id"]],
                todos=[{"content": "执行数据核对", "status": "completed"}],
                tool_calls=[{"name": "read_file", "args": {"file_path": "/data/a.md"}, "id": "tc_pg_1"}],
            )
            return str(e_rev["memory_id"]), str(e_sus["memory_id"])

        e_rev_id, e_sus_id = client1.portal.call(_seed_scene)
        client1.portal.call(ctx1.store.aput, ("agent_platform", "user_mem", u1), "/notes.md", create_file_data("偏好备注: 喜欢深蓝\n"))
        return [tid1, tid2], e_rev_id, e_sus_id


def _verify_second_instance(
    tid: list[str],
    cn_scene_id: str,
    u1: str,
    u2: str,
    scene_id: str,
    run_id: str,
    e_rev_id: str,
    e_sus_id: str,
    h1: dict[str, str],
    h2: dict[str, str],
    admin_h: dict[str, str],
) -> None:
    with TestClient(create_app(settings=_settings())) as client2:
        app2 = client2.app
        ctx2 = app2.state.agent_platform
        assert ctx2.store is not None and app2.state.memory_bridge.store is ctx2.scene_memory_store

        ov = client2.get("/api/v1/agent-memory/overview", headers=h1)
        assert ov.status_code == 200
        body = ov.json()
        assert scene_id in body["scene_ids"] and cn_scene_id in body["scene_ids"]
        session_ids = {s["thread_id"] for s in body["sessions"]}
        assert tid[0] in session_ids and tid[1] not in session_ids
        admin_ov = client2.get("/api/v1/agent-memory/overview", headers=admin_h).json()
        assert {tid[0], tid[1]}.issubset({s["thread_id"] for s in admin_ov["sessions"]})

        sess = client2.get(f"/api/v1/agent-memory/sessions/{tid[0]}", headers=h1)
        assert sess.status_code == 200, sess.text
        sbody = sess.json()
        assert len(sbody["messages"]) >= 4 and sbody["todos"] and isinstance(sbody["summary"], str)
        assert "制定计划" in str(sbody["messages"])
        assert client2.get(f"/api/v1/agent-memory/sessions/{tid[0]}", headers=h2).status_code == 404
        assert client2.get(f"/api/v1/agent-memory/sessions/{tid[0]}", headers=admin_h).status_code == 200

        mem1 = client2.get(f"/api/v1/agent-memory/users/{u1}", headers=h1)
        assert mem1.status_code == 200
        paths = {f["path"]: f for f in mem1.json()["files"]}
        assert "/memories/AGENTS.md" in paths and "偏好蓝色" in paths["/memories/AGENTS.md"]["content"]
        assert paths["/memories/AGENTS.md"]["lines"] >= 1 and paths["/memories/AGENTS.md"]["chars"] > 0
        assert client2.get(f"/api/v1/agent-memory/users/{u2}", headers=h1).status_code == 403
        mem2_self = client2.get(f"/api/v1/agent-memory/users/{u2}", headers=h2)
        assert mem2_self.status_code == 200 and "偏好绿色" in mem2_self.json()["files"][0]["content"]
        mem2_admin = client2.get(f"/api/v1/agent-memory/users/{u2}", headers=admin_h)
        assert mem2_admin.status_code == 200 and "偏好蓝色" not in str(mem2_admin.json())

        scene_resp = client2.get(f"/api/v1/agent-memory/scenes/{scene_id}", headers=h1)
        assert scene_resp.status_code == 200, scene_resp.text
        entries = {e["memory_id"]: e for e in scene_resp.json()["entries"]}
        assert entries[e_rev_id]["content"] == "PG修订后团队经验"
        assert entries[e_sus_id]["status"] == "suspect"
        assert "injection" in scene_resp.json() and isinstance(scene_resp.json()["runs"], list)
        auto_receipts = [r for r in scene_resp.json()["runs"] if r.get("run_id") != run_id]
        assert len(auto_receipts) >= 1, "real graph runs must record receipts into thread scene_id"

        legacy_runs = client2.get(f"/api/v1/scenes/{scene_id}/runs", headers=h1)
        assert legacy_runs.status_code == 200 and any(r["run_id"] == run_id for r in legacy_runs.json()["runs"])
        legacy_bundle = client2.get(f"/api/v1/scenes/{scene_id}", headers=h1)
        assert legacy_bundle.status_code == 200 and any(r["run_id"] == run_id for r in legacy_bundle.json()["runs"])
        replay = client2.get(f"/api/v1/scenes/{scene_id}/runs/{run_id}/replay", headers=h1)
        assert replay.status_code == 200 and replay.json()["tool_calls"][0]["name"] == "read_file"


def test_memory_center_pg_cross_instance_persistence_isolation_and_legacy_scenes() -> None:
    suffix = uuid.uuid4().hex[:10]
    agent_id = f"agent_pg_mem_{suffix}"
    scene_id = f"mem_pg_{suffix}"
    cn_scene_id = f"中文场景{suffix}"
    u1, u2 = f"u_mem_a_{suffix}", f"u_mem_b_{suffix}"
    h1 = {"X-User-Id": u1, "X-User-Role": "editor"}
    h2 = {"X-User-Id": u2, "X-User-Role": "editor"}
    admin_h = {"X-User-Id": f"admin_{suffix}", "X-User-Role": "admin"}
    run_id = f"pg_run_{suffix}"
    thread_ids: list[str] = []

    try:
        thread_ids, e_rev_id, e_sus_id = _seed_first_instance(agent_id, scene_id, cn_scene_id, u1, h1, h2, run_id)
        _verify_second_instance(thread_ids, cn_scene_id, u1, u2, scene_id, run_id, e_rev_id, e_sus_id, h1, h2, admin_h)
    finally:
        _cleanup_sql(agent_id, thread_ids, DSN)
        if DSN:
            asyncio.run(_cleanup_store(DSN, [u1, u2], [scene_id, cn_scene_id]))
