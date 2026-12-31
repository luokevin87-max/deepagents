"""Agent conversation execution service with decoupled background runs and SSE fanout."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from contextlib import suppress
from time import monotonic
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from workflow_platform.platform.budget_tracker import clear_run_budget, prepare_run_budget
from workflow_platform.platform.chat_store import cancel_run_approvals, orchestrate_resume_run
from workflow_platform.platform.contracts import AGENT_TERMINAL_EVENT_TYPES
from workflow_platform.platform.graph_factory import AgentGraphFactory
from workflow_platform.platform.model_resolver import ModelResolutionError
from workflow_platform.platform.runtime_helpers import (
    RUN_TERMINAL_STATUSES,
    RunStreamDecoder,
    build_whitelisted_state,
    checkpoint_interrupts,
    default_user_id,
    get_chat_publisher,
    reconcile_interrupts,
    require_relational,
    resolve_thread_spec,
)
from workflow_platform.platform.secrets_redact import extract_env_refs, redact_secret_text
from workflow_platform.platform.spec import spec_sha256
from workflow_platform.platform.store_base import AgentDraftConflictError, AgentStoreNotFoundError
from workflow_platform.platform.tool_store import get_tool_store

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    from langchain_core.runnables import RunnableConfig

    from workflow_platform.platform.bootstrap import AgentPlatformContext
    from workflow_platform.platform.spec import AgentSpec
    from workflow_platform.platform.store_base import PlatformStore
    from workflow_platform.server.sse import SeqEventPublisher

_MAX_ERROR_LEN = 500
_CANCEL_WAIT_TIMEOUT = 5.0


async def _collect_bound_env_refs(ctx: AgentPlatformContext, spec: AgentSpec) -> list[str]:
    """Collect `env:` credential references of pinned tools so stream redaction masks their values."""
    tool_store = get_tool_store(ctx)
    refs: set[str] = set()
    pins = list(spec.tools)
    for sub in spec.subagents:
        pins.extend(sub.tools or [])
    for binding in pins:
        row = await tool_store.get_tool_version(binding.tool_id, binding.tool_version)
        if row and isinstance(row.get("credential_ref"), str) and row["credential_ref"]:
            refs.add(row["credential_ref"])
    return sorted(refs)


class ChatRunConflictError(RuntimeError):
    """Raised when a run state transition conflicts with its current status."""


def _safe_error_summary(exc: Exception) -> str:
    raw = str(exc) or type(exc).__name__
    if isinstance(exc, ModelResolutionError):
        return raw[:_MAX_ERROR_LEN]
    return redact_secret_text(raw, extract_env_refs(raw))[:_MAX_ERROR_LEN]


async def _stream_not_implemented(message: str) -> AsyncIterator[dict[str, Any] | None]:
    if not message:
        yield None
    raise NotImplementedError(message)


class ChatService:
    """Coordinates run persistence, graph execution, cancellation, and SSE fanout."""

    def __init__(self, ctx: AgentPlatformContext) -> None:
        """Bind the platform context."""
        self.ctx = ctx
        self._tasks: dict[str, asyncio.Task[None]] = {}

    def _require_ctx(self) -> AgentPlatformContext:
        if self.ctx is None:
            msg = "ChatService 尚未初始化 (ctx=None)"
            raise NotImplementedError(msg)
        return self.ctx

    def _relational(self) -> PlatformStore:
        return require_relational(self._require_ctx())

    def _publisher(self) -> SeqEventPublisher:
        return get_chat_publisher(self._require_ctx())

    def _graph_factory(self) -> AgentGraphFactory:
        ctx = self._require_ctx()
        if isinstance(ctx.graph_factory, AgentGraphFactory):
            return ctx.graph_factory
        created = AgentGraphFactory(ctx)
        ctx.graph_factory = created
        return created

    async def start_run(self, *, thread_id: str, input_text: str, request_id: str, user_id: str) -> dict[str, Any]:
        """Create a `pending` run atomically, publish `run.started`, and launch a detached task."""
        self._require_ctx()
        relational = self._relational()
        thread = await relational.get_agent_thread(thread_id)
        if thread is None:
            msg = f"会话不存在: {thread_id}"
            raise AgentStoreNotFoundError(msg)
        existing = await relational.get_chat_run_by_request(thread_id, request_id)
        if existing is not None:
            return {"run": existing, "run_id": existing["run_id"], "idempotent": True}
        run_id = f"arun_{uuid4().hex}"
        row = await relational.create_chat_run(
            run_id=run_id,
            thread_id=thread_id,
            agent_id=str(thread["agent_id"]),
            agent_version=int(thread["agent_version"]),
            request_id=request_id,
            input_data={"text": input_text},
        )
        if row["run_id"] != run_id or row["status"] != "pending":
            return {"run": row, "run_id": row["run_id"], "idempotent": True}
        await self._record_request_mapping(run_id, thread_id, request_id)
        publisher = self._publisher()
        await publisher.publish(
            run_id,
            "run.started",
            {
                "run_id": run_id,
                "thread_id": thread_id,
                "agent_id": str(thread["agent_id"]),
                "agent_version": int(thread["agent_version"]),
            },
        )
        marked = await relational.update_chat_run_status(run_id, "running", expected_status="pending")
        if not marked:
            current = await relational.get_chat_run(run_id) or row
            return {"run": current, "run_id": run_id, "idempotent": True}
        task = asyncio.create_task(
            self._execute_new_run(run_id, thread, default_user_id(user_id), input_text),
            name=f"agent-run-{run_id}",
        )
        self._tasks[run_id] = task
        task.add_done_callback(lambda done: self._on_task_done(run_id, done))
        fresh = await relational.get_chat_run(run_id) or row
        return {"run": fresh, "run_id": run_id, "idempotent": False}

    async def _record_request_mapping(self, run_id: str, thread_id: str, request_id: str) -> None:
        relational = self._relational()
        with suppress(AgentDraftConflictError):
            await relational.insert_agent_run_request(request_id=request_id, run_id=run_id, thread_id=thread_id, kind="new")

    def _on_task_done(self, run_id: str, task: asyncio.Task[None]) -> None:
        if self._tasks.get(run_id) is task:
            self._tasks.pop(run_id, None)
        if not task.cancelled():
            _ = task.exception()

    def subscribe_run_stream(self, run_id: str, *, last_seq: int = 0) -> AsyncIterator[dict[str, Any] | None]:
        """Subscribe to persisted replay followed by live events until terminal status."""
        if self.ctx is None:
            return _stream_not_implemented("ChatService 尚未实现: 平台上下文未绑定")
        return self._subscribe_guarded(run_id, last_seq=last_seq)

    async def _drain_idle_terminal(self, run_id: str, seen_seq: int) -> tuple[list[dict[str, Any]], bool]:
        relational = self._relational()
        row = await relational.get_chat_run(run_id)
        if row is None:
            return [], True
        if str(row.get("status")) not in RUN_TERMINAL_STATUSES:
            return [], False
        missed = await relational.list_chat_events(run_id, after_seq=seen_seq)
        ordered = sorted((m for m in missed if int(m["seq"]) > seen_seq), key=lambda item: int(item["seq"]))
        return ordered, True

    async def _subscribe_guarded(self, run_id: str, *, last_seq: int) -> AsyncIterator[dict[str, Any] | None]:
        publisher = self._publisher()
        seen_seq = max(0, last_seq)
        stream = publisher.subscribe(run_id, last_seq=last_seq)
        try:
            async for item in stream:
                if item is None:
                    extra, close_now = await self._drain_idle_terminal(run_id, seen_seq)
                    for env in extra:
                        seen_seq = max(seen_seq, int(env["seq"]))
                        yield env
                        if env.get("type") in AGENT_TERMINAL_EVENT_TYPES:
                            close_now = True
                            break
                    if close_now:
                        return
                    yield None
                    continue
                seen_seq = max(seen_seq, int(item.get("seq") or 0))
                yield item
                if item.get("type") in AGENT_TERMINAL_EVENT_TYPES:
                    return
        finally:
            closer = getattr(stream, "aclose", None)
            if callable(closer):
                await closer()
            await publisher.cleanup_run(run_id)

    async def resume_run(
        self,
        *,
        thread_id: str,
        resume_decisions: Mapping[str, Sequence[Mapping[str, Any]]],
        request_id: str,
        user_id: str,
    ) -> dict[str, Any]:
        """Atomically claim pending interrupts and resume execution on the original run ID."""
        ctx = self._require_ctx()
        _ = ctx
        return await orchestrate_resume_run(
            self,
            thread_id=thread_id,
            resume_decisions=resume_decisions,
            request_id=request_id,
            user_id=user_id,
        )

    async def cancel_run(self, run_id: str, *, user_id: str = "") -> dict[str, Any]:
        """Idempotently cancel pending/running/interrupted runs and cancel the detached task."""
        self._require_ctx()
        row = await self._relational().get_chat_run(run_id)
        if row is None:
            msg = f"对话运行不存在: {run_id}"
            raise AgentStoreNotFoundError(msg)
        return await self._cancel_with_row(row, user_id)

    async def _cancel_with_row(self, row: Mapping[str, Any], user_id: str) -> dict[str, Any]:
        relational = self._relational()
        run_id = str(row["run_id"])
        status = str(row["status"])
        if status == "cancelled":
            return {"run_id": run_id, "status": "cancelled", "idempotent": True}
        if status in RUN_TERMINAL_STATUSES:
            msg = f"运行已结束 (状态 {status}), 无法取消"
            raise ChatRunConflictError(msg)
        changed = await relational.update_chat_run_status(run_id, "cancelled", expected_status=status)
        if not changed:
            fresh = await relational.get_chat_run(run_id)
            if fresh is None:
                msg = f"对话运行不存在: {run_id}"
                raise AgentStoreNotFoundError(msg)
            if fresh["status"] != status:
                return await self._cancel_with_row(fresh, user_id)
            return {"run_id": run_id, "status": "cancelled", "idempotent": True}
        await cancel_run_approvals(relational, run_id, user_id)
        await self._publisher().publish(run_id, "run.cancelled", {"reason": "用户主动取消"})
        task = self._tasks.get(run_id)
        if task is not None and not task.done():
            task.cancel()
        clear_run_budget(self.ctx.budget_registry, str(row["thread_id"]))
        return {"run_id": run_id, "status": "cancelled", "idempotent": False}

    async def get_thread_state(self, thread_id: str) -> dict[str, Any]:
        """Return whitelisted messages, todos, pending interrupts, and summary only."""
        ctx = self._require_ctx()
        config: RunnableConfig = {"configurable": {"thread_id": thread_id}}
        tup = await ctx.checkpointer.aget_tuple(config)
        values: Mapping[str, Any] | None = None
        tasks: Sequence[Any] | None = None
        thread = await self._relational().get_agent_thread(thread_id)
        if thread is not None:
            try:
                spec = await resolve_thread_spec(ctx, thread)
                graph: Any = await self._graph_factory().get_graph(spec, cache_key=spec_sha256(spec))
                snapshot = await graph.aget_state(config)
                values = snapshot.values if isinstance(snapshot.values, Mapping) else None
                tasks = list(snapshot.tasks or [])
            except (ValueError, KeyError):
                values = None
        return build_whitelisted_state(thread_id, tup, channel_values=values, tasks=tasks)

    async def aclose(self) -> None:
        """Cancel and await all detached run tasks during application shutdown."""
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _thread_config(self, thread_id: str, uid: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": thread_id, "user_id": uid}}

    async def _execute_new_run(self, run_id: str, thread: Mapping[str, Any], user_id: str, input_text: str) -> None:
        ctx = self._require_ctx()
        relational = self._relational()
        publisher = self._publisher()
        thread_id = str(thread["thread_id"])
        uid = default_user_id(user_id)
        interrupted = False
        started_mono = monotonic()
        decoder: RunStreamDecoder | None = None
        try:
            spec = await resolve_thread_spec(ctx, thread)
            budget = spec.budget_ceiling.non_empty_budget() if spec.budget_ceiling is not None else {}
            prepare_run_budget(
                ctx.budget_registry,
                thread_id=thread_id,
                run_id=run_id,
                workflow_name=spec.agent_id,
                budget_ceiling=budget,
            )
            env_refs = await _collect_bound_env_refs(ctx, spec)
            graph: Any = await self._graph_factory().get_graph(spec, cache_key=spec_sha256(spec))
            decoder = RunStreamDecoder(extra_env_refs=env_refs)
            stream_input: dict[str, Any] = {"messages": [{"role": "user", "content": input_text}]}
            if isinstance(thread.get("scene_id"), str) and thread["scene_id"].strip():
                stream_input["scene_id"] = thread["scene_id"].strip()
            async for ns, mode, payload in graph.astream(
                stream_input,
                config=self._thread_config(thread_id, uid),
                context={"user_id": uid, "thread_id": thread_id},
                stream_mode=["messages", "updates", "custom"],
                subgraphs=True,
            ):
                for event_type, data in decoder.feed(ns, mode, payload):
                    await publisher.publish(run_id, event_type, data, extra_env_refs=env_refs)
            config: Any = self._thread_config(thread_id, uid)
            snapshot = await graph.aget_state(config)
            checkpoint_items = checkpoint_interrupts(snapshot)
            items = reconcile_interrupts(decoder.interrupts_map, checkpoint_items, checkpoint_available=True)
            if items:
                interrupted = await self._enter_interrupted(run_id, thread_id, relational, publisher, items, decoder=decoder)
            else:
                await self._complete_success(run_id, thread_id, relational, publisher, decoder, started_mono)
        except asyncio.CancelledError:
            await self._handle_task_cancelled(run_id, relational, publisher)
            raise
        except Exception as exc:  # noqa: BLE001 - detached task boundary persists safe failure
            await self._handle_run_exception(run_id, relational, publisher, exc, decoder=decoder)
        finally:
            if not interrupted:
                clear_run_budget(ctx.budget_registry, thread_id)
                with suppress(asyncio.CancelledError):
                    await publisher.cleanup_run(run_id)

    async def _enter_interrupted(
        self,
        run_id: str,
        thread_id: str,
        relational: PlatformStore,
        publisher: SeqEventPublisher,
        items: list[dict[str, Any]],
        decoder: RunStreamDecoder | None = None,
    ) -> bool:
        changed = await relational.update_chat_run_status(run_id, "interrupted", expected_status="running")
        if not changed:
            return False
        run_row = await relational.get_chat_run(run_id)
        agent_id = str(run_row["agent_id"]) if run_row else ""
        for item in items:
            await relational.insert_agent_approval(
                {
                    "lg_interrupt_id": item["id"],
                    "run_id": run_id,
                    "thread_id": thread_id,
                    "agent_id": agent_id,
                    "action_requests": item["action_requests"],
                    "review_configs": item["review_configs"],
                    "payload": {"run_id": run_id},
                    "status": "pending",
                }
            )
        if decoder is not None:
            for event_type, data in decoder.finish_subagents(interrupted=True):
                await publisher.publish(run_id, event_type, data, extra_env_refs=decoder.extra_env_refs)
        await publisher.publish(run_id, "run.interrupted", {"interrupts": items})
        return True

    async def _complete_success(
        self,
        run_id: str,
        thread_id: str,
        relational: PlatformStore,
        publisher: SeqEventPublisher,
        decoder: RunStreamDecoder,
        started_mono: float,
    ) -> None:
        tracker = self.ctx.budget_registry.get(thread_id)
        total_tokens = tracker.used_tokens if tracker is not None and tracker.used_tokens > 0 else decoder.token_fallback
        cost_usd = tracker.cost_usd if tracker is not None and tracker.cost_usd > 0 else total_tokens / 1000.0 * 0.002
        changed = await relational.update_chat_run_status(
            run_id,
            "succeeded",
            expected_status="running",
            total_tokens=total_tokens,
            cost_usd=round(cost_usd, 6),
        )
        if not changed:
            return
        await relational.touch_agent_thread(thread_id)
        for event_type, data in decoder.finish_subagents():
            await publisher.publish(run_id, event_type, data, extra_env_refs=decoder.extra_env_refs)
        for event_type, data in decoder.flush_uncompleted():
            await publisher.publish(run_id, event_type, data, extra_env_refs=decoder.extra_env_refs)
        summary = redact_secret_text(decoder.last_assistant_text, (*extract_env_refs(decoder.last_assistant_text), *decoder.extra_env_refs))[:2000]
        await publisher.publish(
            run_id,
            "run.completed",
            {
                "output_summary_redacted": summary,
                "total_tokens": total_tokens,
                "cost_usd": round(cost_usd, 6),
                "duration_ms": round((monotonic() - started_mono) * 1000, 2),
            },
            extra_env_refs=decoder.extra_env_refs,
        )

    async def _handle_task_cancelled(self, run_id: str, relational: PlatformStore, publisher: SeqEventPublisher) -> None:
        row = await relational.get_chat_run(run_id)
        if row is not None and row["status"] != "cancelled":
            changed = await relational.update_chat_run_status(run_id, "cancelled", expected_status=str(row["status"]))
            if changed:
                with suppress(asyncio.CancelledError):
                    await asyncio.shield(publisher.publish(run_id, "run.cancelled", {"reason": "运行任务被取消"}))
        if row is not None:
            await cancel_run_approvals(relational, run_id, "system")

    async def _handle_run_exception(
        self,
        run_id: str,
        relational: PlatformStore,
        publisher: SeqEventPublisher,
        exc: Exception,
        decoder: RunStreamDecoder | None = None,
    ) -> None:
        safe_err = _safe_error_summary(exc)
        row = await relational.get_chat_run(run_id)
        expected = str(row["status"]) if row else "running"
        if expected in RUN_TERMINAL_STATUSES:
            return
        changed = await relational.update_chat_run_status(run_id, "failed", error=safe_err, expected_status=expected)
        if changed:
            if decoder is not None:
                for event_type, data in decoder.finish_subagents(status="failed"):
                    await publisher.publish(run_id, event_type, data, extra_env_refs=decoder.extra_env_refs)
            await publisher.publish(run_id, "run.failed", {"error": safe_err, "error_code": "model_or_runtime_error"})

    async def wait_task(self, run_id: str, wait_seconds: float = _CANCEL_WAIT_TIMEOUT) -> None:
        """Await a known background run task if present (test/shutdown helper)."""
        task = self._tasks.get(run_id)
        if task is not None:
            with suppress(asyncio.TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(task), timeout=wait_seconds)
