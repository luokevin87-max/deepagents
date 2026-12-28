"""Unit tests for M4 `/workflow draft` generation gates and HTTP boundary."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

if TYPE_CHECKING:
    from pathlib import Path

    from langchain_core.callbacks import CallbackManagerForLLMRun
    from langchain_core.tools import BaseTool

from deepagents_code import offload_api, workflow_api, workflow_store
from deepagents_code.btw import BTW_OPERATION_ATTR, BtwOperation
from deepagents_code.workflow_draft import (
    MAX_DRAFT_REWRITES,
    build_workflow_draft_prompt,
    draft_workflow,
    extract_workflow_script,
    validate_and_dry_run_draft,
)

ROSTER = [
    {"name": "researcher", "description": "Researches invoice facts"},
    {"name": "reviewer", "description": "Reviews extracted fields"},
]

VALID_SCRIPT = """\
const meta = { name: 'audit-draft', phases: ['scan', 'report'] };
phase('scan');
const found = await task({ description: 'scan invoices', subagentType: 'researcher' });
phase('report');
const rows = Array.isArray(found) ? found
  : (found && Array.isArray(found.items) ? found.items : [found]);
log('collected ' + rows.length);
return { count: rows.length, stub: found.ok === true };
"""


class _QueueChatModel(BaseChatModel):
    """Deterministic chat model returning queued script strings and logging calls."""

    responses: list[str]
    calls: list[list[BaseMessage]] = Field(default_factory=list)
    index: int = 0

    @property
    def _llm_type(self) -> str:
        return "draft-queue-test"

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        del stop, run_manager, kwargs
        self.calls.append(list(messages))
        if self.index >= len(self.responses):
            text = self.responses[-1]
        else:
            text = self.responses[self.index]
        self.index += 1
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=text))])


def _task_tool() -> BaseTool:
    from langchain_core.tools import tool

    @tool("task")
    def task_tool(description: str, subagent_type: str) -> str:
        """Dispatch one task to a named subagent."""
        return f"{description}:{subagent_type}"

    task_tool.description = (
        "Launch a subagent.\n"
        "- researcher: Researches invoice facts\n"
        "- reviewer: Reviews extracted fields\n"
        "Specify subagent_type to choose one."
    )
    return task_tool


def _script_for(name: str, *, subagent: str = "researcher") -> str:
    return f"""\
const meta = {{ name: '{name}', phases: ['scan'] }};
phase('scan');
const r = await task({{ description: 'x', subagentType: '{subagent}' }});
return {{ ok: r.ok === true }};
"""


def test_prompt_injects_roster_and_primitive_signatures() -> None:
    system, user = build_workflow_draft_prompt(
        "核对发票", ROSTER, workflow_name="invoice-audit"
    )

    assert "researcher" in system
    assert "Researches invoice facts" in system
    assert "reviewer" in system
    assert "await task({ description:" in system
    assert "phase(" in system
    assert "fs" in system
    assert "eval" in system
    assert "`meta.name` MUST equal `invoice-audit`." in user
    assert "核对发票" in user


def test_prompt_rewrite_includes_structured_errors_and_previous_script() -> None:
    _system, user = build_workflow_draft_prompt(
        "目标",
        ROSTER,
        script="const meta = {};\n",
        errors=[
            {
                "rule": "phase_undeclared",
                "message": "bad phase",
                "line": 3,
                "expected": ["scan"],
                "source": "static",
            }
        ],
    )

    assert "phase_undeclared" in user
    assert '"line": 3' in user
    assert '"expected": [' in user
    assert "const meta = {};" in user


@pytest.mark.parametrize(
    ("raw", "expected_name"),
    [
        (f"```javascript\n{VALID_SCRIPT}\n```", "audit-draft"),
        (f"Here is the script:\n```js\n{VALID_SCRIPT}\n```\nDone.", "audit-draft"),
        (json.dumps({"script": VALID_SCRIPT}), "audit-draft"),
        (VALID_SCRIPT, "audit-draft"),
    ],
)
def test_extract_workflow_script_formats(raw: str, expected_name: str) -> None:
    script = extract_workflow_script(raw)
    assert extract_workflow_script(script) == script
    assert expected_name in script


async def test_draft_success_first_try_runs_dry_run_without_subagents() -> None:
    model = _QueueChatModel(responses=[f"```javascript\n{VALID_SCRIPT}\n```"])

    result = await draft_workflow(
        model, "audit invoices", roster=ROSTER, workflow_name="audit-draft"
    )

    assert result["ok"] is True
    assert result["workflow_name"] == "audit-draft"
    assert result["phases"] == ["scan", "report"]
    assert result["attempts"] == 1
    assert result["rewrites"] == 0
    assert result["errors"] == []
    assert result["dry_run"] is not None
    assert result["dry_run"]["task_count"] == 0
    assert len(model.calls) == 1


async def test_static_rejects_unregistered_subagent_and_whitelist_and_phase() -> None:
    bad_cases = [
        (_script_for("audit-draft", subagent="ghost"), "unregistered_subagent"),
        (
            (
                "const meta = { name: 'audit-draft', phases: ['scan'] };\n"
                "phase('scan');\nconst x = fs.readFileSync('/etc/passwd');\nreturn x;\n"
            ),
            None,
        ),
        (
            (
                "const meta = { name: 'audit-draft', phases: ['scan'] };\n"
                "phase('missing');\nreturn 1;\n"
            ),
            "phase_undeclared",
        ),
    ]
    for script, expected_rule in bad_cases:
        _meta, envelope, issues = await validate_and_dry_run_draft(
            script, expected_name="audit-draft", allowed_subagents=["researcher"]
        )
        assert envelope is None
        assert issues
        assert "line" in issues[0]
        assert "rule" in issues[0]
        assert "expected" in issues[0]
        assert issues[0]["line"] >= 1
        if expected_rule is not None:
            assert issues[0]["rule"] == expected_rule


async def test_dry_run_catches_nonliteral_subagent_and_runtime_phase_order() -> None:
    dynamic_subagent = """\
const meta = { name: 'audit-draft', phases: ['scan'] };
phase('scan');
const st = input && input.agent ? input.agent : 'unregistered-dynamic';
const r = await task({ description: 'x', subagentType: st });
return r;
"""
    check_sub = await validate_and_dry_run_draft(
        dynamic_subagent,
        expected_name="audit-draft",
        allowed_subagents=["researcher"],
    )
    assert check_sub.issues
    assert check_sub.issues[0]["source"] == "dry_run"
    assert check_sub.issues[0]["rule"] == "unregistered_subagent"
    assert "researcher" in str(check_sub.issues[0]["expected"])
    assert check_sub.envelope is not None
    assert check_sub.envelope["task_count"] == 0

    dynamic_phase = """\
const meta = { name: 'audit-draft', phases: ['scan', 'report'] };
const first = 'report';
phase(first);
phase('scan');
return 1;
"""
    check_phase = await validate_and_dry_run_draft(
        dynamic_phase,
        expected_name="audit-draft",
        allowed_subagents=["researcher"],
    )
    assert check_phase.issues
    assert check_phase.issues[0]["rule"] == "phase_order"
    assert check_phase.issues[0]["expected"] == ["scan", "report"]


async def test_rewrites_until_success_and_feeds_back_errors() -> None:
    bad_name_script = (
        "const meta = { name: 'BadName', phases: ['scan'] };\n"
        "phase('scan');\nreturn 1;\n"
    )
    bad_subagent_script = _script_for("audit-draft", subagent="made-up")
    model = _QueueChatModel(
        responses=[
            bad_name_script,
            bad_subagent_script,
            f"```js\n{_script_for('audit-draft')}\n```",
        ]
    )

    result = await draft_workflow(
        model,
        "audit",
        roster=ROSTER,
        max_rewrites=3,
    )

    assert result["ok"] is True
    assert result["attempts"] == 3
    assert result["rewrites"] == 2
    assert len(model.calls) == 3
    first_feedback = str(model.calls[1][1].content)
    assert "workflow_name_invalid" in first_feedback
    assert "BadName" in first_feedback
    second_feedback = str(model.calls[2][1].content)
    assert "unregistered_subagent" in second_feedback
    assert "made-up" in second_feedback
    assert "researcher" in second_feedback


async def test_persistent_failure_stops_after_three_rewrites() -> None:
    model = _QueueChatModel(responses=[_script_for("audit-draft", subagent="invented")])

    result = await draft_workflow(
        model, "audit", roster=ROSTER, workflow_name="audit-draft"
    )

    assert MAX_DRAFT_REWRITES == 3
    assert result["ok"] is False
    assert result["attempts"] == 4
    assert result["rewrites"] == 3
    assert len(model.calls) == 4
    assert result["errors"][0]["rule"] == "unregistered_subagent"
    assert result["errors"][0]["line"] >= 2
    assert "researcher" in str(result["errors"][0]["expected"])


@pytest.mark.parametrize(
    ("goal", "name"),
    [("", None), ("   ", None), ("x" * 8001, None), ("ok", "Bad Name")],
)
async def test_invalid_inputs_raise_value_error(goal: str, name: str | None) -> None:
    model = _QueueChatModel(responses=[VALID_SCRIPT])
    with pytest.raises(ValueError, match=r"goal must|invalid workflow name"):
        await draft_workflow(model, goal, roster=ROSTER, workflow_name=name)


def _fake_agent_with_roster() -> SimpleNamespace:
    tools_by_name = {"task": _task_tool()}
    return SimpleNamespace(
        nodes={
            "tools": SimpleNamespace(bound=SimpleNamespace(tools_by_name=tools_by_name))
        },
        store=None,
    )


async def test_http_route_generates_draft_and_never_writes_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = _QueueChatModel(
        responses=[
            _script_for("http-draft", subagent="ghost"),
            _script_for("http-draft"),
        ]
    )
    operation = BtwOperation(model, "system", None)
    backend = SimpleNamespace()
    setattr(backend, BTW_OPERATION_ATTR, operation)
    server = SimpleNamespace(agent=_fake_agent_with_roster(), backend=backend)
    monkeypatch.setattr(
        workflow_api, "require_thread_workspace", AsyncMock(return_value=object())
    )
    monkeypatch.setattr(
        offload_api, "get_server_runtime", AsyncMock(return_value=server)
    )
    monkeypatch.chdir(tmp_path)

    transport = ASGITransport(app=offload_api.app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/dcode/threads/t-1/workflows/draft",
            json={"workspace": str(tmp_path), "goal": "scan", "name": "http-draft"},
        )
        bad_name = await client.post(
            "/dcode/threads/t-1/workflows/draft",
            json={"workspace": str(tmp_path), "goal": "scan", "name": "../x"},
        )
        bad_shape = await client.post(
            "/dcode/threads/t-1/workflows/draft",
            json={"workspace": str(tmp_path), "goal": "scan", "extra": 1},
        )

    assert bad_name.status_code == 422
    assert bad_shape.status_code == 422
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["ok"] is True, payload
    assert payload["attempts"] == 2
    assert payload["workflow_name"] == "http-draft"
    assert payload["plan"]["workflow_name"] == "http-draft"
    assert not (tmp_path / ".deepagents").exists()


async def test_btw_model_for_thread_resolves_checkpoint_spec(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fallback = _QueueChatModel(responses=["fallback"])
    resolved = _QueueChatModel(responses=["resolved"])
    operation = BtwOperation(fallback, "system", None)
    monkeypatch.setattr(
        "deepagents_code.config.create_model",
        lambda *_args, **_kwargs: SimpleNamespace(model=resolved),
    )

    model, settings = await operation.model_for_thread(
        "t-1", {"_model_spec": "provider:model"}
    )
    reply = await model.ainvoke("ping")
    assert reply.content == "resolved"
    assert settings == {}
