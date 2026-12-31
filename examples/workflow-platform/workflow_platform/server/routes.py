"""FastAPI `/api/v1` routes for templates, drafts, runs, and SSE streams."""

from __future__ import annotations

import copy
import json
from typing import TYPE_CHECKING, Any, Literal, cast

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from workflow_platform.executor.runner import RunInputValidationError, WorkflowRunManager
from workflow_platform.ir.hardening_templates import builtin_business_templates, get_business_template
from workflow_platform.ir.schema import ValidationReport, WorkflowIRValidationError
from workflow_platform.ir.subgraph import load_subgraph_snapshots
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
from workflow_platform.platform.canvas_agent_bridge import collect_agent_pin_issues, merge_pin_issues
from workflow_platform.redact import MASK_PLACEHOLDER
from workflow_platform.server.permissions import (
    can_handle_approver_role,
    require_permission,
    resolve_request_context,
)
from workflow_platform.storage.base import DraftConflictError, InterruptConflictError, RunConflictError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from workflow_platform.registry import ApproverRoleRegistry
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
    """Body for starting a run pinned to a draft or published IR snapshot."""

    input: dict[str, Any] = Field(default_factory=dict)
    ir: dict[str, Any] | None = None
    mode: Literal["draft", "published"] = "draft"
    version: int | str | None = None


class WorkflowCreateRequest(BaseModel):
    """Body for creating a new workflow draft via `POST /workflows`."""

    workflow_id: str | None = None
    title: str | None = None
    draft_ir: dict[str, Any]


class PublishRequest(BaseModel):
    """Body for publishing an immutable workflow version."""

    expected_revision: int | None = None
    change_note: str | None = None


class DeprecateVersionRequest(BaseModel):
    """Body for marking (or restoring) a published version as deprecated."""

    deprecated: bool = True


class ModuleRunRequest(BaseModel):
    """Body for `POST /modules/{module_id}/runs`.

    Primary contract is `{ "input": {...}, "version"?: ... }`; flat extra fields
    are also merged into `input` for convenience (`input` keys take precedence).
    """

    model_config = ConfigDict(extra="allow")

    input: dict[str, Any] | None = None
    version: int | str | None = None


def _storage(request: Request) -> PlatformStorage:
    return cast("PlatformStorage", request.app.state.storage)


def _runner(request: Request) -> WorkflowRunManager:
    manager = cast("WorkflowRunManager", request.app.state.runner)
    platform_ctx = getattr(request.app.state, "agent_platform", None)
    if platform_ctx is not None:
        manager.platform_context = platform_ctx
    return manager


def _approver_registry(request: Request) -> ApproverRoleRegistry:
    return cast("ApproverRoleRegistry", request.app.state.approver_registry)


async def _manager_for_run(request: Request, run_id: str) -> WorkflowRunManager:
    """Route dynamic runs (`ir_snapshot.kind == 'dynamic'`) to `dynamic_runner`."""
    run = await _storage(request).get_run(run_id)
    ir_snapshot = (run.get("ir_snapshot") or {}) if run is not None else {}
    if isinstance(ir_snapshot, dict) and ir_snapshot.get("kind") == "dynamic":
        manager = getattr(request.app.state, "dynamic_runner", None)
        if manager is not None:
            return cast("WorkflowRunManager", manager)
    return _runner(request)


@router.get("/health")
async def health() -> dict[str, str]:
    """Health probe endpoint."""
    return {"status": "ok"}


@router.get("/me")
async def get_me(request: Request) -> dict[str, Any]:
    """Return current caller's `user_id`, `roles`, and `permissions`."""
    ctx = resolve_request_context(request)
    return {"user_id": ctx.user_id, "roles": sorted(ctx.roles), "permissions": sorted(ctx.permissions)}


@router.get("/registries")
async def registries(request: Request) -> dict[str, Any]:
    """List registered agent templates and whitelist business tools."""
    agents = request.app.state.agent_registry
    tools = request.app.state.tool_registry
    return {"agents": agents.catalog(), "tools": tools.catalog(), "approver_roles": _approver_registry(request).catalog()}


def _builtin_template(workflow_id: str) -> dict[str, Any] | None:
    for template in (INVOICE_TEMPLATE_IR, CONDITION_INVOICE_TEMPLATE_IR, INVOICE_APPROVAL_TEMPLATE_IR, PARALLEL_INVOICE_TEMPLATE_IR):
        if template["workflow_id"] == workflow_id:
            return copy.deepcopy(template)
    business = get_business_template(workflow_id)
    if business is not None:
        return copy.deepcopy(business["ir"])
    return None


@router.get("/templates")
async def list_templates() -> dict[str, Any]:
    """Return the Chinese business template catalog (metadata, guide, and IR)."""
    return {"templates": builtin_business_templates()}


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


@router.get("/templates/{key}")
async def get_template_by_key(key: str) -> JSONResponse:
    """Return one business template by key (fixed `/templates/...` routes take precedence)."""
    business = get_business_template(key)
    ir = _builtin_template(key)
    if ir is None or business is None:
        msg = f"内置业务模板「{key}」不存在"
        raise HTTPException(status_code=404, detail=msg)
    meta = {k: v for k, v in business.items() if k != "ir"}
    return JSONResponse(status_code=200, content={"ir": ir, **meta})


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


@router.post("/workflows")
async def create_workflow(request: Request, body: WorkflowCreateRequest) -> JSONResponse:
    """Create a new workflow draft (requires `edit` permission); 409 if id already exists."""
    ctx = require_permission(request, "edit")
    workflow_id = body.workflow_id or str(body.draft_ir.get("workflow_id") or "")
    if not workflow_id:
        return JSONResponse(status_code=400, content={"detail": "必须提供 workflow_id 或 draft_ir.workflow_id"})
    storage = _storage(request)
    if await storage.get_draft(workflow_id) is not None:
        return JSONResponse(status_code=409, content={"detail": f"工作流草稿「{workflow_id}」已存在, 请使用 PUT 保存"})
    record = await storage.save_draft(
        workflow_id=workflow_id,
        title=body.title,
        draft_ir=body.draft_ir,
        expected_revision=None,
        updated_by=ctx.user_id,
    )
    return JSONResponse(status_code=200, content=record)


@router.put("/workflows/{workflow_id}/draft")
async def save_draft(request: Request, workflow_id: str, body: DraftSaveRequest) -> JSONResponse:
    """Save draft IR with optimistic-lock `expected_revision` (requires `edit` permission)."""
    ctx = require_permission(request, "edit")
    try:
        draft = await _storage(request).save_draft(
            workflow_id=workflow_id,
            title=body.title,
            draft_ir=body.draft_ir,
            expected_revision=body.expected_revision,
            updated_by=ctx.user_id,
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


async def _validate_with_subgraphs(
    request: Request,
    ir: dict[str, Any],
) -> tuple[ValidationReport, dict[str, dict[int, dict[str, Any]]]]:
    """Validate IR with preloaded pinned subgraph version closure."""
    subgraph_versions = await load_subgraph_snapshots(ir, _storage(request))
    report = validate_workflow(
        ir,
        agent_registry=request.app.state.agent_registry,
        tool_registry=request.app.state.tool_registry,
        subgraph_versions=subgraph_versions,
    )
    relational = getattr(getattr(request.app.state, "agent_platform", None), "relational", None)
    report = merge_pin_issues(report, await collect_agent_pin_issues(ir, relational))
    return report, subgraph_versions


@router.post("/workflows/{workflow_id}/validate")
async def validate_ir(request: Request, workflow_id: str, body: ValidateRequest) -> JSONResponse:
    """Validate IR and return Chinese report, `ir_sha256`, and variable catalog."""
    ir = await _resolve_ir_for_validation(request, workflow_id, body)
    agents = request.app.state.agent_registry
    tools = request.app.state.tool_registry
    report, subgraph_versions = await _validate_with_subgraphs(request, ir)
    payload = report.model_dump(mode="json")
    payload["ir_sha256"] = compute_ir_sha256(ir)
    try:
        payload["variable_catalog"] = build_variable_catalog(
            ir,
            agent_registry=agents,
            tool_registry=tools,
            subgraph_versions=subgraph_versions,
        )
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


def _parse_version_number(raw: int | str) -> int | None:
    if isinstance(raw, bool):
        return None
    text = str(raw).strip().lower()
    text = text.removeprefix("v")
    try:
        num = int(text)
    except ValueError:
        return None
    return num if num >= 1 else None


async def _resolve_published_version(
    storage: PlatformStorage,
    workflow_id: str,
    raw_version: int | str | None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Resolve published snapshot: explicit `version` (incl. deprecated) or active latest."""
    if raw_version is not None:
        num = _parse_version_number(raw_version)
        if num is None:
            return None, f"无效的已发布版本号: {raw_version}"
        item = await storage.get_version(workflow_id, num)
        return item, (None if item is not None else f"工作流「{workflow_id}」的已发布版本 v{num} 不存在")
    latest = await storage.get_latest_version(workflow_id)
    return latest, (None if latest is not None else f"工作流「{workflow_id}」尚未发布任何有效已上线版本")


def _run_error_response(exc: WorkflowIRValidationError | RunInputValidationError) -> JSONResponse:
    if isinstance(exc, WorkflowIRValidationError):
        return JSONResponse(
            status_code=422,
            content={
                "detail": "工作流定义校验未通过, 请根据 validation_report 修改画布或输入映射",
                "validation_report": exc.report.model_dump(mode="json"),
                "issues": [item.model_dump(mode="json") for item in exc.report.issues],
            },
        )
    return JSONResponse(status_code=422, content={"detail": str(exc)})


@router.post("/workflows/{workflow_id}/runs")
async def start_run(request: Request, workflow_id: str, body: RunStartRequest) -> JSONResponse:
    """Start a background run pinned to an immutable snapshot.

    `mode="draft"` (default) pins the submitted `ir` or stored draft at request time and
    requires `edit`; `mode="published"` requires `run` and pins `version` (or the latest
    non-deprecated version when omitted) and 404s if no such published version exists.
    """
    ctx = require_permission(request, "run" if body.mode == "published" else "edit")
    storage = _storage(request)
    version_num: int | None = None
    draft_revision: int | None = None
    if body.mode == "published":
        version_item, error = await _resolve_published_version(storage, workflow_id, body.version)
        if version_item is None:
            return JSONResponse(status_code=404, content={"detail": error or "已发布版本不存在"})
        ir = version_item["ir_snapshot"]
        version_num = int(version_item["version"])
    else:
        ir = await _ir_for_run(request, workflow_id, body.ir)
        draft = await storage.get_draft(workflow_id)
        draft_revision = int(draft["revision"]) if draft is not None else None
    try:
        handle = await _runner(request).start_run(
            ir,
            body.input,
            mode=body.mode,
            version=version_num,
            draft_revision=draft_revision,
            workflow_id=workflow_id,
            created_by=ctx.user_id,
        )
    except (WorkflowIRValidationError, RunInputValidationError) as exc:
        return _run_error_response(exc)
    return JSONResponse(status_code=200, content=handle)


@router.post("/workflows/{workflow_id}/publish")
async def publish_workflow(request: Request, workflow_id: str, body: PublishRequest) -> JSONResponse:
    """Publish a new immutable version of the stored draft (requires `publish` permission).

    Idempotency policy: when the draft's canonical `ir_sha256` equals the latest active
    published version's `ir_sha256`, returns that version with `idempotent: True`
    without bumping the version number. Logic changes produce the next monotonic
    integer `version` (`1`, `2`, ...) with display label `version_label` (`"v1"`, `"v2"`).
    Existing version snapshots and hashes are never modified or deleted.

    Returns 403 without `publish` permission, 404 if draft is missing, 409 on
    `expected_revision` mismatch, and 422 with `validation_report` on invalid IR.
    """
    ctx = require_permission(request, "publish")
    storage = _storage(request)
    draft = await storage.get_draft(workflow_id)
    if draft is None:
        return JSONResponse(status_code=404, content={"detail": f"工作流草稿「{workflow_id}」不存在, 请先保存草稿再发布"})
    if body.expected_revision is not None and draft["revision"] != body.expected_revision:
        msg = f"草稿已被他人修改 (当前 revision={draft['revision']}, 期望 {body.expected_revision}), 请刷新合并后再发布"
        return JSONResponse(status_code=409, content={"detail": msg})
    ir = draft["draft_ir"]
    report, _ = await _validate_with_subgraphs(request, ir)
    ir_sha256 = compute_ir_sha256(ir)
    report_dict = report.model_dump(mode="json")
    if not report.valid:
        return JSONResponse(
            status_code=422,
            content={
                "detail": "工作流定义校验未通过, 无法发布不可变版本",
                "valid": False,
                "ir_sha256": ir_sha256,
                "issues": report_dict["issues"],
                "validation_report": report_dict,
            },
        )
    latest = await storage.get_latest_version(workflow_id)
    if latest is not None and latest["ir_sha256"] == ir_sha256:
        return JSONResponse(status_code=200, content={**latest, "idempotent": True})
    try:
        version = await storage.create_version(
            workflow_id=workflow_id,
            ir_snapshot=copy.deepcopy(ir),
            ir_sha256=ir_sha256,
            published_by=ctx.user_id,
            change_note=body.change_note,
            validation_report=report_dict,
            title=draft.get("title") or ir.get("title") or workflow_id,
            expected_revision=body.expected_revision,
        )
    except DraftConflictError as exc:
        return JSONResponse(status_code=409, content={"detail": str(exc)})
    return JSONResponse(status_code=200, content={**version, "idempotent": False})


@router.get("/workflows/{workflow_id}/versions")
async def list_workflow_versions(
    request: Request,
    workflow_id: str,
    *,
    include_deprecated: bool = True,
) -> dict[str, Any]:
    """List published version snapshots newest-first (`latest_version` = active latest)."""
    storage = _storage(request)
    items = await storage.list_versions(workflow_id, include_deprecated=include_deprecated)
    latest = await storage.get_latest_version(workflow_id)
    return {
        "workflow_id": workflow_id,
        "versions": items,
        "latest_version": int(latest["version"]) if latest is not None else None,
        "latest_version_label": latest.get("version_label") if latest is not None else None,
    }


@router.get("/workflows/{workflow_id}/versions/{version}")
async def get_workflow_version(request: Request, workflow_id: str, version: str) -> JSONResponse:
    """Read one immutable published snapshot (`version` accepts `1` or `"v1"`)."""
    num = _parse_version_number(version)
    item = await _storage(request).get_version(workflow_id, num) if num is not None else None
    if item is None:
        return JSONResponse(status_code=404, content={"detail": f"工作流「{workflow_id}」的已发布版本「{version}」不存在"})
    return JSONResponse(status_code=200, content=item)


@router.post("/workflows/{workflow_id}/versions/{version}/deprecate")
async def deprecate_workflow_version(
    request: Request,
    workflow_id: str,
    version: str,
    body: DeprecateVersionRequest,
) -> JSONResponse:
    """Mark/unmark a version `deprecated` (requires `publish`); snapshot stays immutable."""
    require_permission(request, "publish")
    num = _parse_version_number(version)
    item = await _storage(request).deprecate_version(workflow_id, num, deprecated=body.deprecated) if num is not None else None
    if item is None:
        return JSONResponse(status_code=404, content={"detail": f"工作流「{workflow_id}」的已发布版本「{version}」不存在"})
    return JSONResponse(status_code=200, content=item)


@router.get("/modules")
async def list_modules(request: Request) -> dict[str, Any]:
    """List published business modules (`{"modules": [...]}` envelope).

    Only workflows with at least one non-deprecated published version appear.
    Mapping rule: `module_id == workflow_id`, so third parties can pass `module_id`
    straight into `/modules/{module_id}/runs` and `/workflows/{workflow_id}/...`.
    """
    ctx = resolve_request_context(request)
    storage = _storage(request)
    modules: list[dict[str, Any]] = []
    for draft in await storage.list_drafts():
        wf_id = str(draft["workflow_id"])
        latest = await storage.get_latest_version(wf_id)
        if latest is None:
            continue
        ir_snapshot = latest["ir_snapshot"]
        modules.append(
            {
                "module_id": wf_id,
                "workflow_id": wf_id,
                "title": latest.get("title") or draft.get("title") or ir_snapshot.get("title") or wf_id,
                "version": int(latest["version"]),
                "version_label": latest.get("version_label") or f"v{latest['version']}",
                "mode": "workflow",
                "input_schema": ir_snapshot.get("input_schema") or {},
                "ui_schema": {},
                "ir_sha256": latest["ir_sha256"],
                "published_at": latest["published_at"],
                "acl": {"permissions": sorted(ctx.permissions), "can_run": "run" in ctx.permissions},
            },
        )
    modules.sort(key=lambda item: item["module_id"])
    return {"modules": modules}


def _module_input_payload(body: ModuleRunRequest) -> dict[str, Any]:
    extra = {k: v for k, v in (body.model_extra or {}).items() if k not in ("input", "version")}
    return {**extra, **(body.input or {})}


@router.post("/modules/{module_id}/runs")
async def start_module_run(request: Request, module_id: str, body: ModuleRunRequest) -> JSONResponse:
    """Run a published module version (requires `run` permission).

    Never executes unpublished drafts. Returns 404 when the module (or explicitly
    requested version) has no published version; 403 without `run` permission; 422
    when `input` fails the published `input_schema`. By default runs the latest
    non-deprecated version; explicit `version` accepts an integer or `"v1"` label
    (deprecated snapshots remain executable by explicit pin).
    """
    ctx = require_permission(request, "run")
    storage = _storage(request)
    version_item, error = await _resolve_published_version(storage, module_id, body.version)
    if version_item is None:
        return JSONResponse(status_code=404, content={"detail": error or f"模块「{module_id}」未发布"})
    run_input = _module_input_payload(body)
    try:
        handle = await _runner(request).start_run(
            version_item["ir_snapshot"],
            run_input,
            mode="published",
            version=int(version_item["version"]),
            workflow_id=module_id,
            created_by=ctx.user_id,
        )
    except (WorkflowIRValidationError, RunInputValidationError) as exc:
        return _run_error_response(exc)
    return JSONResponse(
        status_code=200,
        content={
            "run_id": handle["run_id"],
            "thread_id": handle["thread_id"],
            "status": handle["status"],
            "workflow_id": module_id,
            "mode": "published",
            "version": int(version_item["version"]),
            "version_label": version_item.get("version_label") or f"v{version_item['version']}",
            "ir_sha256": version_item["ir_sha256"],
        },
    )


def _redact_run_detail(detail: dict[str, Any]) -> dict[str, Any]:
    redacted = dict(detail)
    for key in ("output", "ir_snapshot", "input_json"):
        if redacted.get(key) is not None:
            redacted[key] = MASK_PLACEHOLDER
    redacted["node_outputs"] = dict.fromkeys(redacted.get("node_outputs") or {}, MASK_PLACEHOLDER)
    node_states: dict[str, Any] = {}
    for nid, entry in (redacted.get("node_states") or {}).items():
        if isinstance(entry, dict) and "output" in entry:
            node_states[nid] = {**entry, "output": MASK_PLACEHOLDER}
        else:
            node_states[nid] = entry
    redacted["node_states"] = node_states
    return redacted


@router.get("/runs/{run_id}")
async def get_run(request: Request, run_id: str) -> dict[str, Any]:
    """Return run status, per-node states, output, and error summary.

    Callers without any of `run`/`edit`/`approve` receive redacted outputs and IR.
    """
    run = await _storage(request).get_run(run_id)
    if run is None:
        msg = f"运行记录「{run_id}」不存在"
        raise HTTPException(status_code=404, detail=msg)
    manager = await _manager_for_run(request, run_id)
    build_detail = getattr(manager, "build_detail_payload", None)
    detail = cast("dict[str, Any]", await build_detail(run)) if build_detail is not None else manager.run_detail_payload(run)
    ctx = resolve_request_context(request)
    if not (ctx.permissions & {"run", "edit", "approve"}):
        return _redact_run_detail(detail)
    return detail


@router.get("/interrupts")
async def list_interrupts(
    request: Request,
    status: str | None = "pending",
    run_id: str | None = None,
    approver_role: str | None = None,
) -> dict[str, Any]:
    """List approval todos visible to caller's approver roles (`status=all` for all)."""
    effective_status = None if status in (None, "", "all") else status
    items = await _storage(request).list_interrupts(status=effective_status, run_id=run_id, approver_role=approver_role)
    ctx = resolve_request_context(request)
    registry = _approver_registry(request)
    visible = [
        item
        for item in items
        if (approver_role is None or item.get("approver_role") == approver_role)
        and can_handle_approver_role(ctx, str(item.get("approver_role") or ""), registry)
    ]
    return {"interrupts": visible}


@router.get("/runs/{run_id}/interrupts")
async def list_run_interrupts(request: Request, run_id: str) -> dict[str, Any]:
    """List all interrupt records belonging to one run."""
    if await _storage(request).get_run(run_id) is None:
        msg = f"运行记录「{run_id}」不存在"
        raise HTTPException(status_code=404, detail=msg)
    items = await _storage(request).list_interrupts(run_id=run_id)
    return {"interrupts": items}


async def _execute_resume(
    request: Request,
    run_id: str,
    interrupt_id: str,
    body: ResumeRequest,
    actor_id: str,
) -> JSONResponse:
    try:
        manager = await _manager_for_run(request, run_id)
        result = await manager.resume_run(
            run_id,
            interrupt_id,
            decision=body.decision,
            comment=body.comment,
            request_id=body.request_id,
            actor_id=actor_id,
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


@router.post("/runs/{run_id}/interrupts/{interrupt_id}/resume")
async def resume_interrupt(request: Request, run_id: str, interrupt_id: str, body: ResumeRequest) -> JSONResponse:
    """Resume an interrupted run once; 404 before 403 so state cannot be probed by outsiders."""
    if body.decision not in ("approve", "reject"):
        return JSONResponse(status_code=400, content={"detail": "decision 必须是 approve 或 reject"})
    storage = _storage(request)
    run = await storage.get_run(run_id)
    interrupt_record = await storage.get_interrupt(interrupt_id)
    if run is None or interrupt_record is None or interrupt_record.get("run_id") != run_id:
        return JSONResponse(status_code=404, content={"detail": f"运行或审批待办不存在: run={run_id}, interrupt={interrupt_id}"})
    ctx = resolve_request_context(request)
    if not can_handle_approver_role(ctx, str(interrupt_record.get("approver_role") or ""), _approver_registry(request)):
        return JSONResponse(status_code=403, content={"detail": f"当前用户无该审批角色的处理权限: {interrupt_record.get('approver_role')}"})
    return await _execute_resume(request, run_id, interrupt_id, body, ctx.user_id)


async def _sse_frames(runner: WorkflowRunManager, run_id: str, after_seq: int) -> AsyncIterator[str]:
    async for envelope in runner.stream_events(run_id, after_seq=after_seq):
        if envelope is None:
            yield ": heartbeat\n\n"
            continue
        payload = json.dumps(envelope, ensure_ascii=False)
        yield f"id: {envelope['seq']}\nevent: {envelope['type']}\ndata: {payload}\n\n"


@router.post("/runs/{run_id}/cancel")
async def cancel_run(request: Request, run_id: str) -> JSONResponse:
    """Cancel a running or approval-paused run (requires `run` or `edit`); 409 when finished."""
    ctx = resolve_request_context(request)
    if not (ctx.permissions & {"run", "edit"}):
        return JSONResponse(status_code=403, content={"detail": f"无取消运行权限 (需要 run 或 edit 权限, 当前用户: {ctx.user_id})"})
    try:
        manager = await _manager_for_run(request, run_id)
        result = await manager.cancel_run(run_id)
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
    manager = await _manager_for_run(request, run_id)
    return StreamingResponse(
        _sse_frames(manager, run_id, after_seq),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
