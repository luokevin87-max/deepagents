"""Configuration-level call-limit guards for deep agents.

## Overview

`create_deep_agent` installs no call limits by default. This module provides
validated factories for the two upstream guard middleware so callers can opt
in through the `middleware=[...]` mount point of
[`create_deep_agent`][deepagents.graph.create_deep_agent] without changing
the default stack:

- `create_model_call_limit_middleware` wraps `ModelCallLimitMiddleware` and
  caps how many times the model may be called.
- `create_tool_call_limit_middleware` wraps `ToolCallLimitMiddleware` and
  caps how many times tools may be called.

Both factories refuse implicit defaults: at least one of `run_limit` and
`thread_limit` must be passed, every provided limit must be a positive `int`
(bools are rejected even though `bool` subclasses `int`), and `exit_behavior`
never falls through to an upstream default.

## Why `'continue'` is never offered

The upstream tool guard defaults to `exit_behavior="continue"`, which answers
an exceeded call with an error `ToolMessage` and lets the run continue. That
feeds the limit error back to the model, which then retries the same work
with slightly different arguments and extends the runaway loop instead of
stopping it. A guard the model can out-loop is not a guard, so neither
factory accepts `'continue'`. Callers who genuinely want model self-correction
can still construct the upstream middleware directly.

## Why the tool guard accepts only `'error'`

The model guard defaults to `'end'`: one model call produces one message, so
jumping to the end of the run is unambiguous. The tool guard cannot stop that
way. When a model emits several tool calls in one turn (parallel tool calls),
`'end'` skips the whole batch: calls within the limit never run either, each
skipped call is answered with an artificial error `ToolMessage` ("Execution
stopped before this tool call could run..."), and an explanatory `AIMessage`
ends the run. Two problems follow:

- The stop is silent: `invoke` returns normally, so an orchestrator cannot
  distinguish a guard stop from a finished run without parsing message text,
  and the artificial errors invite the model to retry on the next turn.
- In-limit work is discarded: a guard configured to allow N calls per run can
  still drop the Nth call because its over-limit sibling jumped the batch.

`'error'` instead raises `ToolCallLimitExceededError` from the `after_model`
hook before any tool in the exceeding batch executes, giving the caller a
catchable signal that cannot be confused with normal completion. The
`AIMessage` carrying the skipped calls is left in the checkpointed history,
and the deep agents stack's default `PatchToolCallsMiddleware` answers
dangling calls on the next run, so the thread stays resumable.

## `thread_limit` requires a checkpointer

`thread_limit` counts calls across multiple invocations of the same
`thread_id`. The count persists only through the agent's `checkpointer`;
without one, every invocation starts from zero and `thread_limit` silently
degenerates into a per-run limit. `run_limit` counts within a single
invocation and needs no checkpointer.
"""

from typing import Literal

from langchain.agents.middleware import ModelCallLimitMiddleware, ToolCallLimitMiddleware


def _validate_limit(name: str, value: int | None) -> None:
    """Validate one explicitly provided limit.

    Args:
        name: Parameter name used in the error message.
        value: The limit to validate, or `None` for "not set".

    Raises:
        ValueError: If `value` is set but not a positive `int`. Booleans are
            rejected even though `bool` subclasses `int`.
    """
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        msg = f"{name} must be a positive int, got {value!r}"
        raise ValueError(msg)


def _validate_limits(run_limit: int | None, thread_limit: int | None) -> None:
    """Validate the limit pair of a guard factory.

    Args:
        run_limit: Per-run limit, or `None`.
        thread_limit: Per-thread limit, or `None`.

    Raises:
        ValueError: If both limits are `None`, or if a provided limit is not a
            positive `int`.
    """
    if run_limit is None and thread_limit is None:
        msg = "At least one of run_limit or thread_limit must be set to a positive int"
        raise ValueError(msg)
    _validate_limit("run_limit", run_limit)
    _validate_limit("thread_limit", thread_limit)


def _validate_exit_behavior(behavior: str, allowed: tuple[str, ...]) -> None:
    """Validate `exit_behavior` against the behaviors a factory accepts.

    Args:
        behavior: The requested exit behavior.
        allowed: The behaviors this factory accepts.

    Raises:
        ValueError: If `behavior` is not in `allowed`.
    """
    if behavior not in allowed:
        msg = f"exit_behavior must be one of {allowed}, got {behavior!r}"
        raise ValueError(msg)


def create_model_call_limit_middleware(
    *,
    run_limit: int | None = None,
    thread_limit: int | None = None,
    exit_behavior: Literal["end", "error"] = "end",
) -> ModelCallLimitMiddleware:
    """Create a validated model-call guard for the `middleware=[...]` mount point.

    Caps how many times the model may be called and stops the run when a cap
    is reached. See the module docstring for why `'continue'` is not offered
    and why `thread_limit` requires a checkpointer.

    Args:
        run_limit: Maximum model calls allowed within a single invocation.
            Counted per run and never persisted across invocations.
        thread_limit: Maximum model calls allowed across all invocations of
            one `thread_id`. Requires a `checkpointer` on the agent; without
            one, the count resets each invocation and this degenerates into a
            per-run limit.
        exit_behavior: What to do when the limit is exceeded. `'end'` ends the
            run cleanly with an AI message reporting the exceeded limit;
            `'error'` raises `ModelCallLimitExceededError`.

    Returns:
        A `ModelCallLimitMiddleware` configured with the validated values.

    Raises:
        ValueError: If both limits are `None`; if a provided limit is not a
            positive `int` (bools are rejected); or if `exit_behavior` is
            neither `'end'` nor `'error'`.
    """
    _validate_limits(run_limit, thread_limit)
    _validate_exit_behavior(exit_behavior, ("end", "error"))
    return ModelCallLimitMiddleware(run_limit=run_limit, thread_limit=thread_limit, exit_behavior=exit_behavior)


def create_tool_call_limit_middleware(
    *,
    run_limit: int | None = None,
    thread_limit: int | None = None,
    tool_name: str | None = None,
    exit_behavior: Literal["error"] = "error",
) -> ToolCallLimitMiddleware:
    """Create a validated tool-call guard for the `middleware=[...]` mount point.

    Caps how many times tools may be called and raises when a cap is reached.
    See the module docstring for why `'continue'` is not offered, why only
    `'error'` is accepted here, and why `thread_limit` requires a
    checkpointer.

    Args:
        run_limit: Maximum tool calls allowed within a single invocation.
            Counts every tool call unless `tool_name` narrows the guard to one
            tool.
        thread_limit: Maximum tool calls allowed across all invocations of one
            `thread_id`. Requires a `checkpointer` on the agent; without one,
            the count resets each invocation and this degenerates into a
            per-run limit.
        tool_name: Name of a single tool to guard, or `None` to guard every
            tool the agent can call.
        exit_behavior: Only `'error'` is accepted: raising
            `ToolCallLimitExceededError` is the only stop signal that cannot
            be mistaken for normal completion or invite a model retry.

    Returns:
        A `ToolCallLimitMiddleware` configured with the validated values.

    Raises:
        ValueError: If both limits are `None`; if a provided limit is not a
            positive `int` (bools are rejected); if `tool_name` is neither
            `None` nor a non-empty string; or if `exit_behavior` is not
            `'error'`.
    """
    _validate_limits(run_limit, thread_limit)
    _validate_exit_behavior(exit_behavior, ("error",))
    if tool_name is not None and (not isinstance(tool_name, str) or not tool_name.strip()):
        msg = f"tool_name must be a non-empty string or None, got {tool_name!r}"
        raise ValueError(msg)
    return ToolCallLimitMiddleware(tool_name=tool_name, run_limit=run_limit, thread_limit=thread_limit, exit_behavior=exit_behavior)
