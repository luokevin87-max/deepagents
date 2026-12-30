"""Live Postgres smoke checks for platform Store ownership, atomic claims, and assistant projection."""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from deepagents.backends.utils import create_file_data
from fastapi.testclient import TestClient
from langgraph.store.postgres.aio import AsyncPostgresStore

from workflow_platform.platform.store_base import AgentDraftConflictError
from workflow_platform.platform.store_pg import PlatformStorePG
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


def _new_settings() -> PlatformSettings:
    return PlatformSettings(checkpointer_mode="postgres", database_url=DSN, single_instance_lock=False)


def _load_contract_helper():
    path = Path(__file__).resolve().parents[1] / "unit_tests" / "platform" / "test_store_contract.py"
    spec = importlib.util.spec_from_file_location("_store_contract_shared_smoke", path)
    if spec is None or spec.loader is None:
        msg = "无法加载共享存储契约测试函数"
        raise RuntimeError(msg)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        return module.exercise_atomic_resume_contract
    finally:
        sys.modules.pop(spec.name, None)


async def _clean_shared_rows(relational: PlatformStorePG) -> None:
    def _del(cur: psycopg.Cursor) -> None:
        threads = ("th_c", "th_dup", "th_s", "th_other", "th_reap")
        cur.execute("DELETE FROM agent_chat_events WHERE thread_id = ANY(%s)", (list(threads),))
        cur.execute("DELETE FROM agent_chat_runs WHERE thread_id = ANY(%s)", (list(threads),))
        cur.execute("DELETE FROM agent_approvals WHERE thread_id = ANY(%s)", (list(threads),))
        cur.execute("DELETE FROM agent_run_requests WHERE thread_id = ANY(%s)", (list(threads),))
        cur.execute("DELETE FROM agent_threads WHERE thread_id = ANY(%s)", (list(threads),))

    await relational._execute_tx(_del)


async def _verify_closed_semantics(dsn: str) -> None:
    standalone = PlatformStorePG(dsn)
    await standalone.init()
    await standalone.close()
    with pytest.raises(RuntimeError, match="已关闭"):
        await standalone.list_runtime_assistants()


@pytest.mark.skipif(not _PG_AVAILABLE, reason="需要可达的 workflow_t22 或 workflow_agent_* Postgres 测试库")
def test_agent_platform_smoke_live_pg_store_roundtrip() -> None:
    with TestClient(create_app(settings=_new_settings())) as client:
        ctx = client.app.state.agent_platform
        assert isinstance(ctx.store, AsyncPostgresStore)
        assert isinstance(ctx.relational, PlatformStorePG)
        assert ctx.relational is not None
        assert ctx.app.state.memory_bridge.store is ctx.scene_memory_store
        relational = ctx.relational
        namespace = ("agent_platform_smoke", uuid4().hex)
        key = "/probe.txt"
        agent_id = "smoke_" + uuid4().hex[:10]
        assistant_id = "asst-" + uuid4().hex[:8]
        helper = _load_contract_helper()

        async def _verify() -> None:
            try:
                await _clean_shared_rows(relational)
                await ctx.store.aput(namespace, key, create_file_data("hello-agent-platform"))
                item = await ctx.store.aget(namespace, key)
                assert item is not None and "hello-agent-platform" in str(item.value.get("content", ""))

                draft = await relational.create_draft(agent_id=agent_id, spec={"agent_id": agent_id, "model": "offline-demo"})
                assert draft["revision"] == 1
                loaded = await relational.get_draft(agent_id)
                assert loaded is not None and loaded["spec"] == draft["spec"] and loaded["spec_sha256"] == draft["spec_sha256"]
                saved = await relational.save_draft(agent_id=agent_id, spec={**draft["spec"], "title": "smoke"}, expected_revision=1)
                assert saved["revision"] == 2
                with pytest.raises(AgentDraftConflictError):
                    await relational.save_draft(agent_id=agent_id, spec=draft["spec"], expected_revision=1)

                await relational.upsert_runtime_assistant(
                    assistant_id=assistant_id,
                    graph_id="agent_factory",
                    config={"agent_id": agent_id, "agent_version": 1},
                )
                # Run the exact shared atomic contract helper against real PostgreSQL.
                await helper(relational)
                await _verify_closed_semantics(DSN)
            finally:
                await ctx.store.adelete(namespace, key)
                await _clean_shared_rows(relational)

        async def _cleanup() -> None:
            await relational.delete_draft(agent_id)
            await relational.delete_runtime_assistant(assistant_id)
            await _clean_shared_rows(relational)

        try:
            client.portal.call(_verify)
            resp = client.get("/api/v1/agent-runtime/assistants")
            assert resp.status_code == 200
            found = [row for row in resp.json()["assistants"] if row["assistant_id"] == assistant_id]
            assert len(found) == 1
            assert set(found[0]["config"]) == {"agent_id", "agent_version"}
        finally:
            client.portal.call(_cleanup)


def test_agent_e2e_smoke_assistants_and_docs() -> None:
    settings = _new_settings() if _PG_AVAILABLE else PlatformSettings()
    with TestClient(create_app(settings=settings)) as client:
        resp = client.get("/api/v1/agent-runtime/assistants")
        assert resp.status_code == 200
        payload = resp.json()
        assert isinstance(payload, dict) and "assistants" in payload and isinstance(payload["assistants"], list)
        docs = client.get("/docs")
        assert docs.status_code == 200 and "text/html" in docs.headers["content-type"] and len(docs.content) > 0
