"""No-progress detection middleware for repeated tool calls.

Call-count guards in `deepagents.middleware.loop_guard` cap how many calls an
agent may make in total; they do not distinguish a converging loop from a
stuck loop that keeps re-issuing the exact same call. `NoProgressMiddleware`
fills the complementary half: it watches the tool calls issued in the current
user turn and stops the agent when one tool-call signature repeats without
progress.

Design notes:

- **Orthogonal to call limits**: this middleware bounds repetition, not total
  volume. A varied, productive loop that makes many distinct calls never
  triggers it, while a tiny loop repeating one call can be stopped long before
  a call-count cap is reached.
- **Pure function of current-turn messages**: signatures are derived on every
  `before_model` from the messages after the most recent `HumanMessage`.
  Nothing is accumulated in private state, so checkpoint replay or interrupt
  resumption cannot double-count calls, and a fresh user instruction (e.g.
  explicitly asking to re-run the same query) always starts with a clean slate.
- **Canonical argument hashing**: arguments are serialized as compact JSON
  with sorted keys and hashed with SHA-256, so argument dict key order does not
  affect identity while distinct argument values remain distinct.
- **Window and threshold**: triggers when a single signature appears at least
  `threshold` times among the last `window` tool calls of the current turn. The
  default `window=None` resolves to `threshold`, which means strict consecutive
  repetition. Widening `window` also catches small-period cycles (e.g. `A, B,
  A, B` with `threshold=4, window=6`).
- **Never `continue`**: `'end'` (default) stops cleanly with an explicit AI
  message; `'error'` raises `NoProgressDetectedError`. Feeding a warning back
  to the model is never offered because it invites further looping.

The default `threshold=3` is a conservative starting value, not a formally
calibrated benchmark optimum; callers can tune `threshold` and `window`
explicitly for their domain.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from typing import TYPE_CHECKING, Any, Literal

from langchain.agents.middleware.types import (
    AgentMiddleware,
    AgentState,
    ContextT,
    ResponseT,
    hook_config,
)
from langchain_core.messages import AIMessage, HumanMessage
from typing_extensions import override

if TYPE_CHECKING:
    from langchain_core.messages import AnyMessage, ToolCall
    from langgraph.runtime import Runtime

_HASH_HEX_CHARS = 16


def _validate_positive_int(name: str, value: int) -> None:
    """Validate that `value` is a positive `int` (rejecting `bool`)."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        msg = f"{name} must be a positive int, got {value!r}"
        raise ValueError(msg)


def tool_call_signature(tool_call: ToolCall) -> str:
    """Return a deterministic `<tool_name>:<sha256-prefix>` signature for a tool call.

    Args:
        tool_call: Tool call emitted by the model; uses `name` and `args`.

    Returns:
        A string combining the tool name with a 16-hex-character digest of the
        canonical JSON serialization of `args` (sorted keys, compact separators).
    """
    canonical = json.dumps(tool_call.get("args", {}), sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=repr)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:_HASH_HEX_CHARS]
    return f"{tool_call.get('name', '')}:{digest}"


def _current_turn_signatures(messages: list[AnyMessage], limit: int) -> list[str]:
    """Collect tool-call signatures after the last `HumanMessage`, most recent last.

    Only the final `limit` signatures of the current user turn are returned, so
    history from earlier user turns cannot contribute to a false positive.
    """
    collected: list[str] = []
    for message in reversed(messages):
        if isinstance(message, HumanMessage):
            break
        tool_calls = getattr(message, "tool_calls", None)
        if tool_calls:
            collected.extend(tool_call_signature(tc) for tc in reversed(tool_calls))
    collected.reverse()
    return collected[-limit:]


def _find_repeated_signature(signatures: list[str], threshold: int) -> tuple[str, int] | None:
    """Return `(signature, count)` when a signature meets `threshold` in the window.

    When multiple signatures qualify, picks the one whose latest occurrence is
    most recent so the reported cause matches the tool call just attempted.
    """
    counts = Counter(signatures)
    for signature in reversed(signatures):
        if counts[signature] >= threshold:
            return signature, counts[signature]
    return None


def _stop_message(signature: str, count: int, window_size: int) -> str:
    tool_name = signature.split(":", 1)[0]
    return (
        f"No progress detected: tool '{tool_name}' was called with identical arguments "
        f"{count} times within the last {window_size} tool calls. Stopping repeated calls."
    )


class NoProgressDetectedError(Exception):
    """Raised when `NoProgressMiddleware` is configured with `exit_behavior='error'`."""

    def __init__(self, signature: str, count: int, window_size: int) -> None:
        """Initialize with the repeated signature and observed occurrence count.

        Args:
            signature: Tool-call signature (`<tool_name>:<hash>`) that repeated.
            count: Occurrences of `signature` inside the inspected window.
            window_size: Number of recent tool calls inspected.
        """
        self.signature = signature
        self.tool_name = signature.split(":", 1)[0]
        self.count = count
        self.window_size = window_size
        super().__init__(_stop_message(signature, count, window_size))


class NoProgressMiddleware(AgentMiddleware[AgentState[ResponseT], ContextT, ResponseT]):
    """Stop an agent that repeats identical tool calls without making progress.

    Mount explicitly in the user `middleware=[...]` list of `create_deep_agent`.
    This middleware is never added to the default stack, and its defaults are
    safe to override per deployment.

    Example:
        ```python
        from deepagents import create_deep_agent
        from deepagents.middleware import NoProgressMiddleware

        agent = create_deep_agent(
            model=model,
            middleware=[NoProgressMiddleware(threshold=3)],
        )
        ```
    """

    def __init__(
        self,
        *,
        threshold: int = 3,
        window: int | None = None,
        exit_behavior: Literal["end", "error"] = "end",
    ) -> None:
        """Initialize the no-progress detector.

        Args:
            threshold: Minimum number of occurrences of one identical tool-call
                signature required inside the window to stop the run.
            window: Number of most recent tool calls in the current user turn
                to inspect. Defaults to `threshold` (strict consecutive
                repetition). Must be greater than or equal to `threshold`.
            exit_behavior: `'end'` stops the run cleanly with an explanatory
                `AIMessage`; `'error'` raises `NoProgressDetectedError`.

        Raises:
            ValueError: If `threshold` or `window` is not a positive `int`, if
                `window < threshold`, or if `exit_behavior` is invalid.
        """
        super().__init__()
        _validate_positive_int("threshold", threshold)
        resolved_window = threshold if window is None else window
        _validate_positive_int("window", resolved_window)
        if resolved_window < threshold:
            msg = f"window ({resolved_window}) must be >= threshold ({threshold})"
            raise ValueError(msg)
        if exit_behavior not in {"end", "error"}:
            msg = f"exit_behavior must be 'end' or 'error', got {exit_behavior!r}"
            raise ValueError(msg)
        self.threshold = threshold
        self.window = resolved_window
        self.exit_behavior = exit_behavior

    def _check(self, state: AgentState[ResponseT]) -> tuple[str, int] | None:
        """Inspect current-turn tool calls and return a qualifying repetition."""
        signatures = _current_turn_signatures(state.get("messages", []), self.window)
        return _find_repeated_signature(signatures, self.threshold)

    @hook_config(can_jump_to=["end"])
    @override
    def before_model(self, state: AgentState[ResponseT], runtime: Runtime[ContextT]) -> dict[str, Any] | None:
        """Stop before the next model call when a tool-call signature repeats.

        Args:
            state: Current agent state with message history.
            runtime: LangGraph runtime context.

        Returns:
            A jump-to-end update with a stop message under `'end'`, or `None`
            when no repetition threshold is met.

        Raises:
            NoProgressDetectedError: Under `exit_behavior='error'` on repetition.
        """
        repetition = self._check(state)
        if repetition is None:
            return None
        signature, count = repetition
        if self.exit_behavior == "error":
            raise NoProgressDetectedError(signature, count, self.window)
        return {"jump_to": "end", "messages": [AIMessage(content=_stop_message(signature, count, self.window))]}

    @hook_config(can_jump_to=["end"])
    @override
    async def abefore_model(self, state: AgentState[ResponseT], runtime: Runtime[ContextT]) -> dict[str, Any] | None:
        """Async counterpart of `before_model`, sharing its pure logic."""
        return self.before_model(state, runtime)
