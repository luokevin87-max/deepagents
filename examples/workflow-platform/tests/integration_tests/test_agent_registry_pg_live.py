"""Live Postgres integration tests for agent registry draft persistence and concurrency."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from typing import Any, cast
from uuid import uuid4

import httpx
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


def _pg_json_dump(sql: str, params: tuple[Any, ...]) -> str:
    with psycopg.connect(DSN, connect_timeout=5) as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        return str(cur.fetchone()[0])


def _pg_cleanup(tool_ids: list[str], skill_ids: list[str], agent_ids: list[str]) -> None:
    with psycopg.connect(DSN, connect_timeout=5) as conn, conn.cursor() as cur:
        for tid in tool_ids:
            cur.execute("DELETE FROM tool_definitions WHERE tool_id = %s", (tid,))
        for sid in skill_ids:
            cur.execute("DELETE FROM skill_packages WHERE skill_id = %s", (sid,))
        for aid in agent_ids:
            cur.execute("DELETE FROM agent_drafts WHERE agent_id = %s", (aid,))
        conn.commit()


def test_pg_tool_immutable_versions_and_secret_leak(monkeypatch: pytest.MonkeyPatch) -> None:
    suffix = uuid4().hex[:10]
    tool_id = f"pg_http_{suffix}"
    agent_id = _new_agent_id()
    secret = f"pg-secret-{suffix}-987654"
    monkeypatch.setenv("PG_CRED_ENV", secret)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == f"Bearer {secret}"
        return httpx.Response(200, json={"echo": secret, "value": "pg-ok"})

    try:
        with TestClient(create_app(settings=_settings())) as client:
            ctx = client.app.state.agent_platform
            ctx.extras["http_tool_transport"] = httpx.MockTransport(handler)
            for ver, url_tail in ((1, "/v1"), (2, "/v2")):
                resp = client.post(
                    "/api/v1/agent-tools",
                    json={
                        "tool_id": tool_id,
                        "spec": {
                            "method": "GET",
                            "url": f"https://pg-api.example.test{url_tail}",
                            "timeout_seconds": 5,
                            "credential_ref": "env:PG_CRED_ENV",
                            "input_schema": {"type": "object", "properties": {}, "required": []},
                        },
                    },
                )
                assert resp.status_code == 200 and resp.json()["version"] == ver
            assert client.get(f"/api/v1/agent-tools/{tool_id}?version=1").json()["spec"]["url"].endswith("/v1")
            versions = client.get(f"/api/v1/agent-tools/{tool_id}/versions").json()["versions"]
            assert [v["version"] for v in versions] == [2, 1]
            dump = _pg_json_dump("SELECT row_to_json(t)::text FROM tool_definitions t WHERE tool_id = %s", (tool_id,))
            assert secret not in dump and "env:PG_CRED_ENV" in dump

            tested = client.post(f"/api/v1/agent-tools/{tool_id}/test", json={"args": {}})
            assert tested.status_code == 200 and tested.json()["ok"] is True
            assert secret not in tested.text and "***" in tested.text

            draft_spec = _spec(agent_id, title="PG绑定持久化")
            draft_spec["tools"] = [{"tool_id": tool_id, "tool_version": 2}]
            draft = client.post("/api/v1/agents", json={"spec": draft_spec})
            assert draft.status_code == 200 and draft.json()["spec"]["tools"][0]["tool_version"] == 2
            bad = client.put(
                f"/api/v1/agents/{agent_id}/draft",
                json={"spec": {**draft_spec, "tools": [{"tool_id": tool_id, "tool_version": 99}]}, "expected_revision": 1},
            )
            assert bad.status_code == 422
            draft_dump = _pg_json_dump("SELECT row_to_json(t)::text FROM agent_drafts t WHERE agent_id = %s", (agent_id,))
            assert secret not in draft_dump
    finally:
        _pg_cleanup([tool_id], [], [agent_id])


def test_pg_skill_store_roundtrip_and_restart() -> None:
    from deepagents.backends import CompositeBackend, StoreBackend  # noqa: PLC0415
    from deepagents.middleware.skills import SkillsMiddleware  # noqa: PLC0415

    from workflow_platform.platform.store_paths import NS_SKILLS  # noqa: PLC0415

    skill_id = f"pg_skill_{uuid4().hex[:10]}"
    files_v1 = {
        "SKILL.md": "---\nname: pg-round-skill\ndescription: PG 持久化技能\n---\n\n# PG 版本一\n原始内容\n",
        "ref.md": "v1 参考\n",
    }
    files_v2 = {**files_v1, "SKILL.md": files_v1["SKILL.md"].replace("原始内容", "第二版内容")}
    try:
        with TestClient(create_app(settings=_settings())) as client1:
            s1 = client1.post("/api/v1/agent-skills", json={"skill_id": skill_id, "files": files_v1})
            assert s1.status_code == 200 and s1.json()["version"] == 1
            dup = client1.post("/api/v1/agent-skills", json={"skill_id": skill_id, "files": dict(reversed(list(files_v1.items())))})
            assert dup.json()["version"] == 1 and dup.json()["sha256"] == s1.json()["sha256"]
            s2 = client1.post("/api/v1/agent-skills", json={"skill_id": skill_id, "files": files_v2})
            assert s2.json()["version"] == 2
            assert client1.get(f"/api/v1/agent-skills/{skill_id}").json()["version"] == 2
            versions = client1.get(f"/api/v1/agent-skills/{skill_id}/versions").json()["versions"]
            assert [v["version"] for v in versions] == [2, 1]

            ctx1 = client1.app.state.agent_platform
            item = client1.portal.call(ctx1.store.aget, NS_SKILLS, f"/{skill_id}/v2/pg-round-skill/SKILL.md")
            assert item is not None and "第二版内容" in item.value["content"]

        with TestClient(create_app(settings=_settings())) as client2:
            ctx2 = client2.app.state.agent_platform
            assert client2.get(f"/api/v1/agent-skills/{skill_id}").json()["version"] == 2
            old = client2.get(f"/api/v1/agent-skills/{skill_id}?version=1").json()
            assert old["files"] == files_v1

            async def _verify_pg_store() -> None:
                raw = await ctx2.store.aget(NS_SKILLS, f"/{skill_id}/v2/pg-round-skill/SKILL.md")
                assert raw is not None and "第二版内容" in raw.value["content"]
                sb = StoreBackend(store=ctx2.store, namespace=lambda _rt: NS_SKILLS)
                cb = CompositeBackend(default=sb, routes={"/skills/": sb})
                read = await cb.aread(f"/skills/{skill_id}/v2/pg-round-skill/SKILL.md")
                assert read.error is None and read.file_data is not None and "第二版内容" in read.file_data["content"]
                mw = SkillsMiddleware(backend=cb, sources=[f"/skills/{skill_id}/v2/"])
                upd = await mw.abefore_agent({"messages": []}, cast("Any", None), {})  # type: ignore[arg-type]
                assert upd is not None and not upd.get("skills_load_errors")
                assert any(m["name"] == "pg-round-skill" and m["description"] == "PG 持久化技能" for m in upd["skills_metadata"])

            client2.portal.call(_verify_pg_store)
    finally:
        _pg_cleanup([], [skill_id], [])
        with psycopg.connect(DSN, connect_timeout=5) as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM store WHERE key LIKE %s", (f"/{skill_id}/%",))
            conn.commit()
