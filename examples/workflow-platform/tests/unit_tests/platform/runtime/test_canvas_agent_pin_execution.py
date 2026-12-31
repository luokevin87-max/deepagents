"""Offline unit tests for canvas pin runtime bridge execution, pin stability, and cleanup."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from workflow_platform.ir.schema import IRNode
from workflow_platform.platform.canvas_agent_bridge import build_canvas_agent_pin_runner
from workflow_platform.server.app import PlatformSettings, create_app

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun

_PUB = {"X-User-Role": "publisher", "X-User-Id": "pub_exec"}
_NODE_ID = "ai_pin_node"


def _msg_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(str(b.get("text", "")) for b in content if isinstance(b, dict))
    return ""


class _PromptEchoModel(BaseChatModel):
    """Scripted chat model echoing a marker from system prompt, with optional slow delay."""

    delay_seconds: float = 0.0

    @property
    def _llm_type(self) -> str:
        return "pin-prompt-echo"

    def bind_tools(self, tools: object, **kwargs: object) -> _PromptEchoModel:
        return self

    def _build(self, messages: list[BaseMessage]) -> AIMessage:
        sys_text = next((_msg_text(m.content) for m in messages if m.type == "system"), "")
        marker = next((tok for tok in ("V1_SECRET_MARKER", "V2_SECRET_MARKER") if tok in sys_text), "UNKNOWN")
        human = next((_msg_text(m.content) for m in reversed(messages) if m.type == "human"), "")
        tool_msgs = [m for m in messages if m.type == "tool"]
        if "USE_TOOL" in human and not tool_msgs:
            return AIMessage(
                content="",
                tool_calls=[{"name": "contract_risk_check", "args": {"contract_no": "HT-9", "amount": 5000}, "id": "tc_pin_1"}],
            )
        suffix = f" | TOOL[{_msg_text(tool_msgs[-1].content)}]" if tool_msgs else ""
        return AIMessage(content=f"标记={marker} | 输入={human}{suffix}")

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: object,
    ) -> ChatResult:
        msg = self._build(messages)
        return ChatResult(generations=[ChatGeneration(message=msg)])

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: object,
    ) -> ChatResult:
        if self.delay_seconds > 0:
            await asyncio.sleep(self.delay_seconds)
        return self._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[TestClient]:
    monkeypatch.setenv("PLATFORM_REGISTRY_DIR", str(tmp_path / "reg"))
    monkeypatch.setenv("PLATFORM_OWNER_DIRECTORY", "o1,t1")
    settings = PlatformSettings(checkpointer_mode="memory", database_url=None, single_instance_lock=False)
    with TestClient(create_app(settings=settings)) as test_client:
        test_client.app.state.agent_platform.extras["chat_model_factory"] = lambda _name: _PromptEchoModel()
        yield test_client


def _publish_v(client: TestClient, aid: str, prompt: str, tools: list[dict[str, object]] | None = None) -> int:
    draft = client.get(f"/api/v1/agents/{aid}/draft")
    if draft.status_code == 404:
        spec = {
            "agent_id": aid,
            "title": "画布 Pin 执行智能体",
            "business_owner": "o1",
            "tech_owner": "t1",
            "risk_level": "low",
            "approval_required": False,
            "model": "offline-demo",
            "system_prompt": prompt,
            "tools": tools or [],
            "no_progress_threshold": 0,
            "memory_enabled": False,
            "budget_ceiling": {"max_total_tokens": 100000, "max_cost_usd": 20},
        }
        created = client.post("/api/v1/agents", json={"spec": spec})
        assert created.status_code == 200, created.text
    else:
        body = draft.json()
        spec = {**body["spec"], "system_prompt": prompt}
        saved = client.put(
            f"/api/v1/agents/{aid}/draft",
            json={"spec": spec, "expected_revision": int(body["revision"])},
        )
        assert saved.status_code == 200, saved.text
    pub = client.post(
        f"/api/v1/agents/{aid}/publish",
        json={"target_status": "production", "change_note": prompt, "approver_comment": "同意"},
        headers=_PUB,
    )
    assert pub.status_code == 200 and pub.json().get("published") is True, pub.text
    return int(pub.json()["version"])


def _ir(workflow_id: str, aid: str, version: int, *, timeout_seconds: float | None = None) -> dict[str, object]:
    cfg: dict[str, object] = {
        "title": "已发布智能体节点",
        "agent_source": "agent_pin",
        "agent_id": aid,
        "agent_version": version,
        "agent_title": "执行助手",
        "inputs": {"text": {"type": "ref", "content": ["start", "text"]}},
    }
    if timeout_seconds is not None:
        cfg["timeout_seconds"] = timeout_seconds
    return {
        "schema_version": "1.0",
        "workflow_id": workflow_id,
        "title": "Pin 执行流程",
        "input_schema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
        "output_schema": {"type": "object", "properties": {"answer": {"type": "string"}}},
        "nodes": [
            {"id": "start", "type": "start", "config": {"title": "开始"}},
            {"id": _NODE_ID, "type": "agent", "config": cfg},
            {
                "id": "end",
                "type": "end",
                "config": {"title": "结束", "outputs": {"answer": {"type": "ref", "content": [_NODE_ID, "text"]}}},
            },
        ],
        "edges": [
            {"id": "e1", "source": "start", "target": _NODE_ID},
            {"id": "e2", "source": _NODE_ID, "target": "end"},
        ],
    }


def _wait_run(client: TestClient, run_id: str, timeout: float = 20.0) -> dict[str, object]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        body = client.get(f"/api/v1/runs/{run_id}").json()
        if body.get("status") in ("succeeded", "failed", "cancelled"):
            return body
        time.sleep(0.05)
    msg = f"run {run_id} timed out waiting for terminal state"
    raise AssertionError(msg)


def _run_ir(client: TestClient, workflow_id: str, ir: dict[str, object] | None, text: str = "合同内容ABC", mode: str = "draft") -> dict[str, object]:
    payload: dict[str, object] = {"input": {"text": text}, "mode": mode}
    if ir is not None:
        payload["ir"] = ir
    resp = client.post(f"/api/v1/workflows/{workflow_id}/runs", json=payload)
    assert resp.status_code == 200, resp.text
    return _wait_run(client, str(resp.json()["run_id"]))


def _assert_no_budget_leftover(client: TestClient, run_id: str) -> None:
    registry = client.app.state.agent_platform.budget_registry
    leftover = [key for key in registry._items if key.startswith(f"canvas-pin:{run_id}:")]
    assert leftover == []


def test_pin_v1_immune_to_v2_until_reselected_and_tool_subset(client: TestClient) -> None:
    aid = f"pin_exec_{uuid4().hex[:8]}"
    tools = [{"tool_id": "contract_risk_check", "tool_version": 1}]
    assert _publish_v(client, aid, "提示词 V1_SECRET_MARKER", tools) == 1
    wf_id = f"wf_pin_exec_{uuid4().hex[:6]}"
    ir_v1 = _ir(wf_id, aid, 1)

    run1 = _run_ir(client, wf_id, ir_v1, text="请用工具 USE_TOOL")
    assert run1["status"] == "succeeded", run1
    out1 = run1["output"]
    assert "V1_SECRET_MARKER" in out1["answer"] and "V2_SECRET_MARKER" not in out1["answer"]
    assert "TOOL[" in out1["answer"], out1
    node_out1 = run1["node_outputs"][_NODE_ID]
    assert node_out1["text"] == node_out1["response"] and node_out1["text"] == out1["answer"]
    assert run1["node_states"][_NODE_ID]["status"] == "succeeded"
    _assert_no_budget_leftover(client, str(run1["run_id"]))

    wf_pub = client.put(f"/api/v1/workflows/{wf_id}/draft", json={"draft_ir": ir_v1})
    assert wf_pub.status_code == 200
    wf_version = client.post(f"/api/v1/workflows/{wf_id}/publish", json={})
    assert wf_version.status_code == 200, wf_version.text

    assert _publish_v(client, aid, "提示词 V2_SECRET_MARKER", tools) == 2
    run_still_v1 = _run_ir(client, wf_id, ir_v1)
    assert run_still_v1["status"] == "succeeded"
    assert "V1_SECRET_MARKER" in run_still_v1["output"]["answer"]
    assert "V2_SECRET_MARKER" not in run_still_v1["output"]["answer"]
    _assert_no_budget_leftover(client, str(run_still_v1["run_id"]))

    run_pub_v1 = _run_ir(client, wf_id, None, mode="published")
    assert run_pub_v1["status"] == "succeeded" and "V1_SECRET_MARKER" in run_pub_v1["output"]["answer"]

    ir_v2 = _ir(wf_id, aid, 2)
    run_v2 = _run_ir(client, wf_id, ir_v2)
    assert run_v2["status"] == "succeeded"
    assert "V2_SECRET_MARKER" in run_v2["output"]["answer"] and "V1_SECRET_MARKER" not in run_v2["output"]["answer"]
    _assert_no_budget_leftover(client, str(run_v2["run_id"]))


def test_pin_node_timeout_cleans_budget_and_fails_node(client: TestClient) -> None:
    aid = f"pin_slow_{uuid4().hex[:8]}"
    _publish_v(client, aid, "慢速提示词 V1_SECRET_MARKER")
    client.app.state.agent_platform.extras["chat_model_factory"] = lambda _name: _PromptEchoModel(delay_seconds=30.0)
    ir = _ir("wf_pin_slow", aid, 1, timeout_seconds=0.5)
    started = time.monotonic()
    result = _run_ir(client, "wf_pin_slow", ir, text="慢速输入")
    elapsed = time.monotonic() - started
    assert result["status"] == "failed"
    assert elapsed < 5.0, elapsed
    assert result["node_states"][_NODE_ID]["status"] == "failed"
    assert "超时" in str(result["node_states"][_NODE_ID].get("error") or result.get("error") or "")
    _assert_no_budget_leftover(client, str(result["run_id"]))


async def test_bridge_task_cancel_propagates_and_cleans_budget(client: TestClient) -> None:
    ctx = client.app.state.agent_platform

    async def _scenario() -> None:
        slow_aid = f"pin_cancel_{uuid4().hex[:8]}"
        _publish_v(client, slow_aid, "取消提示词 V1_SECRET_MARKER")
        ctx.extras["chat_model_factory"] = lambda _name: _PromptEchoModel(delay_seconds=30.0)
        node = IRNode(
            id=_NODE_ID,
            type="agent",
            config={"agent_source": "agent_pin", "agent_id": slow_aid, "agent_version": 1},
        )
        run_cb = build_canvas_agent_pin_runner(ctx)
        task = asyncio.create_task(
            run_cb(
                node=node,
                resolved_inputs={"text": "取消输入"},
                state={"inputs": {"text": "取消输入"}, "meta": {"run_id": "cancel_wf_run_1"}},
                run_id="cancel_wf_run_1",
            )
        )
        await asyncio.sleep(0.8)
        keys_during = [k for k in ctx.budget_registry._items if k.startswith("canvas-pin:cancel_wf_run_1:")]
        assert len(keys_during) == 1, keys_during
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.05)
        assert [k for k in ctx.budget_registry._items if k.startswith("canvas-pin:cancel_wf_run_1:")] == []

    await _scenario()


async def test_bridge_rejects_offline_version_at_runtime(client: TestClient) -> None:
    async def _scenario() -> None:
        ctx = client.app.state.agent_platform
        aid = f"pin_rt_off_{uuid4().hex[:8]}"
        _publish_v(client, aid, "运行时防绕过 V1_SECRET_MARKER")
        off = client.post(
            f"/api/v1/agents/{aid}/versions/1/status",
            json={"status": "offline"},
            headers={"X-User-Role": "admin", "X-User-Id": "admin_exec"},
        )
        assert off.status_code == 200
        run_cb = build_canvas_agent_pin_runner(ctx)
        node = IRNode(id=_NODE_ID, type="agent", config={"agent_source": "agent_pin", "agent_id": aid, "agent_version": 1})
        with pytest.raises(ValueError, match=r"不存在或已下线"):
            await run_cb(node=node, resolved_inputs={}, state={}, run_id="rt_off")
        assert [k for k in ctx.budget_registry._items if k.startswith("canvas-pin:rt_off:")] == []

    await _scenario()
