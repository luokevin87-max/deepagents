"""Frontend model gateway settings: defaults, persistence, masking, RBAC, audit, and test endpoint."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient
from langchain_openai import ChatOpenAI

from workflow_platform.platform.model_resolver import (
    OFFLINE_DEMO_MODEL_ID,
    get_runtime_gateway_config,
    resolve_chat_model,
    set_runtime_gateway_config,
)
from workflow_platform.server.app import create_app

if TYPE_CHECKING:
    from collections.abc import Iterator

SECRET_KEY = "gw-secret-key-value-abcdef123456"  # noqa: S105 - synthetic test key
_ENV_KEYS = (
    "PLATFORM_OPENAI_BASE_URL",
    "OPENAI_BASE_URL",
    "PLATFORM_OPENAI_API_KEY",
    "OPENAI_API_KEY",
    "PLATFORM_MODEL_ID",
    "OPENAI_MODEL",
)
_CONFIG_URL = "/api/v1/agent-runtime/model-gateway/config"


@pytest.fixture(autouse=True)
def _clean_gateway_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    set_runtime_gateway_config(None)
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    yield
    set_runtime_gateway_config(None)


def test_gateway_config_defaults_to_offline_demo() -> None:
    with TestClient(create_app()) as client:
        resp = client.get(_CONFIG_URL)
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["source"] == "none" and data["stored"] is False
        assert data["has_api_key"] is False and data["api_key_masked"] == ""
        assert data["effective"] == {
            "configured": False,
            "mode": "offline-demo",
            "label": "内置离线演示模型",
            "default_model": OFFLINE_DEMO_MODEL_ID,
        }
        assert data["can_manage"] is True
        assert client.get("/api/v1/agent-runtime/model-gateway/status").json()["configured"] is False
        models = client.get("/api/v1/agent-runtime/models").json()
        assert [item["id"] for item in models["models"]] == [OFFLINE_DEMO_MODEL_ID]


def test_gateway_config_save_masks_key_and_takes_effect_immediately() -> None:
    with TestClient(create_app()) as client:
        put = client.put(
            _CONFIG_URL,
            json={
                "base_url": "https://gw.internal/v1/",
                "api_key": SECRET_KEY,
                "default_model": "qwen-72b",
                "models": ["deepseek-r1", "qwen-72b"],
            },
        )
        assert put.status_code == 200, put.text
        data = put.json()
        assert data["source"] == "store" and data["stored"] is True
        assert data["base_url"] == "https://gw.internal/v1"
        assert data["default_model"] == "qwen-72b"
        assert data["models"] == ["qwen-72b", "deepseek-r1"]
        assert data["has_api_key"] is True and data["api_key_masked"] == "****3456"
        assert SECRET_KEY not in put.text
        assert data["effective"] == {
            "configured": True,
            "mode": "gateway",
            "label": "已连接网关",
            "default_model": "qwen-72b",
        }

        status = client.get("/api/v1/agent-runtime/model-gateway/status").json()
        assert status["configured"] is True and status["default_model"] == "qwen-72b"
        models = client.get("/api/v1/agent-runtime/models").json()
        assert models["gateway_configured"] is True
        assert [item["id"] for item in models["models"]] == [OFFLINE_DEMO_MODEL_ID, "qwen-72b", "deepseek-r1"]
        assert SECRET_KEY not in json.dumps(models, ensure_ascii=False)

        config = client.get(_CONFIG_URL).json()
        assert config["source"] == "store" and config["api_key_masked"] == "****3456"
        assert SECRET_KEY not in json.dumps(config, ensure_ascii=False)

        runtime = get_runtime_gateway_config()
        assert runtime is not None and runtime.api_key == SECRET_KEY
        model = resolve_chat_model("deepseek-r1")
        assert isinstance(model, ChatOpenAI)
        assert model.model_name == "deepseek-r1"
        assert str(model.openai_api_base).rstrip("/") == "https://gw.internal/v1"


def test_gateway_config_put_keeps_saved_key_when_blank_and_validates_fields() -> None:
    with TestClient(create_app()) as client:
        first = client.put(
            _CONFIG_URL,
            json={"base_url": "https://gw.internal/v1", "api_key": SECRET_KEY, "default_model": "m1"},
        )
        assert first.status_code == 200, first.text
        second = client.put(
            _CONFIG_URL,
            json={"base_url": "https://gw2.internal/v1", "api_key": "", "default_model": "m2"},
        )
        assert second.status_code == 200, second.text
        runtime = get_runtime_gateway_config()
        assert runtime is not None and runtime.api_key == SECRET_KEY and runtime.base_url == "https://gw2.internal/v1"

        bad_cases = [
            ({"base_url": "ftp://gw/v1", "api_key": "x"}, 422, "http://"),
            ({"base_url": "http://user:pass@gw/v1", "api_key": "x"}, 422, "用户名或密码"),
            ({"base_url": "https://gw/v1", "api_key": "x", "default_model": OFFLINE_DEMO_MODEL_ID}, 422, OFFLINE_DEMO_MODEL_ID),
            ({"base_url": "", "api_key": "x"}, 422, "网关地址"),
            ({"base_url": "https://gw/v1", "api_key": 123}, 422, "api_key"),
        ]
        for payload, expected_status, expected_text in bad_cases:
            resp = client.put(_CONFIG_URL, json=payload)
            assert resp.status_code == expected_status, (payload, resp.text)
            assert expected_text in resp.text

        assert client.delete(_CONFIG_URL).status_code == 200
        missing_key = client.put(_CONFIG_URL, json={"base_url": "https://gw/v1"})
        assert missing_key.status_code == 422 and "API Key" in missing_key.text


def test_gateway_config_write_requires_admin_role() -> None:
    with TestClient(create_app()) as client:
        payload = {"base_url": "https://gw/v1", "api_key": "key-123456"}
        for role in ("viewer", "editor", "publisher"):
            headers = {"X-User-Id": f"u_{role}", "X-User-Role": role}
            denied = client.put(_CONFIG_URL, json=payload, headers=headers)
            assert denied.status_code == 403, (role, denied.text)
            assert client.delete(_CONFIG_URL, headers=headers).status_code == 403
            assert client.post("/api/v1/agent-runtime/model-gateway/test", json={}, headers=headers).status_code == 403
        editor_view = client.get(_CONFIG_URL, headers={"X-User-Id": "u_editor", "X-User-Role": "editor"}).json()
        assert editor_view["can_manage"] is False

        admin_headers = {"X-User-Id": "u_admin", "X-User-Role": "admin"}
        allowed = client.put(_CONFIG_URL, json=payload, headers=admin_headers)
        assert allowed.status_code == 200, allowed.text
        assert allowed.json()["can_manage"] is True


def test_gateway_config_delete_falls_back_to_env_then_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PLATFORM_OPENAI_BASE_URL", "https://env-gw.internal/v1")
    monkeypatch.setenv("PLATFORM_OPENAI_API_KEY", "env-secret-9876")
    monkeypatch.setenv("PLATFORM_MODEL_ID", "env-model")
    with TestClient(create_app()) as client:
        env_view = client.get(_CONFIG_URL).json()
        assert env_view["source"] == "env" and env_view["env_configured"] is True
        assert env_view["base_url"] == "https://env-gw.internal/v1"
        assert env_view["has_api_key"] is True and env_view["api_key_masked"] == "已由环境变量提供"
        assert "env-secret-9876" not in json.dumps(env_view, ensure_ascii=False)
        assert env_view["effective"]["configured"] is True and env_view["effective"]["default_model"] == "env-model"

        saved = client.put(
            _CONFIG_URL,
            json={"base_url": "https://page-gw/v1", "api_key": "page-secret-1234", "default_model": "page-model"},
        ).json()
        assert saved["source"] == "store" and saved["effective"]["default_model"] == "page-model"

        reset = client.delete(_CONFIG_URL).json()
        assert reset["source"] == "env" and reset["stored"] is False
        assert reset["effective"]["default_model"] == "env-model"

        monkeypatch.delenv("PLATFORM_OPENAI_BASE_URL")
        monkeypatch.delenv("PLATFORM_OPENAI_API_KEY")
        monkeypatch.delenv("PLATFORM_MODEL_ID")
        offline = client.get("/api/v1/agent-runtime/model-gateway/status").json()
        assert offline["configured"] is False and offline["mode"] == "offline-demo"


def test_gateway_config_audit_never_records_api_key() -> None:
    with TestClient(create_app()) as client:
        resp = client.put(
            _CONFIG_URL,
            json={"base_url": "https://gw/v1", "api_key": SECRET_KEY, "default_model": "m1"},
            headers={"X-Request-ID": "req-gw-1"},
        )
        assert resp.status_code == 200, resp.text
        events = client.get("/api/v1/audit-events", params={"action": "model_gateway.configure"}).json()["events"]
        assert events, "expected audit event for gateway configure"
        serialized = json.dumps(events, ensure_ascii=False)
        assert SECRET_KEY not in serialized and "api_key" not in serialized
        assert events[0]["target_id"] == "model_gateway" and events[0]["detail"]["http_status"] == 200

        assert client.delete(_CONFIG_URL).status_code == 200
        reset_events = client.get("/api/v1/audit-events", params={"action": "model_gateway.reset"}).json()["events"]
        assert reset_events and "api_key" not in json.dumps(reset_events, ensure_ascii=False)


def test_gateway_connection_test_reports_failure_without_leaking_secret() -> None:
    with TestClient(create_app()) as client:
        saved = client.put(
            _CONFIG_URL,
            json={"base_url": "http://127.0.0.1:9/v1", "api_key": SECRET_KEY, "default_model": "m-test"},
        )
        assert saved.status_code == 200, saved.text
        result = client.post("/api/v1/agent-runtime/model-gateway/test", json={})
        assert result.status_code == 200, result.text
        data = result.json()
        assert data["ok"] is False and data["model"] == "m-test"
        assert "连接失败" in data["message"]
        assert SECRET_KEY not in json.dumps(data, ensure_ascii=False)
