"""Fault-tolerance guide: layered exception interception and call guardrails.

Documentation-only module. It carries the deepagents fault-tolerance guide as
plain strings so documentation sites, REPLs, and tests can render or embed it
without adding runtime behavior to the import path. The guide covers the four
interception layers (tool/model call wrapper, node/graph fault tolerance,
outer call boundary, control-flow signals), at-least-once retry semantics and
write-tool idempotency, and the call-limit guardrails.

The statements in this module were verified against the pinned dependencies:
`langchain>=1.7.1,<2.0.0` (tested with 1.7.1) and `langgraph==1.3.6`.
"""

TOOL_ERROR_LAYER_EXAMPLE: str = '''\
"""Convert fixable tool execution errors into feedback; propagate the rest.

Mirrors the official `create_deep_agent` example: `ToolErrorMiddleware` comes
before `ToolRetryMiddleware`, and the retry middleware uses `on_failure="error"`
so the error handler sees every exception the retry layer lets through.
`model` and `search` are application-provided (a chat model and a tool).
"""

from langchain.agents.middleware import (
    ModelRetryMiddleware,
    ToolCallRequest,
    ToolErrorMiddleware,
    ToolRetryMiddleware,
)

from deepagents import create_deep_agent


def on_tool_error(exc: Exception, request: ToolCallRequest) -> str | None:
    """Return actionable feedback for `ValueError`; let everything else propagate."""
    if isinstance(exc, ValueError):
        return f"Check the input to `{request.tool_call['name']}` and try again."
    return None


agent = create_deep_agent(
    model=model,
    tools=[search],
    middleware=[
        ModelRetryMiddleware(max_retries=3),
        ToolErrorMiddleware(on_tool_error),
        ToolRetryMiddleware(
            max_retries=2,
            tools=["search"],
            retry_on=(TimeoutError, ConnectionError),
            on_failure="error",
        ),
    ],
)
'''

IDEMPOTENT_WRITE_TOOL_EXAMPLE: str = '''\
"""A write tool that is safe under at-least-once retries.

LangGraph replays node code when a run resumes (including after an
`interrupt()`) and retry middleware re-invokes tools, so a write tool can run
twice for one logical request. The caller-supplied `order_id` is the
idempotency key and the store dedupes repeats. In production the store is a
database table with a unique constraint on the key, not an in-memory dict.
"""

from langchain_core.tools import tool

_PROCESSED_ORDERS: dict[str, str] = {}


@tool
def place_order(order_id: str, item: str, amount_cents: int) -> str:
    """Charge for and place an order at most once per `order_id`."""
    if order_id in _PROCESSED_ORDERS:
        return f"Order {order_id} already processed: {_PROCESSED_ORDERS[order_id]}"
    outcome = f"placed order {order_id}: {amount_cents} cents for {item}"
    _PROCESSED_ORDERS[order_id] = outcome
    return outcome
'''

CALL_LIMIT_GUARD_EXAMPLE: str = '''\
"""Call guardrails with explicit numeric thresholds.

`run_limit`/`thread_limit` default to `None`, which means no limit: adding
the middleware without numbers is no guardrail at all. Never rely on
`ToolCallLimitMiddleware`'s default `exit_behavior="continue"`: it feeds the
limit error back to the model, which usually retries with different arguments
and prolongs the same loop. `thread_limit` counts across runs and therefore
requires a `checkpointer`. `recursion_limit` is not a substitute for these
limits: it counts graph super-steps, not tool calls. `model`, `search`, and
`checkpointer` are application-provided.
"""

from langchain.agents.middleware import (
    ModelCallLimitMiddleware,
    ToolCallLimitMiddleware,
)

from deepagents import create_deep_agent

guardrails = [
    ModelCallLimitMiddleware(run_limit=50, exit_behavior="end"),
    ToolCallLimitMiddleware(run_limit=100, exit_behavior="error"),
]

agent = create_deep_agent(
    model=model,
    tools=[search],
    middleware=guardrails,
    checkpointer=checkpointer,
)
'''

OUTER_BOUNDARY_EXAMPLE: str = '''\
"""The outer call boundary: resource cleanup and status mapping only.

The boundary around `graph.invoke`/`ainvoke` must not interpret graph-internal
errors and must never swallow control-flow signals: `interrupt()` raises
`GraphInterrupt` (a `GraphBubbleUp`, which subclasses `Exception`), so a bare
`except Exception:` here would eat it. Catch only specific exceptions you can
map, and always release resources in `finally`.
"""

from collections.abc import Callable
from typing import Any

from langchain_core.runnables import Runnable
from langgraph.errors import GraphRecursionError


class AgentRunBudgetExceeded(Exception):
    """The agent exhausted its super-step budget; map this to an HTTP status."""


def run_agent(
    agent: Runnable,
    thread_id: str,
    user_input: str,
    *,
    release: Callable[[], None],
) -> dict[str, Any]:
    """Invoke the agent at the service boundary, map budget errors, always clean up.

    Args:
        agent: A compiled agent runnable.
        thread_id: Conversation thread identifier.
        user_input: The user's message for this turn.
        release: Per-request cleanup (close the DB session, release the lock).

    Returns:
        The agent's final state.

    Raises:
        AgentRunBudgetExceeded: When the agent hits the super-step budget.
        GraphInterrupt: Propagates unchanged; the caller answers it with
            `Command(resume=...)` instead of treating it as a failure.
    """
    config = {"configurable": {"thread_id": thread_id}}
    try:
        return agent.invoke({"messages": [("user", user_input)]}, config)
    except GraphRecursionError as exc:
        raise AgentRunBudgetExceeded("agent exceeded its step budget") from exc
    finally:
        release()
'''

FAULT_TOLERANCE_GUIDE: str = f'''\
# Fault tolerance: layered interception and call guardrails

How to keep a deep agent from looping forever, survive transient failures, and
keep write tools safe when runs are retried or resumed. Everything here
configures existing middleware; you do not need custom retry logic.

## The four interception layers

An exception in an agent run is not one problem, and one broad `try/except` is
the wrong tool for all of them. Interception is layered: each layer catches
what it understands and lets everything else propagate.

| Layer | Catches | Misses by design | Where it lives | Example |
| --- | --- | --- | --- | --- |
| Tool/model call wrapper | Fixable errors (e.g. `ValueError`) as `ToolMessage`s | Bugs; stuck loops | `wrap_tool_call` hooks | Below |
| Node/graph fault tolerance | Transient network/rate-limit/timeout failures | Semantic errors | Node `retry_policy`/`error_handler` | Layer 2 |
| Outer call boundary | Cleanup, status mapping | Graph internals | `try`/`finally` around `invoke` | `OUTER_BOUNDARY_EXAMPLE` |
| Control-flow signals | None - pass-through only | - | `interrupt()` + `Command(resume=...)` | Layer 4 |

### Layer 1: tool/model call wrapper

Argument-binding and schema-validation errors never reach your handler:
`ToolNode` converts them into error `ToolMessage`s before the tool runs. The
wrapper layer handles exceptions raised during execution:

- `ToolErrorMiddleware(on_error)` turns selected execution errors into an
  error `ToolMessage` the model can act on. The handler is the middleware's
  first (positional) argument; it receives `(exc, request)` and returns content
  (a string) to feed the error back, or `None` to let the exception propagate
  and halt the run.
- Put `ToolErrorMiddleware` before `ToolRetryMiddleware`, and configure the
  retry middleware with `on_failure="error"` so the error handler sees every
  exception the retry layer lets through.
- Only convert errors the model can plausibly fix (bad arguments, `ValueError`).
  Do not blindly swallow implementation bugs: an `AttributeError` fed back to
  the model just produces more broken calls.

```python
{TOOL_ERROR_LAYER_EXAMPLE}
```

### Layer 2: node/graph fault tolerance

Transient failures - network resets, rate limits, timeouts - belong in the
retry layer, not in tool-error handlers:

- Per node: `StateGraph.add_node(..., retry_policy=RetryPolicy(max_attempts=3))`
  plus `error_handler=...`; the handler receives a `NodeError` naming the
  failed node and its exception.
- For model calls: `ModelRetryMiddleware(max_retries=...)` with backoff.
- The `deepagents` CLI package (`deepagents_code`) ships its own
  `CodeModelRetryMiddleware`; that is a CLI-side capability, not part of the
  SDK surface. SDK users should use the public
  `langchain.agents.middleware.ModelRetryMiddleware`, and must not import
  private or CLI-internal symbols from other packages.

### Layer 3: the outer call boundary

The code around `graph.invoke`/`ainvoke` in a service owns resource cleanup and
status mapping. It does not know graph internals, so it should not try to
interpret them:

- Map specific, expected failures (e.g. `GraphRecursionError` to a budget
  error or HTTP status); let unexpected exceptions propagate.
- Always release per-request resources in `finally`.
- Never swallow control-flow signals here (see layer 4). The async boundary
  mirrors this with `await agent.ainvoke(...)` and the same shape.

```python
{OUTER_BOUNDARY_EXAMPLE}
```

### Layer 4: control-flow signals (`interrupt()`)

`interrupt()` is a LangGraph control-flow signal, not a business exception.
Mechanics, verified in the langgraph source:

- The first `interrupt(value)` call in a node raises `GraphInterrupt` - a
  subclass of `GraphBubbleUp`, which subclasses `Exception` (not `BaseException`)
  - and suspends the run; the client sees the interrupt payload in the result.
- Resume with `Command(resume=...)`. The graph re-executes the node from the
  start; `interrupt()` calls are matched to resume values by their order in the
  node. A checkpointer is required.
- Because `GraphBubbleUp` subclasses `Exception`, a bare `except Exception:`
  swallows it silently. That is exactly why the rules below matter.

Rules:

- Do not wrap `interrupt()` call sites in business `try`/`except`. Catch only
  specific, recoverable business exceptions (`ValueError`, `TimeoutError`, ...).
  If you must catch broadly, re-raise control flow first:

```python
try:
    ...
except GraphBubbleUp:
    raise  # interrupts and parent commands must propagate
except ValueError:
    ...  # handle the business error
```

- Retries and error handlers must not treat an interrupt as a failure to
  retry. `ToolErrorMiddleware` and `ToolNode` both re-raise `GraphBubbleUp`
  before any handler sees it (verified in source), and `ToolNode` never turns
  an invalid resume value into a model-facing message - it propagates so the
  interrupt can be answered again.
- `GraphRecursionError` is not a `GraphBubbleUp`: it subclasses
  `RecursionError` and is a real failure to handle at the outer boundary.

## Retries are at-least-once: write tools must be idempotent

Retrying a run, resuming after an `interrupt()`, or recovering a failed node
replays node code - including every tool call in it. Delivery is therefore
at-least-once: a tool that writes (places orders, charges cards, sends email,
writes rows) can run twice for one logical request.

Make every write tool idempotent:

- Take an idempotency key from the caller (e.g. `order_id`) and dedupe on it.
- Back it with a unique constraint in the store, not only an in-memory dict,
  if processes can restart.
- Return the same outcome for a repeated key instead of writing again.

Wrong - every replay charges again:

```python
def charge_card(amount_cents: int) -> str:
    """Not idempotent: a retried call charges a second time."""
    return _payment_provider.charge(amount_cents)
```

Right - the idempotency key makes a replay a no-op:

```python
{IDEMPOTENT_WRITE_TOOL_EXAMPLE}
```

## Call guardrails: configure limits explicitly

Call-limit middleware ships upstream; the failure mode is not configuring it:

- `ModelCallLimitMiddleware(run_limit=..., exit_behavior="end")` caps model
  calls per run. Valid `exit_behavior` values are `"end"` and `"error"`
  (default `"end"`).
- `ToolCallLimitMiddleware(run_limit=..., exit_behavior="error")` caps tool
  calls. Its default is `exit_behavior="continue"`, which feeds the limit
  error back to the model; the model usually retries with different arguments
  and prolongs the same loop. Never rely on the default.
- For the global tool limit prefer `"error"` over `"end"`: it raises
  `ToolCallLimitExceededError`, an explicit exception the outer boundary can
  catch and map. Historical note: on langchain 1.2.x, `exit_behavior="end"`
  raised `NotImplementedError` when the same `AIMessage` still had other
  pending tool calls (parallel tool calling); the pinned langchain (>=1.7.1,
  tested with 1.7.1) instead injects an explanatory `ToolMessage` for every
  pending call and jumps to end. `"error"` sidesteps the whole question and
  keeps the stop-loss explicit.
- Thresholds must be explicit numbers. `run_limit`/`thread_limit` default to
  `None`, which means no limit: adding the middleware without numbers is no
  guardrail at all.
- `thread_limit` counts across runs and therefore requires a `checkpointer`;
  without one, every run starts from zero.
- `recursion_limit` (hardcoded to `9_999` by `create_deep_agent`) counts Pregel
  super-steps, not tool or model calls: one turn can issue dozens of tool
  calls within a handful of super-steps. It is a last-resort backstop, not a
  loop guard.

```python
{CALL_LIMIT_GUARD_EXAMPLE}
```

Deep Agents also ships validated factories in `deepagents.middleware` that
wrap these two upstream middleware with guardrail-safe defaults and reject
misconfiguration up front: `create_model_call_limit_middleware` (requires an
explicit `run_limit` and/or `thread_limit`, `exit_behavior="end"` by default
or `"error"`, never `"continue"`) and `create_tool_call_limit_middleware`
(`exit_behavior="error"` only). They add no thresholds of their own and are
mounted explicitly through `middleware=[...]`.

## Subagents need their own guardrails

The `task()` tool runs subagents as separate agents, and they do not inherit
the main agent's user `middleware` list (verified in
`deepagents/middleware/subagents.py` and the assembly in `deepagents/graph.py`):

- Declarative subagents receive only their own spec's `middleware` (plus
  human-in-the-loop middleware from `interrupt_on` and required internal
  middleware). Tools are inherited from the parent unless the spec declares
  its own.
- Only experimental `mode="fork"` subagents inherit the parent's custom
  middleware list; spec entries replace inherited entries with the same name.
- The auto-added `general-purpose` subagent inherits only user middleware that
  replaces one of its default slots by name.

So a `ModelCallLimitMiddleware` or `ToolCallLimitMiddleware` configured on the
main agent does not bound what subagents do. Dynamic workflows and subagents
must inject their own limits: put the guardrail middleware in each `SubAgent`
spec, or compile each `CompiledSubAgent` with it.
'''
