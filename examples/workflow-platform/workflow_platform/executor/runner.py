"""In-process run execution, HITL pause/resume, cancellation, and SSE fan-out."""

from __future__ import annotations

import asyncio
import copy
import logging
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import suppress
from typing import TYPE_CHECKING, Any, Literal

from jsonschema import ValidationError as JsonSchemaError, validate as jsonschema_validate
from langgraph.types import Command

from workflow_platform.compiler import compile_workflow
from workflow_platform.cross_track.scene_ids import workflow_scene_id
from workflow_platform.ir.canonical import compute_ir_sha256
from workflow_platform.ir.schema import WorkflowIR, WorkflowIRValidationError
from workflow_platform.ir.subgraph import load_subgraph_snapshots
from workflow_platform.ir.validate import validate_workflow
from workflow_platform.limits import DEFAULT_LIMITS, NodeExecutionLimitExceededError
from workflow_platform.platform.canvas_agent_bridge import build_canvas_agent_pin_runner, collect_agent_pin_issues, merge_pin_issues
from workflow_platform.redact import mask_sensitive, redact_event_data
from workflow_platform.storage.base import InterruptConflictError, PlatformStorage, RunConflictError, utc_now_iso

if TYPE_CHECKING:
    from langchain_core.runnables import RunnableConfig
    from langgraph.checkpoint.base import BaseCheckpointSaver
    from langgraph.graph.state import CompiledStateGraph

    from workflow_platform.cross_track.memory_bridge import CrossTrackMemoryBridge
    from workflow_platform.platform.bootstrap import AgentPlatformContext
    from workflow_platform.registry import AgentRegistry, ToolRegistry

logger = logging.getLogger(__name__)
TERMINAL_EVENT_TYPES = frozenset({"run.completed", "run.failed", "run.cancelled"})
_TODO_STATUS_BY_RUN_STATUS = {
    "succeeded": "completed",
    "completed": "completed",
    "failed": "failed",
    "running": "in_progress",
    "cancelled": "cancelled",
}
TERMINAL_RUN_STATUSES = frozenset({"succeeded", "failed", "cancelled"})
RESUMABLE_RUN_STATUSES = frozenset({"interrupted"})
_DEFAULT_HEARTBEAT_INTERVAL_SECONDS = 15.0
_STATUS_BY_NODE_EVENT = {
    "node.started": "running",
    "node.completed": "succeeded",
    "node.failed": "failed",
}


class RunInputValidationError(ValueError):
    """Raised when run `input` fails the workflow's `input_schema`."""


def _mark_open_nodes_cancelled(node_states: dict[str, dict[str, Any]]) -> None:
    for entry in node_states.values():
        if entry.get("status") in ("running", "waiting", "pending"):
            entry["status"] = "cancelled"


class WorkflowRunManager:
    """Runs compiled workflows, persists interrupts, and streams SSE envelopes."""

    def __init__(
        self,
        *,
        storage: PlatformStorage,
        checkpointer: BaseCheckpointSaver,
        agent_registry: AgentRegistry,
        tool_registry: ToolRegistry,
        heartbeat_interval: float = _DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
        resume_lease_seconds: float = 60.0,
        memory_bridge: CrossTrackMemoryBridge | None = None,
    ) -> None:
        """Bind storage, shared checkpointer, registries, and SSE/resume settings."""
        self._storage = storage
        self._checkpointer = checkpointer
        self._agents = agent_registry
        self._tools = tool_registry
        self._memory_bridge = memory_bridge
        self._heartbeat_interval = heartbeat_interval
        self._resume_lease_seconds = resume_lease_seconds
        self._tasks: set[asyncio.Task[Any]] = set()
        self._run_tasks: dict[str, asyncio.Task[Any]] = {}
        self._cancelled_runs: set[str] = set()
        self._cancel_emitted: set[str] = set()
        self._subscribers: dict[str, set[asyncio.Queue[dict[str, Any]]]] = {}
        self._pub_lock = asyncio.Lock()
        self._locks_guard = asyncio.Lock()
        self._run_locks: dict[str, asyncio.Lock] = {}
        self.platform_context: AgentPlatformContext | None = None

    def with_platform_context(self, ctx: AgentPlatformContext | None) -> WorkflowRunManager:
        """Bind the platform context and return self for chained lifespan wiring."""
        self.platform_context = ctx
        return self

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
        *,
        mode: str = "draft",
        version: int | None = None,
        draft_revision: int | None = None,
        workflow_id: str | None = None,
        created_by: str = "local-user",
    ) -> dict[str, Any]:
        """Validate IR and inputs, pin an immutable IR snapshot, and schedule execution.

        The snapshot is stored on the run record and reused on resume (`resume_run`)
        so later draft edits or version publishes never alter an in-flight run.
        """
        if mode not in ("draft", "published"):
            msg = f"运行 mode 必须是 draft 或 published, 收到 {mode!r}"
            raise ValueError(msg)
        ir = (
            ir_input.model_dump(mode="json")
            if isinstance(ir_input, WorkflowIR)
            else WorkflowIR.model_validate(dict(ir_input)).model_dump(mode="json")
        )
        subgraph_versions = await load_subgraph_snapshots(ir, self._storage)
        report = validate_workflow(
            ir,
            agent_registry=self._agents,
            tool_registry=self._tools,
            subgraph_versions=subgraph_versions,
        )
        pin_relational = self.platform_context.relational if self.platform_context is not None else None
        pin_issues = await collect_agent_pin_issues(ir, pin_relational)
        report = merge_pin_issues(report, pin_issues)
        if not report.valid:
            raise WorkflowIRValidationError(report)
        try:
            jsonschema_validate(instance=dict(input_data), schema=ir["input_schema"])
        except JsonSchemaError as exc:
            msg = f"运行输入参数不符合 input_schema 要求: {exc.message}"
            raise RunInputValidationError(msg) from exc

        run_id = uuid.uuid4().hex
        thread_id = str(uuid.uuid4())
        now = utc_now_iso()
        ir_sha256 = compute_ir_sha256(ir)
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
            "workflow_id": workflow_id or ir["workflow_id"],
            "mode": mode,
            "version": version,
            "version_label": f"v{version}" if version is not None else None,
            "draft_revision": draft_revision,
            "ir_sha256": ir_sha256,
            "status": "pending",
            "input_json": dict(input_data),
            "output_json": None,
            "error": None,
            "node_states": node_states,
            "ir_snapshot": ir,
            "interrupt_id": None,
            "created_by": created_by,
            "started_at": now,
            "updated_at": now,
            "finished_at": None,
        }
        await self._storage.create_run(record)
        task = asyncio.create_task(
            self._execute(
                run_id,
                thread_id,
                ir,
                dict(input_data),
                node_states,
                created_by=created_by,
                subgraph_versions=subgraph_versions,
            ),
            name=f"workflow-run:{run_id}",
        )
        self._run_tasks[run_id] = task
        self._track_task(task, run_id)
        return {
            "run_id": run_id,
            "thread_id": thread_id,
            "status": "pending",
            "workflow_id": record["workflow_id"],
            "mode": mode,
            "version": version,
            "version_label": record["version_label"],
            "ir_sha256": ir_sha256,
        }

    def _track_task(self, task: asyncio.Task[Any], run_id: str | None = None) -> None:
        self._tasks.add(task)

        def _cleanup(done: asyncio.Task[Any]) -> None:
            self._tasks.discard(done)
            if run_id is not None and self._run_tasks.get(run_id) is done:
                self._run_tasks.pop(run_id, None)

        task.add_done_callback(_cleanup)

    async def _publish(
        self,
        run_id: str,
        event_type: str,
        data: dict[str, Any],
        *,
        extra_fields: tuple[str, ...] = (),
        field_schemas: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Persist redacted event and fan out under one lock so queue order matches `seq`.

        Redaction returns a fresh structure without mutating `data`, keeping
        `node_states` and run detail records intact.
        """
        async with self._pub_lock:
            return await self._publish_locked(run_id, event_type, data, extra_fields=extra_fields, field_schemas=field_schemas)

    async def _publish_locked(
        self,
        run_id: str,
        event_type: str,
        data: dict[str, Any],
        *,
        extra_fields: tuple[str, ...] = (),
        field_schemas: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Append and fan out one event while caller holds `_pub_lock`."""
        safe_data = redact_event_data(data, extra_fields=extra_fields, field_schemas=field_schemas)
        envelope = await self._storage.append_event(run_id, event_type=event_type, ts=utc_now_iso(), data=safe_data)
        for queue in list(self._subscribers.get(run_id, ())):
            queue.put_nowait(envelope)
        return envelope

    async def _finalize_terminal(
        self,
        run_id: str,
        *,
        status: str,
        event_type: str,
        event_data: dict[str, Any],
        output_json: dict[str, Any] | None = None,
        error: str | None = None,
        node_states: dict[str, Any] | None = None,
        field_schemas: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> bool:
        """Atomically persist terminal run fields and publish terminal SSE event.

        Run status and the terminal event become visible in the same `_pub_lock`
        critical section, so idle SSE readers never observe a terminal status
        without its terminal event, and live queues receive the terminal envelope
        before they can time out into `_idle_batch`.
        """
        async with self._pub_lock:
            run = await self._storage.get_run(run_id)
            if run is None or run.get("status") in TERMINAL_RUN_STATUSES:
                return False
            await self._storage.update_run(
                run_id,
                status=status,
                output_json=output_json,
                error=error,
                node_states=node_states,
                finished_at=utc_now_iso(),
            )
            await self._publish_locked(run_id, event_type, event_data, field_schemas=field_schemas)
        # Keep `_cancelled_runs` visible briefly for in-flight graph/resume CancelledError
        # handlers, then release the marker once those handlers have drained.
        asyncio.get_running_loop().call_later(5.0, self._cancelled_runs.discard, run_id)
        return True

    async def stream_events(
        self,
        run_id: str,
        *,
        after_seq: int = 0,
        heartbeat_interval: float | None = None,
    ) -> AsyncIterator[dict[str, Any] | None]:
        """Subscribe with gapless replay after `after_seq`, ending on terminal events.

        Subscribes BEFORE reading history, deduplicates buffered live envelopes by
        `seq > last_sent`, and yields `None` on idle timeouts so callers emit `: heartbeat`
        SSE comments that never advance business `seq`. During `interrupted` the
        stream stays open for `run.resumed` and later events on the same connection.
        """
        interval = heartbeat_interval if heartbeat_interval is not None else self._heartbeat_interval
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        async with self._pub_lock:
            self._subscribers.setdefault(run_id, set()).add(queue)
        last_sent = after_seq
        saw_terminal = False
        try:
            for envelope in await self._unseen_events(run_id, last_sent):
                last_sent = int(envelope["seq"])
                saw_terminal = saw_terminal or envelope["type"] in TERMINAL_EVENT_TYPES
                yield envelope
            while not saw_terminal:
                envelope = await self._poll_queue(queue, interval)
                if envelope is not None:
                    if int(envelope["seq"]) > last_sent:
                        last_sent = int(envelope["seq"])
                        saw_terminal = envelope["type"] in TERMINAL_EVENT_TYPES
                        yield envelope
                    continue
                batch, last_sent, closed = await self._idle_batch(run_id, last_sent)
                for missed in batch:
                    yield missed
                if closed:
                    break
                yield None
        finally:
            async with self._pub_lock:
                subs = self._subscribers.get(run_id)
                if subs is not None:
                    subs.discard(queue)
                    if not subs:
                        self._subscribers.pop(run_id, None)

    async def _unseen_events(self, run_id: str, last_sent: int) -> list[dict[str, Any]]:
        events = await self._storage.list_events(run_id, after_seq=last_sent)
        return [e for e in events if int(e["seq"]) > last_sent]

    @staticmethod
    async def _poll_queue(queue: asyncio.Queue[dict[str, Any]], interval: float) -> dict[str, Any] | None:
        try:
            return await asyncio.wait_for(queue.get(), timeout=interval)
        except TimeoutError:
            return None

    async def _idle_batch(self, run_id: str, last_sent: int) -> tuple[list[dict[str, Any]], int, bool]:
        """On idle timeout, read missed events and run status atomically under `_pub_lock`."""
        async with self._pub_lock:
            batch = await self._unseen_events(run_id, last_sent)
            last_sent = max((int(e["seq"]) for e in batch), default=last_sent)
            if any(e["type"] in TERMINAL_EVENT_TYPES for e in batch):
                return batch, last_sent, True
            run = await self._storage.get_run(run_id)
            return batch, last_sent, run is None or run.get("status") in TERMINAL_RUN_STATUSES

    def _node_redact_hints(
        self,
        ir: Mapping[str, Any] | None,
        node_id: str,
    ) -> tuple[tuple[str, ...], dict[str, Mapping[str, Any]]]:
        """Collect `sensitive_fields` and output JSON schema for a node's events."""
        if not ir:
            return (), {}
        node = next(
            (n for n in ir.get("nodes") or [] if isinstance(n, Mapping) and str(n.get("id")) == node_id),
            None,
        )
        if node is None:
            return (), {}
        config = node.get("config") if isinstance(node.get("config"), Mapping) else {}
        extra = tuple(str(f) for f in config.get("sensitive_fields") or ())
        raw_schema = node.get("output_schema")
        schema = dict(raw_schema) if isinstance(raw_schema, Mapping) else None
        node_type = node.get("type")
        if node_type == "tool":
            tool = self._tools.get(str(config.get("tool_id") or ""))
            if tool is not None:
                extra = (*extra, *(str(f) for f in tool.extra.get("sensitive_fields") or ()))
                schema = schema or tool.output_schema
        elif node_type == "agent":
            tpl = self._agents.get(str(config.get("agent_ref") or ""))
            if tpl is not None:
                schema = schema or tpl.output_schema
        elif node_type == "start" and schema is None:
            raw_input_schema = ir.get("input_schema")
            schema = dict(raw_input_schema) if isinstance(raw_input_schema, Mapping) else None
        return extra, ({"output": schema} if schema else {})

    async def _handle_node_event(
        self,
        run_id: str,
        node_states: dict[str, dict[str, Any]],
        event: dict[str, Any],
        *,
        dedupe_start_node_id: str | None = None,
        max_exec: int | None = None,
        ir: Mapping[str, Any] | None = None,
    ) -> None:
        node_id = str(event.get("node_id") or "")
        kind = str(event.get("kind") or "")
        entry = dict(node_states.get(node_id) or {})
        previous_status = entry.get("status")
        if kind == "node.started":
            used = sum(int(st.get("exec_count", 0)) for st in node_states.values() if isinstance(st, dict))
            if max_exec is not None and used >= max_exec:
                msg = f"节点执行次数超过限额 limits.max_node_executions ({max_exec}), 工作流已终止"
                raise NodeExecutionLimitExceededError(msg)
            entry["exec_count"] = int(entry.get("exec_count", 0)) + 1
        status = _STATUS_BY_NODE_EVENT.get(kind, "running")
        entry["status"] = status
        entry["title"] = event.get("title") or entry.get("title") or node_id
        if "output" in event:
            entry["output"] = event["output"]
        if "error" in event:
            entry["error"] = event["error"]
        if "duration_ms" in event:
            entry["duration_ms"] = event["duration_ms"]
        if "playbook_injected" in event:
            entry["playbook_injected"] = bool(event["playbook_injected"])
        if "playbook_available" in event:
            entry["playbook_available"] = bool(event["playbook_available"])
        if "playbook_scene_id" in event:
            entry["playbook_scene_id"] = str(event["playbook_scene_id"])
        node_states[node_id] = entry
        await self._storage.update_run(run_id, node_states=node_states)
        if kind == "node.started" and node_id == dedupe_start_node_id and previous_status == "waiting":
            return
        data = {key: value for key, value in event.items() if key != "kind"}
        extra_fields, field_schemas = self._node_redact_hints(ir, node_id)
        await self._publish(run_id, kind, data, extra_fields=extra_fields, field_schemas=field_schemas)

    def _graph_config(self, ir: dict[str, Any], thread_id: str) -> RunnableConfig:
        max_exec = int((ir.get("limits") or {}).get("max_node_executions", DEFAULT_LIMITS["max_node_executions"]))
        recursion_limit = max(10, min(max_exec * 2, 5000))
        return {"configurable": {"thread_id": thread_id}, "recursion_limit": recursion_limit}

    def _compile_for_run(
        self,
        run_id: str,
        ir: dict[str, Any],
        node_states: dict[str, dict[str, Any]],
        dedupe_node: str | None,
        subgraph_versions: Mapping[str, Mapping[int, Mapping[str, Any]]] | None = None,
        *,
        check_deprecated: bool = True,
    ) -> CompiledStateGraph[Any, Any, Any, Any]:
        max_exec = int((ir.get("limits") or {}).get("max_node_executions", DEFAULT_LIMITS["max_node_executions"]))

        async def on_node_event(event: dict[str, Any]) -> None:
            await self._handle_node_event(
                run_id,
                node_states,
                event,
                dedupe_start_node_id=dedupe_node,
                max_exec=max_exec,
                ir=ir,
            )

        return compile_workflow(
            ir,
            agent_registry=self._agents,
            tool_registry=self._tools,
            checkpointer=self._checkpointer,
            on_node_event=on_node_event,
            subgraph_versions=subgraph_versions or {},
            check_deprecated=check_deprecated,
            node_hooks=self._memory_bridge.node_hooks if self._memory_bridge is not None else None,
            run_id=run_id,
            agent_pin_runner=build_canvas_agent_pin_runner(self.platform_context) if self.platform_context is not None else None,
        )

    async def _process_graph_result(
        self,
        run_id: str,
        state: Mapping[str, Any],
        node_states: dict[str, dict[str, Any]],
        *,
        ir: Mapping[str, Any] | None = None,
        created_by: str | None = None,
    ) -> None:
        if run_id in self._cancelled_runs:
            return
        interrupts = state.get("__interrupt__") if isinstance(state, Mapping) else None
        approval_items: list[tuple[Mapping[str, Any], str | None]] = []
        for item in interrupts or ():
            value = getattr(item, "value", None)
            if isinstance(value, Mapping) and value.get("kind") == "approval":
                raw_lg_id = getattr(item, "id", None)
                approval_items.append((value, str(raw_lg_id) if raw_lg_id else None))
        if approval_items:
            await self._persist_interrupts(run_id, approval_items, node_states, ir=ir, created_by=created_by)
            return

        result = state.get("result") if isinstance(state, Mapping) else {}
        result_dict = dict(result) if isinstance(result, Mapping) else {"result": result}
        async with await self._run_lock(run_id):
            if run_id in self._cancelled_runs:
                return
            run = await self._storage.get_run(run_id)
            if run is None or run.get("status") in TERMINAL_RUN_STATUSES:
                return
            await self._write_flow_receipt(run_id, "success", node_states=node_states, target_status="succeeded")
            output_schema = ir.get("output_schema") if ir and isinstance(ir.get("output_schema"), Mapping) else None
            await self._finalize_terminal(
                run_id,
                status="succeeded",
                event_type="run.completed",
                event_data={"output": result_dict},
                output_json=result_dict,
                node_states=node_states,
                field_schemas={"output": output_schema} if output_schema else None,
            )

    @staticmethod
    def _interrupt_meta(item: Mapping[str, Any], lg_interrupt_id: str | None) -> dict[str, Any]:
        meta: dict[str, Any] = {"lg_interrupt_id": lg_interrupt_id}
        if item.get("subgraph_node_id"):
            for key in ("subgraph_node_id", "inner_node_id", "subgraph_workflow_id", "subgraph_version", "subgraph_node_path"):
                meta[key] = item.get(key)
        return meta

    @staticmethod
    def _find_pending_record(
        existing: list[dict[str, Any]],
        outer_node_id: str,
        lg_interrupt_id: str | None,
    ) -> dict[str, Any] | None:
        for record in existing:
            if lg_interrupt_id and record.get("lg_interrupt_id") == lg_interrupt_id:
                return record
            if not lg_interrupt_id and record.get("node_id") == outer_node_id:
                return record
        return None

    async def _persist_one_interrupt(
        self,
        run_id: str,
        item: Mapping[str, Any],
        lg_interrupt_id: str | None,
        existing: list[dict[str, Any]],
        *,
        ir: Mapping[str, Any] | None,
        created_by: str | None,
    ) -> tuple[dict[str, Any], bool]:
        outer_node_id = str(item.get("subgraph_node_id") or item.get("node_id") or "")
        reused = self._find_pending_record(existing, outer_node_id, lg_interrupt_id)
        if reused is not None:
            return reused, False
        meta = self._interrupt_meta(item, lg_interrupt_id)
        title = str(item.get("title") or outer_node_id)
        role = str(item.get("approver_role") or "")
        extra_fields, _ = self._node_redact_hints(ir, outer_node_id)
        payload = mask_sensitive(dict(item.get("payload") or {}), extra_fields=extra_fields)
        record = {
            "interrupt_id": str(uuid.uuid4()),
            "run_id": run_id,
            "node_id": outer_node_id,
            "title": title,
            "approver_role": role,
            "payload": payload,
            "status": "pending",
            "kind": str(item.get("kind") or "approval"),
            "created_by": created_by,
            "created_at": utc_now_iso(),
            "interrupt_meta": meta,
        }
        saved = await self._storage.create_interrupt(record)
        existing.append(saved)
        event_data: dict[str, Any] = {
            "interrupt_id": saved["interrupt_id"],
            "node_id": outer_node_id,
            "title": title,
            "approver_role": role,
            "payload": payload,
        }
        event_data.update({key: value for key, value in meta.items() if key != "lg_interrupt_id" and value is not None})
        await self._publish(run_id, "interrupt", event_data)
        return saved, True

    async def _persist_interrupts(
        self,
        run_id: str,
        approval_items: list[tuple[Mapping[str, Any], str | None]],
        node_states: dict[str, dict[str, Any]],
        *,
        ir: Mapping[str, Any] | None = None,
        created_by: str | None = None,
    ) -> None:
        """Persist new pending approvals (deduping by LangGraph interrupt id)."""
        existing = await self._storage.list_interrupts(status="pending", run_id=run_id)
        pending: list[dict[str, Any]] = []
        for item, lg_id in approval_items:
            record, _ = await self._persist_one_interrupt(run_id, item, lg_id, existing, ir=ir, created_by=created_by)
            pending.append(record)
        first_by_node: dict[str, dict[str, Any]] = {}
        for record in pending:
            first_by_node.setdefault(str(record["node_id"]), record)
        for nid, record in first_by_node.items():
            entry = dict(node_states.get(nid) or {})
            entry.update(status="waiting", interrupt_id=record["interrupt_id"])
            for key in ("subgraph_node_id", "inner_node_id", "subgraph_workflow_id", "subgraph_version"):
                if record.get(key) is not None:
                    entry[key] = record[key]
            node_states[nid] = entry
        first_interrupt_id = str(pending[0]["interrupt_id"]) if pending else ""
        await self._storage.update_run(
            run_id,
            status="interrupted",
            node_states=node_states,
            interrupt_id=first_interrupt_id or None,
        )

    async def _write_flow_receipt(
        self,
        run_id: str,
        outcome: Literal["success", "failure"],
        reason: str = "",
        *,
        node_states: Mapping[str, Any] | None = None,
        target_status: str | None = None,
    ) -> None:
        """Persist flow-level scene receipt (`flow:<workflow_id>`) before terminal SSE."""
        if self._memory_bridge is None:
            return
        try:
            run = await self._storage.get_run(run_id)
            if run is None:
                return
            wf_id = str(run.get("workflow_id") or "workflow")
            ir = run.get("ir_snapshot") or {}
            states = node_states if node_states is not None else (run.get("node_states") or {})
            todos: list[dict[str, str]] = []
            phases = (ir.get("meta") or {}).get("phases") if isinstance(ir, Mapping) else None
            if isinstance(phases, list):
                todos = [
                    {"content": f"{phase} (phase)", "status": _TODO_STATUS_BY_RUN_STATUS.get(str((states.get(phase) or {}).get("status")), "pending")}
                    for phase in phases
                ]
            else:
                for node in ir.get("nodes") or [] if isinstance(ir, Mapping) else []:
                    if not isinstance(node, Mapping) or not node.get("id"):
                        continue
                    st = str((states.get(str(node["id"])) or {}).get("status"))
                    cfg = node.get("config") if isinstance(node.get("config"), Mapping) else {}
                    agent_ref = cfg.get("agent_ref")
                    label = f"{node['id']} ({node.get('type')}" + (f", agent_ref={agent_ref}" if agent_ref else "") + ")"
                    todos.append({"content": label, "status": _TODO_STATUS_BY_RUN_STATUS.get(st, "pending")})
            scene_id = workflow_scene_id(wf_id)
            run_status = target_status or str(run.get("status") or "")
            evidence = [f"scene_id={scene_id}", f"run_id={run_id}", f"workflow_id={wf_id}", f"run_status={run_status}"]
            if reason:
                evidence.append(f"reason={reason[:1000]}")
            await self._memory_bridge.record_flow_receipt(
                run_id=run_id,
                workflow_id=wf_id,
                outcome=outcome,
                todos=todos,
                evidence=evidence,
            )
        except Exception as exc:  # noqa: BLE001 - flow memory receipt must never alter terminal run status
            logger.warning("flow receipt skipped for run %s: %s", run_id, exc)

    async def _mark_failed(self, run_id: str, node_states: dict[str, dict[str, Any]], exc: Exception) -> None:
        if run_id in self._cancelled_runs:
            return
        error_text = str(exc) or type(exc).__name__
        for entry in node_states.values():
            if entry.get("status") == "running":
                entry["status"] = "failed"
        failed_node = next((nid for nid, item in node_states.items() if item.get("status") == "failed"), None)
        async with await self._run_lock(run_id):
            if run_id in self._cancelled_runs:
                return
            current = await self._storage.get_run(run_id)
            if current is None or current.get("status") in TERMINAL_RUN_STATUSES:
                return
            await self._write_flow_receipt(run_id, "failure", error_text, node_states=node_states, target_status="failed")
            await self._finalize_terminal(
                run_id,
                status="failed",
                event_type="run.failed",
                event_data={"error": error_text, "node_id": failed_node},
                error=error_text,
                node_states=node_states,
            )

    async def _mark_cancelled_once(
        self,
        run_id: str,
        node_states: dict[str, dict[str, Any]] | None,
        reason: str,
    ) -> None:
        async with await self._run_lock(run_id):
            await self._mark_cancelled_core(run_id, node_states, reason)

    async def _mark_cancelled_core(
        self,
        run_id: str,
        node_states: dict[str, dict[str, Any]] | None,
        reason: str,
    ) -> None:
        """Write cancelled receipt and terminal status while caller holds `_run_lock`."""
        if run_id in self._cancel_emitted:
            return
        current = await self._storage.get_run(run_id)
        if current and current.get("status") in TERMINAL_RUN_STATUSES:
            return
        states = node_states if node_states is not None else ((current or {}).get("node_states") or {})
        states = copy.deepcopy(states)
        _mark_open_nodes_cancelled(states)
        self._cancelled_runs.add(run_id)
        await self._write_flow_receipt(run_id, "failure", reason, node_states=states, target_status="cancelled")
        await self._finalize_terminal(
            run_id,
            status="cancelled",
            event_type="run.cancelled",
            event_data={"error": reason, "reason": reason},
            error=reason,
            node_states=states,
        )
        self._cancel_emitted.add(run_id)

    async def cancel_run(self, run_id: str) -> dict[str, Any]:
        """Cancel a running or interrupted run; idempotent on `cancelled`, 409 on done.

        Raises:
            KeyError: If `run_id` does not exist.
            RunConflictError: If the run already finished as `succeeded`/`failed`.
        """
        run = await self._storage.get_run(run_id)
        if run is None:
            raise KeyError(run_id)
        status = run.get("status")
        if status == "cancelled":
            payload = self.run_detail_payload(run)
            payload["idempotent"] = True
            return payload
        if status in TERMINAL_RUN_STATUSES:
            msg = f"运行记录当前状态为 {status}, 已进入终态不能取消"
            raise RunConflictError(msg)
        self._cancelled_runs.add(run_id)
        cancelled_interrupts = await self._storage.cancel_pending_interrupts(run_id)
        await self._mark_cancelled_once(run_id, None, "用户手动取消工作流运行")
        task = self._run_tasks.get(run_id)
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
            with suppress(TimeoutError):
                await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=2.0)
        updated = await self._storage.get_run(run_id) or run
        payload = self.run_detail_payload(updated)
        payload["cancelled_interrupts"] = len(cancelled_interrupts)
        return payload

    async def _execute(
        self,
        run_id: str,
        thread_id: str,
        ir: dict[str, Any],
        input_data: dict[str, Any],
        node_states: dict[str, dict[str, Any]],
        *,
        created_by: str = "local-user",
        subgraph_versions: Mapping[str, Mapping[int, Mapping[str, Any]]] | None = None,
    ) -> None:
        if run_id in self._cancelled_runs:
            await self._mark_cancelled_once(run_id, node_states, "工作流运行被取消")
            return
        await self._storage.update_run(run_id, status="running")
        raw_input_schema = ir.get("input_schema")
        input_schema = dict(raw_input_schema) if isinstance(raw_input_schema, Mapping) else None
        await self._publish(
            run_id,
            "run.started",
            {"workflow_id": ir["workflow_id"], "title": ir.get("title", ""), "input": input_data},
            field_schemas={"input": input_schema} if input_schema else None,
        )
        graph = self._compile_for_run(run_id, ir, node_states, None, subgraph_versions, check_deprecated=True)
        initial = {
            "inputs": input_data,
            "node_outputs": {},
            "meta": {"run_id": run_id, "user_id": created_by, "created_by": created_by},
            "result": {},
        }
        run_timeout = float((ir.get("limits") or {}).get("run_timeout_seconds", DEFAULT_LIMITS["run_timeout_seconds"]))
        try:
            state = await asyncio.wait_for(graph.ainvoke(initial, config=self._graph_config(ir, thread_id)), timeout=run_timeout)
        except asyncio.CancelledError:
            await self._mark_cancelled_once(run_id, node_states, "工作流运行被取消")
            raise
        except TimeoutError:
            timeout_exc = TimeoutError(f"工作流运行超过全局超时 limits.run_timeout_seconds ({run_timeout:g} 秒), 已终止")
            await self._mark_failed(run_id, node_states, timeout_exc)
            return
        except Exception as exc:  # noqa: BLE001 - run boundary captures node failures
            await self._mark_failed(run_id, node_states, exc)
            return
        if run_id not in self._cancelled_runs:
            await self._process_graph_result(run_id, state, node_states, ir=ir, created_by=created_by)

    async def resume_run(
        self,
        run_id: str,
        interrupt_id: str,
        *,
        decision: str,
        comment: str = "",
        request_id: str | None = None,
        actor_id: str | None = None,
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
                lease_seconds=self._resume_lease_seconds,
            )
            if not should_invoke:
                result = self.run_detail_payload(run)
                result["idempotent"] = True
                result["interrupt"] = claimed
                return result
            if run.get("status") not in RESUMABLE_RUN_STATUSES or run_id in self._cancelled_runs:
                await self._storage.release_interrupt(interrupt_id, error="run 不在 interrupted 状态")
                msg = f"运行记录当前状态为 {run.get('status')}, 不能从审批恢复"
                raise InterruptConflictError(msg)
            node_id = str(interrupt_record.get("node_id") or "")
            lg_interrupt_id = interrupt_record.get("lg_interrupt_id")
        return await self._invoke_resume(
            run_id,
            interrupt_id,
            run,
            node_id=node_id,
            decision=decision,
            comment=comment,
            actor_id=actor_id,
            lg_interrupt_id=str(lg_interrupt_id) if lg_interrupt_id else None,
        )

    async def _rollback_resume(
        self,
        run_id: str,
        interrupt_id: str,
        node_states: dict[str, dict[str, Any]],
        node_id: str,
        exc: Exception,
    ) -> None:
        await self._storage.release_interrupt(interrupt_id, error=str(exc) or type(exc).__name__)
        if node_id in node_states:
            node_states[node_id]["status"] = "waiting"
        await self._storage.update_run(run_id, status="interrupted", node_states=node_states)

    async def _resume_cancelled_result(self, run_id: str, node_states: dict[str, dict[str, Any]]) -> dict[str, Any]:
        await self._storage.cancel_pending_interrupts(run_id)
        await self._mark_cancelled_once(run_id, node_states, "工作流运行被取消")
        return self.run_detail_payload(await self._storage.get_run(run_id) or {"node_states": node_states})

    async def _invoke_resume(
        self,
        run_id: str,
        interrupt_id: str,
        run: dict[str, Any],
        *,
        node_id: str,
        decision: str,
        comment: str,
        actor_id: str | None = None,
        lg_interrupt_id: str | None = None,
    ) -> dict[str, Any]:
        """Resume by pinned `ir_snapshot` and exact pin versions.

        Deprecated target pins do not block resuming an already-interrupted run;
        `deprecated` is enforced only for new runs and new publishes.
        """
        node_states = copy.deepcopy(run.get("node_states") or {})
        ir = run.get("ir_snapshot")
        if not isinstance(ir, dict):
            await self._storage.release_interrupt(interrupt_id, error="缺少 ir_snapshot")
            msg = "运行记录缺少 IR 快照, 无法恢复"
            raise TypeError(msg)
        thread_id = str(run["thread_id"])
        run_timeout = float((ir.get("limits") or {}).get("run_timeout_seconds", DEFAULT_LIMITS["run_timeout_seconds"]))
        try:
            subgraph_versions = await load_subgraph_snapshots(ir, self._storage)
            graph = self._compile_for_run(run_id, ir, node_states, node_id, subgraph_versions, check_deprecated=False)
            await self._storage.update_run(run_id, status="running", node_states=node_states)
            await self._publish(
                run_id,
                "run.resumed",
                {"interrupt_id": interrupt_id, "node_id": node_id, "decision": decision, "comment": comment},
            )
            resume_value = {"interrupt_id": interrupt_id, "decision": decision, "comment": comment}
            command = Command(resume={lg_interrupt_id: resume_value} if lg_interrupt_id else resume_value)
            invoke_task = asyncio.create_task(
                asyncio.wait_for(graph.ainvoke(command, config=self._graph_config(ir, thread_id)), timeout=run_timeout),
                name=f"workflow-resume:{run_id}",
            )
            self._run_tasks[run_id] = invoke_task
            self._track_task(invoke_task, run_id)
            if run_id in self._cancelled_runs:
                invoke_task.cancel()
            state = await invoke_task
        except asyncio.CancelledError:
            if run_id in self._cancelled_runs:
                return await self._resume_cancelled_result(run_id, node_states)
            await self._storage.release_interrupt(interrupt_id, error="resume cancelled")
            raise
        except Exception as exc:
            if run_id in self._cancelled_runs:
                return await self._resume_cancelled_result(run_id, node_states)
            await self._rollback_resume(run_id, interrupt_id, node_states, node_id, exc)
            msg = f"审批恢复执行失败, 待办已回滚为待审批可重试: {exc}"
            raise RuntimeError(msg) from exc

        if run_id in self._cancelled_runs:
            return self.run_detail_payload(await self._storage.get_run(run_id) or run)
        completed = await self._storage.complete_interrupt(
            interrupt_id,
            decision=decision,
            comment=comment,
            resolved_by=actor_id or "local-user",
        )
        raw_ir = run.get("ir_snapshot")
        await self._process_graph_result(
            run_id,
            state,
            node_states,
            ir=raw_ir if isinstance(raw_ir, dict) else None,
            created_by=run.get("created_by"),
        )
        updated = await self._storage.get_run(run_id)
        result = self.run_detail_payload(updated or run)
        result["interrupt"] = completed
        return result

    @staticmethod
    def run_detail_payload(run: dict[str, Any]) -> dict[str, Any]:
        """Build API run detail dict with `output` and aggregated `node_outputs`."""
        payload = dict(run)
        payload["output"] = payload.get("output_json")
        payload.setdefault("mode", "draft")
        version = payload.get("version")
        payload.setdefault("version_label", f"v{version}" if version is not None else None)
        payload["node_outputs"] = {
            nid: st["output"] for nid, st in (payload.get("node_states") or {}).items() if isinstance(st, dict) and "output" in st
        }
        payload["flow_scene_id"] = workflow_scene_id(str(payload.get("workflow_id") or "workflow"))
        return payload
