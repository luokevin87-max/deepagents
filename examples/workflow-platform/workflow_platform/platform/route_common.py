"""Shared helper for unimplemented platform route skeletons."""

from __future__ import annotations

from typing import NoReturn

from fastapi import HTTPException


def not_implemented(feature: str) -> NoReturn:
    """Raise a Chinese HTTP 501 response for a reserved platform endpoint."""
    msg = f"{feature} 尚未实现(将在后续票据开放)"
    raise HTTPException(status_code=501, detail=msg)
