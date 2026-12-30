"""FastAPI `/api/v1` routes for model drafting, asset registry, and dynamic runs."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from workflow_platform.dynamic.assets import AssetRegistrationError, register_dynamic_asset
from workflow_platform.dynamic.draft import DEFAULT_MAX_ROUNDS, draft_workflow
from workflow_platform.dynamic.runner_graph import WORKFLOW_RUNNER_GRAPH_ID
from workflow_platform.server.permissions import require_permission, resolve_request_context

if TYPE_CHECKING:
    from workflow_platform.dynamic.run_manager import DynamicRunManager
    from workflow_platform.storage.dynamic_assets import DynamicPlatformStore

router = APIRouter(prefix="/api/v1")


class DraftWorkflowRequest(BaseModel):
    """Body for `POST /dynamic-workflows/draft`."""

    goal: str
    max_rounds: int | None = None


class RegisterAssetRequest(BaseModel):
    """Body for `POST /dynamic-workflows` (requires explicit `approved=true`)."""

    script: str
    owner: str
    risk: str
    approved: bool = False
    name: str | None = None
    approval_required: bool | None = None
    launch_approver_role: str | None = None
    interrupt_approver_role: str | None = None
    budget: dict[str, Any] | None = None


class StartDynamicRunRequest(BaseModel):
    """Body for `POST /dynamic-workflows/{name}/runs`."""

    input: dict[str, Any] = Field(default_factory=dict)
    version: int | str | None = None
    parent_run_id: str | None = None
    require_launch_approval: bool | None = None
    budget: dict[str, Any] | None = None


def _dynamic_runner(request: Request) -> DynamicRunManager:
    return cast("DynamicRunManager", request.app.state.dynamic_runner)


def _dynamic_store(request: Request) -> DynamicPlatformStore:
    return cast("DynamicPlatformStore", request.app.state.dynamic_store)


def _allowed_subagents(request: Request) -> list[str]:
    runner = _dynamic_runner(request)
    return runner.subagent_names


def _roster_descriptions(request: Request) -> list[dict[str, str]]:
    raw = getattr(request.app.state, "dynamic_subagents", None) or []
    descriptions = {
        str(item.get("name")): str(item.get("description") or item.get("name")) for item in raw if isinstance(item, dict) and item.get("name")
    }
    return [{"name": name, "description": descriptions.get(name, name)} for name in _allowed_subagents(request)]


def _hitl_subagent_names(request: Request) -> list[str]:
    raw = getattr(request.app.state, "dynamic_subagents", None) or []
    return [str(item["name"]) for item in raw if isinstance(item, dict) and item.get("name") and item.get("interrupt_on")]


def _parse_version_param(version: int | str | None) -> int | None:
    if version is None:
        return None
    raw = str(version).strip()
    if raw.lower().startswith("v"):
        raw = raw[1:]
    try:
        num = int(raw)
    except ValueError:
        msg = f"无效的版本号: {version!r}"
        raise ValueError(msg) from None
    if num < 1:
        msg = f"版本号必须 >= 1: {version!r}"
        raise ValueError(msg)
    return num


@router.post("/dynamic-workflows/draft")
async def draft_dynamic_workflow(request: Request, body: DraftWorkflowRequest) -> JSONResponse:
    """Draft and validate a script via the configured model without persisting it."""
    require_permission(request, "edit")
    goal = body.goal.strip()
    if not goal:
        raise HTTPException(status_code=400, detail="goal 不能为空")
    max_rounds = body.max_rounds if body.max_rounds is not None else DEFAULT_MAX_ROUNDS
    if max_rounds < 1:
        raise HTTPException(status_code=400, detail="max_rounds 必须 >= 1")
    model = getattr(request.app.state, "draft_model", None)
    if model is None:
        raise HTTPException(status_code=503, detail="未配置起草模型 (draft_model), 无法生成动态工作流草稿")
    result = await draft_workflow(
        model,
        goal,
        roster=_roster_descriptions(request),
        max_rounds=max_rounds,
    )
    if not result["ok"]:
        return JSONResponse(
            status_code=422,
            content={
                "detail": f"模型起草在 {max_rounds} 轮内未通过静态校验与干跑, 未写入资产表",
                "issues": result["issues"],
                "attempts": result["attempts"],
                "approved": False,
            },
        )
    return JSONResponse(status_code=200, content=result)


@router.post("/dynamic-workflows")
async def create_dynamic_workflow(request: Request, body: RegisterAssetRequest) -> JSONResponse:
    """Register an immutable dynamic asset version after human approval."""
    ctx = require_permission(request, "edit")
    if body.approved is not True:
        raise HTTPException(status_code=403, detail="动态工作流资产必须显式人工批准 (approved=true) 才能入库")
    approval_required = True if body.approval_required is None else body.approval_required
    kwargs: dict[str, Any] = {}
    if body.launch_approver_role is not None:
        kwargs["launch_approver_role"] = body.launch_approver_role
    if body.interrupt_approver_role is not None:
        kwargs["interrupt_approver_role"] = body.interrupt_approver_role
    try:
        asset = await register_dynamic_asset(
            _dynamic_store(request),
            script=body.script,
            owner=body.owner,
            risk=body.risk,
            allowed_subagents=_allowed_subagents(request),
            approved=True,
            name=body.name,
            approval_required=approval_required,
            created_by=ctx.user_id,
            budget=body.budget,
            hitl_subagent_types=_hitl_subagent_names(request),
            **kwargs,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except AssetRegistrationError as exc:
        return JSONResponse(status_code=422, content={"detail": str(exc), "issues": exc.issues})
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"detail": str(exc)})
    return JSONResponse(status_code=200, content=asset)


@router.get("/dynamic-workflows")
async def list_dynamic_workflows(request: Request, name: str | None = None) -> dict[str, Any]:
    """List registered immutable dynamic workflow asset versions."""
    items = await _dynamic_store(request).list_assets(name=name)
    return {"assets": items, "items": items}


@router.get("/dynamic-workflows/{name}/versions/{version}")
async def get_dynamic_workflow_version(request: Request, name: str, version: str) -> dict[str, Any]:
    """Fetch one immutable asset version by `1` or `"v1"`."""
    try:
        num = _parse_version_param(version)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    asset = await _dynamic_store(request).get_asset(name, num)
    if asset is None:
        raise HTTPException(status_code=404, detail=f"动态工作流资产 {name} 版本 {version} 不存在")
    return asset


@router.get("/graphs")
async def list_graphs(request: Request) -> dict[str, Any]:
    """List registered graph factories (`workflow_runner` plus fixed workflows)."""
    catalog = request.app.state.graph_registry.catalog()
    return {"graphs": catalog}


@router.get("/registry/assets")
async def list_registry_assets(request: Request) -> dict[str, Any]:
    """List fixed published modules (`kind="fixed"`) and dynamic immutable assets."""
    storage = request.app.state.storage
    assets: list[dict[str, Any]] = []
    for draft in await storage.list_drafts():
        wf_id = str(draft["workflow_id"])
        latest = await storage.get_latest_version(wf_id)
        if latest is None or latest.get("deprecated"):
            continue
        ir_snapshot = latest["ir_snapshot"]
        assets.append(
            {
                "kind": "fixed",
                "graph_id": f"fixed:{wf_id}",
                "module_id": wf_id,
                "workflow_id": wf_id,
                "name": wf_id,
                "title": latest.get("title") or draft.get("title") or wf_id,
                "version": int(latest["version"]),
                "version_label": latest.get("version_label") or f"v{latest['version']}",
                "sha256": latest["ir_sha256"],
                "ir_sha256": latest["ir_sha256"],
                "phases": [n["id"] for n in (ir_snapshot.get("nodes") or []) if isinstance(n, dict)],
                "run_endpoint": f"/api/v1/modules/{wf_id}/runs",
            },
        )
    assets.extend(
        {
            **item,
            "kind": "dynamic",
            "graph_id": WORKFLOW_RUNNER_GRAPH_ID,
            "phases": list((item.get("meta") or {}).get("phases") or []),
            "run_endpoint": f"/api/v1/dynamic-workflows/{item['name']}/runs",
        }
        for item in await _dynamic_store(request).list_assets()
    )
    return {"assets": assets}


@router.post("/dynamic-workflows/{name}/runs")
async def start_dynamic_workflow_run(request: Request, name: str, body: StartDynamicRunRequest) -> JSONResponse:
    """Start a dynamic run from a registered asset snapshot (never ad-hoc script)."""
    require_permission(request, "run")
    try:
        version_num = _parse_version_param(body.version)
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"detail": str(exc)})
    store = _dynamic_store(request)
    asset = await store.get_asset(name, version_num)
    if asset is None:
        return JSONResponse(status_code=404, content={"detail": f"动态工作流资产 {name} 指定版本未注册"})
    try:
        detail = await _dynamic_runner(request).start_dynamic_run(
            asset,
            body.input,
            parent_run_id=body.parent_run_id,
            require_launch_approval=body.require_launch_approval,
            budget=body.budget,
        )
    except KeyError as exc:
        return JSONResponse(status_code=404, content={"detail": str(exc)})
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"detail": str(exc)})
    return JSONResponse(status_code=200, content=detail)


@router.get("/runs/{run_id}/root-cost")
async def get_run_root_cost(request: Request, run_id: str) -> JSONResponse:
    """Return settled root cost receipt (or unsettled status) for a run's root lineage."""
    ctx = resolve_request_context(request)
    if not (ctx.permissions & {"run", "edit", "approve"}):
        return JSONResponse(status_code=403, content={"detail": "无权限查看运行成本"})
    store = _dynamic_store(request)
    meta = await store.get_run_meta(run_id)
    if meta is None:
        run = await request.app.state.storage.get_run(run_id)
        if run is None:
            return JSONResponse(status_code=404, content={"detail": f"运行记录不存在: {run_id}"})
        return JSONResponse(status_code=200, content={"root_run_id": run_id, "settled": False})
    root_run_id = str(meta["root_run_id"])
    settled = await store.get_root_cost(root_run_id)
    if settled is None:
        return JSONResponse(status_code=200, content={"root_run_id": root_run_id, "settled": False})
    return JSONResponse(status_code=200, content=settled)
