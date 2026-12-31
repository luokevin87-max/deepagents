"""Persistence, validation, and view helpers for frontend-configured model gateway settings."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from workflow_platform.platform.model_resolver import (
    OFFLINE_DEMO_MODEL_ID,
    RuntimeGatewayConfig,
    env_gateway_config,
    get_runtime_gateway_config,
    model_gateway_status,
    set_runtime_gateway_config,
)

if TYPE_CHECKING:
    from workflow_platform.platform.bootstrap import AgentPlatformContext

NS_SETTINGS = ("agent_platform", "settings")
KEY_MODEL_GATEWAY = "model_gateway"
_MAX_MODELS = 32
_MAX_MODEL_ID_LEN = 120
_CONTROL_CHAR_MAX = 32
_MASK_VISIBLE_CHARS = 4


class GatewayConfigError(ValueError):
    """Raised with a Chinese validation message for invalid gateway settings."""


def normalize_base_url(raw: str) -> str:
    """Validate an OpenAI-compatible gateway base URL and strip trailing slashes."""
    text = raw.strip()
    if not text:
        msg = "请填写网关地址 base_url (OpenAI 兼容地址, 例如 https://your-gateway/v1)"
        raise GatewayConfigError(msg)
    if any(ch.isspace() or ord(ch) < _CONTROL_CHAR_MAX for ch in text):
        msg = "网关地址不能包含空白或控制字符"
        raise GatewayConfigError(msg)
    parts = urlsplit(text)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        msg = "网关地址必须是 http:// 或 https:// 开头的合法 URL"
        raise GatewayConfigError(msg)
    if parts.username or parts.password:
        msg = "网关地址不能包含用户名或密码, 请将密钥填写在 API Key 字段"
        raise GatewayConfigError(msg)
    return text.rstrip("/")


def normalize_model_ids(default_model: str, models: list[str]) -> tuple[str, list[str]]:
    """Normalize default model and extra gateway model IDs into one deduplicated ordered list."""
    cleaned: list[str] = []
    for raw in [default_model, *models]:
        item = raw.strip()
        if not item:
            continue
        if len(item) > _MAX_MODEL_ID_LEN or any(ch.isspace() or ord(ch) < _CONTROL_CHAR_MAX for ch in item):
            msg = f"模型 ID 不合法: {item[:40]}"
            raise GatewayConfigError(msg)
        if item == OFFLINE_DEMO_MODEL_ID:
            msg = "offline-demo 为内置离线模型, 无需作为网关模型配置"
            raise GatewayConfigError(msg)
        if item not in cleaned:
            cleaned.append(item)
    if len(cleaned) > _MAX_MODELS:
        msg = f"模型 ID 数量不能超过 {_MAX_MODELS} 个"
        raise GatewayConfigError(msg)
    if not cleaned:
        return "", []
    return cleaned[0], cleaned


def mask_api_key(api_key: str) -> str:
    """Return a masked display value that never reveals more than the last four characters."""
    text = api_key.strip()
    if not text:
        return ""
    if len(text) <= _MASK_VISIBLE_CHARS:
        return "****"
    return f"****{text[-_MASK_VISIBLE_CHARS:]}"


def _parse_stored_config(raw: object) -> RuntimeGatewayConfig | None:
    if not isinstance(raw, dict):
        return None
    base_url = str(raw.get("base_url") or "").strip()
    api_key = str(raw.get("api_key") or "").strip()
    if not base_url or not api_key:
        return None
    default_model = str(raw.get("default_model") or "").strip()
    models: list[str] = []
    raw_models = raw.get("models")
    if isinstance(raw_models, list):
        for item in raw_models:
            if isinstance(item, str) and item.strip() and item.strip() not in models:
                models.append(item.strip())
    if default_model and default_model not in models:
        models.insert(0, default_model)
    if not default_model and models:
        default_model = models[0]
    updated_at = raw.get("updated_at")
    updated_by = raw.get("updated_by")
    return RuntimeGatewayConfig(
        base_url=base_url,
        api_key=api_key,
        default_model=default_model,
        models=tuple(models),
        updated_at=updated_at if isinstance(updated_at, str) else None,
        updated_by=updated_by if isinstance(updated_by, str) else None,
    )


async def load_runtime_gateway_config(ctx: AgentPlatformContext) -> RuntimeGatewayConfig | None:
    """Read persisted gateway settings from Store and apply them to the runtime cache."""
    try:
        item = await ctx.store.aget(NS_SETTINGS, KEY_MODEL_GATEWAY)
    except Exception:  # noqa: BLE001 - store read failure keeps the env/offline fallback
        return get_runtime_gateway_config()
    config = _parse_stored_config(item.value if item is not None else None)
    set_runtime_gateway_config(config)
    return config


async def save_runtime_gateway_config(
    ctx: AgentPlatformContext,
    *,
    base_url: str,
    api_key: str,
    default_model: str,
    models: list[str],
    updated_by: str,
) -> RuntimeGatewayConfig:
    """Persist gateway settings to Store and apply them immediately to the runtime cache."""
    updated_at = datetime.now(UTC).isoformat()
    value: dict[str, Any] = {
        "base_url": base_url,
        "api_key": api_key,
        "default_model": default_model,
        "models": models,
        "updated_at": updated_at,
        "updated_by": updated_by,
    }
    await ctx.store.aput(NS_SETTINGS, KEY_MODEL_GATEWAY, value)
    config = RuntimeGatewayConfig(
        base_url=base_url,
        api_key=api_key,
        default_model=default_model,
        models=tuple(models),
        updated_at=updated_at,
        updated_by=updated_by,
    )
    set_runtime_gateway_config(config)
    return config


async def clear_runtime_gateway_config(ctx: AgentPlatformContext) -> None:
    """Delete Store-backed gateway settings so env/offline fallback applies immediately."""
    await ctx.store.adelete(NS_SETTINGS, KEY_MODEL_GATEWAY)
    set_runtime_gateway_config(None)


def gateway_config_view(stored: RuntimeGatewayConfig | None, *, can_manage: bool) -> dict[str, Any]:
    """Build the non-sensitive settings payload for the frontend configuration page."""
    env_base, env_key, env_default = env_gateway_config()
    env_configured = bool(env_base and env_key)
    if stored is not None:
        source = "store"
        base_url = stored.base_url
        default_model = stored.default_model
        models = list(stored.models)
        has_api_key = bool(stored.api_key)
        api_key_masked = mask_api_key(stored.api_key)
    else:
        source = "env" if env_configured else "none"
        base_url = env_base
        default_model = env_default
        models = [env_default] if env_default else []
        has_api_key = bool(env_key)
        api_key_masked = "已由环境变量提供" if env_key else ""
    return {
        "source": source,
        "stored": stored is not None,
        "env_configured": env_configured,
        "base_url": base_url,
        "default_model": default_model,
        "models": models,
        "has_api_key": has_api_key,
        "api_key_masked": api_key_masked,
        "updated_at": stored.updated_at if stored is not None else None,
        "updated_by": stored.updated_by if stored is not None else None,
        "effective": model_gateway_status(),
        "can_manage": can_manage,
    }
