"""Request context, header/JWT permission mapping, and role-based approval checks.

Precedence and resolution rules (also used for SSO hook results):
- When `app.state.context_resolver` (injected via `create_app(context_resolver=...)`)
  is callable, it wins over header/JWT parsing. It is the extension point for formal
  SSO/OIDC authentication and signature verification.
- `Authorization: Bearer <jwt>`: decodes the base64url JWT payload segment without
  verifying the signature itself (signature verification belongs to the SSO/OIDC
  gateway or an injected `context_resolver`). Malformed Bearer values or undecodable
  payloads raise `HTTPException(401)`. Claims map `sub` -> `user_id`, `roles`/`role`
  -> `roles`, and `permissions` or space-separated `scope` -> `permissions`
  (optional `workflow:` prefix normalized to bare names such as `edit`).
- Explicit headers take precedence over JWT claims field by field:
  `X-User-Id`, `X-User-Role` (comma-separated), `X-User-Roles` and
  `X-Approver-Roles` (merged into `roles`), and `X-Permissions` (when present, even
  empty, explicitly sets permissions).
- Built-in roles map through `ROLE_PERMISSIONS`; business approver roles present in
  `ApproverRoleRegistry` (such as `finance_lead`, `dept_manager`, `general_manager`)
  map to `{"run", "approve"}`.
- Local compatibility default (no role headers and no JWT permission claim): grants
  `ALL_PERMISSIONS` so headerless local trials and existing tests keep working.
  Without any identity headers `is_local_default=True` and caller can see/handle all
  approver roles. With an explicit `X-User-Id` and no role headers, `roles` is
  reverse-looked-up from the approver registry (empty for unknown outsiders).
"""

from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from workflow_platform.registry import ApproverRoleRegistry, default_approver_registry

if TYPE_CHECKING:
    from collections.abc import Callable

    from fastapi import Request
    from starlette.datastructures import Headers

ALL_PERMISSIONS = frozenset({"edit", "publish", "run", "approve", "audit"})
ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "viewer": frozenset(),
    "editor": frozenset({"edit", "run"}),
    "approver": frozenset({"run", "approve"}),
    "publisher": frozenset({"edit", "publish", "run"}),
    "admin": ALL_PERMISSIONS,
    "auditor": frozenset({"audit"}),
}
BUSINESS_APPROVER_ROLES = frozenset({"finance_lead", "dept_manager", "general_manager"})

_PERMISSION_LABELS_ZH = {
    "edit": "编辑草稿",
    "publish": "发布上线",
    "run": "运行模块",
    "approve": "审批处理",
    "audit": "审计查询",
}
_SPLIT_TOKENS = re.compile(r"[,\s]+")


@dataclass(frozen=True)
class RequestContext:
    """Resolved caller identity, granted permissions, and roles."""

    user_id: str
    permissions: frozenset[str]
    roles: frozenset[str] = field(default_factory=frozenset)
    is_local_default: bool = False


def _registry_from_request(request: Request) -> ApproverRoleRegistry:
    registry = getattr(request.app.state, "approver_registry", None)
    return registry if isinstance(registry, ApproverRoleRegistry) else default_approver_registry()


def _role_permissions(role: str, registry: ApproverRoleRegistry) -> frozenset[str]:
    if role in ROLE_PERMISSIONS:
        return ROLE_PERMISSIONS[role]
    if role in registry.roles() or role in BUSINESS_APPROVER_ROLES:
        return frozenset({"run", "approve"})
    return frozenset()


def _parse_permission_tokens(raw: str) -> frozenset[str]:
    tokens = set()
    for part in _SPLIT_TOKENS.split(raw.strip()):
        token = part.strip().lower()
        if token.startswith("workflow:"):
            token = token.removeprefix("workflow:")
        if token:
            tokens.add(token)
    return frozenset(tokens)


def _parse_role_tokens(raw: str) -> list[str]:
    return [part.strip().lower() for part in raw.split(",") if part.strip()]


_BEARER_PARTS = 2
_JWT_SEGMENT_COUNTS = (2, 3)


def _decode_jwt_payload(authorization: str) -> dict[str, Any]:
    parts = authorization.strip().split()
    if len(parts) != _BEARER_PARTS or parts[0].lower() != "bearer" or not parts[1]:
        msg = "Authorization Bearer 格式非法, 应为 Bearer <jwt>"
        raise HTTPException(status_code=401, detail=msg)
    segments = parts[1].split(".")
    if len(segments) not in _JWT_SEGMENT_COUNTS or not segments[1]:
        msg = "JWT 格式非法, 无法解析 payload 段"
        raise HTTPException(status_code=401, detail=msg)
    segment = segments[1]
    try:
        padded = segment + "=" * (-len(segment) % 4)
        decoded = base64.b64decode(padded, altchars=b"-_", validate=True)
        claims = json.loads(decoded.decode("utf-8"))
    except Exception as exc:
        msg = "JWT payload 解码失败, 请检查令牌格式"
        raise HTTPException(status_code=401, detail=msg) from exc
    if not isinstance(claims, dict):
        msg = "JWT payload 不是 JSON 对象"
        raise HTTPException(status_code=401, detail=msg)
    return claims


def _string_list(value: object) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value if isinstance(item, str)]
    if isinstance(value, str):
        return [item for item in _SPLIT_TOKENS.split(value.strip()) if item]
    return []


def _jwt_roles(claims: dict[str, Any]) -> set[str]:
    raw = [*_string_list(claims.get("roles")), *_string_list(claims.get("role"))]
    return {item.strip().lower() for item in raw if item.strip()}


def _jwt_permissions(claims: dict[str, Any]) -> frozenset[str] | None:
    if "permissions" in claims:
        raw = claims["permissions"]
        return _parse_permission_tokens(" ".join(_string_list(raw)) if isinstance(raw, list) else str(raw))
    if "scope" in claims:
        raw_scope = claims["scope"]
        return _parse_permission_tokens(" ".join(_string_list(raw_scope)) if isinstance(raw_scope, list) else str(raw_scope))
    return None


def _roles_for_context(
    *,
    headers: Headers,
    claims: dict[str, Any],
    user_id: str,
    is_local_default: bool,
    registry: ApproverRoleRegistry,
) -> set[str]:
    roles: set[str] = set()
    raw_role = headers.get("x-user-role")
    if raw_role is not None:
        roles.update(_parse_role_tokens(raw_role))
    else:
        roles.update(_jwt_roles(claims))
    if headers.get("x-user-roles") is not None:
        roles.update(_parse_role_tokens(headers["x-user-roles"]))
    if headers.get("x-approver-roles") is not None:
        roles.update(_parse_role_tokens(headers["x-approver-roles"]))
    if roles:
        return roles
    if is_local_default:
        return set(registry.roles())
    return _reverse_lookup_roles(user_id, registry)


def _reverse_lookup_roles(user_id: str, registry: ApproverRoleRegistry) -> set[str]:
    return {role for role in registry.roles() if user_id in registry.approvers_for(role)}


def _permissions_for_context(
    *,
    headers: Headers,
    claims: dict[str, Any],
    roles: set[str],
    registry: ApproverRoleRegistry,
) -> frozenset[str]:
    raw_perms = headers.get("x-permissions")
    if raw_perms is not None:
        return _parse_permission_tokens(raw_perms)
    jwt_perms = _jwt_permissions(claims)
    if jwt_perms is not None:
        return jwt_perms
    explicit_roles = (
        headers.get("x-user-role") is not None
        or headers.get("x-user-roles") is not None
        or headers.get("x-approver-roles") is not None
        or bool(_jwt_roles(claims))
    )
    if not explicit_roles:
        return ALL_PERMISSIONS
    merged: set[str] = set()
    for role in roles:
        merged.update(_role_permissions(role, registry))
    return frozenset(merged)


def _coerce_context(value: RequestContext | dict[str, Any]) -> RequestContext:
    if isinstance(value, RequestContext):
        return value
    return RequestContext(
        user_id=str(value.get("user_id") or "local-user"),
        permissions=frozenset(value.get("permissions") or ()),
        roles=frozenset(value.get("roles") or ()),
        is_local_default=bool(value.get("is_local_default", False)),
    )


def resolve_request_context(request: Request) -> RequestContext:
    """Resolve `RequestContext` via injected `context_resolver`, headers, or Bearer JWT.

    Raises:
        HTTPException: With status 401 when a Bearer token is malformed or undecodable.
    """
    resolver: Callable[[Request], RequestContext] | None = getattr(request.app.state, "context_resolver", None)
    if callable(resolver):
        return _coerce_context(resolver(request))
    registry = _registry_from_request(request)
    headers = request.headers
    auth = headers.get("authorization")
    claims = _decode_jwt_payload(auth) if auth is not None and auth.strip() else {}
    identity_keys = ("authorization", "x-user-id", "x-user-role", "x-user-roles", "x-approver-roles")
    is_local_default = not any(key in headers for key in identity_keys)

    raw_uid = headers.get("x-user-id")
    user_id = (raw_uid or "").strip() or str(claims.get("sub") or "local-user")
    roles = _roles_for_context(
        headers=headers,
        claims=claims,
        user_id=user_id,
        is_local_default=is_local_default,
        registry=registry,
    )
    permissions = _permissions_for_context(
        headers=headers,
        claims=claims,
        roles=roles,
        registry=registry,
    )
    return RequestContext(
        user_id=user_id,
        permissions=permissions,
        roles=frozenset(roles),
        is_local_default=is_local_default,
    )


def can_handle_approver_role(
    ctx: RequestContext,
    approver_role: str,
    registry: ApproverRoleRegistry,
) -> bool:
    """Return True when caller has both role match and approval capability for `approver_role`."""
    in_registry = ctx.user_id in registry.approvers_for(approver_role)
    role_match = ctx.is_local_default or approver_role in ctx.roles or in_registry
    approve_capable = "approve" in ctx.permissions or approver_role in ctx.roles or in_registry or ctx.is_local_default
    return bool(role_match and approve_capable)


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
