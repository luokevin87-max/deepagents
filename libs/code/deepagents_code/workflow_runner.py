"""Foreground workflow execution helpers.

The dynamic-workflow M1 slice runs scripts in the foreground: the CLI reads and
validates the script, then the server executes it against the current thread's
agent tools through `langchain_quickjs.workflow.run_workflow`. The dedicated
`workflow_runner` graph for background runs arrives with M2 and reuses these
helpers.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

    from langchain_core.runnables import RunnableConfig
    from langchain_core.tools import BaseTool
    from langchain_quickjs import WorkflowBudget, WorkflowResult


def collect_agent_tools(agent: object) -> list[BaseTool]:
    """Return the tool objects bound to a compiled agent's tool node.

    LangGraph does not expose a public tool-enumeration API, so this reads the
    compiled graph's conventional `nodes["tools"].bound.tools_by_name` shape,
    matching `tool_catalog.collect_tools_from_agent`.

    Args:
        agent: Compiled agent graph.

    Returns:
        Bound tool objects in graph order; empty when the agent is not a local
        graph or binds no tools.
    """
    nodes = getattr(agent, "nodes", None)
    if not isinstance(nodes, Mapping):
        return []
    tool_node = getattr(nodes.get("tools"), "bound", None)
    tools_by_name = getattr(tool_node, "tools_by_name", None)
    if not isinstance(tools_by_name, Mapping):
        return []
    return [tool for name, tool in tools_by_name.items() if isinstance(name, str)]


async def run_workflow_for_agent(
    agent: object,
    script: str,
    *,
    workflow_name: str,
    state: Mapping[str, Any],
    config: RunnableConfig,
    budget: WorkflowBudget | None = None,
    stream_writer: Callable[[object], None] | None = None,
) -> WorkflowResult:
    """Execute a workflow script against a compiled agent's tools.

    Args:
        agent: Compiled agent graph (or any object exposing `nodes["tools"]`
            and optionally `store`).
        script: Full JavaScript workflow script text.
        workflow_name: Expected workflow name checked against `meta.name`.
        state: Graph state handed to the task tool runtime.
        config: Runnable config for the task tool runtime; should carry
            `configurable.thread_id`.
        budget: Workflow resource budget overrides.
        stream_writer: Receiver for subagent lifecycle events; defaults to a
            no-op sink.

    Returns:
        The workflow result envelope from `arun_workflow` (`outcome`,
        `result`, `phases`, `error`, ...).
    """
    from langchain_quickjs import arun_workflow
    from langgraph.prebuilt import ToolRuntime

    runtime = ToolRuntime(
        state=dict(state),
        context=None,
        config=config,
        stream_writer=stream_writer or _noop_writer,
        tool_call_id=f"workflow_{uuid.uuid4().hex}",
        store=getattr(agent, "store", None),
        tools=collect_agent_tools(agent),
    )
    return await arun_workflow(
        script,
        runtime,
        budget,
        expected_name=workflow_name,
    )


def _noop_writer(_event: object) -> None:
    """Drop one subagent lifecycle event."""
