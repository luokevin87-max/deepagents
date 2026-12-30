"""Event names, payload TypedDicts, and stored event envelopes for agent runs."""

from typing import Any, Literal, NotRequired, TypedDict

AgentEventType = Literal[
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
]

AGENT_EVENT_TYPES: tuple[str, ...] = (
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

AGENT_TERMINAL_EVENT_TYPES = frozenset({"run.completed", "run.failed", "run.cancelled"})


class RunStartedData(TypedDict):
    """Payload for `run.started`."""

    run_id: str
    thread_id: str
    agent_id: str
    agent_version: int


class MessageDeltaData(TypedDict):
    """Payload for `message.delta`."""

    text: str
    role: Literal["main", "subagent"]
    agent_name: str
    message_id: str


class MessageCompletedData(TypedDict):
    """Payload for `message.completed`."""

    text: str
    role: Literal["main", "subagent"]
    agent_name: str
    message_id: str


class ToolStartedData(TypedDict):
    """Payload for `tool.started`."""

    tool_call_id: str
    name: str
    args_redacted: dict[str, Any]


class ToolFinishedData(TypedDict):
    """Payload for `tool.finished`."""

    tool_call_id: str
    name: str
    status: str
    summary_redacted: str
    duration_ms: float


class SubagentStartedData(TypedDict):
    """Payload for `subagent.started`."""

    subagent_id: str
    name: str
    status: str
    duration_ms: NotRequired[float]


class SubagentFinishedData(TypedDict):
    """Payload for `subagent.finished`."""

    subagent_id: str
    name: str
    status: str
    duration_ms: NotRequired[float]


class MemoryUsageData(TypedDict):
    """Payload for `memory.usage` including optional budget and usage metrics."""

    loaded_skills: list[str]
    injected_bytes: int
    read_memory_paths: list[str]
    total_tokens: NotRequired[int]
    cost_usd: NotRequired[float]
    model_call_run_limit: NotRequired[int]
    model_calls_used: NotRequired[int]
    tool_call_run_limit: NotRequired[int]
    tool_calls_used: NotRequired[int]
    max_total_tokens: NotRequired[int]
    max_cost_usd: NotRequired[float]


class InterruptItem(TypedDict):
    """One pending LangGraph interrupt in `run.interrupted`."""

    id: str
    action_requests: list[dict[str, Any]]
    review_configs: list[dict[str, Any]]


class RunInterruptedData(TypedDict):
    """Payload for `run.interrupted`."""

    interrupts: list[InterruptItem]


class RunCompletedData(TypedDict):
    """Payload for `run.completed`."""

    output_summary_redacted: str
    total_tokens: int
    cost_usd: float
    duration_ms: float


class RunFailedData(TypedDict):
    """Payload for `run.failed`."""

    error: str
    error_code: NotRequired[str]


class RunCancelledData(TypedDict):
    """Payload for `run.cancelled`."""

    reason: str


class AgentEventEnvelope(TypedDict):
    """Stored or replayed per-run event envelope."""

    run_id: str
    seq: int
    type: AgentEventType
    data: dict[str, Any]
    ts: str


ChatEventRow = AgentEventEnvelope
