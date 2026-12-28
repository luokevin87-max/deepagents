"""In-process run execution, status tracking, and SSE event fan-out."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Mapping
from typing import TYPE_CHECKING, Any, cast

from jsonschema import ValidationError as JsonSchemaError, validate as jsonschema_validate

from workflow_platform.compiler import compile_workflow
from workflow_platform.ir.schema import WorkflowIR, WorkflowIRValidationError
from workflow_platform.ir.validate import validate_workflow
from workflow_platform.storage.base import PlatformStorage, utc_now_iso

if TYPE_CHECKING:
    from langchain_core.runnables import RunnableConfig
    from langgraph.checkpoint.base import BaseCheckpointSaver

    from workflow_platform.registry import AgentRegistry, ToolRegistry

TERMINAL_EVENT_TYPES = frozenset({"run.completed", "run.failed", "run.cancelled"})
TERMINAL_RUN_STATUSES = frozenset({"succeeded", "failed", "cancelled"})
_HEARTBEAT_INTERVAL_SECONDS = 15.0
_STATUS_BY_NODE_EVENT = {
    "node.started": "running",
    "node.completed": "succeeded",
    "node.failed": "failed",
}


class RunInputValidationError(ValueError):
    """Raised when run `input` fails the workflow's `input_schema`."""


class WorkflowRunManager:
    """Runs compiled workflows in background tasks and streams `run.*`/`node.*` events."""

    def __init__(
        self,
        *,
        storage: PlatformStorage,
        checkpointer: BaseCheckpointSaver,
        agent_registry: AgentRegistry,
        tool_registry: ToolRegistry,
    ) -> None:
        """Bind storage, shared checkpointer, and registries."""
        self._storage = storage
        self._checkpointer = checkpointer
        self._agents = agent_registry
        self._tools = tool_registry
        self._tasks: set[asyncio.Task[None]] = set()
        self._subscribers: dict[str, set[asyncio.Queue[dict[str, Any]]]] = {}
        self._pub_lock = asyncio.Lock()

    async def start_run(
        self,
        ir_input: Mapping[str, Any] | WorkflowIR,
        input_data: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Validate IR and inputs, snapshot IR, and schedule background execution.

        Args:
            ir_input: Semantic Workflow IR to run (pinned snapshot at start).
            input_data: Entry inputs matching `input_schema`.

        Returns:
            Handle dict with `run_id`, `thread_id`, `status`, `workflow_id`.

        Raises:
            WorkflowIRValidationError: If IR validation report is invalid.
            RunInputValidationError: If input fails `input_schema`.
        """
        report = validate_workflow(ir_input, agent_registry=self._agents, tool_registry=self._tools)
        if not report.valid:
            raise WorkflowIRValidationError(report)
        ir = (
            ir_input.model_dump(mode="json")
            if isinstance(ir_input, WorkflowIR)
            else WorkflowIR.model_validate(dict(ir_input)).model_dump(mode="json")
        )
        try:
            jsonschema_validate(instance=dict(input_data), schema=ir["input_schema"])
        except JsonSchemaError as exc:
            msg = f"试运行输入参数不符合 input_schema 要求: {exc.message}"
            raise RunInputValidationError(msg) from exc

        run_id = uuid.uuid4().hex
        thread_id = str(uuid.uuid4())
        node_states = {
            node["id"]: {
                "status": "pending",
                "title": (node.get("config") or {}).get("title") or node["id"],
            }
            for node in ir["nodes"]
        }
        record = {
            "run_id": run_id,
            "thread_id": thread_id,
            "workflow_id": ir["workflow_id"],
            "status": "pending",
            "input_json": dict(input_data),
            "output_json": None,
            "error": None,
            "node_states": node_states,
            "started_at": utc_now_iso(),
            "finished_at": None,
        }
        await self._storage.create_run(record)
        task = asyncio.create_task(
            self._execute(run_id, thread_id, ir, dict(input_data), node_states),
            name=f"workflow-run:{run_id}",
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return {
            "run_id": run_id,
            "thread_id": thread_id,
            "status": "pending",
            "workflow_id": ir["workflow_id"],
        }

    async def _publish(self, run_id: str, event_type: str, data: dict[str, Any]) -> dict[str, Any]:
        envelope = await self._storage.append_event(run_id, event_type=event_type, ts=utc_now_iso(), data=data)
        async with self._pub_lock:
            queues = list(self._subscribers.get(run_id, ()))
        for queue in queues:
            queue.put_nowait(envelope)
        return envelope

    async def stream_events(self, run_id: str, *, after_seq: int = 0) -> AsyncIterator[dict[str, Any] | None]:
        """Subscribe to live events with gapless replay after `after_seq`.

        Subscribes to the in-memory queue before reading persisted history,
        then deduplicates by `seq` so no events are lost or repeated. Yields
        `None` as a heartbeat tick on idle timeout and stops after a terminal
        `run.completed`/`run.failed`/`run.cancelled` event.
        """
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        async with self._pub_lock:
            self._subscribers.setdefault(run_id, set()).add(queue)
        last_sent = after_seq
        try:
            history = await self._storage.list_events(run_id, after_seq=after_seq)
            saw_terminal = False
            for envelope in history:
                seq = int(envelope["seq"])
                if seq > last_sent:
                    last_sent = seq
                    yield envelope
                    saw_terminal = saw_terminal or envelope["type"] in TERMINAL_EVENT_TYPES
            while not saw_terminal:
                try:
                    envelope = await asyncio.wait_for(queue.get(), timeout=_HEARTBEAT_INTERVAL_SECONDS)
                except TimeoutError:
                    run = await self._storage.get_run(run_id)
                    if run is None or run.get("status") in TERMINAL_RUN_STATUSES:
                        break
                    yield None
                    continue
                seq = int(envelope["seq"])
                if seq <= last_sent:
                    continue
                last_sent = seq
                yield envelope
                saw_terminal = envelope["type"] in TERMINAL_EVENT_TYPES
        finally:
            async with self._pub_lock:
                subs = self._subscribers.get(run_id)
                if subs is not None:
                    subs.discard(queue)
                    if not subs:
                        self._subscribers.pop(run_id, None)

    async def _handle_node_event(
        self,
        run_id: str,
        node_states: dict[str, dict[str, Any]],
        event: dict[str, Any],
    ) -> None:
        node_id = str(event.get("node_id") or "")
        kind = str(event.get("kind") or "")
        status = _STATUS_BY_NODE_EVENT.get(kind, "running")
        entry = dict(node_states.get(node_id) or {})
        entry["status"] = status
        entry["title"] = event.get("title") or entry.get("title") or node_id
        if "output" in event:
            entry["output"] = event["output"]
        if "error" in event:
            entry["error"] = event["error"]
        if "duration_ms" in event:
            entry["duration_ms"] = event["duration_ms"]
        node_states[node_id] = entry
        await self._storage.update_run(run_id, node_states=node_states)
        data = {key: value for key, value in event.items() if key != "kind"}
        await self._publish(run_id, kind, data)

    async def _execute(
        self,
        run_id: str,
        thread_id: str,
        ir: dict[str, Any],
        input_data: dict[str, Any],
        node_states: dict[str, dict[str, Any]],
    ) -> None:
        await self._storage.update_run(run_id, status="running")
        await self._publish(
            run_id,
            "run.started",
            {
                "workflow_id": ir["workflow_id"],
                "title": ir.get("title", ""),
                "input": input_data,
            },
        )

        async def on_node_event(event: dict[str, Any]) -> None:
            await self._handle_node_event(run_id, node_states, event)

        graph = compile_workflow(
            ir,
            agent_registry=self._agents,
            tool_registry=self._tools,
            checkpointer=self._checkpointer,
            on_node_event=on_node_event,
        )
        max_exec = ir.get("limits", {}).get("max_node_executions", 200)
        recursion_limit = max(50, min(int(max_exec) * 4, len(ir["nodes"]) * 20 + 50))
        run_timeout = float(ir.get("limits", {}).get("run_timeout_seconds", 1800))
        config = cast("RunnableConfig", {"configurable": {"thread_id": thread_id}, "recursion_limit": recursion_limit})
        initial = {"inputs": input_data, "node_outputs": {}, "meta": {"run_id": run_id}, "result": {}}
        try:
            state = await asyncio.wait_for(graph.ainvoke(initial, config=config), timeout=run_timeout)
        except asyncio.CancelledError:
            msg = "工作流运行被取消"
            await self._storage.update_run(run_id, status="cancelled", error=msg, finished_at=utc_now_iso())
            await self._publish(run_id, "run.cancelled", {"error": msg})
            raise
        except Exception as exc:  # noqa: BLE001 — run boundary captures node failures
            error_text = str(exc) or type(exc).__name__
            failed_node = next(
                (nid for nid, item in node_states.items() if item.get("status") == "failed"),
                None,
            )
            await self._storage.update_run(run_id, status="failed", error=error_text, finished_at=utc_now_iso())
            await self._publish(run_id, "run.failed", {"error": error_text, "node_id": failed_node})
            return

        result = state.get("result") if isinstance(state, Mapping) else {}
        result_dict = dict(result) if isinstance(result, Mapping) else {"result": result}
        await self._storage.update_run(
            run_id,
            status="succeeded",
            output_json=result_dict,
            finished_at=utc_now_iso(),
        )
        await self._publish(run_id, "run.completed", {"output": result_dict})
