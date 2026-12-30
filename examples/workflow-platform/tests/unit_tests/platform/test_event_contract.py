"""Python/TypeScript dual contract tests for agent SSE events and AgentSpec fields."""

from __future__ import annotations

import re
from pathlib import Path
from typing import get_type_hints

from workflow_platform.platform import contracts
from workflow_platform.platform.contracts import (
    AGENT_EVENT_TYPES,
    AGENT_TERMINAL_EVENT_TYPES,
    AgentEventEnvelope,
    InterruptItem,
    RunCancelledData,
    RunCompletedData,
    RunFailedData,
    RunInterruptedData,
)
from workflow_platform.platform.registry_validate import GateResult
from workflow_platform.platform.spec import AgentSpec, SceneMemorySpec, SpecIssue


def _ts_source() -> str:
    path = Path(__file__).resolve().parents[3] / "web" / "src" / "platform" / "types.ts"
    return path.read_text(encoding="utf-8")


def _interface_keys(ts: str, name: str) -> set[str]:
    match = re.search(rf"export interface {re.escape(name)}\s*\{{", ts)
    assert match is not None, name
    pos = match.end()
    depth = 1
    while depth > 0 and pos < len(ts):
        if ts[pos] == "{":
            depth += 1
        elif ts[pos] == "}":
            depth -= 1
        pos += 1
    body = ts[match.end() : pos - 1]
    return {m.group(1) for line in body.splitlines() if (m := re.match(r"\s*([a-zA-Z_]\w*)\??\s*:", line))}


def test_event_enum_matches_ts_union_and_terminal_excludes_interrupted() -> None:
    expected = (
        "run.started",
        "message.delta",
        "message.completed",
        "tool.started",
        "tool.finished",
        "subagent.started",
        "subagent.finished",
        "memory.usage",
        "run.interrupted",
        "run.completed",
        "run.failed",
        "run.cancelled",
    )
    assert expected == AGENT_EVENT_TYPES
    assert len(set(AGENT_EVENT_TYPES)) == 12
    assert frozenset({"run.completed", "run.failed", "run.cancelled"}) == AGENT_TERMINAL_EVENT_TYPES
    assert "run.interrupted" not in AGENT_TERMINAL_EVENT_TYPES

    ts = _ts_source()
    match = re.search(r"export type AgentEventType\s*=\s*([^;]+);", ts)
    literals = set(re.findall(r"'([^']+)'", match.group(1)))
    assert literals == set(AGENT_EVENT_TYPES)


def test_agent_spec_field_names_match_ts_interface() -> None:
    ts = _ts_source()
    assert _interface_keys(ts, "AgentSpec") == set(AgentSpec.model_fields)


def test_all_twelve_event_payload_typeddicts_cover_samples() -> None:
    samples = {
        "RunStartedData": (contracts.RunStartedData, {"run_id": "r1", "thread_id": "t1", "agent_id": "a1", "agent_version": 1}),
        "MessageDeltaData": (contracts.MessageDeltaData, {"text": "hi", "role": "main", "agent_name": "main", "message_id": "m1"}),
        "MessageCompletedData": (contracts.MessageCompletedData, {"text": "hi", "role": "subagent", "agent_name": "sub", "message_id": "m2"}),
        "ToolStartedData": (contracts.ToolStartedData, {"tool_call_id": "tc1", "name": "t", "args_redacted": {"x": 1}}),
        "ToolFinishedData": (
            contracts.ToolFinishedData,
            {"tool_call_id": "tc1", "name": "t", "status": "ok", "summary_redacted": "done", "duration_ms": 12.0},
        ),
        "SubagentStartedData": (contracts.SubagentStartedData, {"subagent_id": "s1", "name": "sub", "status": "started"}),
        "SubagentFinishedData": (contracts.SubagentFinishedData, {"subagent_id": "s1", "name": "sub", "status": "done", "duration_ms": 5.0}),
        "MemoryUsageData": (
            contracts.MemoryUsageData,
            {"loaded_skills": ["s"], "injected_bytes": 12, "read_memory_paths": ["/memory/a"], "total_tokens": 20, "cost_usd": 0.01},
        ),
        "RunInterruptedData": (RunInterruptedData, {"interrupts": [{"id": "abc", "action_requests": [], "review_configs": []}]}),
        "RunCompletedData": (RunCompletedData, {"output_summary_redacted": "ok", "total_tokens": 10, "cost_usd": 0.1, "duration_ms": 100.0}),
        "RunFailedData": (RunFailedData, {"error": "bad", "error_code": "E1"}),
        "RunCancelledData": (RunCancelledData, {"reason": "user"}),
    }
    assert len(samples) == 12
    ts = _ts_source()
    for name, (td, data) in samples.items():
        hints = get_type_hints(td, include_extras=True)
        required = set(hints) - set(getattr(td, "__optional_keys__", ()))
        assert set(data).issubset(set(hints)), name
        assert required.issubset(set(data)), name
        assert _interface_keys(ts, name) == set(hints)

    item_hints = get_type_hints(InterruptItem)
    assert set(item_hints) == {"id", "action_requests", "review_configs"}


def test_extended_frozen_types_match_ts_interfaces() -> None:
    ts = _ts_source()
    assert _interface_keys(ts, "SpecIssue") == set(SpecIssue.__annotations__)
    assert _interface_keys(ts, "GateResult") == set(GateResult.__annotations__)
    assert _interface_keys(ts, "SceneMemorySpec") == set(SceneMemorySpec.model_fields)
    assert _interface_keys(ts, "AgentEventEnvelope") == {"run_id", "seq", "type", "data", "ts"}
    assert AgentEventEnvelope.__annotations__["type"] is contracts.AgentEventType
    assert "type: AgentEventType;" in ts
    assert "| string" not in ts.split("interface AgentEventEnvelope")[1].split("}")[0]
    block = ts.split("export type AgentStreamEvent =", 1)[1].split("\n\n", 1)[0]
    literals = set(re.findall(r"type:\s*'([^']+)'", block))
    assert literals == set(AGENT_EVENT_TYPES)
    for name in (
        "SpecIssue",
        "GateResult",
        "AgentDraft",
        "AgentVersion",
        "AgentSummary",
        "ToolDefinition",
        "SkillPackage",
        "ThreadInfo",
        "ChatRunInfo",
        "AgentApprovalItem",
    ):
        assert len(_interface_keys(ts, name)) >= 3, name
