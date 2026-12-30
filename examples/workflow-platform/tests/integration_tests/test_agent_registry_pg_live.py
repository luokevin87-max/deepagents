"""Live Postgres integration tests for agent registry draft persistence and concurrency."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient

from workflow_platform.platform.store_base import AgentDraftConflictError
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


def _spec(agent_id: str, title: str = "PG草稿助手", prompt: str = "初始系统提示词") -> dict[str, Any]:
    return {
        "agent_id": agent_id,
        "title": title,
        "domain": "集成测试",
        "business_owner": "测试负责人",
        "tech_owner": "平台负责人",
        "risk_level": "low",
        "model": "offline-demo",
        "system_prompt": prompt,
    }


def _new_agent_id() -> str:
    return f"agent_pg_{uuid4().hex[:12]}"


def _delete_draft_sync(agent_id: str) -> None:
    with psycopg.connect(DSN, connect_timeout=5) as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM agent_drafts WHERE agent_id=%s", (agent_id,))
        conn.commit()


def _fetch_draft_row_sync(agent_id: str) -> tuple[Any, ...] | None:
    with psycopg.connect(DSN, connect_timeout=5) as conn, conn.cursor() as cur:
        cur.execute("SELECT agent_id, revision, spec, spec_sha256 FROM agent_drafts WHERE agent_id=%s", (agent_id,))
        return cur.fetchone()


def test_pg_draft_crud_matches_agent_drafts_table() -> None:
    agent_id = _new_agent_id()
    try:
        with TestClient(create_app(settings=_settings())) as client:
            created = client.post("/api/v1/agents", json={"spec": _spec(agent_id)})
            assert created.status_code == 200, created.text
            assert created.json()["revision"] == 1

            row = _fetch_draft_row_sync(agent_id)
            assert row is not None and row[0] == agent_id and row[1] == 1
            assert row[2]["system_prompt"] == "初始系统提示词"
            assert row[3] == created.json()["spec_sha256"]

            updated = client.put(
                f"/api/v1/agents/{agent_id}/draft",
                json={"spec": _spec(agent_id, title="PG更新后"), "expected_revision": 1},
            )
            assert updated.status_code == 200 and updated.json()["revision"] == 2

            listed = client.get("/api/v1/agents").json()["agents"]
            match = [item for item in listed if item["agent_id"] == agent_id]
            assert len(match) == 1 and match[0]["draft_revision"] == 2 and match[0]["title"] == "PG更新后"

            detail = client.get(f"/api/v1/agents/{agent_id}")
            assert detail.status_code == 200 and detail.json()["spec"]["title"] == "PG更新后"
    finally:
        _delete_draft_sync(agent_id)


def test_pg_draft_survives_app_instance_restart() -> None:
    agent_id = _new_agent_id()
    try:
        with TestClient(create_app(settings=_settings())) as client:
            created = client.post("/api/v1/agents", json={"spec": _spec(agent_id, title="重启持久化验证")})
            assert created.status_code == 200 and created.json()["revision"] == 1
            saved = client.put(
                f"/api/v1/agents/{agent_id}/draft",
                json={"spec": _spec(agent_id, title="重启持久化验证", prompt="第二版提示词"), "expected_revision": 1},
            )
            assert saved.status_code == 200 and saved.json()["revision"] == 2

        with TestClient(create_app(settings=_settings())) as client:
            draft_resp = client.get(f"/api/v1/agents/{agent_id}/draft")
            assert draft_resp.status_code == 200, draft_resp.text
            draft = draft_resp.json()
            assert draft["revision"] == 2 and draft["spec"]["title"] == "重启持久化验证"
            assert draft["spec"]["system_prompt"] == "第二版提示词"
            detail = client.get(f"/api/v1/agents/{agent_id}")
            assert detail.status_code == 200 and detail.json()["spec"]["system_prompt"] == "第二版提示词"
    finally:
        _delete_draft_sync(agent_id)


def test_pg_concurrent_save_draft_exactly_one_conflict() -> None:
    agent_id = _new_agent_id()
    try:
        with TestClient(create_app(settings=_settings())) as client:
            assert client.post("/api/v1/agents", json={"spec": _spec(agent_id)}).status_code == 200

            def _worker(marker: str) -> tuple[int, str]:
                resp = client.put(
                    f"/api/v1/agents/{agent_id}/draft",
                    json={"spec": _spec(agent_id, prompt=f"并发提示词-{marker}"), "expected_revision": 1},
                )
                return resp.status_code, resp.text

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(_worker, ["one", "two"]))
            codes = sorted(code for code, _ in results)
            assert codes == [200, 409], results
            assert "草稿已被他人修改" in next(text for code, text in results if code == 409)

            relational = client.app.state.agent_platform.relational
            assert relational is not None
            with pytest.raises(AgentDraftConflictError):
                client.portal.call(lambda: relational.save_draft(agent_id=agent_id, spec=_spec(agent_id), expected_revision=1))
            final = client.get(f"/api/v1/agents/{agent_id}/draft").json()
            assert final["revision"] == 2
    finally:
        _delete_draft_sync(agent_id)
