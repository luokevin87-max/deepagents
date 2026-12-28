"""In-process run execution, HITL pause/resume, status tracking, and SSE fan-out."""

from __future__ import annotations

import asyncio
import copy
import uuid
from collections.abc import AsyncIterator, Mapping
from typing import TYPE_CHECKING, Any

from jsonschema import ValidationError as JsonSchemaError, validate as jsonschema_validate
from langgraph.types import Command

from workflow_platform.compiler import compile_workflow
from workflow_platform.ir.schema import WorkflowIR, WorkflowIRValidationError
from workflow_platform.ir.validate import validate_workflow
from workflow_platform.storage.base import InterruptConflictError, PlatformStorage, utc_now_iso

if TYPE_CHECKING:
    from langchain_core.runnables import RunnableConfig
    from langgraph.checkpoint.base import BaseCheckpointSaver
    from langgraph.graph.state import CompiledStateGraph

    from workflow_platform.registry import AgentRegistry, ToolRegistry

TERMINAL_EVENT_TYPES = frozenset({"run.completed", "run.failed", "run.cancelled"})
TERMINAL_RUN_STATUSES = frozenset({"succeeded", "failed", "cancelled"})
RESUMABLE_RUN_STATUSES = frozenset({"interrupted"})
_HEARTBEAT_INTERVAL_SECONDS = 15.0
_STATUS_BY_NODE_EVENT = {
    "node.started": "running",
    "node.completed": "succeeded",
    "node.failed": "failed",
}


class RunInputValidationError(ValueError):
    """Raised when run `input` fails the workflow's `input_schema`."""


class WorkflowRunManager:
    """Runs compiled workflows, persists interrupts, and streams SSE envelopes."""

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
        self._locks_guard = asyncio.Lock()
        self._run_locks: dict[str, asyncio.Lock] = {}

    async def aclose(self) -> None:
        """Cancel and await background tasks owned by this manager on shutdown."""
        tasks = [t for t in self._tasks if not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run_lock(self, run_id: str) -> asyncio.Lock:
        async with self._locks_guard:
            return self._run_locks.setdefault(run_id, asyncio.Lock())

    async def start_run(
        self,
        ir_input: Mapping[str, Any] | WorkflowIR,
        input_data: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Validate IR and inputs, snapshot IR, and schedule background execution."""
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
        now = utc_now_iso()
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
            "ir_snapshot": ir,
            "interrupt_id": None,
            "started_at": now,
            "updated_at": now,
            "finished_at": None,
        }
        await self._storage.create_run(record)
        task = asyncio.create_task(
            self._execute(run_id, thread_id, ir, dict(input_data), node_states),
            name=f"workflow-run:{run_id}",
        )
        self._track_task(task)
        return {
            "run_id": run_id,
            "thread_id": thread_id,
            "status": "pending",
            "workflow_id": ir["workflow_id"],
        }

    def _track_task(self, task: asyncio.Task[None]) -> None:
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _publish(self, run_id: str, event_type: str, data: dict[str, Any]) -> dict[str, Any]:
        envelope = await self._storage.append_event(run_id, event_type=event_type, ts=utc_now_iso(), data=data)
        async with self._pub_lock:
            queues = list(self._subscribers.get(run_id, ()))
        for queue in queues:
            queue.put_nowait(envelope)
        return envelope

    async def stream_events(self, run_id: str, *, after_seq: int = 0) -> AsyncIterator[dict[str, Any] | None]:
        """Subscribe with gapless replay after `after_seq`, ending on terminal run events.

        During `interrupted` the stream stays open (heartbeat comments on idle)
        so `run.resumed` and subsequent events flow on the same connection.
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
                    for missed in await self._storage.list_events(run_id, after_seq=last_sent):
                        last_sent = int(missed["seq"])
                        yield missed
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
        *,
        dedupe_start_node_id: str | None = None,
    ) -> None:
        node_id = str(event.get("node_id") or "")
        kind = str(event.get("kind") or "")
        status = _STATUS_BY_NODE_EVENT.get(kind, "running")
        entry = dict(node_states.get(node_id) or {})
        previous_status = entry.get("status")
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
        if kind == "node.started" and node_id == dedupe_start_node_id and previous_status == "waiting":
            return
        data = {key: value for key, value in event.items() if key != "kind"}
        await self._publish(run_id, kind, data)

    def _graph_config(self, ir: dict[str, Any], thread_id: str) -> RunnableConfig:
        max_exec = ir.get("limits", {}).get("max_node_executions", 200)
        recursion_limit = max(50, min(int(max_exec) * 4, len(ir["nodes"]) * 20 + 50))
        return {"configurable": {"thread_id": thread_id}, "recursion_limit": recursion_limit}

    def _compile_for_run(
        self,
        run_id: str,
        ir: dict[str, Any],
        node_states: dict[str, dict[str, Any]],
        dedupe_node: str | None,
    ) -> CompiledStateGraph[Any, Any, Any, Any]:
        async def on_node_event(event: dict[str, Any]) -> None:
            await self._handle_node_event(run_id, node_states, event, dedupe_start_node_id=dedupe_node)

        return compile_workflow(
            ir,
            agent_registry=self._agents,
            tool_registry=self._tools,
            checkpointer=self._checkpointer,
            on_node_event=on_node_event,
        )

    async def _process_graph_result(
        self,
        run_id: str,
        state: Mapping[str, Any],
        node_states: dict[str, dict[str, Any]],
    ) -> None:
        interrupts = state.get("__interrupt__") if isinstance(state, Mapping) else None
        approval_items = [
            item.value for item in (interrupts or []) if isinstance(getattr(item, "value", None), Mapping) and item.value.get("kind") == "approval"
        ]
        if approval_items:
            first_interrupt_id = ""
            for item in approval_items:
                interrupt_id = str(uuid.uuid4())
                if not first_interrupt_id:
                    first_interrupt_id = interrupt_id
                node_id = str(item.get("node_id") or "")
                title = str(item.get("title") or node_id)
                role = str(item.get("approver_role") or "")
                payload = dict(item.get("payload") or {})
                record = {
                    "interrupt_id": interrupt_id,
                    "run_id": run_id,
                    "node_id": node_id,
                    "title": title,
                    "approver_role": role,
                    "payload": payload,
                    "status": "pending",
                    "created_at": utc_now_iso(),
                }
                await self._storage.create_interrupt(record)
                entry = dict(node_states.get(node_id) or {})
                entry.update(status="waiting", interrupt_id=interrupt_id)
                node_states[node_id] = entry
                await self._publish(
                    run_id,
                    "interrupt",
                    {
                        "interrupt_id": interrupt_id,
                        "node_id": node_id,
                        "title": title,
                        "approver_role": role,
                        "payload": payload,
                    },
                )
            await self._storage.update_run(
                run_id,
                status="interrupted",
                node_states=node_states,
                interrupt_id=first_interrupt_id,
            )
            return

        result = state.get("result") if isinstance(state, Mapping) else {}
        result_dict = dict(result) if isinstance(result, Mapping) else {"result": result}
        await self._storage.update_run(
            run_id,
            status="succeeded",
            output_json=result_dict,
            node_states=node_states,
            finished_at=utc_now_iso(),
        )
        await self._publish(run_id, "run.completed", {"output": result_dict})

    async def _mark_failed(self, run_id: str, node_states: dict[str, dict[str, Any]], exc: Exception) -> None:
        error_text = str(exc) or type(exc).__name__
        failed_node = next((nid for nid, item in node_states.items() if item.get("status") == "failed"), None)
        await self._storage.update_run(run_id, status="failed", error=error_text, finished_at=utc_now_iso())
        await self._publish(run_id, "run.failed", {"error": error_text, "node_id": failed_node})

    async def _execute(
        self,
        run_id: str,
        thread_id: str,
        ir: dict[str, Any],
        input_data: dict[str, Any],
        node_states: dict[str, dict[str, Any]],
    ) -> None:
        await self._storage.update_run(run_id, status="running")
        await self._publish(run_id, "run.started", {"workflow_id": ir["workflow_id"], "title": ir.get("title", ""), "input": input_data})
        graph = self._compile_for_run(run_id, ir, node_states, None)
        initial = {"inputs": input_data, "node_outputs": {}, "meta": {"run_id": run_id}, "result": {}}
        run_timeout = float(ir.get("limits", {}).get("run_timeout_seconds", 1800))
        try:
            state = await asyncio.wait_for(graph.ainvoke(initial, config=self._graph_config(ir, thread_id)), timeout=run_timeout)
        except asyncio.CancelledError:
            msg = "工作流运行被取消"
            await self._storage.update_run(run_id, status="cancelled", error=msg, finished_at=utc_now_iso())
            await self._publish(run_id, "run.cancelled", {"error": msg})
            raise
        except Exception as exc:  # noqa: BLE001 - run boundary captures node failures
            await self._mark_failed(run_id, node_states, exc)
            return
        await self._process_graph_result(run_id, state, node_states)

    async def resume_run(
        self,
        run_id: str,
        interrupt_id: str,
        *,
        decision: str,
        comment: str = "",
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Resume an interrupted run once from checkpoint with decision payload."""
        if decision not in ("approve", "reject"):
            msg = "审批 decision 必须是 approve 或 reject"
            raise ValueError(msg)
        async with await self._run_lock(run_id):
            run = await self._storage.get_run(run_id)
            interrupt_record = await self._storage.get_interrupt(interrupt_id)
            if run is None or interrupt_record is None or interrupt_record.get("run_id") != run_id:
                raise KeyError(interrupt_id)
            claimed, should_invoke = await self._storage.claim_interrupt(
                interrupt_id,
                decision=decision,
                comment=comment,
                request_id=request_id,
            )
            if not should_invoke:
                result = self.run_detail_payload(run)
                result["idempotent"] = True
                result["interrupt"] = claimed
                return result
            if run.get("status") not in RESUMABLE_RUN_STATUSES:
                await self._storage.release_interrupt(interrupt_id, error="run 不在 interrupted 状态")
                msg = f"运行记录当前状态为 {run.get('status')}, 不能从审批恢复"
                raise InterruptConflictError(msg)

            node_states = copy.deepcopy(run.get("node_states") or {})
            ir = run.get("ir_snapshot")
            if not isinstance(ir, dict):
                await self._storage.release_interrupt(interrupt_id, error="缺少 ir_snapshot")
                msg = "运行记录缺少 IR 快照, 无法恢复"
                raise TypeError(msg)
            node_id = str(interrupt_record.get("node_id") or "")
            thread_id = str(run["thread_id"])
            await self._storage.update_run(run_id, status="running", node_states=node_states)
            await self._publish(
                run_id,
                "run.resumed",
                {"interrupt_id": interrupt_id, "node_id": node_id, "decision": decision, "comment": comment},
            )
            command = Command(resume={"interrupt_id": interrupt_id, "decision": decision, "comment": comment})
            run_timeout = float(ir.get("limits", {}).get("run_timeout_seconds", 1800))
            try:
                graph = self._compile_for_run(run_id, ir, node_states, node_id)
                state = await asyncio.wait_for(
                    graph.ainvoke(command, config=self._graph_config(ir, thread_id)),
                    timeout=run_timeout,
                )
            except asyncio.CancelledError:
                await self._storage.release_interrupt(interrupt_id, error="resume cancelled")
                raise
            except Exception as exc:
                await self._storage.release_interrupt(interrupt_id, error=str(exc) or type(exc).__name__)
                if node_id in node_states:
                    node_states[node_id]["status"] = "waiting"
                await self._storage.update_run(run_id, status="interrupted", node_states=node_states)
                msg = f"审批恢复执行失败, 待办已回滚为待审批可重试: {exc}"
                raise RuntimeError(msg) from exc

            await self._storage.complete_interrupt(interrupt_id, decision=decision, comment=comment)
            await self._process_graph_result(run_id, state, node_states)
            updated = await self._storage.get_run(run_id)
            return self.run_detail_payload(updated or run)

    @staticmethod
    def run_detail_payload(run: dict[str, Any]) -> dict[str, Any]:
        """Build API run detail dict with `output` and aggregated `node_outputs`."""
        payload = dict(run)
        payload["output"] = payload.get("output_json")
        payload["node_outputs"] = {
            nid: st["output"] for nid, st in (payload.get("node_states") or {}).items() if isinstance(st, dict) and "output" in st
        }
        return payload
