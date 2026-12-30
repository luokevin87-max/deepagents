"""FastAPI route exposing pre-built Chinese business workflow templates."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from workflow_platform.ir.hardening_templates import builtin_business_templates

router = APIRouter(prefix="/api/v1")


@router.get("/business-templates")
async def list_business_templates() -> dict[str, Any]:
    """Return preset Chinese business templates (delegates to `builtin_business_templates`)."""
    return {"templates": builtin_business_templates()}
