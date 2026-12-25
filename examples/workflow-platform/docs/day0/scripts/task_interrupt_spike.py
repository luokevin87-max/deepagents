"""Day-0 spike: does a `task()` subagent's `interrupt_on` bubble up as a parent interrupt?

Question under test: when a subagent dispatched through the QuickJS REPL
`task()` bridge calls a tool configured with `interrupt_on` (deepagents maps
this to `HumanInTheLoopMiddleware`), does the pause surface as an interrupt on
the *parent* graph (`__interrupt__` in the `ainvoke` result and in
`snapshot.interrupts`), and can the parent resume the subagent with
`Command(resume=...)` without re-running work that already completed?

Test layer: full end-to-end stack -- `create_deep_agent` +
`CodeInterpreterMiddleware` (QuickJS REPL) + declarative `SubAgent` spec with
`interrupt_on` -- matching `tests/unit_tests/test_subagent_replay.py`, which
proves the same checkpoint/resume machinery for a `CompiledSubAgent` child.

Offline only: scripted fake models, in-memory checkpointer, no network, no API
keys, no conda. Run from `libs/partners/quickjs` (where the test venv lives):

    uv run --no-sync python ../../../examples/workflow-platform/docs/day0/scripts/task_interrupt_spike.py

Exit code 0 means every scenario met its assertions. Each scenario prints the
interrupt payload, the checkpoint namespace of the interrupted task, and the
side-effect counts so the Day-0 report can quote them verbatim.
"""

from __future__ import annotations

import asyncio
import json
import sys
import traceback
from collections import Counter
from collections.abc import Iterator, Sequence
from typing import Any

from deepagents import create_deep_agent
from deepagents.middleware.subagents import SubAgent
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import BaseTool, tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command, StateSnapshot
from pydantic import Field

from langchain_quickjs import CodeInterpreterMiddleware

WRITE_PATH = "/notes/release.md"
WRITE_CONTENT = "ship it"
EVAL_CODE = (
    "const r = await task({description: 'Write the release note', "
    "subagentType: 'writer'});\nr"
)
MAX_ROUNDS = 4


class FakeChatModel(GenericFakeChatModel):
    """Scripted model whose `bind_tools` returns self.

    Mirrors `libs/partners/quickjs/tests/_common.py`: without the override,
    `create_deep_agent` wraps the model in a binding that no longer reads from
    the scripted message iterator.
    """

    messages: Iterator[AIMessage | str] = Field(exclude=True)

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> FakeChatModel:
        del tools, kwargs
        return self


def _dump(payload: Any) -> str:
    """Return a stable JSON rendering for report quoting."""
    return json.dumps(payload, indent=2, default=str, ensure_ascii=False)


def _make_sensitive_write(writes: Counter[str]) -> BaseTool:
    """Build the gated side-effect tool for one scenario."""

    @tool
    def sensitive_write(path: str, content: str) -> str:
        """Write `content` to `path` and record the side effect."""
        writes[path] += 1
        return f"wrote {len(content)} chars to {path}"

    return sensitive_write


def _child_spec(writes: Counter[str]) -> SubAgent:
    """Return the declarative subagent whose model first calls `sensitive_write`.

    The child model is scripted with exactly two turns: the gated tool call,
    then the final answer. On resume the child continues from its checkpointed
    tools node, so the second turn is consumed there and never re-scripted.
    """
    child_model = FakeChatModel(
        messages=iter(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "sensitive_write",
                            "args": {"path": WRITE_PATH, "content": WRITE_CONTENT},
                            "id": "call_write_1",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessage(content="writer finished"),
            ]
        )
    )
    return {
        "name": "writer",
        "description": "Writes the release note after approval.",
        "tools": [_make_sensitive_write(writes)],
        "model": child_model,
        "interrupt_on": {"sensitive_write": True},
    }


def _outer_model() -> FakeChatModel:
    """Return the parent model: one `eval` call running `task()`, then a finish."""
    return FakeChatModel(
        messages=iter(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "eval",
                            "args": {"code": EVAL_CODE},
                            "id": "eval_1",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessage(content="all done"),
            ]
        )
    )


def _describe_tasks(snapshot: StateSnapshot) -> list[dict[str, Any]]:
    """Return the pending-task identities (node, path, checkpoint namespace)."""
    described: list[dict[str, Any]] = []
    for task in snapshot.tasks:
        ns: Any = None
        state = task.state
        if isinstance(state, dict):
            configurable = state.get("configurable")
            if isinstance(configurable, dict):
                ns = configurable.get("checkpoint_ns")
        described.append(
            {
                "task_id": task.id,
                "node": task.name,
                "path": list(task.path),
                "checkpoint_ns": ns,
                "interrupt_ids": [item.id for item in task.interrupts],
            }
        )
    return described


async def _drive_to_completion(
    agent: Any,
    config: dict[str, Any],
    resume_value: dict[str, Any],
) -> tuple[dict[str, Any], StateSnapshot, int, list[Any], list[dict[str, Any]], bool]:
    """Invoke, then resume until no interrupts remain.

    Returns:
        The final result, the final state snapshot, the number of resume
        rounds, the interrupts observed in the first round, the pending task
        identities (node/path/checkpoint namespace) at that point, and whether
        the first `ainvoke` result carried the `__interrupt__` key.
    """
    result = await agent.ainvoke(
        {"messages": [HumanMessage(content="Run the writer.")]}, config
    )
    first_result_has_interrupt_key = "__interrupt__" in result
    snapshot = await agent.aget_state(config)
    first_interrupts = list(snapshot.interrupts)
    first_tasks = _describe_tasks(snapshot)
    rounds = 0
    while snapshot.interrupts:
        rounds += 1
        if rounds > MAX_ROUNDS:
            msg = f"more than {MAX_ROUNDS} interrupt rounds; aborting"
            raise AssertionError(msg)
        resume = {item.id: resume_value for item in snapshot.interrupts}
        result = await agent.ainvoke(Command(resume=resume), config)
        snapshot = await agent.aget_state(config)
    return (
        result,
        snapshot,
        rounds,
        first_interrupts,
        first_tasks,
        first_result_has_interrupt_key,
    )


def _eval_tool_messages(result: dict[str, Any]) -> list[ToolMessage]:
    """Return the ToolMessages produced by the parent `eval` tool call."""
    return [
        message
        for message in result["messages"]
        if isinstance(message, ToolMessage) and message.tool_call_id == "eval_1"
    ]


async def scenario_hitl_approve() -> dict[str, Any]:
    """Full stack; the reviewer approves the gated tool call."""
    writes: Counter[str] = Counter()
    middleware = CodeInterpreterMiddleware()
    agent = create_deep_agent(
        model=_outer_model(),
        middleware=[middleware],
        subagents=[_child_spec(writes)],
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": "spike-approve"}}
    (
        result,
        snapshot,
        rounds,
        interrupts,
        interrupt_tasks,
        first_key,
    ) = await _drive_to_completion(
        agent, config, {"decisions": [{"type": "approve"}]}
    )

    assert len(interrupts) == 1, f"expected 1 interrupt, got {len(interrupts)}"
    assert first_key, "first ainvoke result lacked the __interrupt__ key"
    payload = interrupts[0].value
    action_requests = payload.get("action_requests", [])
    assert len(action_requests) == 1, f"expected 1 action request: {payload}"
    assert action_requests[0]["name"] == "sensitive_write", payload
    assert action_requests[0]["args"] == {"path": WRITE_PATH, "content": WRITE_CONTENT}
    assert rounds == 1, f"expected 1 resume round, got {rounds}"
    assert writes == Counter({WRITE_PATH: 1}), f"side effects: {dict(writes)}"
    assert not snapshot.interrupts, "graph still interrupted after resume"
    assert result["messages"][-1].content == "all done", result["messages"][-1]
    eval_messages = _eval_tool_messages(result)
    assert len(eval_messages) == 1, f"eval ToolMessages: {len(eval_messages)}"
    assert "writer finished" in eval_messages[0].content, eval_messages[0].content
    assert "<error" not in eval_messages[0].content, eval_messages[0].content

    return {
        "interrupt_count": len(interrupts),
        "ainvoke_result_had_interrupt_key": first_key,
        "interrupt_id": interrupts[0].id,
        "interrupt_payload": payload,
        "pending_tasks_at_interrupt": interrupt_tasks,
        "resume_rounds": rounds,
        "side_effect_count": dict(writes),
        "eval_tool_message_content": eval_messages[0].content,
        "final_message": result["messages"][-1].content,
    }


async def scenario_hitl_reject() -> dict[str, Any]:
    """Full stack; the reviewer rejects the gated tool call."""
    writes: Counter[str] = Counter()
    middleware = CodeInterpreterMiddleware()
    agent = create_deep_agent(
        model=_outer_model(),
        middleware=[middleware],
        subagents=[_child_spec(writes)],
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": "spike-reject"}}
    (
        result,
        snapshot,
        rounds,
        interrupts,
        interrupt_tasks,
        first_key,
    ) = await _drive_to_completion(
        agent,
        config,
        {"decisions": [{"type": "reject", "message": "Not this release."}]},
    )

    assert len(interrupts) == 1, f"expected 1 interrupt, got {len(interrupts)}"
    assert first_key, "first ainvoke result lacked the __interrupt__ key"
    assert rounds == 1, f"expected 1 resume round, got {rounds}"
    assert writes == Counter(), f"rejected call must not run, got {dict(writes)}"
    assert not snapshot.interrupts, "graph still interrupted after resume"
    assert result["messages"][-1].content == "all done", result["messages"][-1]
    eval_messages = _eval_tool_messages(result)
    assert len(eval_messages) == 1, f"eval ToolMessages: {len(eval_messages)}"

    return {
        "interrupt_count": len(interrupts),
        "pending_tasks_at_interrupt": interrupt_tasks,
        "resume_rounds": rounds,
        "side_effect_count": dict(writes),
        "eval_tool_message_content": eval_messages[0].content,
        "final_message": result["messages"][-1].content,
    }


async def scenario_concurrency_option() -> dict[str, Any]:
    """`max_subagent_concurrency=4` constructs and a trivial eval works."""
    middleware = CodeInterpreterMiddleware(max_subagent_concurrency=4)
    model = FakeChatModel(
        messages=iter(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "eval",
                            "args": {"code": "2 + 2"},
                            "id": "e_1",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessage(content="ok"),
            ]
        )
    )
    agent = create_deep_agent(
        model=model,
        middleware=[middleware],
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": "spike-concurrency"}}
    result = await agent.ainvoke(
        {"messages": [HumanMessage(content="Compute.")]}, config
    )
    assert not (isinstance(result, dict) and "__interrupt__" in result), result
    tool_contents = [
        str(message.content)
        for message in result["messages"]
        if isinstance(message, ToolMessage)
    ]
    assert any("4" in content for content in tool_contents), tool_contents
    return {
        "constructed_with": 4,
        "trivial_eval_result": tool_contents,
        "final_message": result["messages"][-1].content,
    }


async def scenario_subagent_identity_events() -> dict[str, Any]:
    """Where the subagent identity is observable: `custom` stream events.

    The parent-level interrupt payload (HITLRequest) carries the tool name and
    args but not the subagent name. The `subagent` custom events emitted by
    `langchain_quickjs._subagent` carry `subagent_type` and `label`, and the
    checkpoint namespace ties the interrupted child run to its dispatch.
    """
    writes: Counter[str] = Counter()
    middleware = CodeInterpreterMiddleware()
    agent = create_deep_agent(
        model=_outer_model(),
        middleware=[middleware],
        subagents=[_child_spec(writes)],
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": "spike-identity"}}
    payload: Any = {"messages": [HumanMessage(content="Run the writer.")]}
    events: list[dict[str, Any]] = []
    rounds = 0
    for _ in range(MAX_ROUNDS + 2):
        async for mode, chunk in agent.astream(
            payload, config, stream_mode=["custom", "updates"]
        ):
            if mode == "custom" and chunk.get("type") == "subagent":
                events.append(chunk)
        snapshot = await agent.aget_state(config)
        if not snapshot.interrupts:
            break
        rounds += 1
        payload = Command(
            resume={item.id: {"decisions": [{"type": "approve"}]} for item in snapshot.interrupts}
        )
    else:
        msg = "subagent identity scenario did not finish"
        raise AssertionError(msg)

    starts = [e for e in events if e.get("phase") == "start"]
    completes = [e for e in events if e.get("phase") == "complete"]
    assert starts, f"no start events: {events}"
    assert all(e["subagent_type"] == "writer" for e in starts), starts
    # An interrupted dispatch re-emits `start` with the same id on replay;
    # the id is the idempotency key (SubagentStartEvent docstring).
    start_ids = {e["id"] for e in starts}
    assert len(start_ids) == 1, f"dispatch id changed across replays: {start_ids}"
    assert all(e.get("eval_id") == "eval_1" for e in starts), starts
    assert completes, f"no complete events: {events}"
    assert {e["id"] for e in completes} == start_ids, events
    assert writes == Counter({WRITE_PATH: 1}), f"side effects: {dict(writes)}"
    snapshot = await agent.aget_state(config)
    assert not snapshot.interrupts

    return {
        "subagent_events": events,
        "resume_rounds": rounds,
        "side_effect_count": dict(writes),
    }


SCENARIOS: list[tuple[str, Any]] = [
    ("hitl_approve", scenario_hitl_approve),
    ("hitl_reject", scenario_hitl_reject),
    ("subagent_identity_events", scenario_subagent_identity_events),
    ("concurrency_option", scenario_concurrency_option),
]


async def _run_scenario(name: str, scenario: Any) -> dict[str, Any]:
    """Run one scenario, printing its payload dump for the report."""
    print(f"\n{'=' * 72}\nSCENARIO: {name}\n{'=' * 72}", flush=True)
    outcome = await scenario()
    print(_dump(outcome), flush=True)
    return outcome


def main() -> int:
    """Run every scenario; return 0 when all pass."""
    failures: list[str] = []
    for name, scenario in SCENARIOS:
        try:
            asyncio.run(_run_scenario(name, scenario))
        except Exception:
            failures.append(name)
            print(f"SCENARIO {name} FAILED:\n{traceback.format_exc()}", flush=True)
    print(f"\n{'=' * 72}")
    if failures:
        print(f"RESULT: FAIL ({', '.join(failures)})")
        return 1
    print("RESULT: PASS (all scenarios met their assertions)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
