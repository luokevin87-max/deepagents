# ruff: noqa: RUF001
"""HTTP structured tool validation, SSRF guards, and LangChain builder."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import socket
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, NoReturn
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

import httpx
from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, ConfigDict, Field, create_model

from workflow_platform.platform.secrets_redact import redact_secret_text, redact_secret_values

ENV_CREDENTIAL_REF_PATTERN = r"^env:[A-Z][A-Z0-9_]{1,63}$"
ALLOWED_METHODS = ("GET", "POST", "PUT", "DELETE", "PATCH")
MAX_TIMEOUT_SECONDS = 60.0
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_METADATA_HOSTS = frozenset({"169.254.169.254", "metadata.google.internal", "metadata"})
_CRED_ENV_RE = re.compile(ENV_CREDENTIAL_REF_PATTERN)
_PARAM_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_PLACEHOLDER_RE = re.compile(r"\{([^{}]+)\}")
_JSON_TYPES: dict[str, type] = {"string": str, "integer": int, "number": float, "boolean": bool, "array": list, "object": dict}
_SENSITIVE_HEADER_MARKERS = ("authorization", "token", "secret", "apikey", "password", "passwd", "cookie", "credential", "session")
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]{1,128}$")
_HTTP_2XX_MIN, _HTTP_3XX_MIN, _HTTP_4XX_MIN = 200, 300, 400
_FIELD_URL = "url"


class HttpToolSpecError(ValueError):
    """Raised with a precise field name and Chinese message for HTTP tool spec errors."""

    def __init__(self, field: str, message_zh: str) -> None:
        """Store `field` alongside the Chinese error message."""
        self.field = field
        super().__init__(message_zh)


def raise_http_tool_error(field: str, message_zh: str) -> NoReturn:
    """Raise an `HttpToolSpecError` carrying the offending field name."""
    raise HttpToolSpecError(field, message_zh)


def allow_hosts_from_env() -> list[str]:
    """Read comma-separated `PLATFORM_TOOL_ALLOW_HOSTS` host allowlist entries."""
    raw = os.environ.get("PLATFORM_TOOL_ALLOW_HOSTS", "")
    return [part.strip() for part in raw.split(",") if part.strip()]


def _merged_allow_hosts(allow_hosts: Sequence[str]) -> set[str]:
    return {h.strip().lower() for h in allow_hosts if h and h.strip()} | {h.lower() for h in allow_hosts_from_env()}


def validate_credential_ref(credential_ref: str) -> None:
    """Validate that a credential reference is empty or `env:VAR_NAME`."""
    if credential_ref == "":
        return
    if not isinstance(credential_ref, str) or not _CRED_ENV_RE.fullmatch(credential_ref):
        raise_http_tool_error("credential_ref", "凭据引用格式不合法：须为空或 env:VAR_NAME（大写字母开头的大写字母、数字、下划线）")


def _ip_from(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        return None


def _check_ip_rules(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    hostname: str,
    allow_set: set[str],
) -> None:
    mapped = ip.ipv4_mapped if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None else ip
    if mapped.is_link_local or ip.is_link_local:
        raise_http_tool_error("url", f"禁止访问链路本地或云元数据网段地址 ({ip})")
    if mapped.is_unspecified or mapped.is_multicast:
        raise_http_tool_error("url", f"禁止访问未指定或多播地址 ({ip})")
    is_loop = bool(ip.is_loopback or mapped.is_loopback)
    if is_loop and hostname.lower() not in allow_set and str(ip) not in allow_set and str(mapped) not in allow_set:
        raise_http_tool_error("url", f"非白名单回环地址 ({ip})，需在 PLATFORM_TOOL_ALLOW_HOSTS 中显式配置")


def _check_hostname_rules(hostname: str, allow_set: set[str]) -> None:
    host_lower = hostname.lower()
    if host_lower in _METADATA_HOSTS:
        raise_http_tool_error("url", f"禁止访问云元数据地址 ({hostname})")
    if host_lower == "localhost":
        if "localhost" not in allow_set:
            raise_http_tool_error("url", "回环地址 localhost 未加入白名单 PLATFORM_TOOL_ALLOW_HOSTS")
        return
    ip = _ip_from(host_lower)
    if ip is None:
        try:
            ip = ipaddress.ip_address(socket.inet_aton(host_lower))
        except OSError:
            ip = None
    if ip is not None:
        _check_ip_rules(ip, hostname=host_lower, allow_set=allow_set)


def validate_http_tool_url(url: str, *, allow_hosts: Sequence[str] = ()) -> None:
    """Validate HTTP/HTTPS scheme, userinfo, and literal host SSRF restrictions without DNS."""
    if not isinstance(url, str) or not url.strip():
        raise_http_tool_error("url", "工具 URL 不能为空")
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        msg = "工具 URL 无法解析"
        raise HttpToolSpecError(_FIELD_URL, msg) from exc
    if parts.scheme.lower() not in ("http", "https"):
        raise_http_tool_error("url", f"仅允许 http 或 https 协议，当前协议为 {parts.scheme or '(空)'}")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise_http_tool_error("url", "工具 URL 禁止嵌入用户名或密码等 userinfo 凭据")
    if not parts.hostname:
        raise_http_tool_error("url", "工具 URL 必须包含有效主机名")
    _check_hostname_rules(parts.hostname, _merged_allow_hosts(allow_hosts))


def validate_resolved_ips(ips: Iterable[str], *, hostname: str, allow_hosts: Sequence[str] = ()) -> None:
    """Validate every DNS-resolved IP so mixed metadata/loopback answers cannot bypass SSRF checks."""
    allow_set = _merged_allow_hosts(allow_hosts)
    for raw_ip in ips:
        ip = _ip_from(str(raw_ip).strip())
        if ip is None:
            raise_http_tool_error("url", f"DNS 解析返回了非法 IP 地址 ({raw_ip})")
        _check_ip_rules(ip, hostname=hostname, allow_set=allow_set)


async def _resolve_host_ips(host: str) -> list[str]:
    if _ip_from(host) is not None:
        return [host]
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError as exc:
        msg = f"工具目标主机 {host} 域名解析失败或网络不可达，请检查地址配置"
        raise HttpToolSpecError(_FIELD_URL, msg) from exc
    return sorted({str(info[4][0]) for info in infos})


def _validate_input_schema(raw: object) -> dict[str, Any]:
    if not isinstance(raw, Mapping) or raw.get("type") != "object":
        raise_http_tool_error("input_schema", "入参 schema 必须是 type=object 的 JSON Schema 对象")
    props = raw.get("properties", {})
    if not isinstance(props, Mapping):
        raise_http_tool_error("input_schema", "入参 schema 的 properties 必须是对象")
    for key, prop in props.items():
        if not _PARAM_NAME_RE.fullmatch(str(key)) or not isinstance(prop, Mapping) or prop.get("type") not in _JSON_TYPES:
            raise_http_tool_error("input_schema", f"入参字段 {key} 声明不合法：类型须为 string/number/integer/boolean/array/object")
    required = raw.get("required", [])
    if not isinstance(required, list) or any(str(r) not in props for r in required):
        raise_http_tool_error("input_schema", "入参 schema 的 required 列表只能包含已声明的参数名")
    return {**dict(raw), "properties": {str(k): dict(v) for k, v in props.items()}}


def _validate_mapping_dict(raw: object, field_name: str, props: Mapping[str, Any]) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise_http_tool_error(field_name, f"{field_name} 必须是字符串映射对象")
    out: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(value, str) or not value:
            raise_http_tool_error(field_name, f"{field_name}.{key} 的值必须是非空参数名或字面量字符串")
        if _PARAM_NAME_RE.fullmatch(value) and value not in props:
            raise_http_tool_error(field_name, f"{field_name}.{key} 引用了未在 input_schema 声明的参数 {value}")
        out[str(key)] = value
    return out


def _validate_static_headers(raw: object) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping) or any(not isinstance(v, str) for v in raw.values()):
        raise_http_tool_error("headers_static", "headers_static 必须是字符串键值对象")
    for key in raw:
        name = str(key)
        compact = re.sub(r"[-_\s]", "", name.lower())
        if not _HEADER_NAME_RE.fullmatch(name):
            raise_http_tool_error("headers_static", f"静态请求头名称 {name!r} 不合法（禁止空格、换行或控制字符）")
        if "\r" in str(raw[key]) or "\n" in str(raw[key]):
            raise_http_tool_error("headers_static", f"静态请求头 {name} 的值禁止包含换行符")
        if any(marker in compact for marker in _SENSITIVE_HEADER_MARKERS):
            raise_http_tool_error("headers_static", f"静态请求头 {name} 含敏感凭据字段，凭据请改用 credential_ref 环境变量引用")
    return {str(k): str(v) for k, v in raw.items()}


def _validate_response_path(raw: object) -> str:
    response_path = raw or ""
    if response_path and (
        not isinstance(response_path, str) or any(not (seg.isdigit() or _PARAM_NAME_RE.fullmatch(seg)) for seg in response_path.split("."))
    ):
        raise_http_tool_error("response_path", "response_path 必须为点分字段名路径（段为合法字段名或列表下标）")
    return str(response_path)


def validate_http_tool_spec(spec: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize and validate an HTTP tool spec dict with field-level Chinese errors."""
    if not isinstance(spec, Mapping):
        raise_http_tool_error("spec", "工具定义必须为对象")
    method = str(spec.get("method") or "GET").upper()
    if method not in ALLOWED_METHODS:
        raise_http_tool_error("method", f"请求方法 {method} 不在允许范围 {ALLOWED_METHODS} 内")
    url = spec.get("url")
    if not isinstance(url, str):
        raise_http_tool_error("url", "工具 URL 必须为字符串")
    parts = urlsplit(url) if url else None
    if parts is not None and ("{" in parts.scheme or "}" in parts.scheme or "{" in parts.netloc or "}" in parts.netloc):
        raise_http_tool_error("url", "URL 协议或主机部分不允许使用 {param} 占位符，占位符仅限 path 或 query")
    validate_http_tool_url(url, allow_hosts=allow_hosts_from_env())
    timeout = spec.get("timeout_seconds", 30)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0 or timeout > MAX_TIMEOUT_SECONDS:
        raise_http_tool_error("timeout_seconds", "超时必须在 0–60 秒之间")
    input_schema = _validate_input_schema(spec.get("input_schema", {"type": "object", "properties": {}}))
    props = input_schema["properties"]
    credential_ref = spec.get("credential_ref", "") or ""
    validate_credential_ref(credential_ref)
    for name in _PLACEHOLDER_RE.findall(url):
        if not _PARAM_NAME_RE.fullmatch(name) or name not in props:
            raise_http_tool_error("url", f"URL 占位符 {{{name}}} 未在 input_schema.properties 中声明")
    return {
        "method": method,
        "url": url,
        "timeout_seconds": float(timeout),
        "input_schema": input_schema,
        "credential_ref": credential_ref,
        "headers_static": _validate_static_headers(spec.get("headers_static")),
        "query_mapping": _validate_mapping_dict(spec.get("query_mapping"), "query_mapping", props),
        "body_mapping": _validate_mapping_dict(spec.get("body_mapping"), "body_mapping", props),
        "response_path": _validate_response_path(spec.get("response_path")),
    }


def build_args_model(model_name: str, input_schema: Mapping[str, Any]) -> type[BaseModel]:
    """Create a strict Pydantic model containing only business input parameters."""
    props = input_schema.get("properties") if isinstance(input_schema, Mapping) else {}
    required = set(input_schema.get("required") or []) if isinstance(input_schema, Mapping) else set()
    fields: dict[str, Any] = {}
    for name, spec in (props or {}).items():
        desc = str((spec or {}).get("description") or (spec or {}).get("title") or "")
        base_type: type = _JSON_TYPES.get(str((spec or {}).get("type")), str)
        field_type: Any = base_type if name in required else base_type | None
        default: Any = ... if name in required else None
        fields[str(name)] = (field_type, Field(default=default, description=desc))
    return create_model(re.sub(r"\W", "_", model_name) or "HttpToolArgs", __config__=ConfigDict(extra="forbid"), **fields)


def _map_values(mapping: Mapping[str, str], clean_args: Mapping[str, Any]) -> tuple[dict[str, Any], set[str]]:
    values: dict[str, Any] = {}
    used: set[str] = set()
    for key, mapped in mapping.items():
        values[str(key)] = clean_args.get(mapped, mapped)
        if mapped in clean_args:
            used.add(mapped)
    return values, used


def _build_url_and_query(tool_spec: Mapping[str, Any], clean_args: Mapping[str, Any]) -> tuple[str, dict[str, Any], set[str]]:
    method = str(tool_spec.get("method") or "GET").upper()
    url = str(tool_spec.get("url") or "")
    used: set[str] = set()
    for param in _PLACEHOLDER_RE.findall(url):
        if param not in clean_args:
            raise_http_tool_error("url", f"缺少 URL 路径参数 {param}")
        url = url.replace("{" + param + "}", quote(str(clean_args[param]), safe=""))
        used.add(param)
    query_mapping = tool_spec.get("query_mapping") or {}
    query_params, mapped_keys = _map_values(query_mapping, clean_args)
    used |= mapped_keys
    if not query_mapping and method in ("GET", "DELETE"):
        for key, value in clean_args.items():
            if key not in used and isinstance(value, (str, int, float, bool)):
                query_params[key] = value
                used.add(key)
    return url, query_params, used


def _pick_response_path(data: object, response_path: str) -> object:
    if not response_path:
        return data
    current: object = data
    for seg in response_path.split("."):
        if isinstance(current, Mapping) and seg in current:
            current = current[seg]
        elif isinstance(current, list) and seg.isdigit() and int(seg) < len(current):
            current = current[int(seg)]
        else:
            raise_http_tool_error("response_path", f"响应路径 response_path={response_path} 在返回数据中不存在（断于 {seg}）")
    return current


async def _read_capped_response(response: httpx.Response, credential_ref: str) -> bytes:
    if _HTTP_3XX_MIN <= response.status_code < _HTTP_4XX_MIN:
        raise_http_tool_error("url", f"禁止重定向跳转（HTTP {response.status_code}）：HTTP 工具不允许跟随 3xx 响应")
    content_length = response.headers.get("content-length")
    if content_length is not None and content_length.isdigit() and int(content_length) > MAX_RESPONSE_BYTES:
        raise_http_tool_error("url", "HTTP 工具响应体超过 2MB 上限（Content-Length 超限）")
    buf = bytearray()
    try:
        async for chunk in response.aiter_bytes():
            buf.extend(chunk)
            if len(buf) > MAX_RESPONSE_BYTES:
                raise_http_tool_error("url", "HTTP 工具响应体超过 2MB 上限")
    finally:
        await response.aclose()
    if not (_HTTP_2XX_MIN <= response.status_code < _HTTP_3XX_MIN):
        refs = [credential_ref] if credential_ref else []
        snippet = redact_secret_text(bytes(buf).decode("utf-8", errors="replace")[:1000], refs)
        raise_http_tool_error("url", f"HTTP 工具返回非成功状态码 {response.status_code}：{snippet}")
    return bytes(buf)


def _append_query_params(url: str, query_params: Mapping[str, Any]) -> str:
    if not query_params:
        return url
    parts = urlsplit(url)
    extra_qs = urlencode(dict(query_params), doseq=True)
    merged = f"{parts.query}&{extra_qs}" if parts.query else extra_qs
    return urlunsplit(parts._replace(query=merged))


async def _execute_http_request(
    method: str,
    url: str,
    *,
    timeout_seconds: float,
    headers: dict[str, str],
    body: dict[str, Any] | None,
    transport: httpx.AsyncBaseTransport | None,
    credential_ref: str,
) -> bytes:
    try:
        async with httpx.AsyncClient(transport=transport, follow_redirects=False, timeout=timeout_seconds) as client:
            if body is not None:
                request = client.build_request(method, url, headers=headers, json=body)
            else:
                request = client.build_request(method, url, headers=headers)
            response = await client.send(request, stream=True)
            return await _read_capped_response(response, credential_ref)
    except httpx.TimeoutException as exc:
        msg = f"HTTP 工具请求超时（上限 {int(timeout_seconds)} 秒）"
        raise HttpToolSpecError(_FIELD_URL, msg) from exc
    except httpx.HTTPError as exc:
        msg = "HTTP 工具请求失败：网络错误"
        raise HttpToolSpecError(_FIELD_URL, msg) from exc


def build_http_structured_tool(
    tool_spec: Mapping[str, Any],
    *,
    allow_hosts: Sequence[str] = (),
    transport: httpx.AsyncBaseTransport | None = None,
) -> BaseTool:
    """Build a `StructuredTool` that injects env credentials and guards outbound HTTP."""
    credential_ref = str(tool_spec.get("credential_ref") or "")
    validate_credential_ref(credential_ref)
    timeout_seconds = min(float(tool_spec.get("timeout_seconds") or 30), MAX_TIMEOUT_SECONDS)
    if timeout_seconds <= 0:
        raise_http_tool_error("timeout_seconds", "超时必须在 0–60 秒之间")
    cred_header = str(tool_spec.get("credential_header") or "Authorization")
    raw_prefix = tool_spec.get("credential_prefix")
    cred_prefix = raw_prefix if isinstance(raw_prefix, str) else "Bearer "
    static_headers = _validate_static_headers(tool_spec.get("headers_static"))
    method = str(tool_spec.get("method") or "GET").upper()
    args_model = build_args_model(str(tool_spec.get("tool_id") or "http_tool"), tool_spec.get("input_schema") or {})
    tool_name = re.sub(r"\W", "_", str(tool_spec.get("tool_id") or "http_tool"))
    description = str(tool_spec.get("description") or tool_spec.get("name") or tool_name)

    async def _run(**kwargs: Any) -> object:
        clean_args = {k: v for k, v in kwargs.items() if v is not None}
        raw_url, query_params, used = _build_url_and_query(tool_spec, clean_args)
        body_map = tool_spec.get("body_mapping") or {}
        if body_map:
            body, _ = _map_values(body_map, clean_args)
        else:
            body = {k: v for k, v in clean_args.items() if k not in used} if method in ("POST", "PUT", "PATCH") else {}
        final_url = _append_query_params(raw_url, query_params)
        merged_allow = sorted(_merged_allow_hosts(allow_hosts))
        validate_http_tool_url(final_url, allow_hosts=merged_allow)
        hostname = urlsplit(final_url).hostname or ""
        if transport is None and hostname.lower() != "localhost":
            # MockTransport tests stay offline against fake domains; only real network
            # execution performs async DNS pre-resolution to validate every resolved IP.
            ips = await _resolve_host_ips(hostname)
            validate_resolved_ips(ips, hostname=hostname, allow_hosts=merged_allow)
        headers = dict(static_headers)
        if credential_ref:
            env_name = credential_ref[4:]
            secret_value = os.environ.get(env_name)
            if not secret_value:
                raise_http_tool_error("credential_ref", f"凭据环境变量 {env_name} 未设置或为空，已在发送请求前拦截")
            headers[cred_header] = f"{cred_prefix}{secret_value}"
        content = await _execute_http_request(
            method,
            final_url,
            timeout_seconds=timeout_seconds,
            headers=headers,
            body=body if (body or method in ("POST", "PUT", "PATCH")) else None,
            transport=transport,
            credential_ref=credential_ref,
        )
        try:
            parsed: object = json.loads(content.decode("utf-8", errors="replace"))
        except ValueError:
            parsed = content.decode("utf-8", errors="replace")
        refs = [credential_ref] if credential_ref else []
        return redact_secret_values(_pick_response_path(parsed, str(tool_spec.get("response_path") or "")), refs)

    return StructuredTool.from_function(
        coroutine=_run,
        name=tool_name or "http_tool",
        description=description or tool_name,
        args_schema=args_model,
        infer_schema=False,
    )
