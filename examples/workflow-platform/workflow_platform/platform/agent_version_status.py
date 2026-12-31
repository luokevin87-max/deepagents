"""Lifecycle status transition and ownership guards for agent version rows."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

if TYPE_CHECKING:
    from workflow_platform.platform.store_base import PlatformStore
    from workflow_platform.server.permissions import RequestContext

ALLOWED_STATUS_TARGETS = frozenset({"offline", "staging"})
# `update_agent_version_status` sets `deprecated=True` for `offline` in both stores,
# so `status == "offline"` distinguishes reversible offline rows from `deprecated` rows.
_ALLOWED_TRANSITIONS = frozenset({("staging", "offline"), ("production", "offline"), ("offline", "staging")})
_INACTIVE_STATUS_VALUES = frozenset({"deprecated", "disabled", "retired"})


def _owner_names(row: dict[str, Any]) -> set[str]:
    spec = row.get("spec")
    spec_map = spec if isinstance(spec, dict) else {}
    names = {
        str(row.get("owner") or "").strip(),
        str(spec_map.get("owner") or "").strip(),
        str(spec_map.get("business_owner") or "").strip(),
        str(spec_map.get("tech_owner") or "").strip(),
    }
    names.discard("")
    return names


def ensure_status_actor_allowed(req_ctx: RequestContext, row: dict[str, Any]) -> None:
    """Require admin role (or local default) or matching agent/version owner."""
    is_admin = "admin" in req_ctx.roles or req_ctx.is_local_default
    if is_admin or req_ctx.user_id in _owner_names(row):
        return
    msg = f"仅智能体 owner 或管理员可变更版本状态 (当前用户: {req_ctx.user_id})"
    raise HTTPException(status_code=403, detail=msg)


def validate_status_transition(row: dict[str, Any], target_status: str) -> None:
    """Validate target status and `(current -> target)` against the lifecycle allowlist."""
    current = str(row.get("status") or "staging")
    if target_status == "production":
        msg = "进入生产环境必须通过发布六闸门与发布审批, 禁止通过状态接口直接设为 production"
        raise HTTPException(status_code=422, detail=msg)
    if target_status not in ALLOWED_STATUS_TARGETS:
        msg = "版本状态 status 仅允许 offline (下线) 或 staging (从下线恢复为非生产环境); 废弃操作不可通过本接口执行"
        raise HTTPException(status_code=422, detail=msg)
    is_deprecated_row = current in _INACTIVE_STATUS_VALUES or (row.get("deprecated") is True and current != "offline")
    if is_deprecated_row:
        msg = f"当前版本已废弃 (status={current}), 废弃版本不可直接恢复, 请重新发布新版本"
        raise HTTPException(status_code=422, detail=msg)
    if (current, target_status) not in _ALLOWED_TRANSITIONS:
        msg = f"不允许的版本状态迁移: {current} -> {target_status} (仅支持下线为 offline 或从 offline 恢复为 staging; 进入生产须走发布审批)"
        raise HTTPException(status_code=422, detail=msg)


async def apply_version_status_change(
    store: PlatformStore,
    *,
    agent_id: str,
    version: int,
    target_status: str,
    req_ctx: RequestContext,
) -> dict[str, Any]:
    """Fetch one version row, enforce RBAC/owner and transition rules, then persist."""
    row = await store.get_agent_version(agent_id, version)
    if row is None:
        msg = f"智能体版本不存在 (agent_id={agent_id}, version={version})"
        raise HTTPException(status_code=404, detail=msg)
    ensure_status_actor_allowed(req_ctx, row)
    validate_status_transition(row, target_status)
    return await store.update_agent_version_status(agent_id, version, target_status)
