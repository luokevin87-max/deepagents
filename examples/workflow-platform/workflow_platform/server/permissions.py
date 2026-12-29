"""Lightweight header-based permission model (A6/C3; full RBAC lands in ticket 18).

Resolution rules:
- `X-User-Id` sets caller identity (default `"local-user"`), used as `published_by`
  and `updated_by`.
- `X-Permissions` (comma-separated permission tokens such as `edit,publish,run,approve`,
  optional `workflow:` prefix accepted) explicitly sets granted permissions when present,
  even when empty (an explicit empty header grants nothing).
- Else `X-User-Role` (comma-separated role names) maps built-in roles:
  - `viewer` -> `{}` (read-only)
  - `editor` -> `{"edit", "run"}`
  - `approver` -> `{"run", "approve"}`
  - `publisher` -> `{"edit", "publish", "run"}`
  - `admin` -> `{"edit", "publish", "run", "approve"}`
- When neither header is sent, all permissions are granted so local trials and
  existing tests keep working unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from fastapi import HTTPException

if TYPE_CHECKING:
    from fastapi import Request

ALL_PERMISSIONS = frozenset({"edit", "publish", "run", "approve"})
ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "viewer": frozenset(),
    "editor": frozenset({"edit", "run"}),
    "approver": frozenset({"run", "approve"}),
    "publisher": frozenset({"edit", "publish", "run"}),
    "admin": ALL_PERMISSIONS,
}

_PERMISSION_LABELS_ZH = {
    "edit": "编辑草稿",
    "publish": "发布上线",
    "run": "运行模块",
    "approve": "审批处理",
}


@dataclass(frozen=True)
class RequestContext:
    """Resolved caller identity and granted permission set."""

    user_id: str
    permissions: frozenset[str]


def _parse_permission_tokens(raw: str) -> frozenset[str]:
    tokens = set()
    for part in raw.split(","):
        token = part.strip().lower()
        if token.startswith("workflow:"):
            token = token.removeprefix("workflow:")
        if token:
            tokens.add(token)
    return frozenset(tokens)


def resolve_request_context(request: Request) -> RequestContext:
    """Resolve `RequestContext` from request headers per module rules."""
    user_id = (request.headers.get("x-user-id") or "").strip() or "local-user"
    raw_perms = request.headers.get("x-permissions")
    raw_role = request.headers.get("x-user-role")
    if raw_perms is not None:
        permissions = _parse_permission_tokens(raw_perms)
    elif raw_role is not None and raw_role.strip():
        roles = [part.strip().lower() for part in raw_role.split(",") if part.strip()]
        merged: set[str] = set()
        for role in roles:
            merged.update(ROLE_PERMISSIONS.get(role, frozenset()))
        permissions = frozenset(merged)
    else:
        permissions = ALL_PERMISSIONS
    return RequestContext(user_id=user_id, permissions=permissions)


def require_permission(request: Request, permission: str) -> RequestContext:
    """Return caller context or raise `HTTPException(403)` when permission is missing.

    Raises:
        HTTPException: With status 403 and a Chinese detail message.
    """
    ctx = resolve_request_context(request)
    if permission not in ctx.permissions:
        label = _PERMISSION_LABELS_ZH.get(permission, permission)
        msg = f"无{label}权限 (缺少 {permission} 权限, 当前用户: {ctx.user_id})"
        raise HTTPException(status_code=403, detail=msg)
    return ctx
