"""FastAPI `/api/v1` routes for templates, drafts, runs, and SSE streams."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, cast

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from workflow_platform.executor.runner import RunInputValidationError, WorkflowRunManager
from workflow_platform.ir.schema import WorkflowIRValidationError
from workflow_platform.ir.template_data import (
    CONDITION_INVOICE_TEMPLATE_IR,
    INVOICE_APPROVAL_TEMPLATE_IR,
    INVOICE_TEMPLATE_IR,
    PARALLEL_INVOICE_TEMPLATE_IR,
)
from workflow_platform.ir.validate import (
    build_variable_catalog,
    compute_ir_sha256,
    validate_workflow,
)
from workflow_platform.registry import default_approver_registry
from workflow_platform.storage.base import DraftConflictError, InterruptConflictError, RunConflictError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from workflow_platform.storage.base import PlatformStorage

router = APIRouter(prefix="/api/v1")


class DraftSaveRequest(BaseModel):
    """Body for saving a semantic draft IR."""

    draft_ir: dict[str, Any]
    expected_revision: int | None = None
    title: str | None = None


class ResumeRequest(BaseModel):
    """Body for approving or rejecting one pending workflow interrupt."""

    decision: str
    comment: str = ""
    request_id: str | None = None


class ValidateRequest(BaseModel):
    """Body for validating an inline IR or the stored draft."""

    ir: dict[str, Any] | None = None


class RunStartRequest(BaseModel):
    """Body for starting a draft run with pinned IR snapshot and inputs."""

    input: dict[str, Any] = Field(default_factory=dict)
    ir: dict[str, Any] | None = None


def _storage(request: Request) -> PlatformStorage:
    return cast("PlatformStorage", request.app.state.storage)


def _runner(request: Request) -> WorkflowRunManager:
    return cast("WorkflowRunManager", request.app.state.runner)


@router.get("/health")
async def health() -> dict[str, str]:
    """Health probe endpoint."""
    return {"status": "ok"}


@router.get("/registries")
async def registries(request: Request) -> dict[str, Any]:
    """List registered agent templates and whitelist business tools."""
    agents = request.app.state.agent_registry
    tools = request.app.state.tool_registry
    return {"agents": agents.catalog(), "tools": tools.catalog(), "approver_roles": default_approver_registry().catalog()}


def _builtin_template(workflow_id: str) -> dict[str, Any] | None:
    for template in (INVOICE_TEMPLATE_IR, CONDITION_INVOICE_TEMPLATE_IR, INVOICE_APPROVAL_TEMPLATE_IR, PARALLEL_INVOICE_TEMPLATE_IR):
        if template["workflow_id"] == workflow_id:
            return dict(template)
    return None


@router.get("/templates/invoice")
async def invoice_template() -> dict[str, Any]:
    """Return the built-in invoice extraction/verify/summary template IR."""
    return {"ir": INVOICE_TEMPLATE_IR}


@router.get("/templates/condition")
async def condition_template() -> dict[str, Any]:
    """Return the built-in invoice condition-branch template IR."""
    return {"ir": CONDITION_INVOICE_TEMPLATE_IR}


@router.get("/templates/approval")
async def approval_template() -> dict[str, Any]:
    """Return the invoice approval template IR (`workflow_id="invoice_approval"`)."""
    return {"ir": INVOICE_APPROVAL_TEMPLATE_IR}


@router.get("/templates/parallel")
async def parallel_template() -> dict[str, Any]:
    """Return the built-in parallel fork/join invoice review template IR."""
    return {"ir": PARALLEL_INVOICE_TEMPLATE_IR}


@router.get("/workflows")
async def list_drafts(request: Request) -> dict[str, Any]:
    """List stored workflow drafts."""
    return {"drafts": await _storage(request).list_drafts()}


@router.get("/workflows/{workflow_id}/draft")
async def get_draft(request: Request, workflow_id: str) -> dict[str, Any]:
    """Read a saved draft record by workflow id."""
    draft = await _storage(request).get_draft(workflow_id)
    if draft is None:
        msg = f"工作流草稿「{workflow_id}」不存在"
        raise HTTPException(status_code=404, detail=msg)
    return draft


@router.put("/workflows/{workflow_id}/draft")
async def save_draft(request: Request, workflow_id: str, body: DraftSaveRequest) -> JSONResponse:
    """Save draft IR with optional optimistic-lock `expected_revision`."""
    try:
        draft = await _storage(request).save_draft(
            workflow_id=workflow_id,
            title=body.title,
            draft_ir=body.draft_ir,
            expected_revision=body.expected_revision,
        )
    except DraftConflictError as exc:
        return JSONResponse(status_code=409, content={"detail": str(exc)})
    return JSONResponse(status_code=200, content=draft)


async def _resolve_ir_for_validation(request: Request, workflow_id: str, body: ValidateRequest) -> dict[str, Any]:
    if body.ir is not None:
        return body.ir
    draft = await _storage(request).get_draft(workflow_id)
    if draft is not None:
        return dict(draft["draft_ir"])
    builtin = _builtin_template(workflow_id)
    if builtin is not None:
        return builtin
    msg = "没有可校验的 IR (body 未提供 ir, 且服务端未保存该工作流草稿)"
    raise HTTPException(status_code=404, detail=msg)


@router.post("/workflows/{workflow_id}/validate")
async def validate_ir(request: Request, workflow_id: str, body: ValidateRequest) -> JSONResponse:
    """Validate IR and return Chinese report, `ir_sha256`, and variable catalog."""
    ir = await _resolve_ir_for_validation(request, workflow_id, body)
    agents = request.app.state.agent_registry
    tools = request.app.state.tool_registry
    report = validate_workflow(ir, agent_registry=agents, tool_registry=tools)
    payload = report.model_dump(mode="json")
    payload["ir_sha256"] = compute_ir_sha256(ir)
    try:
        payload["variable_catalog"] = build_variable_catalog(ir, agent_registry=agents, tool_registry=tools)
    except Exception:  # noqa: BLE001 — catalog optional on malformed IR
        payload["variable_catalog"] = {}
    return JSONResponse(status_code=200, content=payload)


async def _ir_for_run(request: Request, workflow_id: str, body_ir: dict[str, Any] | None) -> dict[str, Any]:
    if body_ir is not None:
        return body_ir
    draft = await _storage(request).get_draft(workflow_id)
    if draft is not None:
        return dict(draft["draft_ir"])
    builtin = _builtin_template(workflow_id)
    if builtin is not None:
        return builtin
    msg = f"找不到可运行的草稿「{workflow_id}」, 请在 body.ir 中传入当前画布 IR"
    raise HTTPException(status_code=404, detail=msg)


@router.post("/workflows/{workflow_id}/runs")
async def start_run(request: Request, workflow_id: str, body: RunStartRequest) -> JSONResponse:
    """Start a background run pinned to the submitted (or stored) IR snapshot."""
    ir = await _ir_for_run(request, workflow_id, body.ir)
    try:
        handle = await _runner(request).start_run(ir, body.input)
    except WorkflowIRValidationError as exc:
        content = {
            "detail": "工作流定义校验未通过, 请根据 validation_report 修改画布或输入映射",
            "validation_report": exc.report.model_dump(mode="json"),
        }
        return JSONResponse(status_code=422, content=content)
    except RunInputValidationError as exc:
        return JSONResponse(status_code=422, content={"detail": str(exc)})
    return JSONResponse(status_code=200, content=handle)


@router.get("/runs/{run_id}")
async def get_run(request: Request, run_id: str) -> dict[str, Any]:
    """Return run status, per-node states, output, and error summary."""
    run = await _storage(request).get_run(run_id)
    if run is None:
        msg = f"运行记录「{run_id}」不存在"
        raise HTTPException(status_code=404, detail=msg)
    return _runner(request).run_detail_payload(run)


@router.get("/interrupts")
async def list_interrupts(
    request: Request,
    status: str | None = "pending",
    run_id: str | None = None,
    approver_role: str | None = None,
) -> dict[str, Any]:
    """List approval todos; defaults to `status="pending"` (`status=all` for all)."""
    effective_status = None if status in (None, "", "all") else status
    items = await _storage(request).list_interrupts(status=effective_status, run_id=run_id, approver_role=approver_role)
    return {"interrupts": items}


@router.get("/runs/{run_id}/interrupts")
async def list_run_interrupts(request: Request, run_id: str) -> dict[str, Any]:
    """List all interrupt records belonging to one run."""
    if await _storage(request).get_run(run_id) is None:
        msg = f"运行记录「{run_id}」不存在"
        raise HTTPException(status_code=404, detail=msg)
    items = await _storage(request).list_interrupts(run_id=run_id)
    return {"interrupts": items}


@router.post("/runs/{run_id}/interrupts/{interrupt_id}/resume")
async def resume_interrupt(request: Request, run_id: str, interrupt_id: str, body: ResumeRequest) -> JSONResponse:
    """Resume an interrupted run once; idempotent for repeated same `request_id`."""
    if body.decision not in ("approve", "reject"):
        return JSONResponse(status_code=400, content={"detail": "decision 必须是 approve 或 reject"})
    try:
        result = await _runner(request).resume_run(
            run_id,
            interrupt_id,
            decision=body.decision,
            comment=body.comment,
            request_id=body.request_id,
        )
    except KeyError:
        return JSONResponse(status_code=404, content={"detail": f"运行或审批待办不存在: run={run_id}, interrupt={interrupt_id}"})
    except InterruptConflictError as exc:
        return JSONResponse(status_code=409, content={"detail": str(exc)})
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"detail": str(exc)})
    except (RuntimeError, TypeError) as exc:
        return JSONResponse(status_code=500, content={"detail": str(exc)})
    return JSONResponse(status_code=200, content=result)


async def _sse_frames(runner: WorkflowRunManager, run_id: str, after_seq: int) -> AsyncIterator[str]:
    async for envelope in runner.stream_events(run_id, after_seq=after_seq):
        if envelope is None:
            yield ": heartbeat\n\n"
            continue
        payload = json.dumps(envelope, ensure_ascii=False)
        yield f"id: {envelope['seq']}\nevent: {envelope['type']}\ndata: {payload}\n\n"


@router.post("/runs/{run_id}/cancel")
async def cancel_run(request: Request, run_id: str) -> JSONResponse:
    """Cancel a running or approval-paused run; 409 on already-finished runs."""
    try:
        result = await _runner(request).cancel_run(run_id)
    except KeyError:
        return JSONResponse(status_code=404, content={"detail": f"运行记录「{run_id}」不存在"})
    except RunConflictError as exc:
        return JSONResponse(status_code=409, content={"detail": str(exc)})
    return JSONResponse(status_code=200, content=result)


@router.get("/runs/{run_id}/stream")
async def stream_run(request: Request, run_id: str, last_event_id: str | None = None) -> StreamingResponse:
    """Stream SSE `run.*`/`node.*` events, honoring `Last-Event-ID` header/query replay."""
    run = await _storage(request).get_run(run_id)
    if run is None:
        msg = f"运行记录「{run_id}」不存在"
        raise HTTPException(status_code=404, detail=msg)
    raw_last_id = request.headers.get("last-event-id") or last_event_id or "0"
    try:
        after_seq = max(0, int(raw_last_id))
    except ValueError:
        after_seq = 0
    return StreamingResponse(
        _sse_frames(_runner(request), run_id, after_seq),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
