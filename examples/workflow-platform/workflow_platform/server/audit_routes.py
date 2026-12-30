"""FastAPI route for querying recorded operation audit events."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request

from workflow_platform.server.permissions import require_permission

if TYPE_CHECKING:
    from workflow_platform.storage.audit_store import AuditStore

router = APIRouter(prefix="/api/v1")


@router.get("/audit-events")
async def list_audit_events(
    request: Request,
    action: str | None = None,
    target_id: str | None = None,
    actor_id: str | None = None,
    before_seq: Annotated[int | None, Query(ge=1)] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
) -> dict[str, Any]:
    """Return newest-first audit events (requires `audit` permission)."""
    require_permission(request, "audit")
    store: AuditStore | None = getattr(request.app.state, "audit_store", None)
    if store is None:
        msg = "审计存储尚未初始化"
        raise HTTPException(status_code=503, detail=msg)
    events = await store.list_events(
        action=action,
        target_id=target_id,
        actor_id=actor_id,
        before_seq=before_seq,
        limit=limit,
    )
    return {"events": events}
