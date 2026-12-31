"""Model gateway resolution and offline demo model contract tests."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessageChunk, HumanMessage, ToolMessage
from langchain_openai import ChatOpenAI
from pydantic import SecretStr

from workflow_platform.platform.model_resolver import (
    OFFLINE_DEMO_MODEL_ID,
    ModelResolutionError,
    OfflineDemoChatModel,
    model_gateway_status,
    model_options_payload,
    resolve_chat_model,
)

SECRET_VALUE = "gateway-super-secret-value-123"  # noqa: S105 - synthetic test marker


def test_gateway_env_priority_and_secretstr_no_leak() -> None:
    env = {
        "PLATFORM_OPENAI_BASE_URL": "https://primary-gw.internal/v1",
        "OPENAI_BASE_URL": "https://secondary-gw.internal/v1",
        "PLATFORM_OPENAI_API_KEY": SECRET_VALUE,
        "OPENAI_API_KEY": "other-secret-key-999",
        "PLATFORM_MODEL_ID": "qwen-internal-72b",
    }
    model = resolve_chat_model("openai:deepseek-r1-70b", env=env)
    assert isinstance(model, ChatOpenAI)
    assert str(model.openai_api_base).rstrip("/") == "https://primary-gw.internal/v1"
    assert model.model_name == "deepseek-r1-70b"
    assert isinstance(model.openai_api_key, SecretStr)
    assert model.openai_api_key.get_secret_value() == SECRET_VALUE
    assert SECRET_VALUE not in str(model) and SECRET_VALUE not in repr(model)
    opts = model_options_payload(env)
    assert opts["gateway_configured"] is True and "已连接网关" in opts["gateway_label"]
    assert any(item["kind"] == "gateway" and item["id"] == "qwen-internal-72b" for item in opts["models"])
    assert SECRET_VALUE not in repr(opts)
    status = model_gateway_status(env)
    assert status["configured"] is True and status["mode"] == "gateway" and status["default_model"] == "qwen-internal-72b"
    assert SECRET_VALUE not in repr(status)


def test_offline_demo_and_missing_gateway_error_and_factory() -> None:
    m = resolve_chat_model(" offline-demo ", env={})
    assert isinstance(m, OfflineDemoChatModel) and m._llm_type == OFFLINE_DEMO_MODEL_ID
    with pytest.raises(ModelResolutionError, match=r"OPENAI_BASE_URL.*offline-demo"):
        resolve_chat_model("qwen-max", env={})
    with pytest.raises(ModelResolutionError, match="OPENAI_API_KEY"):
        resolve_chat_model("qwen-max", env={"OPENAI_BASE_URL": "https://gw.internal/v1"})

    sentinel = OfflineDemoChatModel()
    calls: list[str] = []

    def _factory(name: str) -> BaseChatModel | None:
        calls.append(name)
        return sentinel if name == "custom-scripted" else None

    assert resolve_chat_model("custom-scripted", env={}, model_factory=_factory) is sentinel
    assert calls == ["custom-scripted"]
    fallback = resolve_chat_model("offline-demo", env={}, model_factory=_factory)
    assert isinstance(fallback, OfflineDemoChatModel) and fallback is not sentinel


def test_offline_options_when_gateway_unset() -> None:
    opts = model_options_payload({})
    assert opts["gateway_configured"] is False
    assert opts["default_model"] == "offline-demo"
    assert "内置离线演示模型" in opts["gateway_label"] and "已连接网关" not in opts["gateway_label"]
    assert opts["models"][0] == {
        "id": "offline-demo",
        "label": "内置离线演示模型（offline-demo）",  # noqa: RUF001 - exact UI label
        "kind": "offline",
        "badge": "内置离线演示模型",
    }
    assert model_gateway_status({}) == {
        "configured": False,
        "mode": "offline-demo",
        "label": "内置离线演示模型",
        "default_model": "offline-demo",
    }


async def test_offline_demo_streaming_chunks_usage_and_slow_mode() -> None:
    model = OfflineDemoChatModel(
        bound_tools=[
            {"type": "function", "function": {"name": "write_todos", "parameters": {"type": "object"}}},
        ]
    )
    model = model.bind_tools([])
    assert len(model.bound_tools) == 1
    chunks = [item.message async for item in model._astream([HumanMessage(content="你好")]) if isinstance(item.message, AIMessageChunk)]
    assert len(chunks) >= 2
    assert {c.id for c in chunks} and len({c.id for c in chunks}) == 1
    assert chunks[-1].usage_metadata and chunks[-1].usage_metadata["total_tokens"] > 0
    assert "内置离线演示模型" in "".join(str(c.content) for c in chunks)

    slow = OfflineDemoChatModel(chunk_delay=0.0)
    slow_chunks = [item async for item in slow._astream([HumanMessage(content="请慢速回答")])]
    assert len(slow_chunks) >= 30


def test_offline_demo_tool_and_memory_decisions() -> None:
    bound = OfflineDemoChatModel(
        bound_tools=[
            {"type": "function", "function": {"name": "write_todos", "parameters": {"type": "object"}}},
            {"type": "function", "function": {"name": "write_file", "parameters": {"type": "object"}}},
            {
                "type": "function",
                "function": {
                    "name": "contract_risk_check",
                    "parameters": {"type": "object", "properties": {"contract_no": {"type": "string"}}},
                },
            },
        ]
    )
    _text, plan_calls = bound._decide([HumanMessage(content="制定计划")])
    assert plan_calls[0]["name"] == "write_todos" and len(plan_calls[0]["args"]["todos"]) == 3
    _t2, mem_calls = bound._decide([HumanMessage(content="记住:偏好蓝色")])
    assert mem_calls[0]["name"] == "write_file" and mem_calls[0]["args"]["file_path"] == "/memories/AGENTS.md"
    _t3, path_calls = bound._decide([HumanMessage(content="记住 /memories/profile.md 偏好深色")])
    assert path_calls[0]["args"]["file_path"] == "/memories/profile.md"
    _t4, tool_calls = bound._decide([HumanMessage(content="调用工具 contract_risk_check")])
    assert tool_calls[0]["args"] == {"contract_no": "HT-DEMO-1", "amount": 5000}
    _t5, json_calls = bound._decide([HumanMessage(content='调用工具 contract_risk_check {"contract_no": "HT-9"}')])
    assert json_calls[0]["args"] == {"contract_no": "HT-9"}
    done_text, done_calls = bound._decide([ToolMessage(content="规则通过", tool_call_id="t1", name="contract_risk_check")])
    assert not done_calls and "规则通过" in done_text


def test_offline_demo_delegation_dispatches_task_tool_calls() -> None:
    task_desc = "可用子代理:\n- researcher: 研究职责\n- b_alias: 引用成员\n- general-purpose: 通用"
    bound = OfflineDemoChatModel(
        bound_tools=[
            {
                "type": "function",
                "function": {
                    "name": "task",
                    "description": task_desc,
                    "parameters": {"type": "object", "properties": {"subagent_type": {"type": "string"}, "description": {"type": "string"}}},
                },
            }
        ]
    )
    _text, calls = bound._decide([HumanMessage(content="请委派团队处理合同风险")])
    assert [c["name"] for c in calls] == ["task", "task"]
    assert [c["args"]["subagent_type"] for c in calls] == ["researcher", "b_alias"]
    assert all(c["args"]["description"] == "请委派团队处理合同风险" for c in calls)
    assert len({c["id"] for c in calls}) == 2

    no_task = OfflineDemoChatModel()
    reply, no_calls = no_task._decide([HumanMessage(content="请委派团队处理")])
    assert not no_calls and "内置离线演示模型" in reply
