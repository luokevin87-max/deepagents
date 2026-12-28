"""Unit tests for workflow `meta` validation and `run_workflow` kernel."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import pytest
from langchain_core.tools import StructuredTool
from langgraph.errors import GraphInterrupt
from pydantic import BaseModel, Field

from langchain_quickjs import (
    WorkflowResult,
    WorkflowValidationError,
    arun_workflow,
    parse_workflow_meta,
    run_workflow,
    validate_workflow_script,
)


class _TaskArgs(BaseModel):
    description: str = Field(...)
    subagent_type: str = Field(...)
    runtime: Any = None


@dataclass
class _FakeRuntime:
    """Minimal dataclass stand-in for `ToolRuntime` (supports dataclasses.replace)."""

    tools: list[Any] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    tool_call_id: str | None = "call_workflow_test"
    config: dict[str, Any] | None = None

    @property
    def stream_writer(self) -> Any:
        return self.events.append


def _assert_error(res: WorkflowResult, expected_type: str) -> None:
    assert res["outcome"] == "error"
    assert res["error"] is not None
    assert res["error"]["type"] == expected_type


def _make_task_tool(
    calls: list[tuple[str, str]], behavior: Any = None
) -> StructuredTool:
    async def _task(description: str, subagent_type: str, runtime: Any = None) -> Any:
        calls.append((description, subagent_type))
        if behavior is not None:
            return await behavior(description, subagent_type)
        defaults = {"reviewer": '{"risk": "low"}', "verifier": "confirmed"}
        return defaults.get(subagent_type, "ok")

    return StructuredTool.from_function(
        coroutine=_task,
        name="task",
        description="- reviewer: review files\n- verifier: verify findings",
        args_schema=_TaskArgs,
    )


AUDIT_SCRIPT = """const meta = { name: "audit", phases: ["scan", "report"] };
phase("scan");
log("starting scan");
const items = input.files;
const hits = await Promise.all(items.map((f) => task({
  description: `scan ${f}`,
  subagentType: "reviewer",
  responseSchema: {
    type: "object", properties: { risk: { type: "string" } }, required: ["risk"]
  },
})));
phase("report");
return { count: hits.length, risks: hits.map((h) => h.risk) };"""


# ---------------------------------------------------------------------------
# Static meta and whitelist validation
# ---------------------------------------------------------------------------


def test_parse_meta_accepts_const_and_export_const() -> None:
    assert parse_workflow_meta(AUDIT_SCRIPT)["name"] == "audit"
    exported = 'export const meta = { name: "m", phases: ["one"] };\nphase("one");'
    meta = validate_workflow_script(exported, expected_name="m")
    assert meta == {"name": "m", "phases": ["one"]}


def test_parse_meta_rejects_non_literal_values() -> None:
    script = 'const meta = { name: makeName(), phases: ["a"] };'
    with pytest.raises(WorkflowValidationError) as exc_info:
        parse_workflow_meta(script)
    assert exc_info.value.rule == "meta_literal"


@pytest.mark.parametrize(
    ("script", "rule"),
    [
        ("const x = 1;", "meta_missing"),
        ('const meta = { phases: ["a"] };', "meta_name"),
        ('const meta = { name: "a", phases: [] };', "meta_phases"),
        ('const meta = { name: "a", phases: "a" };', "meta_phases"),
        ('const meta = { name: "a", phases: ["a", "a"] };', "duplicate_phase"),
        ('const meta = { name: "a/b", phases: ["a"] };', "meta_name"),
    ],
)
def test_parse_meta_rejects_invalid_fields(script: str, rule: str) -> None:
    with pytest.raises(WorkflowValidationError) as exc_info:
        parse_workflow_meta(script)
    assert exc_info.value.rule == rule


def test_expected_name_must_match_meta_name() -> None:
    with pytest.raises(WorkflowValidationError) as exc_info:
        parse_workflow_meta(AUDIT_SCRIPT, expected_name="other-name")
    assert exc_info.value.rule == "meta_name_mismatch"
    assert exc_info.value.expected == "other-name"


@pytest.mark.parametrize(
    ("body", "rule"),
    [
        ('phase("missing");', "phase_undeclared"),
        ('phase("b"); phase("a");', "phase_order"),
        ('const r = fs.readFileSync("x");', "forbidden_global"),
        ('tools.readFile("x");', "forbidden_global"),
        ('eval("1+1");', "forbidden_global"),
        ('const x = Function("return 1")();', "forbidden_global"),
        ('globalThis["task"];', "forbidden_global"),
        ('import("fs");', "forbidden_global"),
        ('__tools_call("read", {});', "forbidden_global"),
        ("unknownHelper();", "global_whitelist"),
        ('meta = { name: "hijack" };', "meta_immutable"),
        ("let meta = 1;", "meta_immutable"),
    ],
)
def test_validate_script_rejects_forbidden_constructs(body: str, rule: str) -> None:
    script = 'const meta = { name: "w", phases: ["a", "b"] };\n' + body
    with pytest.raises(WorkflowValidationError) as exc_info:
        validate_workflow_script(script)
    assert exc_info.value.rule == rule


def test_validate_script_allows_locals_and_linear_forward_phases() -> None:
    script = """const meta = { name: "ok", phases: ["a", "b"] };
const { list = [], size: n = 2 } = input;
const doubled = list.map((x) => x * n);
function fmt({ label }, [first]) { return `${label}:${first}`; }
phase("a");
phase("a");
phase("b");
return fmt({ label: "sum" }, [doubled[0]]);
"""
    meta = validate_workflow_script(script, allowed_subagents={"reviewer"})
    assert meta["phases"] == ["a", "b"]


def test_validate_script_allows_branches_with_non_linear_static_phases() -> None:
    script = """const meta = { name: "br", phases: ["a", "b"] };
if (input.flag) { phase("b"); } else { phase("a"); }
return true;
"""
    meta = validate_workflow_script(script)
    assert meta["name"] == "br"


def test_literal_unregistered_subagent_rejected_statically() -> None:
    script = (
        'const meta = { name: "s", phases: ["a"] };\n'
        'await task({ description: "x", subagentType: "ghost" });'
    )
    with pytest.raises(WorkflowValidationError) as exc_info:
        validate_workflow_script(script, allowed_subagents={"reviewer"})
    assert exc_info.value.rule == "unregistered_subagent"
    assert exc_info.value.expected == ["reviewer"]


def test_workflow_validation_error_exposes_structured_fields() -> None:
    with pytest.raises(WorkflowValidationError) as exc_info:
        validate_workflow_script(
            'const meta = { name: "w", phases: ["a"] };\nphase("z");'
        )
    err = exc_info.value
    assert err.line == 2
    assert err.rule == "phase_undeclared"
    assert err.expected == ["a"]


# ---------------------------------------------------------------------------
# Kernel execution behavior
# ---------------------------------------------------------------------------


async def test_fanout_workflow_is_deterministic_and_emits_events() -> None:
    results = []
    for _ in range(2):
        calls: list[tuple[str, str]] = []
        rt = _FakeRuntime(tools=[_make_task_tool(calls)])
        res = await arun_workflow(AUDIT_SCRIPT, rt, inputs={"files": ["a.py", "b.py"]})
        assert res["outcome"] == "success", res
        assert res["result"] == {"count": 2, "risks": ["low", "low"]}
        assert res["phases"] == ["scan", "report"]
        assert res["task_count"] == 2
        assert len(calls) == 2
        assert res["stdout"].strip() == "starting scan"
        assert res["error"] is None
        assert res["cost"] is None
        phase_titles = [
            e["phase"] for e in rt.events if e.get("type") == "workflow_phase"
        ]
        sub_phases = [e["phase"] for e in rt.events if e.get("type") == "subagent"]
        assert phase_titles == ["scan", "report"]
        assert sub_phases.count("start") == 2
        assert sub_phases.count("complete") == 2
        results.append(res["result"])
    assert results[0] == results[1]


async def test_static_validation_failure_returns_error_envelope() -> None:
    res = await arun_workflow('const meta = { name: "x", phases: [] };')
    _assert_error(res, "WorkflowValidationError")
    assert res["error"] is not None
    assert res["error"]["rule"] == "meta_phases"
    assert res["task_count"] == 0


async def test_dynamic_unregistered_subagent_fails_with_zero_dispatches() -> None:
    calls: list[tuple[str, str]] = []
    script = """const meta = { name: "u", phases: ["p"] };
phase("p");
const bad = "gh" + "ost";
const r = await task({ description: "x", subagentType: bad });
return r;"""
    res = await arun_workflow(
        script,
        _FakeRuntime(tools=[_make_task_tool(calls)]),
        allowed_subagents={"reviewer"},
    )
    _assert_error(res, "WorkflowSubagentError")
    assert calls == []
    assert res["task_count"] == 0


async def test_task_tool_refusal_string_treated_as_unregistered_error() -> None:
    async def refuse(_d: str, subagent_type: str) -> str:
        return (
            f"We cannot invoke subagent {subagent_type} because it does not exist, "
            "the only allowed types are reviewer"
        )

    calls: list[tuple[str, str]] = []
    tool = _make_task_tool(calls, refuse)
    script = """const meta = { name: "u", phases: ["p"] };
const r = await task({ description: "x", subagentType: input.t });
return "ok";"""
    # Dynamic `input.t` skips static literal check; refusal string catches it.
    res = await arun_workflow(
        script,
        _FakeRuntime(tools=[tool]),
        inputs={"t": "ghost"},
    )
    _assert_error(res, "WorkflowSubagentError")


async def test_phase_undeclared_literal_rejected_statically_with_line() -> None:
    script = """const meta = { name: "p", phases: ["p1", "p2"] };
phase("p1");
phase("nope");"""
    res = await arun_workflow(script)
    _assert_error(res, "WorkflowValidationError")
    assert res["error"] is not None
    assert res["error"]["rule"] == "phase_undeclared"
    assert res["error"]["line"] == 3


async def test_phase_backward_and_undeclared_cannot_be_swallowed_by_try_catch() -> None:
    undeclared = """const meta = { name: "p", phases: ["p1", "p2"] };
phase("p1");
try { phase(input.bad); } catch (e) {}
return "swallowed";"""
    res = await arun_workflow(undeclared, inputs={"bad": "not-a-phase"})
    _assert_error(res, "WorkflowPhaseError")
    assert res["phases"] == ["p1"]

    backward = """const meta = { name: "p", phases: ["p1", "p2"] };
phase("p2");
try { phase(input.prev); } catch (e) {}
return "swallowed";"""
    res2 = await arun_workflow(backward, inputs={"prev": "p1"})
    _assert_error(res2, "WorkflowPhaseError")
    assert res2["error"] is not None
    assert res2["error"]["rule"] == "phase_order"
    assert res2["phases"] == ["p2"]


async def test_mutating_js_meta_cannot_expand_allowed_phases() -> None:
    script = """const meta = { name: "m", phases: ["a"] };
meta.phases.push("injected");
try { phase(input.extra); } catch (e) {}
return "nope";"""
    res = await arun_workflow(script, inputs={"extra": "injected"})
    _assert_error(res, "WorkflowPhaseError")
    assert res["phases"] == []


async def test_repeating_current_phase_is_idempotent_not_double_counted() -> None:
    script = """const meta = { name: "p", phases: ["a", "b"] };
phase("a"); phase("a");
phase("b"); phase("b");
return "ok";"""
    res = await arun_workflow(script)
    assert res["outcome"] == "success"
    assert res["phases"] == ["a", "b"]


async def test_max_tasks_budget_stops_further_dispatches_despite_try_catch() -> None:
    calls: list[tuple[str, str]] = []
    script = """const meta = { name: "b", phases: ["p"] };
phase("p");
for (let i = 0; i < 6; i++) {
  try {
    await task({ description: "task-" + i, subagentType: "reviewer" });
  } catch (e) {}
}
return "finished";"""
    res = await arun_workflow(
        script,
        _FakeRuntime(tools=[_make_task_tool(calls)]),
        budget={"max_tasks": 2},
    )
    _assert_error(res, "WorkflowTaskBudgetError")
    assert len(calls) == 2
    assert res["task_count"] == 2


async def test_graph_interrupt_bubbles_even_if_js_catches_it() -> None:
    async def interrupt_on_call(_d: str, _s: str) -> str:
        raise GraphInterrupt(("approval-needed", "danger"))

    calls: list[tuple[str, str]] = []
    script = """const meta = { name: "gi", phases: ["p"] };
phase("p");
try {
  await task({ description: "danger", subagentType: "reviewer" });
} catch (e) {
  log("js tried to swallow interrupt");
}
await task({ description: "after", subagentType: "reviewer" });
return "should never reach";"""
    with pytest.raises(GraphInterrupt):
        await arun_workflow(
            script, _FakeRuntime(tools=[_make_task_tool(calls, interrupt_on_call)])
        )
    assert len(calls) == 1


async def test_dry_run_stubs_tasks_with_zero_dispatches_and_checks_roster() -> None:
    script = """const meta = { name: "d", phases: ["a", "b"] };
phase("a");
const r = await task({ description: "x", subagentType: input.sa });
phase("b");
return { stubOk: r.ok };"""
    res = await arun_workflow(
        script, inputs={"sa": "reviewer"}, allowed_subagents={"reviewer"}, dry_run=True
    )
    assert res["outcome"] == "success"
    assert res["result"] == {"stubOk": True}
    assert res["task_count"] == 0
    assert res["phases"] == ["a", "b"]

    bad = await arun_workflow(
        script,
        inputs={"sa": "made-up"},
        allowed_subagents={"reviewer"},
        dry_run=True,
    )
    _assert_error(bad, "WorkflowSubagentError")


async def test_input_global_is_injected_and_deeply_frozen() -> None:
    script = """const meta = { name: "in", phases: ["p"] };
return [
  Object.isFrozen(input),
  Object.isFrozen(input.nested),
  input.nested.value,
];"""
    res = await arun_workflow(script, inputs={"nested": {"value": 7}, "text": "中文"})
    assert res["outcome"] == "success"
    assert res["result"] == [True, True, 7]


async def test_result_truncation_and_vm_timeout() -> None:
    big = 'const meta = { name: "big", phases: ["p"] };\nreturn "x".repeat(500);'
    res = await arun_workflow(big, budget={"max_result_chars": 64})
    assert res["outcome"] == "success"
    assert res["result_truncated"] is True

    runaway = 'const meta = { name: "loop", phases: ["p"] };\nwhile (true) {}'
    res2 = await arun_workflow(
        runaway, budget={"vm_timeout": 0.2, "max_wall_clock": 10.0}
    )
    assert res2["outcome"] == "error"
    assert res2["error"] is not None


async def test_wall_clock_timeout_returns_timeout_error() -> None:
    async def slow(_d: str, _s: str) -> str:
        await asyncio.sleep(2.0)
        return "late"

    script = """const meta = { name: "slow", phases: ["p"] };
await task({ description: "s", subagentType: "reviewer" });
return "done";"""
    res = await arun_workflow(
        script,
        _FakeRuntime(tools=[_make_task_tool([], slow)]),
        budget={"max_wall_clock": 0.2},
    )
    _assert_error(res, "WorkflowTimeoutError")


def test_sync_run_workflow_works_without_running_loop() -> None:
    script = 'const meta = { name: "sync", phases: ["p"] };\nphase("p");\nreturn 6 * 7;'
    res = run_workflow(script)
    assert res["outcome"] == "success"
    assert res["result"] == 42
    assert res["phases"] == ["p"]
