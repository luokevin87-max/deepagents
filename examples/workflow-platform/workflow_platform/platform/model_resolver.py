"""OpenAI-compatible intranet model gateway resolution and deterministic offline demo model."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.utils.function_calling import convert_to_openai_tool
from langchain_openai import ChatOpenAI
from pydantic import ConfigDict, Field, SecretStr

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Mapping, Sequence

    from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
    from langchain_core.language_models.base import LanguageModelInput
    from langchain_core.messages import BaseMessage
    from langchain_core.runnables import Runnable
    from langchain_core.tools import BaseTool

OFFLINE_DEMO_MODEL_ID = "offline-demo"
OFFLINE_DEMO_MODEL_LABEL = "内置离线演示模型"
GATEWAY_CONNECTED_LABEL = "已连接网关"
GATEWAY_OFFLINE_LABEL = "未配置网关（当前使用内置离线演示模型）"  # noqa: RUF001 - exact UI contract label
_DEFAULT_GATEWAY_MODEL = "intranet-model"
_BUILTIN_TOOL_NAMES = frozenset({"write_file", "read_file", "edit_file", "ls", "glob", "grep", "write_todos", "task", "execute"})
_MEMORY_PATH_RE = re.compile(r"/memories/[A-Za-z0-9_.-]+\.md")
_JSON_OBJECT_RE = re.compile(r"\{[^{}]*\}")
_SLOW_TEXT = "这是一个慢速离线流式演示回复，用于验证断流重连、后台继续执行以及显式取消行为。" * 5  # noqa: RUF001 - user-facing text


class ModelResolutionError(ValueError):
    """Raised with a Chinese configuration guide when model gateway settings are incomplete."""


@dataclass(frozen=True)
class RuntimeGatewayConfig:
    """Store-backed model gateway settings configured from the frontend."""

    base_url: str
    api_key: str
    default_model: str = ""
    models: tuple[str, ...] = ()
    updated_at: str | None = None
    updated_by: str | None = None


class _RuntimeGatewayHolder:
    config: RuntimeGatewayConfig | None = None


_RUNTIME_GATEWAY = _RuntimeGatewayHolder()


def get_runtime_gateway_config() -> RuntimeGatewayConfig | None:
    """Return the active Store-backed gateway config, if any."""
    return _RUNTIME_GATEWAY.config


def set_runtime_gateway_config(config: RuntimeGatewayConfig | None) -> None:
    """Apply Store-backed gateway config; `None` falls back to environment variables and offline demo."""
    _RUNTIME_GATEWAY.config = config


def env_gateway_config(env: Mapping[str, str] | None = None) -> tuple[str, str, str]:
    """Read gateway base URL, API key, and default model strictly from environment variables."""
    source = os.environ if env is None else env
    base_url = (source.get("PLATFORM_OPENAI_BASE_URL") or source.get("OPENAI_BASE_URL") or "").strip()
    api_key = (source.get("PLATFORM_OPENAI_API_KEY") or source.get("OPENAI_API_KEY") or "").strip()
    default_model = (source.get("PLATFORM_MODEL_ID") or source.get("OPENAI_MODEL") or "").strip()
    return base_url, api_key, default_model


def _gateway_config(env: Mapping[str, str] | None) -> tuple[str, str, str]:
    if env is None and _RUNTIME_GATEWAY.config is not None:
        runtime = _RUNTIME_GATEWAY.config
        if runtime.base_url and runtime.api_key:
            return runtime.base_url, runtime.api_key, runtime.default_model
    return env_gateway_config(env)


def _gateway_model_ids(env: Mapping[str, str] | None, default_model: str) -> list[str]:
    candidates: list[str] = [default_model]
    if env is None and _RUNTIME_GATEWAY.config is not None:
        candidates.extend(_RUNTIME_GATEWAY.config.models)
    cleaned = [item.strip().removeprefix("openai:").strip() for item in candidates if item and item.strip()]
    if not cleaned:
        cleaned = [_DEFAULT_GATEWAY_MODEL]
    ids: list[str] = []
    for model_id in cleaned:
        if model_id and model_id != OFFLINE_DEMO_MODEL_ID and model_id not in ids:
            ids.append(model_id)
    return ids


def _content_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(str(block["text"]))
        return "".join(parts)
    return str(content or "")


def _tool_names_and_schemas(bound_tools: list[dict[str, Any]]) -> tuple[set[str], dict[str, dict[str, Any]]]:
    names: set[str] = set()
    schemas: dict[str, dict[str, Any]] = {}
    for item in bound_tools:
        raw_fn: Any = item.get("function")
        fn: dict[str, Any] = raw_fn if isinstance(raw_fn, dict) else item
        name = fn.get("name") if isinstance(fn, dict) else None
        if isinstance(name, str) and name:
            names.add(name)
            params = fn.get("parameters")
            schemas[name] = params if isinstance(params, dict) else {}
    return names, schemas


def _sample_value(prop: dict[str, Any], key: str) -> object:
    kind = prop.get("type")
    if kind == "string":
        return "HT-DEMO-1" if "contract" in key else "BX-DEMO-1" if "expense" in key else f"{key}_demo"
    if kind in ("number", "integer"):
        return 5000 if kind == "number" else 100
    if kind == "boolean":
        return True
    if kind == "array":
        return []
    if kind == "object":
        return {}
    return "demo"


def _args_for_tool(tool_name: str, schema: dict[str, Any], text: str) -> dict[str, Any]:
    for raw in _JSON_OBJECT_RE.findall(text):
        try:
            parsed = json.loads(raw)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    if tool_name == "contract_risk_check":
        return {"contract_no": "HT-DEMO-1", "amount": 5000}
    if tool_name == "expense_policy_check":
        return {"expense_no": "BX-DEMO-1", "amount": 800}
    raw_props: Any = schema.get("properties")
    props: dict[str, Any] = raw_props if isinstance(raw_props, dict) else {}
    raw_required: Any = schema.get("required")
    required: list[Any] = raw_required if isinstance(raw_required, list) else list(props)[:2]
    return {str(key): _sample_value(props.get(str(key), {}), str(key)) for key in required if str(key) in props}


_TASK_MEMBER_RE = re.compile(r"-\s+([a-z][a-z0-9_-]*)\s*:")


def _task_member_names(bound_tools: list[dict[str, Any]]) -> list[str]:
    """Parse team member routing names listed in the bound `task` tool description."""
    for item in bound_tools:
        raw_fn: Any = item.get("function")
        fn: dict[str, Any] = raw_fn if isinstance(raw_fn, dict) else item
        if not isinstance(fn, dict) or fn.get("name") != "task":
            continue
        desc = fn.get("description")
        if not isinstance(desc, str):
            continue
        names: list[str] = []
        for match in _TASK_MEMBER_RE.finditer(desc):
            name = match.group(1)
            if name != "general-purpose" and name not in names:
                names.append(name)
        if names:
            return names
    return []


def _choose_tool(text: str, names: set[str]) -> str | None:
    mentioned = sorted(name for name in names if name in text and name not in _BUILTIN_TOOL_NAMES)
    if mentioned:
        return mentioned[0]
    custom_names = sorted(name for name in names if name not in _BUILTIN_TOOL_NAMES)
    if custom_names:
        return custom_names[0]
    candidates = sorted(names - {"write_todos", "write_file", "read_file"})
    return candidates[0] if candidates else None


def _memory_call(text: str) -> dict[str, Any]:
    path_match = _MEMORY_PATH_RE.search(text)
    path = path_match.group(0) if path_match else "/memories/AGENTS.md"
    cleaned = re.sub(r"^(?:请)?(?:帮我)?(?:记住|写入记忆)\s*[:：]?", "", text.strip())  # noqa: RUF001
    cleaned = cleaned.replace(path, "").strip() or text.strip()
    return {"file_path": path, "content": f"- {cleaned}\n"}


def _tool_call_id(messages: list[BaseMessage], suffix: str) -> str:
    digest = hashlib.sha256(f"{len(messages)}:{suffix}".encode()).hexdigest()[:8]
    return f"call_{len(messages)}_{digest}"


class OfflineDemoChatModel(BaseChatModel):
    """Deterministic offline chat model supporting streaming, tools, and memory writes."""

    model_config = ConfigDict(extra="ignore")

    bound_tools: list[dict[str, Any]] = Field(default_factory=list)
    chunk_delay: float = 0.01
    model_name: str = "offline-demo"

    @property
    def _llm_type(self) -> str:
        """Return the LangChain model type identifier."""
        return OFFLINE_DEMO_MODEL_ID

    def bind_tools(
        self,
        tools: Sequence[dict[str, Any] | type | BaseTool | Callable[..., Any]],
        *,
        tool_choice: str | None = None,
        **kwargs: Any,
    ) -> Runnable[LanguageModelInput, AIMessage]:
        """Bind OpenAI-format tool definitions into a copied model instance."""
        _ = (tool_choice, kwargs)
        merged: dict[str, dict[str, Any]] = {}
        for item in [*self.bound_tools, *(convert_to_openai_tool(t) for t in tools)]:
            fn = item.get("function") if isinstance(item.get("function"), dict) else item
            name = fn.get("name") if isinstance(fn, dict) else None
            if isinstance(name, str) and name:
                merged[name] = item if "function" in item else {"type": "function", "function": fn}
        return self.model_copy(update={"bound_tools": list(merged.values())})

    def _decide(self, messages: list[BaseMessage]) -> tuple[str, list[dict[str, Any]]]:
        last = messages[-1] if messages else None
        if isinstance(last, ToolMessage):
            if last.name == "write_todos":
                return "计划已生成并写入待办清单。", []
            summary = _content_text(last.content)[:300]
            return f"工具 {last.name or 'tool'} 执行完成。结果摘要：{summary}", []  # noqa: RUF001 - UI text
        text = self._last_human_text(messages)
        names, schemas = _tool_names_and_schemas(self.bound_tools)
        if ("制定计划" in text or "生成计划" in text) and "write_todos" in names:
            cid = _tool_call_id(messages, "write_todos")
            todos = [
                {"content": "梳理用户目标与约束", "status": "completed"},
                {"content": "调用工具或检索记忆完成核验", "status": "in_progress"},
                {"content": "汇总结果并给出结论", "status": "pending"},
            ]
            return "先制定执行计划。", [{"name": "write_todos", "args": {"todos": todos}, "id": cid}]
        return self._human_decision(text, names, schemas, messages)

    def _human_decision(
        self,
        text: str,
        names: set[str],
        schemas: dict[str, dict[str, Any]],
        messages: list[BaseMessage],
    ) -> tuple[str, list[dict[str, Any]]]:
        if ("记住" in text or "写入记忆" in text) and "write_file" in names:
            cid = _tool_call_id(messages, "write_file")
            return "正在将这条信息写入你的个人记忆文件。", [{"name": "write_file", "args": _memory_call(text), "id": cid}]
        if any(word in text for word in ("委派", "派单", "团队任务")):
            members = _task_member_names(self.bound_tools)
            if members:
                calls = [
                    {
                        "name": "task",
                        "args": {"subagent_type": member, "description": text},
                        "id": _tool_call_id(messages, f"task:{member}"),
                    }
                    for member in members
                ]
                return f"正在将任务委派给团队成员: {', '.join(members)}。", calls
        if any(word in text for word in ("调用工具", "测试工具", "使用工具")):
            chosen = _choose_tool(text, names)
            if chosen:
                args = _args_for_tool(chosen, schemas.get(chosen, {}), text)
                cid = _tool_call_id(messages, chosen)
                return f"正在调用工具 {chosen}。", [{"name": chosen, "args": args, "id": cid}]
        if "慢速" in text:
            return _SLOW_TEXT, []
        reply = f"【内置离线演示模型】已收到：{text}。当前使用确定性离线回复，支持工具调用与记忆读写演示。"  # noqa: RUF001
        if "较长" in text or "长文" in text:
            reply += "持续流式输出用于验证客户端断开后后台运行仍然继续执行并落库完整事件。"
        return reply, []

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        """Generate one complete non-streaming response."""
        _ = (stop, run_manager, kwargs)
        text, tool_calls = self._decide(messages)
        usage = {"input_tokens": 20, "output_tokens": max(12, len(text) // 2), "total_tokens": 20 + max(12, len(text) // 2)}
        msg = AIMessage(content=text, tool_calls=tool_calls, usage_metadata=usage, id=f"msg-{uuid4().hex}")
        return ChatResult(generations=[ChatGeneration(message=msg)])

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        """Yield deterministic small chunks with usage metadata on the final chunk."""
        _ = (stop, run_manager, kwargs)
        text, tool_calls = self._decide(messages)
        message_id = f"msg-{uuid4().hex}"
        delay = 0.2 if "慢速" in self._last_human_text(messages) else self.chunk_delay
        pieces = [text[i : i + 6] for i in range(0, len(text), 6)] or [""]
        in_tokens = 20
        out_tokens = max(12, len(text) // 2)
        for idx, piece in enumerate(pieces):
            is_last = idx == len(pieces) - 1
            chunk = AIMessageChunk(
                content=piece,
                id=message_id,
                tool_calls=tool_calls if is_last else [],
                usage_metadata=(
                    {"input_tokens": in_tokens, "output_tokens": out_tokens, "total_tokens": in_tokens + out_tokens} if is_last else None
                ),
            )
            yield ChatGenerationChunk(message=chunk)
            if self.chunk_delay > 0:
                await asyncio.sleep(delay)

    @staticmethod
    def _last_human_text(messages: list[BaseMessage]) -> str:
        for msg in reversed(messages):
            if isinstance(msg, HumanMessage):
                return _content_text(msg.content)
        return ""


def resolve_chat_model(
    model: str,
    *,
    env: Mapping[str, str] | None = None,
    model_factory: Callable[[str], BaseChatModel | None] | None = None,
) -> BaseChatModel:
    """Resolve a model ID to a non-None `BaseChatModel` using the intranet gateway or offline demo."""
    if model_factory is not None:
        custom = model_factory(model)
        if custom is not None:
            return custom
    model_id = (model or "").strip()
    if model_id == OFFLINE_DEMO_MODEL_ID:
        return OfflineDemoChatModel()
    real_model_id = model_id.removeprefix("openai:").strip()
    base_url, api_key, _default_model = _gateway_config(env)
    if base_url and api_key:
        return ChatOpenAI(
            model=real_model_id,
            base_url=base_url,
            api_key=SecretStr(api_key),
            temperature=0,
            max_retries=1,
            timeout=60,
        )
    msg = (
        "未完整配置内网模型网关环境变量 OPENAI_BASE_URL (或 PLATFORM_OPENAI_BASE_URL) 与 "
        "OPENAI_API_KEY (或 PLATFORM_OPENAI_API_KEY); 请补齐网关地址与密钥, 或改用 "
        "offline-demo 内置离线演示模型。"
    )
    raise ModelResolutionError(msg)


def model_options_payload(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Return the model dropdown options and gateway badge label without secrets."""
    base_url, api_key, default_model = _gateway_config(env)
    configured = bool(base_url and api_key)
    models: list[dict[str, Any]] = [
        {
            "id": OFFLINE_DEMO_MODEL_ID,
            "label": f"{OFFLINE_DEMO_MODEL_LABEL}（{OFFLINE_DEMO_MODEL_ID}）",  # noqa: RUF001 - exact UI label
            "kind": "offline",
            "badge": OFFLINE_DEMO_MODEL_LABEL,
        }
    ]
    if configured:
        models.extend(
            {
                "id": model_id,
                "label": f"{model_id}（{GATEWAY_CONNECTED_LABEL}）",  # noqa: RUF001 - exact UI label
                "kind": "gateway",
                "badge": GATEWAY_CONNECTED_LABEL,
            }
            for model_id in _gateway_model_ids(env, default_model)
        )
    return {
        "models": models,
        "gateway_configured": configured,
        "default_model": OFFLINE_DEMO_MODEL_ID,
        "gateway_label": GATEWAY_CONNECTED_LABEL if configured else GATEWAY_OFFLINE_LABEL,
    }


def model_gateway_status(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Return non-sensitive gateway connection status and default model display name."""
    base_url, api_key, default_model = _gateway_config(env)
    configured = bool(base_url and api_key)
    return {
        "configured": configured,
        "mode": "gateway" if configured else "offline-demo",
        "label": GATEWAY_CONNECTED_LABEL if configured else OFFLINE_DEMO_MODEL_LABEL,
        "default_model": (default_model or _DEFAULT_GATEWAY_MODEL) if configured else OFFLINE_DEMO_MODEL_ID,
    }
