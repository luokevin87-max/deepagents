"""Reusable call-limit guardrails for workflow agent nodes.

Defaults are not guardrails: both limit middlewares default to unlimited
counts, and `ToolCallLimitMiddleware` defaults to `exit_behavior="continue"`,
which feeds the overrun message back to the model and lets it keep looping on
the same call. `CallLimitConfig` forces explicit positive counts and a safe
exit behavior, per the loop-guard plan (optimization note 05, P0).
"""

from dataclasses import dataclass
from typing import Literal

from langchain.agents.middleware import ModelCallLimitMiddleware, ToolCallLimitMiddleware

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
