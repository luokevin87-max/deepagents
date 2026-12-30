"""Pure helpers masking environment-sourced secret values in logs and payloads."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

_MIN_SECRET_LEN = 8
_SECRET_KEY_MARKERS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL", "CREDS")
_ENV_REF_RE = re.compile(r"^env:([A-Z][A-Z0-9_]{1,63})$")


def extract_env_refs(value: object) -> list[str]:
    """Recursively extract environment variable names referenced as `env:VAR` strings."""
    found: set[str] = set()

    def _walk(node: object) -> None:
        if isinstance(node, str):
            match = _ENV_REF_RE.fullmatch(node.strip())
            if match is not None:
                found.add(match.group(1))
        elif isinstance(node, Mapping):
            for item in node.values():
                _walk(item)
        elif isinstance(node, (list, tuple)):
            for item in node:
                _walk(item)

    _walk(value)
    return sorted(found)


def _env_name_from_ref(ref: str) -> str:
    text = ref.strip()
    if text.startswith("env:"):
        text = text[4:].strip()
    return text


def collect_secret_values(extra_env_refs: Iterable[str] = ()) -> list[str]:
    """Collect environment secret literals sorted longest first without duplicates."""
    found: set[str] = set()
    for key, value in os.environ.items():
        if len(value) >= _MIN_SECRET_LEN and value.strip() and any(marker in key.upper() for marker in _SECRET_KEY_MARKERS):
            found.add(value)
    for ref in extra_env_refs:
        name = _env_name_from_ref(str(ref))
        value = os.environ.get(name) if name else None
        if value and value.strip():
            found.add(value)
    return sorted(found, key=lambda item: (-len(item), item))


def redact_secret_text(text: str, extra_env_refs: Iterable[str] = ()) -> str:
    """Replace every known non-empty secret literal in `text` with `***`."""
    result = text
    for secret in collect_secret_values(extra_env_refs):
        if secret and secret in result:
            result = result.replace(secret, "***")
    return result


def redact_secret_values(value: object, extra_env_refs: Iterable[str] = ()) -> object:
    """Recursively redact secret literals in strings inside mappings and sequences."""
    refs = tuple(extra_env_refs)
    if isinstance(value, str):
        return redact_secret_text(value, refs)
    if isinstance(value, Mapping):
        return {key: redact_secret_values(item, refs) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_secret_values(item, refs) for item in value]
    return value
