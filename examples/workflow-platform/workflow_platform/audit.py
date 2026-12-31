"""Pure ASGI middleware recording operation audit events for mutating endpoints.

Only specific non-streaming POST/PUT routes under `/api/v1` are intercepted; SSE
streams, GETs, and all other traffic pass straight through without body buffering.
Audit persistence failures are logged and never break an already-sent response.
"""

from __future__ import annotations

import json
import logging
import re
from typing import TYPE_CHECKING, Any

from starlette.requests import Request

from workflow_platform.platform.secrets_redact import extract_env_refs, redact_secret_text, redact_secret_values
from workflow_platform.redact import mask_sensitive
from workflow_platform.server.permissions import resolve_request_context

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

    from workflow_platform.storage.audit_store import AuditStore

logger = logging.getLogger(__name__)
_MAX_TEXT_LEN = 2000
_STATUS_OK_MIN = 200
_STATUS_REDIRECT_MIN = 300


class _RouteRule:
    def __init__(self, method: str, pattern: str, action: str, target_type: str) -> None:
        self.method = method
        self.regex = re.compile(pattern)
        self.action = action
        self.target_type = target_type

    def match(self, method: str, path: str) -> re.Match[str] | None:
        if method != self.method:
            return None
        return self.regex.fullmatch(path)


_RULES: tuple[_RouteRule, ...] = (
    _RouteRule("POST", r"/api/v1/workflows", "draft.create", "workflow"),
    _RouteRule("PUT", r"/api/v1/workflows/([^/]+)/draft", "draft.save", "workflow"),
    _RouteRule("POST", r"/api/v1/workflows/([^/]+)/publish", "workflow.publish", "workflow"),
    _RouteRule("POST", r"/api/v1/runs/([^/]+)/interrupts/([^/]+)/resume", "approval.resume", "run"),
    _RouteRule("POST", r"/api/v1/runs/([^/]+)/cancel", "run.cancel", "run"),
    _RouteRule("POST", r"/api/v1/dynamic-workflows", "dynamic.register", "dynamic_asset"),
    # Agent platform plain-JSON mutations only. Never add `/agent-runtime` SSE stream
    # paths (response buffering would stall long-lived streams) or `/agent-approvals`
    # resume decisions (chat_service writes `approval.resume` atomically on claim).
    _RouteRule("POST", r"/api/v1/agents", "agent.create", "agent"),
    _RouteRule("PUT", r"/api/v1/agents/([^/]+)/draft", "agent.draft.save", "agent"),
    _RouteRule("POST", r"/api/v1/agents/([^/]+)/publish", "agent.publish", "agent"),
    _RouteRule("POST", r"/api/v1/agent-tools", "tool.create", "tool"),
    _RouteRule("POST", r"/api/v1/agent-tools/([^/]+)/test", "tool.test", "tool"),
    _RouteRule("POST", r"/api/v1/agent-skills", "skill.save", "skill"),
    _RouteRule("POST", r"/api/v1/agent-memory/scenes/([^/]+)/entries/([^/]+)/revise", "memory.revise", "memory"),
    _RouteRule("POST", r"/api/v1/agent-memory/scenes/([^/]+)/entries/([^/]+)/suspect", "memory.mark_suspect", "memory"),
    _RouteRule("POST", r"/api/v1/agent-memory/scenes/([^/]+)/consolidate", "memory.consolidate", "memory"),
    _RouteRule("POST", r"/api/v1/agents/([^/]+)/versions/([^/]+)/status", "agent.version.status", "agent"),
    # Model gateway settings are admin-only; audit detail only records actor/status/request_id (never api_key).
    _RouteRule("PUT", r"/api/v1/agent-runtime/model-gateway/config", "model_gateway.configure", "model_gateway"),
    _RouteRule("DELETE", r"/api/v1/agent-runtime/model-gateway/config", "model_gateway.reset", "model_gateway"),
)


def _json_object(raw: bytes) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _clip(value: object, limit: int = _MAX_TEXT_LEN) -> str:
    text = "" if value is None else str(value)
    return text[:limit]


def _run_version(run: dict[str, Any] | None) -> str | None:
    if not run:
        return None
    for key, prefix in (("version", ""), ("draft_revision", "draft-"), ("ir_sha256", "")):
        value = run.get(key)
        if value is not None and str(value):
            text = str(value)
            return f"{prefix}{text}" if prefix else (text[:12] if key == "ir_sha256" else text)
    return None


def _headers(scope: Scope) -> dict[str, str]:
    return {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}


def _actor_for(scope: Scope) -> tuple[str, list[str]]:
    headers = _headers(scope)
    try:
        ctx = resolve_request_context(Request(scope))
        return ctx.user_id, sorted(ctx.roles)
    except Exception:  # noqa: BLE001 - audit identity fallback must never break requests
        return headers.get("x-user-id") or "unknown", []


def _effective_rule_for_response(rule: _RouteRule, resp: dict[str, Any]) -> _RouteRule:
    """Record ticket-only publish submissions as `agent.publish_requested` rather than a release."""
    if rule.action == "agent.publish" and resp.get("published") is False:
        return _RouteRule(rule.method, rule.regex.pattern, "agent.publish_requested", rule.target_type)
    return rule


async def _run_record(scope: Scope, run_id: str) -> dict[str, Any]:
    storage = getattr(scope["app"].state, "storage", None)
    if storage is None:
        return {}
    try:
        run = await storage.get_run(run_id)
        return run if isinstance(run, dict) else {}
    except Exception:  # noqa: BLE001 - audit enrichment must never break requests
        return {}


async def _interrupt_role(scope: Scope, interrupt_id: str) -> str | None:
    storage = getattr(scope["app"].state, "storage", None)
    if storage is None:
        return None
    try:
        item = await storage.get_interrupt(interrupt_id)
        return str(item["approver_role"]) if isinstance(item, dict) and item.get("approver_role") else None
    except Exception:  # noqa: BLE001 - audit enrichment must never break requests
        return None


def _platform_target_id(rule: _RouteRule, groups: tuple[str, ...], req: dict[str, Any], resp: dict[str, Any]) -> str:
    if rule.action == "agent.create":
        spec_raw = req.get("spec")
        spec = spec_raw if isinstance(spec_raw, dict) else {}
        return str(resp.get("agent_id") or req.get("agent_id") or spec.get("agent_id") or "")
    if rule.action in ("agent.draft.save", "agent.publish", "agent.publish_requested", "agent.version.status", "tool.test", "memory.consolidate"):
        return str(groups[0] if groups else "")
    if rule.action in ("memory.revise", "memory.mark_suspect"):
        return f"{groups[0]}:{groups[1]}"
    key = "tool_id" if rule.action == "tool.create" else "skill_id"
    return str(resp.get(key) or req.get(key) or "")


def _platform_version_detail(
    req: dict[str, Any],
    resp: dict[str, Any],
    status_code: int,
    roles: list[str],
    headers: dict[str, str],
) -> tuple[str | None, dict[str, Any]]:
    raw_version = resp.get("version") if resp.get("version") is not None else resp.get("revision")
    version = str(raw_version) if raw_version is not None else None
    detail = _base_detail(req, headers, roles, status_code)
    for key in ("status", "revision", "version", "target_status", "mode", "expected_revision", "pending_approval"):
        val = resp.get(key, req.get(key))
        if val is not None:
            detail[key] = val
    refs = extract_env_refs(req)
    for key in ("reason", "change_note", "comment", "decision"):
        if req.get(key) is not None:
            safe_text = redact_secret_text(str(req.get(key)), refs)
            detail[key] = _clip(safe_text)
    masked = mask_sensitive(detail)
    redacted = redact_secret_values(masked, refs)
    result = dict(redacted) if isinstance(redacted, dict) else detail
    return version, result


def _target_id_for(rule: _RouteRule, groups: tuple[str, ...], req: dict[str, Any], resp: dict[str, Any]) -> str:
    if rule.action.startswith("model_gateway."):
        return "model_gateway"
    if rule.action.startswith(("agent.", "tool.", "skill.", "memory.")):
        return _platform_target_id(rule, groups, req, resp)
    draft_ir_raw = req.get("draft_ir")
    draft_ir = draft_ir_raw if isinstance(draft_ir_raw, dict) else {}
    if rule.action == "draft.create":
        return str(resp.get("workflow_id") or req.get("workflow_id") or draft_ir.get("workflow_id") or "")
    if rule.action in ("draft.save", "workflow.publish", "approval.resume", "run.cancel"):
        return groups[0]
    return str(resp.get("name") or req.get("name") or "")


def _base_detail(req: dict[str, Any], headers: dict[str, str], roles: list[str], status_code: int) -> dict[str, Any]:
    return {
        "http_status": status_code,
        "request_id": headers.get("x-request-id") or req.get("request_id"),
        "roles": roles,
    }


def _approval_detail(detail: dict[str, Any], groups: tuple[str, ...], req: dict[str, Any], resp: dict[str, Any], ctx: dict[str, Any]) -> None:
    detail.update(
        {
            "decision": req.get("decision"),
            "comment": _clip(req.get("comment", "")),
            "interrupt_id": groups[1],
            "approver_role": ctx.get("approver_role"),
            "workflow_id": ctx.get("workflow_id") or resp.get("workflow_id"),
            "run_status": resp.get("status"),
        }
    )


def _version_and_detail(
    rule: _RouteRule,
    groups: tuple[str, ...],
    req: dict[str, Any],
    resp: dict[str, Any],
    status_code: int,
    roles: list[str],
    headers: dict[str, str],
    run_record: dict[str, Any],
    approver_role: str | None,
) -> tuple[str | None, dict[str, Any]]:
    if rule.action.startswith(("agent.", "tool.", "skill.", "memory.")):
        return _platform_version_detail(req, resp, status_code, roles, headers)
    detail = _base_detail(req, headers, roles, status_code)
    version: str | None = None
    if rule.action in ("draft.create", "draft.save"):
        version = str(resp["revision"]) if resp.get("revision") is not None else None
        detail.update({"expected_revision": req.get("expected_revision"), "revision": resp.get("revision")})
    elif rule.action == "workflow.publish":
        version = str(resp["version"]) if resp.get("version") is not None else None
        detail.update({"change_note": _clip(req.get("change_note")), "version_label": resp.get("version_label"), "ir_sha256": resp.get("ir_sha256")})
    elif rule.action == "approval.resume":
        version = _run_version(run_record)
        _approval_detail(detail, groups, req, resp, {"approver_role": approver_role, "workflow_id": run_record.get("workflow_id")})
    elif rule.action == "run.cancel":
        version = _run_version(run_record)
        detail.update({"run_status": resp.get("status"), "workflow_id": run_record.get("workflow_id")})
    elif rule.action == "dynamic.register":
        version = str(resp["version"]) if resp.get("version") is not None else None
        detail.update({"sha256": resp.get("sha256"), "name": resp.get("name"), "risk": resp.get("risk") or req.get("risk")})
    masked = mask_sensitive(detail)
    return version, dict(masked) if isinstance(masked, dict) else detail


class AuditMiddleware:
    """Record successful non-idempotent operations into `app.state.audit_store`."""

    def __init__(self, app: ASGIApp, *, store: AuditStore | None = None) -> None:
        """Wrap downstream ASGI app; `store` defaults to `scope['app'].state.audit_store`."""
        self.app = app
        self._store = store

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Intercept matching mutating calls and record audit after normal completion."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path") or "")
        method = str(scope.get("method") or "")
        for rule in _RULES:
            found = rule.match(method, path)
            if found is not None:
                await self._intercept(scope, receive, send, rule, found.groups())
                return
        await self.app(scope, receive, send)

    async def _intercept(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        rule: _RouteRule,
        groups: tuple[str, ...],
    ) -> None:
        body_parts: list[bytes] = []
        response_parts: list[bytes] = []
        status_holder = {"status": 200}

        async def wrapped_receive() -> Message:
            message = await receive()
            if message["type"] == "http.request":
                body_parts.append(message.get("body", b""))
            return message

        async def wrapped_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                status_holder["status"] = int(message["status"])
            elif message["type"] == "http.response.body":
                response_parts.append(message.get("body", b""))
            await send(message)

        await self.app(scope, wrapped_receive, wrapped_send)
        try:
            await self._persist(scope, rule, groups, status_holder["status"], b"".join(body_parts), b"".join(response_parts))
        except Exception:
            logger.exception("写入操作审计事件失败")

    async def _persist(
        self,
        scope: Scope,
        rule: _RouteRule,
        groups: tuple[str, ...],
        status_code: int,
        raw_req: bytes,
        raw_resp: bytes,
    ) -> None:
        if not (_STATUS_OK_MIN <= status_code < _STATUS_REDIRECT_MIN):
            return
        req = _json_object(raw_req)
        resp = _json_object(raw_resp)
        if resp.get("idempotent") is True:
            return
        store = self._store or getattr(scope["app"].state, "audit_store", None)
        if store is None:
            return
        actor_id, roles = _actor_for(scope)
        run_record = await _run_record(scope, groups[0]) if rule.action in ("approval.resume", "run.cancel") else {}
        approver_role = await _interrupt_role(scope, groups[1]) if rule.action == "approval.resume" else None
        active_rule = _effective_rule_for_response(rule, resp)
        version, detail = _version_and_detail(active_rule, groups, req, resp, status_code, roles, _headers(scope), run_record, approver_role)
        await store.record(
            actor_id=actor_id,
            action=active_rule.action,
            target_type=active_rule.target_type,
            target_id=_target_id_for(active_rule, groups, req, resp),
            version=version,
            detail=detail,
        )
