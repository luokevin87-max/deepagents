"""Reusable call-limit guardrails for workflow agent nodes.

Defaults are not guardrails: both limit middlewares default to unlimited
counts, and `ToolCallLimitMiddleware` defaults to `exit_behavior="continue"`,
which feeds the overrun message back to the model and lets it keep looping on
the same call. `CallLimitConfig` forces explicit positive counts and a safe
exit behavior, per the loop-guard plan (optimization note 05, P0).
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from langchain.agents.middleware import ModelCallLimitMiddleware, ToolCallLimitMiddleware
from typing_extensions import TypeIs

if TYPE_CHECKING:
    from workflow_platform.ir.schema import WorkflowIR

DEFAULT_LIMITS: dict[str, Any] = {
    "run_timeout_seconds": 1800,
    "max_node_executions": 200,
}
MAX_RUN_TIMEOUT_SECONDS = 86400.0
MAX_NODE_EXECUTIONS_LIMIT = 10000
MAX_NODE_TIMEOUT_SECONDS = 3600.0
MAX_AGENT_MODEL_CALLS = 30
MAX_AGENT_TOOL_CALLS = 50
MAX_AGENT_INSTRUCTIONS_CHARS = 2000
AGENT_LIMIT_KEYS = ("model_call_run_limit", "tool_call_run_limit")

IssueAdder = Callable[..., None]


class NodeExecutionLimitExceededError(RuntimeError):
    """Raised when a run exceeds `limits.max_node_executions`."""


def is_positive_finite_number(value: object) -> TypeIs[int | float]:
    """Return True for positive finite int/float values (bools rejected)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0


def validate_node_timeout(node_id: str, title: str, raw_timeout: object, *, add_issue: IssueAdder) -> None:
    """Validate a node `timeout_seconds` override with Chinese diagnostics."""
    if is_positive_finite_number(raw_timeout) and float(raw_timeout) <= MAX_NODE_TIMEOUT_SECONDS:
        return
    add_issue(
        "timeout_invalid",
        f"节点「{title}」({node_id}) 的 timeout_seconds 必须是 0 到 {int(MAX_NODE_TIMEOUT_SECONDS)} 秒之间大于 0 的有限数字",
        node_id=node_id,
        field_path="config.timeout_seconds",
        suggestion_zh="填写大于 0 且不超过上限的秒数,例如 30 或 0.5",
    )


def validate_workflow_limits(ir: WorkflowIR, *, add_issue: IssueAdder) -> None:
    """Validate workflow-level `limits` and every explicit node `timeout_seconds`."""
    run_timeout = ir.limits.get("run_timeout_seconds", DEFAULT_LIMITS["run_timeout_seconds"])
    max_exec = ir.limits.get("max_node_executions", DEFAULT_LIMITS["max_node_executions"])
    if not (is_positive_finite_number(run_timeout) and float(run_timeout) <= MAX_RUN_TIMEOUT_SECONDS):
        add_issue(
            "limits_invalid",
            f"全局运行超时 limits.run_timeout_seconds 必须是大于 0 且不超过 {int(MAX_RUN_TIMEOUT_SECONDS)} 秒的数字",
            field_path="limits.run_timeout_seconds",
        )
    if isinstance(max_exec, bool) or not isinstance(max_exec, int) or not 1 <= max_exec <= MAX_NODE_EXECUTIONS_LIMIT:
        add_issue(
            "limits_invalid",
            f"全局节点执行上限 limits.max_node_executions 必须是 1 到 {MAX_NODE_EXECUTIONS_LIMIT} 之间的整数",
            field_path="limits.max_node_executions",
        )
    for node in ir.nodes:
        if node.config.get("timeout_seconds") is not None:
            validate_node_timeout(node.id, node.display_name(), node.config.get("timeout_seconds"), add_issue=add_issue)


def validate_agent_node_config(node_id: str, title: str, config: Mapping[str, Any], *, add_issue: IssueAdder) -> None:
    """Validate optional `instructions` and per-node `limits` on an `agent` node."""
    instructions = config.get("instructions")
    if instructions is not None:
        if not isinstance(instructions, str):
            add_issue(
                "agent_instructions_invalid",
                f"AI 助手节点「{title}」的补充要求必须是文本",
                node_id=node_id,
                field_path="config.instructions",
            )
        elif len(instructions) > MAX_AGENT_INSTRUCTIONS_CHARS:
            add_issue(
                "agent_instructions_too_long",
                f"AI 助手节点「{title}」的补充要求最多 {MAX_AGENT_INSTRUCTIONS_CHARS} 个字符,当前 {len(instructions)} 个",
                node_id=node_id,
                field_path="config.instructions",
            )
    limits = config.get("limits")
    if limits is None:
        return
    if not isinstance(limits, Mapping):
        add_issue(
            "agent_limits_invalid",
            f"AI 助手节点「{title}」的 limits 必须是对象",
            node_id=node_id,
            field_path="config.limits",
        )
        return
    for key in limits:
        if key not in AGENT_LIMIT_KEYS:
            add_issue(
                "agent_limit_unknown",
                f"AI 助手节点「{title}」的限额字段「{key}」不受支持,仅支持 model_call_run_limit 与 tool_call_run_limit",
                node_id=node_id,
                field_path=f"config.limits.{key}",
            )
    _validate_agent_limit(node_id, title, limits, "model_call_run_limit", MAX_AGENT_MODEL_CALLS, add_issue=add_issue)
    _validate_agent_limit(node_id, title, limits, "tool_call_run_limit", MAX_AGENT_TOOL_CALLS, add_issue=add_issue)


def _validate_agent_limit(
    node_id: str,
    title: str,
    limits: Mapping[str, Any],
    key: str,
    upper: int,
    *,
    add_issue: IssueAdder,
) -> None:
    value = limits.get(key)
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= upper:
        add_issue(
            "agent_limit_invalid",
            f"AI 助手节点「{title}」的 {key} 必须是 1 到 {upper} 之间的整数",
            node_id=node_id,
            field_path=f"config.limits.{key}",
        )


ExitBehavior = Literal["end", "error"]
"""Exit behaviors accepted for the model-call limit; `"continue"` is rejected."""


@dataclass(frozen=True)
class CallLimitConfig:
    """Explicit call budgets for one agent node.

    Attributes:
        model_run_limit: Maximum model calls allowed in a single run.
        tool_run_limit: Maximum tool calls allowed in a single run.
        model_exit_behavior: What happens when the model-call limit is
            exceeded: `"end"` stops the agent cleanly, `"error"` raises.
            `"continue"` (feeding the error back to the model) is rejected
            because it lets the model keep hammering the same loop.
    """

    model_run_limit: int
    tool_run_limit: int
    model_exit_behavior: ExitBehavior = "end"

    def __post_init__(self) -> None:
        """Validate budgets eagerly so misconfiguration fails at construction."""
        _require_positive_int("model_run_limit", self.model_run_limit)
        _require_positive_int("tool_run_limit", self.tool_run_limit)
        if self.model_exit_behavior not in ("end", "error"):
            msg = (
                "model_exit_behavior must be 'end' or 'error', got "
                f"{self.model_exit_behavior!r}; 'continue' feeds overrun errors "
                "back to the model and is rejected"
            )
            raise ValueError(msg)

    def to_middleware(self) -> list[ModelCallLimitMiddleware | ToolCallLimitMiddleware]:
        """Build the limit middlewares enforcing this configuration.

        Returns:
            A `ModelCallLimitMiddleware` and a `ToolCallLimitMiddleware`, both
            with explicit `run_limit` values. The tool limit always exits with
            `"error"` so an overrun can never loop silently. The return type is
            the concrete union because `AgentMiddleware`'s state parameter is
            invariant, so no single parameterized base fits both middlewares.
        """
        return [
            ModelCallLimitMiddleware(
                run_limit=self.model_run_limit,
                exit_behavior=self.model_exit_behavior,
            ),
            ToolCallLimitMiddleware(run_limit=self.tool_run_limit, exit_behavior="error"),
        ]


def _require_positive_int(name: str, value: int) -> None:
    """Raise `ValueError` unless `value` is a positive integer.

    Args:
        name: Parameter name used in the error message.
        value: Candidate limit value; `None` and `bool` are rejected.

    Raises:
        ValueError: If `value` is not a positive integer.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        msg = f"{name} must be a positive integer, got {value!r}"
        raise ValueError(msg)
