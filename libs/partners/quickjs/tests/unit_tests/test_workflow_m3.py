"""M3 kernel tests: stage attribution, task cache hits, and roster helpers."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from langchain_quickjs import (
    arun_workflow,
    extract_workflow_subagent_roster,
    extract_workflow_subagent_types,
    workflow_task_cache_key,
)


class _TaskArgs(BaseModel):
    description: str = Field(...)
    subagent_type: str = Field(...)
    runtime: Any = None


@dataclass
class _FakeRuntime:
    """Minimal stand-in carrying tools and collecting stream events."""

    tools: list[Any] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    tool_call_id: str | None = "call_workflow_m3"
    config: dict[str, Any] | None = None

    @property
    def stream_writer(self) -> Any:
        return self.events.append


def _rt(tools: list[Any] | None = None) -> Any:
    """Return fake runtime typed as Any for kernel calls."""
    return cast("Any", _FakeRuntime(tools=list(tools or [])))


def _make_task_tool(
    calls: list[tuple[str, str]],
    behavior: Callable[[str, str], Awaitable[Any]] | None = None,
) -> StructuredTool:
    async def _task(description: str, subagent_type: str, runtime: Any = None) -> Any:
        del runtime
        calls.append((description, subagent_type))
        if behavior is not None:
            return await behavior(description, subagent_type)
        return "ok"

    return StructuredTool.from_function(
        coroutine=_task,
        name="task",
        description="- reviewer: review files\n- verifier: verify findings",
        args_schema=_TaskArgs,
    )


RESUME_SCRIPT = """const meta = { name: "staged", phases: [
  "scan", "verify", "report"
] };
phase("scan");
const s1 = await task({ description: "scan-a", subagentType: "reviewer" });
const s2 = await task({ description: "scan-b", subagentType: "reviewer" });
phase("verify");
const v1 = await task({ description: "verify-a", subagentType: "verifier" });
phase("report");
return { combined: [s1, s2, v1] };
"""


async def test_extract_subagent_types_and_roster() -> None:
    script = """const meta = { name: "r", phases: ["p"] };
// subagentType: 'in-comment' should be ignored
const decoy = "subagentType: 'in-string'";
await task({ subagentType: 'verifier', description: 'v' });
await task({ description: 'r', subagentType: "reviewer" });
const t = 'verifier';
await task({ subagentType: t, description: 'dynamic' });
await task({ subagentType: 'verifier', description: 'v2' });
"""
    assert extract_workflow_subagent_types(script) == ["verifier", "reviewer"]

    tool = _make_task_tool([])
    tool.description = (
        "Launch a subagent.\nAvailable:\n"
        "- reviewer: review files carefully\n"
        "- verifier: verify findings\n"
        "Specify subagent_type to select.\n"
        "- fake-bullet: should not be listed"
    )
    roster = extract_workflow_subagent_roster([tool])
    assert roster == [
        {"name": "reviewer", "description": "review files carefully"},
        {"name": "verifier", "description": "verify findings"},
    ]
    assert extract_workflow_subagent_roster([]) == []


def test_workflow_task_cache_key_stability() -> None:
    payload = {"description": "scan-a", "subagentType": "reviewer"}
    assert workflow_task_cache_key(0, payload) == workflow_task_cache_key(0, payload)
    assert workflow_task_cache_key(0, payload) != workflow_task_cache_key(1, payload)
    assert workflow_task_cache_key(0, payload) != workflow_task_cache_key(
        0, {**payload, "description": "other"}
    )


async def test_task_failure_reports_stage_subagent_and_completed_phases() -> None:
    calls: list[tuple[str, str]] = []

    async def behavior(description: str, _subagent: str) -> str:
        if description.startswith("verify"):
            msg = "verifier exploded"
            raise RuntimeError(msg)
        return f"ok:{description}"

    rt = _rt([_make_task_tool(calls, behavior)])
    res = await arun_workflow(RESUME_SCRIPT, rt)

    assert res["outcome"] == "error"
    assert res["failed_phase"] == "verify"
    assert res["completed_phases"] == ["scan"]
    error = res["error"]
    assert error is not None
    assert error["stage"] == "verify"
    assert error["subagent_type"] == "verifier"


async def test_dynamic_undeclared_phase_reports_attempted_stage() -> None:
    script = (
        "const meta = { name: 'dyn', phases: ['a', 'b'] };\n"
        "phase('a');\n"
        "const target = 'c';\n"
        "phase(target);\n"
        "return 1;\n"
    )
    res = await arun_workflow(script, _rt())

    assert res["outcome"] == "error"
    assert res["failed_phase"] == "c"
    assert res["error"] is not None
    assert res["error"]["type"] == "WorkflowPhaseError"
    assert res["error"]["stage"] == "c"
    assert res["completed_phases"] == ["a"]


async def test_stage_resume_uses_zero_real_dispatches_for_completed_phase() -> None:
    saved: dict[str, tuple[str | None, Any]] = {}
    calls: list[tuple[str, str]] = []
    fail_verify = {"flag": True}

    async def behavior(description: str, subagent: str) -> Any:
        if description.startswith("verify") and fail_verify["flag"]:
            msg = "temporary verify failure"
            raise RuntimeError(msg)
        return {"echo": description, "by": subagent}

    async def on_task_complete(key: str, phase: str | None, result: Any) -> None:
        saved[key] = (phase, result)

    first = await arun_workflow(
        RESUME_SCRIPT,
        _rt([_make_task_tool(calls, behavior)]),
        on_task_complete=on_task_complete,
    )
    assert first["outcome"] == "error"
    assert first["completed_phases"] == ["scan"]
    assert first["phases"] == ["scan", "verify"]
    completed_set = set(first["completed_phases"])
    cached_for_resume = {
        key: result for key, (phase, result) in saved.items() if phase in completed_set
    }
    assert len(cached_for_resume) == 2

    # Second attempt: fail flag cleared; completed scan tasks come from cache.
    fail_verify["flag"] = False
    calls.clear()
    resumed = await arun_workflow(
        RESUME_SCRIPT,
        _rt([_make_task_tool(calls, behavior)]),
        task_cache=cached_for_resume,
    )

    assert resumed["outcome"] == "success", resumed
    assert resumed["task_cache_hits"] == 2
    assert resumed["task_count"] == 1  # only verify-a really dispatched
    assert resumed["phases"] == ["scan", "verify", "report"]
    assert resumed["completed_phases"] == ["scan", "verify", "report"]
    executed_descriptions = [desc for desc, _ in calls]
    assert executed_descriptions == ["verify-a"]

    clean_calls: list[tuple[str, str]] = []
    clean = await arun_workflow(
        RESUME_SCRIPT,
        _rt([_make_task_tool(clean_calls, behavior)]),
    )
    assert clean["outcome"] == "success"
    assert resumed["result"] == clean["result"]
