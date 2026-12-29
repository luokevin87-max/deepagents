"""Model-driven fixed `agent` node execution with call-limit middlewares.

Templates with `AgentTemplate.model is not None` run `create_agent` with
`CallLimitConfig(model_run_limit=limits.model_call_run_limit or 10,
tool_run_limit=limits.tool_call_run_limit or 20, model_exit_behavior=...)` and a
prompt combining business inputs, node `instructions`, and `playbook_context`.

Pure fixture templates (`model is None`, custom `runner`) keep running their
registered Python callable unchanged so deterministic templates and existing
tests stay backward compatible; they remain bounded by run-level workflow
limits (`limits.run_timeout_seconds`, `limits.max_node_executions`, node
`timeout_seconds`) rather than inner LLM tool loops.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal

from deepagents.middleware import NoProgressDetectedError, NoProgressMiddleware
from langchain.agents import create_agent
from langchain.agents.middleware.model_call_limit import ModelCallLimitExceededError
from langchain.agents.middleware.tool_call_limit import ToolCallLimitExceededError
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage

from workflow_platform.limits import CallLimitConfig

if TYPE_CHECKING:
    from langchain_core.language_models import BaseChatModel
    from langchain_core.tools import BaseTool

DEFAULT_MODEL_CALL_RUN_LIMIT = 10
DEFAULT_TOOL_CALL_RUN_LIMIT = 20
_LIMIT_END_MARKER = "Model call limits exceeded"


def _message_text(message: BaseMessage) -> str:
    """Extract plain text from a message's string or block content."""
    content = message.content
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for block in content:
        if isinstance(block, Mapping) and block.get("type") == "text":
            parts.append(str(block.get("text") or ""))
        elif isinstance(block, str):
            parts.append(block)
    return "\n".join(p for p in parts if p)


def _build_system_prompt(
    title: str,
    output_schema: Mapping[str, Any],
    *,
    instructions: str | None,
    playbook_context: str,
) -> str:
    """Build system prompt combining role, instructions, output schema, and playbook."""
    lines = [f"你是固定工作流中的 AI 助手「{title}」。请根据用户输入完成任务。"]
    if instructions:
        lines.append(f"补充要求: {instructions}")
    lines.append(f"请返回一个 JSON 对象作为结果,尽量符合以下 output_schema: {json.dumps(dict(output_schema), ensure_ascii=False)}")
    if playbook_context.strip():
        lines.append(f"## 场景 Playbook 经验(参考并核对当前输入)\n{playbook_context}")
    return "\n\n".join(lines)


def _parse_agent_output(text: str) -> dict[str, Any]:
    """Parse model text into a dict result, falling back to `text`/`result` keys."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        cleaned = cleaned.removeprefix("json")
        cleaned = cleaned.strip()
    try:
        parsed = json.loads(cleaned)
    except (TypeError, ValueError):
        parsed = None
    if isinstance(parsed, dict):
        return dict(parsed)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if 0 <= start < end:
        try:
            candidate = json.loads(cleaned[start : end + 1])
        except (TypeError, ValueError):
            candidate = None
        if isinstance(candidate, dict):
            return dict(candidate)
    return {"text": text, "result": text}


def _check_end_limit_message(messages: Sequence[BaseMessage], model_limit: int) -> None:
    """Raise explicit limit error when model limit `exit_behavior='end'` stopped run."""
    ai_messages = [m for m in messages if isinstance(m, AIMessage)]
    if ai_messages and _LIMIT_END_MARKER in _message_text(ai_messages[-1]):
        msg = f"模型调用次数超限 (Model call limit exceeded, limit={model_limit}): {_message_text(ai_messages[-1])}"
        raise RuntimeError(msg)


async def run_model_agent(
    *,
    title: str,
    model: BaseChatModel,
    tools: Sequence[BaseTool],
    output_schema: Mapping[str, Any],
    inputs: Mapping[str, Any],
    limits: Mapping[str, Any] | None = None,
    instructions: str | None = None,
    model_exit_behavior: Literal["end", "error"] = "end",
    no_progress_threshold: int | None = None,
    recursion_limit: int | None = None,
) -> dict[str, Any]:
    """Run a model-driven fixed agent node under `CallLimitConfig` middleware.

    Args:
        title: Human-readable node/template title for the prompt.
        model: Chat model instance used by `create_agent`.
        tools: Tools bound to the inner agent loop.
        output_schema: Expected node output JSON schema (prompt hint).
        inputs: Resolved node inputs; optional `playbook_context` key is placed
            into the system prompt rather than treated as a business field.
        limits: Node `config.limits` (`model_call_run_limit`, `tool_call_run_limit`).
        instructions: Optional node `config.instructions` text.
        model_exit_behavior: `"end"` or `"error"` for model call limit.
        no_progress_threshold: Optional consecutive identical tool-call limit.
        recursion_limit: Optional outer graph recursion limit override; bounded
            from `model_limit` by default so inner loops never recurse unbounded.

    Returns:
        Dict result produced by the model (parsed JSON object when possible).

    Raises:
        RuntimeError: With explicit Chinese/English limit text when a model or
            tool call limit is exceeded. `GraphBubbleUp` is never caught here.
    """
    raw_model_limit = (limits or {}).get("model_call_run_limit")
    raw_tool_limit = (limits or {}).get("tool_call_run_limit")
    model_limit = int(raw_model_limit) if raw_model_limit is not None else DEFAULT_MODEL_CALL_RUN_LIMIT
    tool_limit = int(raw_tool_limit) if raw_tool_limit is not None else DEFAULT_TOOL_CALL_RUN_LIMIT
    call_config = CallLimitConfig(
        model_run_limit=model_limit,
        tool_run_limit=tool_limit,
        model_exit_behavior=model_exit_behavior,
    )
    playbook_context = inputs.get("playbook_context")
    playbook_text = playbook_context if isinstance(playbook_context, str) else ""
    business_inputs = {k: v for k, v in inputs.items() if k != "playbook_context"}
    system_prompt = _build_system_prompt(
        title,
        output_schema,
        instructions=instructions,
        playbook_context=playbook_text,
    )
    middleware: list[Any] = list(call_config.to_middleware())
    if no_progress_threshold is not None and no_progress_threshold > 0:
        middleware.append(NoProgressMiddleware(threshold=no_progress_threshold, exit_behavior="error"))
    graph = create_agent(
        model=model,
        tools=list(tools),
        system_prompt=system_prompt,
        middleware=middleware,
    )
    bounded_recursion = max(10, min(int(recursion_limit), 500)) if recursion_limit is not None else max(30, min(model_limit * 8, 500))
    try:
        state = await graph.ainvoke(
            {"messages": [HumanMessage(content=json.dumps(business_inputs, ensure_ascii=False, default=str))]},
            config={"recursion_limit": bounded_recursion},
        )
    except ModelCallLimitExceededError as exc:
        msg = f"模型调用次数超限 (Model call limit exceeded, limit={model_limit}): {exc}"
        raise RuntimeError(msg) from exc
    except ToolCallLimitExceededError as exc:
        msg = f"工具调用次数超限 (Tool call limit exceeded, limit={tool_limit}): {exc}"
        raise RuntimeError(msg) from exc
    except NoProgressDetectedError as exc:
        msg = f"工具重复调用无进展 (No progress detected): {exc}"
        raise RuntimeError(msg) from exc
    messages = list(state.get("messages") or ())
    _check_end_limit_message(messages, model_limit)
    last_ai = next((m for m in reversed(messages) if isinstance(m, AIMessage)), None)
    text = _message_text(last_ai) if last_ai is not None else ""
    return _parse_agent_output(text)


__all__ = ["DEFAULT_MODEL_CALL_RUN_LIMIT", "DEFAULT_TOOL_CALL_RUN_LIMIT", "run_model_agent"]
