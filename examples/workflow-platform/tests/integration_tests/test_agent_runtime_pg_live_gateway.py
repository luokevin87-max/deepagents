"""Live Postgres persistence tests for frontend-managed model gateway settings."""

from __future__ import annotations

import asyncio
import json
import os

import psycopg
import pytest
from fastapi.testclient import TestClient
from langgraph.store.postgres.aio import AsyncPostgresStore

from workflow_platform.platform.model_gateway_settings import KEY_MODEL_GATEWAY, NS_SETTINGS
from workflow_platform.platform.model_resolver import set_runtime_gateway_config
from workflow_platform.server.app import PlatformSettings, create_app

DSN = os.environ.get("WORKFLOW_PLATFORM_TEST_PG_DSN", "")
SECRET = "pg-gateway-secret-0123456789abcdef"  # noqa: S105 - synthetic test key
_ENV_KEYS = (
    "PLATFORM_OPENAI_BASE_URL",
    "OPENAI_BASE_URL",
    "PLATFORM_OPENAI_API_KEY",
    "OPENAI_API_KEY",
    "PLATFORM_MODEL_ID",
    "OPENAI_MODEL",
)
_CONFIG_URL = "/api/v1/agent-runtime/model-gateway/config"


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


async def _cleanup_store() -> None:
    async with AsyncPostgresStore.from_conn_string(DSN) as store:
        items = await store.asearch(NS_SETTINGS, limit=100)
        for item in items:
            if item.key == KEY_MODEL_GATEWAY:
                await store.adelete(NS_SETTINGS, item.key)


def test_gateway_config_persists_across_app_instances_and_clears(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    asyncio.run(_cleanup_store())
    set_runtime_gateway_config(None)
    try:
        with TestClient(create_app(settings=_settings())) as client:
            saved = client.put(
                _CONFIG_URL,
                json={
                    "base_url": "https://pg-gw.internal/v1",
                    "api_key": SECRET,
                    "default_model": "pg-model",
                    "models": ["pg-model", "pg-extra"],
                },
            )
            assert saved.status_code == 200, saved.text
            assert SECRET not in saved.text
            assert saved.json()["api_key_masked"] == "****cdef"

        # Simulate a process restart: drop the in-memory cache and open a fresh app instance.
        set_runtime_gateway_config(None)
        with TestClient(create_app(settings=_settings())) as restarted:
            config = restarted.get(_CONFIG_URL).json()
            assert config["source"] == "store" and config["stored"] is True
            assert config["base_url"] == "https://pg-gw.internal/v1"
            assert config["default_model"] == "pg-model" and config["models"] == ["pg-model", "pg-extra"]
            assert config["has_api_key"] is True and config["api_key_masked"] == "****cdef"
            assert SECRET not in json.dumps(config, ensure_ascii=False)
            models = restarted.get("/api/v1/agent-runtime/models").json()
            assert models["gateway_configured"] is True
            assert [item["id"] for item in models["models"]] == ["offline-demo", "pg-model", "pg-extra"]
            status = restarted.get("/api/v1/agent-runtime/model-gateway/status").json()
            assert status["configured"] is True and status["default_model"] == "pg-model"

            with psycopg.connect(DSN) as conn:
                row = conn.execute(
                    "SELECT count(*) FROM store WHERE prefix = %s AND key = %s",
                    ("agent_platform.settings", KEY_MODEL_GATEWAY),
                ).fetchone()
            assert row is not None and int(row[0]) == 1

            cleared = restarted.delete(_CONFIG_URL)
            assert cleared.status_code == 200, cleared.text
            assert cleared.json()["stored"] is False and cleared.json()["source"] == "none"

        set_runtime_gateway_config(None)
        with TestClient(create_app(settings=_settings())) as after_clear:
            final = after_clear.get(_CONFIG_URL).json()
            assert final["source"] == "none" and final["stored"] is False
            assert final["effective"]["configured"] is False
    finally:
        asyncio.run(_cleanup_store())
        set_runtime_gateway_config(None)
