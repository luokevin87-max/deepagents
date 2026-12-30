"""HTTP structured tool validation and builder skeleton owned by batch B2."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from langchain_core.tools import BaseTool


def validate_http_tool_url(url: str, *, allow_hosts: Sequence[str] = ()) -> None:
    """Validate HTTP URL scheme and SSRF restrictions."""
    _ = (url, allow_hosts)
    msg = "validate_http_tool_url 尚未实现(由 B2 填充)"
    raise NotImplementedError(msg)


def build_http_structured_tool(tool_spec: Mapping[str, Any], *, allow_hosts: Sequence[str] = ()) -> BaseTool:
    """Build a `StructuredTool` wrapper for an HTTP tool definition."""
    _ = (tool_spec, allow_hosts)
    msg = "build_http_structured_tool 尚未实现(由 B2 填充)"
    raise NotImplementedError(msg)
