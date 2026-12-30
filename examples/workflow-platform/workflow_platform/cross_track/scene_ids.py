"""Deterministic, injective `scene_id` mappings for workflow memory scenes.

Each variable component encodes unsafe ASCII bytes (including `.`, `%`, `/`,
whitespace, and control bytes) as `~XX` tokens while keeping ASCII alphanumerics,
`_`, `-`, and printable non-ASCII labels (such as Chinese phase names) verbatim.
Using `~XX` rather than `%XX` avoids double percent-decoding of `%2E`/`%25` by
ASGI URL layers. Every `scene_id` therefore never contains `..` or path
separators and distinct raw components map to distinct scene IDs.

Components that would exceed their character budget are truncated on whole
token boundaries and suffixed with `-<sha256(raw)[:12]>`, avoiding prefix-only
collisions on long workflow/node names.

Mappings (documented cross-track contract):

- Node-level fixed scene: `node:<workflow_id>:<node_id>` (`node_scene_id`).
- Flow-level fixed scene: `flow:<workflow_id>` (`workflow_scene_id`).
- Phase-level dynamic scene: `phase:<workflow_name>:<phase>` (`phase_scene_id`).
"""

from __future__ import annotations

import hashlib

MAX_SCENE_ID_LENGTH = 200
_MAX_SINGLE_COMPONENT = 120
_NON_ASCII_MIN_ORD = 128
_SAFE_ASCII = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")


def _char_tokens(value: str) -> list[str]:
    """Split `value` into indivisible encoding tokens (`~XX` for unsafe bytes)."""
    tokens: list[str] = []
    for ch in str(value):
        if ch in _SAFE_ASCII or (ord(ch) >= _NON_ASCII_MIN_ORD and ch.isprintable() and not ch.isspace()):
            tokens.append(ch)
        else:
            tokens.extend(f"~{byte:02X}" for byte in ch.encode("utf-8"))
    return tokens


def _encode_component(value: str, max_len: int) -> str:
    """Encode one component into safe tokens and shorten with hash if over budget."""
    tokens = _char_tokens(value)
    full = "".join(tokens)
    if len(full) <= max_len:
        return full
    budget = max(1, max_len - 13)
    used = 0
    kept: list[str] = []
    for token in tokens:
        if used + len(token) > budget:
            break
        kept.append(token)
        used += len(token)
    digest = hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:12]
    return f"{''.join(kept)}-{digest}"


def _compose(label: str, components: list[str]) -> str:
    """Join a fixed scene label and encoded components within 200 chars total."""
    separators = 1 + max(0, len(components) - 1)
    per_component = min(_MAX_SINGLE_COMPONENT, (MAX_SCENE_ID_LENGTH - len(label) - separators) // max(1, len(components)))
    encoded = [_encode_component(part, per_component) for part in components]
    return ":".join([label, *encoded])


def node_scene_id(workflow_id: str, node_id: str) -> str:
    """Build the node-level scene ID `node:<workflow_id>:<node_id>`.

    Args:
        workflow_id: Owning workflow identifier (child `workflow_id` inside a
            mounted subgraph).
        node_id: Node identifier within that workflow IR.

    Returns:
        ASCII-safe `scene_id` string for node plans, receipts, and playbooks.
    """
    return _compose("node", [str(workflow_id), str(node_id)])


def workflow_scene_id(workflow_id: str) -> str:
    """Build the flow-level scene ID `flow:<workflow_id>`.

    Args:
        workflow_id: Workflow identifier (dynamic asset name for script runs).

    Returns:
        ASCII-safe `scene_id` string for run-level plans and receipts.
    """
    return _compose("flow", [str(workflow_id)])


def phase_scene_id(workflow_name: str, phase: str) -> str:
    """Build the phase-level scene ID `phase:<workflow_name>:<phase>`.

    Printable non-ASCII labels such as Chinese titles are preserved verbatim;
    callers embedding a scene ID into an HTTP URL path should still apply
    `urllib.parse.quote(..., safe="")`.

    Args:
        workflow_name: Dynamic workflow asset name.
        phase: Declared phase title.

    Returns:
        ASCII-safe `scene_id` string for phase playbooks and receipts.
    """
    return _compose("phase", [str(workflow_name), str(phase)])


__all__ = ["node_scene_id", "phase_scene_id", "workflow_scene_id"]
