"""Unit tests for foreground workflow execution helpers and server route."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

from deepagents_code.workflow_api import workflow_run
from deepagents_code.workflow_runner import collect_agent_tools, run_workflow_for_agent

if TYPE_CHECKING:
    from collections.abc import Sequence

    import pytest
    from langchain_core.tools import BaseTool
    from starlette.requests import Request


class _FakeChatModel(GenericFakeChatModel):
    """Fake model whose `bind_tools` returns itself."""

    def bind_tools(self, tools: Sequence[object], **_: object) -> _FakeChatModel:
        del tools
        return self


def _task_tool() -> BaseTool:
    from deepagents.middleware.subagents import _build_task_tool

    return _build_task_tool(
        [
            {
                "name": "researcher",
                "description": "Researches things",
                "system_prompt": "Answer briefly.",
                "tools": [],
                "model": _FakeChatModel(messages=iter([AIMessage("found it")])),
            }
        ]
    )


def _agent_with_tools(*tools: BaseTool) -> SimpleNamespace:
    tool_node = SimpleNamespace(tools_by_name={tool.name: tool for tool in tools})
    return SimpleNamespace(
        nodes={"tools": SimpleNamespace(bound=tool_node)},
        store=None,
    )


SCRIPT = """\
const meta = { name: 'demo', phases: ['scan', 'report'] };
phase('scan');
const out = await task({ description: 'look it up', subagentType: 'researcher' });
phase('report');
return { out };
"""


def test_collect_agent_tools_reads_tool_node() -> None:
    tool = _task_tool()

    tools = collect_agent_tools(_agent_with_tools(tool))

    assert tools == [tool]


def test_collect_agent_tools_handles_uninspectable_agent() -> None:
    assert collect_agent_tools(object()) == []


async def test_run_workflow_for_agent_dispatches_real_task_tool() -> None:
    events: list[object] = []
    agent = _agent_with_tools(_task_tool())

    result = await run_workflow_for_agent(
        agent,
        SCRIPT,
        workflow_name="demo",
        state={"messages": []},
        config={"configurable": {"thread_id": "thread-1"}},
        stream_writer=events.append,
    )

    assert result["outcome"] == "success"
    assert result["result"] == {"out": "found it"}
    assert result["phases"] == ["scan", "report"]
    events_by_type = [cast("dict[str, object]", event) for event in events]
    phase_events = [e["phase"] for e in events_by_type if e["type"] == "workflow_phase"]
    subagent_phases = [e["phase"] for e in events_by_type if e["type"] == "subagent"]
    assert phase_events == ["scan", "report"]
    assert subagent_phases == ["start", "complete"]


class _FakeRequest:
    def __init__(self, payload: object, thread_id: str = "thread-1") -> None:
        self._payload = payload
        self.path_params = {"thread_id": thread_id}

    async def json(self) -> object:
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


def _patch_route_dependencies(
    monkeypatch: pytest.MonkeyPatch,
    *,
    agent: object,
    state: dict[str, object] | None = None,
) -> None:
    from deepagents_code import offload_api, workspace

    monkeypatch.setattr(
        workspace,
        "require_thread_workspace",
        AsyncMock(return_value=object()),
    )
    monkeypatch.setattr(
        offload_api,
        "get_server_runtime",
        AsyncMock(return_value=SimpleNamespace(agent=agent)),
    )
    client = SimpleNamespace(
        threads=SimpleNamespace(
            get_state=AsyncMock(return_value={"values": state or {"messages": []}})
        )
    )
    monkeypatch.setattr(offload_api, "_thread_client", lambda: client)


async def test_workflow_route_rejects_bad_payload() -> None:
    request = cast("Request", _FakeRequest({"script": "x", "workflow_name": "demo"}))
    response = await workflow_run(request)

    assert response.status_code == 422
    assert b"workspace" in bytes(response.body)


async def test_workflow_route_rejects_invalid_json() -> None:
    request = cast("Request", _FakeRequest(ValueError("bad json")))
    response = await workflow_run(request)

    assert response.status_code == 422


async def test_workflow_route_runs_script_against_thread_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_route_dependencies(monkeypatch, agent=_agent_with_tools(_task_tool()))
    payload = {"script": SCRIPT, "workflow_name": "demo", "workspace": {"cwd": "/x"}}

    response = await workflow_run(cast("Request", _FakeRequest(payload)))

    assert response.status_code == 200
    body = bytes(response.body).decode()
    assert '"outcome":"success"' in body.replace(" ", "")
    assert "found it" in body
    assert "report" in body


async def test_workflow_route_reports_validation_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_route_dependencies(monkeypatch, agent=_agent_with_tools(_task_tool()))
    payload = {"script": "return 1;", "workflow_name": "demo", "workspace": {}}

    response = await workflow_run(cast("Request", _FakeRequest(payload)))

    assert response.status_code == 200
    body = bytes(response.body).decode()
    assert '"outcome":"error"' in body.replace(" ", "")
    assert "meta_missing" in body
