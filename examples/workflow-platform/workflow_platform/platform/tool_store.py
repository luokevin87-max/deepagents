# ruff: noqa: RUF001
"""Immutable HTTP and builtin tool definitions with credential reference isolation."""

from __future__ import annotations

import asyncio
import copy
import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import httpx
import psycopg
from langchain_core.tools import StructuredTool
from psycopg.types.json import Jsonb

from workflow_platform.platform.http_tools import (
    allow_hosts_from_env,
    build_args_model,
    build_http_structured_tool,
    raise_http_tool_error,
    validate_credential_ref,
    validate_http_tool_spec,
    validate_http_tool_url,
)
from workflow_platform.platform.secrets_redact import redact_secret_values
from workflow_platform.registry import ToolDefinition, default_tool_registry

if TYPE_CHECKING:
    from collections.abc import Sequence

    from langchain_core.tools import BaseTool

    from workflow_platform.platform.bootstrap import AgentPlatformContext

TOOL_COLUMNS = (
    "tool_id",
    "version",
    "kind",
    "name",
    "description",
    "input_schema",
    "spec",
    "origin",
    "credential_ref",
    "credential_header",
    "credential_prefix",
    "created_by",
    "created_at",
)
_COL_SQL = ", ".join(TOOL_COLUMNS)
_TOOL_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_MEMORY_KEY = "platform_tool_rows"
_LOCK_KEY = "platform_tool_lock"
TOOL_STORE_CACHE_KEY = "tool_store_service"
_SQL_INSERT = (
    "INSERT INTO tool_definitions (tool_id, version, kind, name, description, input_schema, spec, origin, credential_ref, "
    "credential_header, credential_prefix, created_by, created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, now()) "
    "RETURNING tool_id, version, kind, name, description, input_schema, spec, origin, credential_ref, credential_header, "
    "credential_prefix, created_by, created_at"
)
_SQL_LIST_ALL = (
    "SELECT tool_id, version, kind, name, description, input_schema, spec, origin, credential_ref, credential_header, "
    "credential_prefix, created_by, created_at FROM tool_definitions ORDER BY tool_id ASC, version DESC"
)


def _decode_json(value: object) -> object:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _row_dict(row: Sequence[object]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in zip(TOOL_COLUMNS, row, strict=True):
        if isinstance(value, datetime):
            out[key] = value.isoformat()
        elif key in ("input_schema", "spec"):
            out[key] = _decode_json(value)
        else:
            out[key] = value
    return out


def _pg_insert_row(dsn: str, row: Mapping[str, Any]) -> dict[str, Any]:
    with psycopg.connect(dsn, connect_timeout=5) as conn, conn.transaction(), conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (row["tool_id"],))
        cur.execute("SELECT COALESCE(MAX(version), 0) + 1 FROM tool_definitions WHERE tool_id = %s", (row["tool_id"],))
        fetched = cur.fetchone()
        version = int(fetched[0]) if fetched is not None else 1
        cur.execute(
            _SQL_INSERT,
            (
                row["tool_id"],
                version,
                row["kind"],
                row["name"],
                row["description"],
                Jsonb(dict(row["input_schema"])),
                Jsonb(dict(row["spec"])),
                row["origin"],
                row["credential_ref"],
                row["credential_header"],
                row["credential_prefix"],
                row["created_by"],
            ),
        )
        result = cur.fetchone()
        if result is None:
            msg = "工具版本写入 Postgres 后未返回数据行"
            raise ValueError(msg)
        return _row_dict(result)


def _pg_list_rows(dsn: str) -> list[dict[str, Any]]:
    with psycopg.connect(dsn, connect_timeout=5) as conn, conn.cursor() as cur:
        cur.execute(_SQL_LIST_ALL)
        return [_row_dict(r) for r in cur.fetchall()]


def _builtin_catalog(ctx: AgentPlatformContext) -> list[dict[str, Any]]:
    registry = getattr(ctx.app.state, "tool_registry", None) or default_tool_registry()
    rows: list[dict[str, Any]] = []
    for item in registry.catalog():
        tool_id = str(item["tool_id"])
        if "invoice" in tool_id.lower():
            continue
        rows.append(
            {
                "tool_id": tool_id,
                "version": 1,
                "kind": "builtin",
                "origin": "builtin",
                "name": item["title"],
                "description": item["title"],
                "input_schema": item["input_schema"],
                "spec": {"input_schema": item["input_schema"], "output_schema": item["output_schema"]},
                "credential_ref": "",
                "credential_header": "Authorization",
                "credential_prefix": "Bearer ",
                "available_versions": [1],
            }
        )
    return rows


def _builtin_definition(ctx: AgentPlatformContext, tool_id: str) -> ToolDefinition | None:
    if "invoice" in tool_id.lower():
        return None
    registry = getattr(ctx.app.state, "tool_registry", None) or default_tool_registry()
    definition = registry.get(tool_id)
    return definition if definition is not None and "invoice" not in definition.tool_id.lower() else None


def _latest_grouped(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_id: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_id.setdefault(str(row["tool_id"]), []).append(row)
    latest: list[dict[str, Any]] = []
    for group in by_id.values():
        group.sort(key=lambda r: int(r["version"]), reverse=True)
        head = copy.deepcopy(group[0])
        head["available_versions"] = [int(r["version"]) for r in group]
        latest.append(head)
    return sorted(latest, key=lambda r: str(r["tool_id"]))


def _memory_rows(ctx: AgentPlatformContext) -> dict[tuple[str, int], dict[str, Any]]:
    existing = ctx.extras.get(_MEMORY_KEY)
    if isinstance(existing, dict):
        return existing
    created: dict[tuple[str, int], dict[str, Any]] = {}
    ctx.extras[_MEMORY_KEY] = created
    return created


def _memory_lock(ctx: AgentPlatformContext) -> asyncio.Lock:
    lock = ctx.extras.get(_LOCK_KEY)
    if isinstance(lock, asyncio.Lock):
        return lock
    created = asyncio.Lock()
    ctx.extras[_LOCK_KEY] = created
    return created


async def _all_rows(ctx: AgentPlatformContext) -> list[dict[str, Any]]:
    if ctx.pg_dsn:
        return await asyncio.to_thread(_pg_list_rows, ctx.pg_dsn)
    return list(_memory_rows(ctx).values())


async def list_tool_version_rows(ctx: AgentPlatformContext, tool_id: str) -> list[dict[str, Any]]:
    """List every immutable version row of one tool (builtin tools expose v1 only) in DESC order."""
    builtin = [row for row in _builtin_catalog(ctx) if row["tool_id"] == tool_id]
    if builtin:
        return builtin
    rows = [row for row in await _all_rows(ctx) if row["tool_id"] == tool_id]
    rows.sort(key=lambda r: int(r["version"]), reverse=True)
    return rows


def get_tool_store(ctx: AgentPlatformContext) -> ToolStore:
    """Return the context-cached `ToolStore` singleton."""
    cached = ctx.extras.get(TOOL_STORE_CACHE_KEY)
    if isinstance(cached, ToolStore):
        return cached
    service = ToolStore(ctx)
    ctx.extras[TOOL_STORE_CACHE_KEY] = service
    return service


def _build_builtin_tool(definition: ToolDefinition) -> BaseTool:
    model = build_args_model(definition.tool_id, definition.input_schema)

    async def _call_builtin(**kwargs: Any) -> object:
        clean = {k: v for k, v in kwargs.items() if v is not None}
        result = await definition.run(clean)
        return redact_secret_values(result)

    return StructuredTool.from_function(
        coroutine=_call_builtin,
        name=definition.tool_id,
        description=definition.title or definition.tool_id,
        args_schema=model,
        infer_schema=False,
    )


_MAX_CRED_PREFIX_LEN = 64
_MIN_PRINTABLE_ASCII = 32
_ASCII_DEL_CODE = 127
_HTTP_SPEC_INPUT_KEYS = frozenset(
    {
        "method",
        "url",
        "timeout_seconds",
        "input_schema",
        "headers_static",
        "query_mapping",
        "body_mapping",
        "response_path",
        "credential_ref",
        "credential_header",
        "credential_prefix",
    }
)
_HTTP_SPEC_STORE_KEYS = (
    "method",
    "url",
    "timeout_seconds",
    "input_schema",
    "headers_static",
    "query_mapping",
    "body_mapping",
    "response_path",
)


def _validate_credential_header_fields(raw_header: object, raw_prefix: object) -> tuple[str, str]:
    header = "Authorization" if raw_header is None else str(raw_header)
    if not isinstance(raw_header, (str, type(None))) or not re.fullmatch(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]{1,128}$", header):
        raise_http_tool_error("credential_header", "凭据请求头名称不合法：须为合法 HTTP Header 标识（1–128 字符，不含空格或换行）")
    prefix = "Bearer " if raw_prefix is None else raw_prefix
    if (
        not isinstance(prefix, str)
        or len(prefix) > _MAX_CRED_PREFIX_LEN
        or any(ord(c) < _MIN_PRINTABLE_ASCII or ord(c) == _ASCII_DEL_CODE for c in prefix)
    ):
        raise_http_tool_error("credential_prefix", "凭据前缀不合法：长度不超过 64 字符且不得包含控制字符或换行")
    return header, prefix


class ToolStore:
    """Manages immutable tool definitions and credential references."""

    def __init__(self, ctx: AgentPlatformContext) -> None:
        """Bind the platform context."""
        self.ctx = ctx

    async def register_version(self, *, tool_id: str, tool_spec: Mapping[str, Any], created_by: str = "") -> dict[str, Any]:
        """Validate and append an immutable incrementing tool version row."""
        if self.ctx is None:
            msg = "ToolStore.register_version 尚未绑定平台上下文"
            raise NotImplementedError(msg)
        if not isinstance(tool_id, str) or not _TOOL_ID_RE.fullmatch(tool_id):
            raise_http_tool_error("tool_id", "工具 ID 格式不合法：须以小写字母开头，仅含小写字母、数字、下划线或连字符，长度 1–64 位")
        kind = str(tool_spec.get("kind") or "http")
        if kind != "http":
            raise_http_tool_error("kind", "仅支持登记 kind=http 的自定义工具，内置工具只读不可新建")
        registry = getattr(self.ctx.app.state, "tool_registry", None) or default_tool_registry()
        if tool_id in registry.names():
            raise_http_tool_error("tool_id", f"工具 ID {tool_id} 与平台已注册内置工具冲突，请更换自定义工具 ID")
        cred_header, cred_prefix = _validate_credential_header_fields(tool_spec.get("credential_header"), tool_spec.get("credential_prefix"))
        spec_for_validation = {k: v for k, v in tool_spec.items() if k in _HTTP_SPEC_INPUT_KEYS}
        spec_for_validation["credential_header"] = cred_header
        spec_for_validation["credential_prefix"] = cred_prefix
        validate_credential_ref(str(spec_for_validation.get("credential_ref") or ""))
        normalized = validate_http_tool_spec(spec_for_validation)
        validate_http_tool_url(normalized["url"], allow_hosts=allow_hosts_from_env())
        spec_to_store = {k: normalized[k] for k in _HTTP_SPEC_STORE_KEYS}
        row_base = {
            "tool_id": tool_id,
            "kind": "http",
            "name": str(tool_spec.get("name") or tool_spec.get("title") or tool_id),
            "description": str(tool_spec.get("description") or tool_spec.get("name") or tool_id),
            "input_schema": dict(normalized["input_schema"]),
            "spec": spec_to_store,
            "origin": "http",
            "credential_ref": str(normalized.get("credential_ref") or ""),
            "credential_header": cred_header,
            "credential_prefix": cred_prefix,
            "created_by": str(created_by or ""),
        }
        if self.ctx.pg_dsn:
            return await asyncio.to_thread(_pg_insert_row, self.ctx.pg_dsn, row_base)
        async with _memory_lock(self.ctx):
            store = _memory_rows(self.ctx)
            versions = [v for (tid, v) in store if tid == tool_id]
            version = max(versions, default=0) + 1
            row = {**row_base, "version": version, "created_at": datetime.now(UTC).isoformat()}
            store[(tool_id, version)] = copy.deepcopy(row)
            return copy.deepcopy(row)

    async def list_tools(self, *, kind: str | None = None) -> list[dict[str, Any]]:
        """List latest custom HTTP tools plus non-invoice builtin tools with available versions."""
        if self.ctx is None:
            msg = "ToolStore.list_tools 尚未绑定平台上下文"
            raise NotImplementedError(msg)
        custom = _latest_grouped(await _all_rows(self.ctx)) if kind in (None, "http") else []
        builtin = _builtin_catalog(self.ctx) if kind in (None, "builtin") else []
        merged = [*builtin, *custom]
        return sorted(merged, key=lambda r: str(r["tool_id"]))

    async def get_tool_version(self, tool_id: str, version: int | None = None) -> dict[str, Any] | None:
        """Fetch one immutable custom tool version or a builtin tool (`version` 1 / None)."""
        if self.ctx is None:
            msg = "ToolStore.get_tool_version 尚未绑定平台上下文"
            raise NotImplementedError(msg)
        if version in (None, 1) and _builtin_definition(self.ctx, tool_id) is not None:
            return next(row for row in _builtin_catalog(self.ctx) if row["tool_id"] == tool_id)
        if self.ctx.pg_dsn:
            rows = [r for r in await asyncio.to_thread(_pg_list_rows, self.ctx.pg_dsn) if r["tool_id"] == tool_id]
        else:
            store = _memory_rows(self.ctx)
            rows = [copy.deepcopy(row) for (tid, _v), row in store.items() if tid == tool_id]
        if not rows:
            return None
        rows.sort(key=lambda r: int(r["version"]), reverse=True)
        if version is None:
            return rows[0]
        return next((r for r in rows if int(r["version"]) == int(version)), None)

    async def build_tool(self, *, tool_id: str, version: int | None = None) -> object:
        """Build a LangChain `BaseTool` for a builtin or immutable HTTP tool version."""
        if self.ctx is None:
            msg = "ToolStore.build_tool 尚未绑定平台上下文"
            raise NotImplementedError(msg)
        builtin_def = _builtin_definition(self.ctx, tool_id) if version in (None, 1) else None
        if builtin_def is not None:
            return _build_builtin_tool(builtin_def)
        row = await self.get_tool_version(tool_id, version)
        if row is None:
            raise_http_tool_error("tool_id", f"工具不存在 (tool_id={tool_id}, version={version})")
        raw_spec = row.get("spec")
        full_spec: dict[str, Any] = dict(raw_spec) if isinstance(raw_spec, Mapping) else {}
        for key in ("name", "description", "input_schema", "credential_ref", "credential_header", "credential_prefix"):
            full_spec[key] = row.get(key)
        full_spec["tool_id"] = row["tool_id"]
        transport = self.ctx.extras.get("http_tool_transport")
        injected_transport = transport if isinstance(transport, httpx.AsyncBaseTransport) else None
        return build_http_structured_tool(full_spec, allow_hosts=allow_hosts_from_env(), transport=injected_transport)
