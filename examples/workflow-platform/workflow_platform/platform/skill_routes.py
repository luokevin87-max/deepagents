"""Skill package management routes under `/api/v1/agent-skills`."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, HTTPException, Request

from workflow_platform.platform.registry_helpers import read_json_object
from workflow_platform.platform.skill_store import (
    SkillPackageError,
    get_skill_store,
    list_skill_version_rows,
)
from workflow_platform.server.permissions import require_permission, resolve_request_context

if TYPE_CHECKING:
    from workflow_platform.platform.bootstrap import AgentPlatformContext

router = APIRouter(prefix="/api/v1/agent-skills", tags=["agent-skills"])


def _platform_ctx(request: Request) -> AgentPlatformContext:
    ctx = getattr(request.app.state, "agent_platform", None)
    if ctx is None:
        msg = "智能体平台上下文尚未初始化"
        raise HTTPException(status_code=503, detail=msg)
    return ctx


@router.get("")
async def list_skills(request: Request) -> dict[str, Any]:
    """List latest version of each skill package with `available_versions`."""
    resolve_request_context(request)
    store = get_skill_store(_platform_ctx(request))
    return {"skills": await store.list_packages()}


@router.post("")
async def save_skill(request: Request) -> dict[str, Any]:
    """Save an immutable skill package version (idempotent by sha256) and materialize Store."""
    req_ctx = require_permission(request, "edit")
    body = await read_json_object(request)
    raw_pkg = body.get("package")
    nested: dict[str, Any] = dict(raw_pkg) if isinstance(raw_pkg, dict) else {}
    skill_id = str(body.get("skill_id") or nested.get("skill_id") or "")
    files = body.get("files") if "files" in body else nested.get("files")
    store = get_skill_store(_platform_ctx(request))
    try:
        return await store.save_package(skill_id=skill_id, package_spec={"files": files}, created_by=req_ctx.user_id)
    except SkillPackageError as exc:
        raise HTTPException(status_code=422, detail={"message_zh": "技能包校验失败", "issues": exc.issues}) from exc


@router.get("/{skill_id}")
async def get_skill(request: Request, skill_id: str, version: int | None = None) -> dict[str, Any]:
    """Fetch a skill package version (`version` omitted returns the latest version)."""
    resolve_request_context(request)
    store = get_skill_store(_platform_ctx(request))
    row = await store.get_version(skill_id, version)
    if row is None:
        msg = f"技能包或指定版本不存在 (skill_id={skill_id}, version={version})"
        raise HTTPException(status_code=404, detail=msg)
    return row


@router.get("/{skill_id}/versions")
async def list_skill_versions(request: Request, skill_id: str) -> dict[str, Any]:
    """List all immutable versions of `skill_id` in `version` DESC order, or 404 when unknown."""
    resolve_request_context(request)
    rows = await list_skill_version_rows(_platform_ctx(request), skill_id)
    if not rows:
        msg = f"技能包不存在 (skill_id={skill_id})"
        raise HTTPException(status_code=404, detail=msg)
    return {"versions": rows}
