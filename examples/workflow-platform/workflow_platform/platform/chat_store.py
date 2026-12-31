"""Compound chat storage delegation with the frozen five-method service contract."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import TYPE_CHECKING, Any

from workflow_platform.platform.budget_tracker import clear_run_budget
from workflow_platform.platform.resume_builder import (
    approval_resolved_status,
    build_resume_command,
    validate_resume_args,
)
from workflow_platform.platform.runtime_helpers import (
    RunStreamDecoder,
    checkpoint_interrupts,
    default_user_id,
    reconcile_interrupts,
    resolve_thread_spec,
)
from workflow_platform.platform.secrets_redact import redact_secret_values
from workflow_platform.platform.spec import spec_sha256
from workflow_platform.platform.store_base import (
    AgentDraftConflictError,
    AgentStoreNotFoundError,
    ThreadBusyError,
)
from workflow_platform.platform.tool_store import get_tool_store
from workflow_platform.redact import mask_sensitive

if TYPE_CHECKING:
    from langgraph.graph.state import CompiledStateGraph
    from langgraph.types import Command

    from workflow_platform.platform.bootstrap import AgentPlatformContext
    from workflow_platform.platform.chat_service import ChatService
    from workflow_platform.platform.spec import AgentSpec
    from workflow_platform.platform.store_base import PlatformStore

_RESUME_LEASE_SECONDS = 60.0
_MIN_RENEW_INTERVAL = 0.05
_SUMMARY_MAX_LEN = 500


class ResumeAdmissionError(RuntimeError):
    """Raised when post-claim acceptance fails and the lease has been rolled back."""

    def __init__(self, message: str) -> None:
        """Store the safe Chinese message."""
        self.message = message
        super().__init__(message)


def _clip(text: str, limit: int = _SUMMARY_MAX_LEN) -> str:
    return text[:limit]


async def _bound_env_refs(ctx: AgentPlatformContext, spec: AgentSpec) -> list[str]:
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


async def cancel_run_approvals(relational: PlatformStore, run_id: str, user_id: str) -> int:
    """Cancel both pending and resuming approval rows for a cancelled run."""
    count = await relational.cancel_pending_agent_approvals(run_id, resolved_by=user_id)
    resuming = await relational.list_agent_approvals(status="resuming", run_id=run_id, limit=500)
    for row in resuming:
        lid = str(row["lg_interrupt_id"])
        if await relational.update_agent_approval(lid, status="cancelled", expected_status="resuming", resolved_by=user_id):
            count += 1
    return count


async def _finalize_resume_approvals(
    relational: PlatformStore,
    resume_decisions: Mapping[str, Sequence[Mapping[str, Any]]],
    request_id: str,
    user_id: str,
    env_refs: Sequence[str],
    *,
    failed: bool = False,
    status_override: str | None = None,
) -> None:
    for lid, raw_decisions in sorted(resume_decisions.items()):
        current = await relational.get_agent_approval(str(lid))
        if current is None or current.get("status") != "resuming" or str(current.get("request_id") or "") != request_id:
            continue
        clean = [dict(d) for d in raw_decisions]
        target_status = status_override or ("failed" if failed else approval_resolved_status(clean))
        redacted = redact_secret_values(mask_sensitive(clean), env_refs)
        safe_list = [dict(x) for x in redacted if isinstance(x, Mapping)] if isinstance(redacted, list) else []
        await relational.update_agent_approval(
            str(lid),
            status=target_status,
            expected_status="resuming",
            decisions=safe_list,
            request_id=request_id,
            resolved_by=user_id,
        )


async def _renew_leases_once(
    relational: PlatformStore,
    lids: Sequence[str],
    request_id: str,
    lease_seconds: float,
) -> None:
    lease_until = datetime.now(UTC) + timedelta(seconds=lease_seconds)
    for lid in lids:
        row = await relational.get_agent_approval(lid)
        if row and row.get("status") == "resuming" and str(row.get("request_id") or "") == request_id:
            with suppress(RuntimeError):
                await relational.update_agent_approval(
                    lid,
                    status="resuming",
                    expected_status="resuming",
                    lease_until=lease_until,
                    request_id=request_id,
                )


async def _renew_leases_loop(
    relational: PlatformStore,
    lids: Sequence[str],
    request_id: str,
    lease_seconds: float,
    main_task: asyncio.Task[Any] | None,
) -> None:
    interval = max(lease_seconds / 3.0, _MIN_RENEW_INTERVAL)
    while main_task is None or not main_task.done():
        await asyncio.sleep(interval)
        if main_task is not None and main_task.done():
            break
        try:
            await _renew_leases_once(relational, lids, request_id, lease_seconds)
        except Exception as renew_exc:  # noqa: BLE001 - best-effort heartbeat retries next tick
            _ = renew_exc


async def _write_resume_audit(
    ctx: AgentPlatformContext,
    *,
    actor_id: str,
    run_id: str,
    thread: Mapping[str, Any],
    request_id: str,
    resume_decisions: Mapping[str, Sequence[Mapping[str, Any]]],
    approval_rows: Sequence[Mapping[str, Any]],
    env_refs: Sequence[str],
) -> None:
    audit_store = getattr(ctx.app.state, "audit_store", None)
    if audit_store is None:
        return
    sorted_ids = sorted(str(k) for k in resume_decisions)
    types = {str(d.get("type") or "") for v in resume_decisions.values() for d in v}
    decision_label = next(iter(types)) if len(types) == 1 else "batch"
    redacted = redact_secret_values(mask_sensitive({k: [dict(x) for x in v] for k, v in resume_decisions.items()}), env_refs)
    first_message = ""
    for values in resume_decisions.values():
        for entry in values:
            if isinstance(entry.get("message"), str) and str(entry["message"]).strip():
                first_message = str(entry["message"])
                break
        if first_message:
            break
    summary_message = first_message or f"恢复 {len(sorted_ids)} 个待审批中断"
    version_raw = thread.get("agent_version")
    detail = {
        "decision": decision_label,
        "interrupt_ids": sorted_ids,
        "interrupt_id": sorted_ids[0] if sorted_ids else "",
        "decisions": redacted,
        "request_id": request_id,
        "actor_id": actor_id,
        "approver_role": approval_rows[0].get("approver_role") if approval_rows else None,
        "run_status": "running",
        "message": _clip(summary_message),
    }
    await audit_store.record(
        actor_id=actor_id,
        action="approval.resume",
        target_type="run",
        target_id=run_id,
        version=str(version_raw) if version_raw else None,
        detail=detail,
    )


async def _idempotent_resume_result(
    relational: PlatformStore,
    request_id: str,
    thread_id: str,
) -> dict[str, Any] | None:
    req_map = await relational.get_agent_run_request(request_id)
    if not req_map or req_map.get("kind") == "new" or not req_map.get("run_id"):
        return None
    mapped_run = await relational.get_chat_run(str(req_map["run_id"]))
    if mapped_run is not None and mapped_run.get("thread_id") == thread_id:
        return {"run_id": str(mapped_run["run_id"]), "thread_id": thread_id, "idempotent": True}
    return None


def _conflict_error(message: str) -> Exception:
    from workflow_platform.platform.chat_service import ChatRunConflictError  # noqa: PLC0415 - avoid circular import

    return ChatRunConflictError(message)


async def _collect_target_rows(
    relational: PlatformStore,
    thread_id: str,
    resume_decisions: Mapping[str, Sequence[Mapping[str, Any]]],
) -> tuple[str, list[dict[str, Any]]]:
    approval_rows: list[dict[str, Any]] = []
    for raw_lid in sorted(str(k) for k in resume_decisions):
        row = await relational.get_agent_approval(raw_lid)
        if row is None:
            msg = f"审批中断记录不存在: {raw_lid}"
            raise AgentStoreNotFoundError(msg)
        approval_rows.append(row)
    run_ids = {str(r.get("run_id") or "") for r in approval_rows}
    if len(run_ids) != 1 or any(str(r.get("thread_id") or "") != thread_id for r in approval_rows):
        msg = "提交的中断不属于同一会话或同一运行"
        raise _conflict_error(msg)
    run_id = next(iter(run_ids))
    run = await relational.get_chat_run(run_id)
    if run is None:
        msg = f"对话运行不存在: {run_id}"
        raise AgentStoreNotFoundError(msg)
    if str(run.get("status")) != "interrupted":
        msg = f"当前运行不在待审批状态 (当前状态 {run.get('status')}), 无法恢复"
        raise _conflict_error(msg)
    return run_id, approval_rows


async def _claim_resume_rows(
    relational: PlatformStore,
    run_id: str,
    thread_id: str,
    request_id: str,
    resume_decisions: Mapping[str, Sequence[Mapping[str, Any]]],
) -> dict[str, Any]:
    try:
        return await relational.claim_chat_resume(
            run_id=run_id,
            thread_id=thread_id,
            request_id=request_id,
            lg_interrupt_ids=sorted(str(k) for k in resume_decisions),
            lease_seconds=_RESUME_LEASE_SECONDS,
        )
    except ThreadBusyError as exc:
        msg = "当前会话正忙或该审批已被他人处理, 请稍后重试"
        raise _conflict_error(msg) from exc
    except AgentDraftConflictError as exc:
        msg = "审批恢复请求冲突或已被他人处理, 请刷新后重试"
        raise _conflict_error(msg) from exc


def _start_resume_task(
    service: ChatService,
    *,
    run_id: str,
    thread: Mapping[str, Any],
    uid: str,
    cmd: Command,
    request_id: str,
    resume_decisions: dict[str, list[dict[str, Any]]],
    graph: CompiledStateGraph,
    env_refs: Sequence[str],
) -> asyncio.Task[None]:
    task = asyncio.create_task(
        execute_resume_graph(
            service,
            run_id=run_id,
            thread=thread,
            user_id=uid,
            cmd=cmd,
            request_id=request_id,
            resume_decisions=resume_decisions,
            graph=graph,
            env_refs=env_refs,
        ),
        name=f"agent-resume-{run_id}",
    )
    service._tasks[run_id] = task
    task.add_done_callback(lambda done: service._on_task_done(run_id, done))
    return task


async def orchestrate_resume_run(
    service: ChatService,
    *,
    thread_id: str,
    resume_decisions: Mapping[str, Sequence[Mapping[str, Any]]],
    request_id: str,
    user_id: str,
) -> dict[str, Any]:
    """Validate, atomically claim, audit, and launch detached HITL resume execution."""
    ctx = service._require_ctx()
    clean_request_id = validate_resume_args(thread_id, resume_decisions, request_id)
    relational = service._relational()
    thread = await relational.get_agent_thread(thread_id)
    if thread is None:
        msg = f"会话不存在: {thread_id}"
        raise AgentStoreNotFoundError(msg)
    idem = await _idempotent_resume_result(relational, clean_request_id, thread_id)
    if idem is not None:
        return idem
    run_id, approval_rows = await _collect_target_rows(relational, thread_id, resume_decisions)
    spec = await resolve_thread_spec(ctx, thread)
    graph: Any = await service._graph_factory().get_graph(spec, cache_key=spec_sha256(spec))
    snapshot = await graph.aget_state({"configurable": {"thread_id": thread_id}})
    ck_items = checkpoint_interrupts(snapshot)
    if not ck_items:
        await relational.cancel_pending_agent_approvals(run_id, resolved_by="system")
        msg = "检查点已无未决中断, 无法恢复"
        raise _conflict_error(msg)
    cmd = build_resume_command(ck_items, resume_decisions)
    env_refs = await _bound_env_refs(ctx, spec)
    claimed = await _claim_resume_rows(relational, run_id, thread_id, clean_request_id, resume_decisions)
    if claimed.get("idempotent"):
        return {"run_id": run_id, "thread_id": thread_id, "idempotent": True}
    uid = default_user_id(user_id)
    task_created = False
    try:
        await _write_resume_audit(
            ctx,
            actor_id=uid,
            run_id=run_id,
            thread=thread,
            request_id=clean_request_id,
            resume_decisions=resume_decisions,
            approval_rows=approval_rows,
            env_refs=env_refs,
        )
        _task = _start_resume_task(
            service,
            run_id=run_id,
            thread=thread,
            uid=uid,
            cmd=cmd,
            request_id=clean_request_id,
            resume_decisions={str(k): [dict(d) for d in v] for k, v in resume_decisions.items()},
            graph=graph,
            env_refs=env_refs,
        )
        task_created = True
    except BaseException as exc:
        if not task_created:
            await asyncio.shield(relational.release_chat_resume_claim(run_id, clean_request_id, restore_interrupted=True))
        if isinstance(exc, Exception):
            msg = "恢复请求受理失败, 请重试"
            raise ResumeAdmissionError(msg) from exc
        raise
    return {"run_id": run_id, "thread_id": thread_id, "idempotent": False, "status": "running"}


async def execute_resume_graph(
    service: ChatService,
    *,
    run_id: str,
    thread: Mapping[str, Any],
    user_id: str,
    cmd: Command,
    request_id: str,
    resume_decisions: Mapping[str, Sequence[Mapping[str, Any]]],
    graph: CompiledStateGraph,
    env_refs: Sequence[str],
) -> None:
    """Stream a claimed resume on the original run ID with lease renewal and safe rollback."""
    ctx = service._require_ctx()
    relational = service._relational()
    publisher = service._publisher()
    thread_id = str(thread["thread_id"])
    uid = default_user_id(user_id)
    config: dict[str, Any] = {"configurable": {"thread_id": thread_id, "user_id": uid}}
    decoder = RunStreamDecoder(extra_env_refs=env_refs)
    started_mono = monotonic()
    lease_seconds = _RESUME_LEASE_SECONDS
    target_ids = set(resume_decisions)
    g: Any = graph
    renew_task = asyncio.create_task(
        _renew_leases_loop(relational, sorted(target_ids), request_id, lease_seconds, asyncio.current_task()),
        name=f"agent-lease-renew-{run_id}",
    )
    try:
        async for ns, mode, payload in g.astream(
            cmd,
            config=config,
            context={"user_id": uid, "thread_id": thread_id},
            stream_mode=["messages", "updates", "custom"],
            subgraphs=True,
        ):
            for event_type, data in decoder.feed(ns, mode, payload):
                await publisher.publish(run_id, event_type, data, extra_env_refs=env_refs)
        snapshot = await g.aget_state(config)
        ck_items = checkpoint_interrupts(snapshot)
        items = reconcile_interrupts(decoder.interrupts_map, ck_items, checkpoint_available=True)
        await _finalize_resume_approvals(relational, resume_decisions, request_id, uid, env_refs)
        if items:
            await service._enter_interrupted(run_id, thread_id, relational, publisher, items, decoder=decoder)
        else:
            await service._complete_success(run_id, thread_id, relational, publisher, decoder, started_mono)
    except asyncio.CancelledError:
        await service._handle_task_cancelled(run_id, relational, publisher)
        await cancel_run_approvals(relational, run_id, uid)
        raise
    except Exception as exc:  # noqa: BLE001 - detached task boundary persists safe failure
        current_row = await relational.get_chat_run(run_id)
        if current_row and str(current_row.get("status")) == "cancelled":
            await cancel_run_approvals(relational, run_id, uid)
            return
        remaining_ids: set[str] = set()
        with suppress(Exception):
            snap = await g.aget_state(config)
            remaining_ids = {str(it["id"]) for it in checkpoint_interrupts(snap)}
        if target_ids.issubset(remaining_ids) and (not current_row or current_row.get("status") not in ("cancelled", "succeeded")):
            await relational.release_chat_resume_claim(run_id, request_id, restore_interrupted=True)
        else:
            await _finalize_resume_approvals(relational, resume_decisions, request_id, uid, env_refs, status_override="resolved")
            await service._handle_run_exception(run_id, relational, publisher, exc, decoder=decoder)
    finally:
        renew_task.cancel()
        await asyncio.gather(renew_task, return_exceptions=True)
        final_row = await relational.get_chat_run(run_id)
        if final_row is None or str(final_row.get("status")) != "interrupted":
            clear_run_budget(ctx.budget_registry, thread_id)
        with suppress(asyncio.CancelledError):
            await publisher.cleanup_run(run_id)


class ChatStore:
    """Executes compound chat operations through relational store methods."""

    def __init__(self, ctx: AgentPlatformContext) -> None:
        """Bind the platform context."""
        self.ctx = ctx

    def _relational(self) -> PlatformStore:
        if self.ctx is None:
            msg = "ChatStore 尚未实现: ctx 未绑定"
            raise NotImplementedError(msg)
        relational = self.ctx.relational
        if relational is None:
            msg = "平台关系存储未初始化"
            raise RuntimeError(msg)
        return relational

    async def create_thread(self, *, thread_id: str, agent_id: str, agent_version: int, user_id: str) -> dict[str, Any]:
        """Create a conversation thread row."""
        return await self._relational().create_agent_thread(thread_id=thread_id, agent_id=agent_id, agent_version=agent_version, user_id=user_id)

    async def get_thread(self, thread_id: str) -> dict[str, Any] | None:
        """Fetch a thread row by ID."""
        return await self._relational().get_agent_thread(thread_id)

    async def append_event(self, *, run_id: str, thread_id: str, event_type: str, data: Mapping[str, Any]) -> dict[str, Any]:
        """Append the next sequenced event for a run."""
        relational = self._relational()
        rows = await relational.list_chat_events(run_id, 0)
        next_seq = max((int(item["seq"]) for item in rows), default=0) + 1
        return await relational.append_chat_event(run_id=run_id, seq=next_seq, thread_id=thread_id, event_type=event_type, data=dict(data))

    async def claim_resume(self, *, run_id: str, thread_id: str, request_id: str, lg_interrupt_ids: Sequence[str]) -> dict[str, Any]:
        """Atomically claim interrupted approvals for resume."""
        return await self._relational().claim_chat_resume(
            run_id=run_id, thread_id=thread_id, request_id=request_id, lg_interrupt_ids=lg_interrupt_ids
        )

    async def release_resume(self, run_id: str, request_id: str) -> int:
        """Release a claimed resume lease back to pending."""
        return await self._relational().release_chat_resume_claim(run_id, request_id)
