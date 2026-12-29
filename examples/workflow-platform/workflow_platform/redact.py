"""Pure-function sensitive field masking for SSE, run events, and todo summaries (C7)."""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Collection

MASK_PLACEHOLDER = "***"
_COMPACT_KEY_PATTERNS = (
    "apikey",
    "password",
    "passwd",
    "secret",
    "token",
    "authorization",
    "privatekey",
    "systemprompt",
)
_KEY_SEPARATORS = re.compile(r"[_\-\s]")


def is_sensitive_key(key: str) -> bool:
    """Return True when a field name matches built-in credential/prompt patterns.

    Matching is case-insensitive and ignores `_`, `-`, and whitespace so names such
    as `api_key`, `apiKey`, and `system_prompt` are all recognized.
    """
    compact = _KEY_SEPARATORS.sub("", key.lower())
    return any(pattern in compact for pattern in _COMPACT_KEY_PATTERNS)


def schema_sensitive_fields(schema: Mapping[str, Any] | None) -> set[str]:
    """Collect property names marked with `"sensitive": True` in a JSON Schema object."""
    if not isinstance(schema, Mapping):
        return set()
    props = schema.get("properties")
    if not isinstance(props, Mapping):
        return set()
    return {str(name) for name, spec in props.items() if isinstance(spec, Mapping) and spec.get("sensitive") is True}


def _child_schema(schema: Mapping[str, Any] | None, key: str) -> Mapping[str, Any] | None:
    if not isinstance(schema, Mapping):
        return None
    props = schema.get("properties")
    if isinstance(props, Mapping):
        candidate = props.get(key)
        return candidate if isinstance(candidate, Mapping) else None
    return None


def _items_schema(schema: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    if isinstance(schema, Mapping):
        items = schema.get("items")
        if isinstance(items, Mapping):
            return items
    return None


def mask_sensitive(
    value: object,
    *,
    schema: Mapping[str, Any] | None = None,
    extra_fields: Collection[str] = (),
) -> object:
    """Return a deep-copied value with sensitive fields replaced by `"***"`.

    A value is masked when its key matches built-in credential/prompt patterns, is
    listed in `extra_fields` (such as node `config.sensitive_fields` or tool
    `extra.sensitive_fields`), or is marked `"sensitive": True` in `schema`
    properties. Nested dicts and lists of dicts are traversed recursively. The
    input object is never mutated.
    """
    extra = {str(f) for f in extra_fields}
    return _mask_value(value, schema, extra)


def _mask_value(value: object, schema: Mapping[str, Any] | None, extra: set[str]) -> object:
    if isinstance(value, Mapping):
        masked_names = schema_sensitive_fields(schema)
        return {
            str(k): (
                MASK_PLACEHOLDER
                if str(k) in extra or str(k) in masked_names or is_sensitive_key(str(k))
                else _mask_value(v, _child_schema(schema, str(k)), extra)
            )
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        item_schema = _items_schema(schema)
        return [_mask_value(item, item_schema, extra) for item in value]
    return copy.deepcopy(value)


def redact_event_data(
    data: Mapping[str, Any],
    *,
    schema: Mapping[str, Any] | None = None,
    extra_fields: Collection[str] = (),
    field_schemas: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return a redacted copy of an SSE `data` payload for persistence and broadcast.

    Args:
        data: Event data mapping (for example `node.completed` or `run.started`).
        schema: Optional schema applied to the whole mapping (rarely needed).
        extra_fields: Extra field names to mask anywhere in the payload.
        field_schemas: Per-top-level-field JSON schemas (e.g. `{"output": output_schema}`).
    """
    return {
        key: mask_sensitive(
            value,
            schema=(field_schemas or {}).get(key) or schema,
            extra_fields=extra_fields,
        )
        for key, value in data.items()
    }
