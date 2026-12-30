"""Idempotent DDL and explicit column lists for the 11 agent platform tables."""

from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal
from typing import Any

PLATFORM_TABLE_NAMES: tuple[str, ...] = (
    "agent_drafts",
    "agent_versions",
    "runtime_assistants",
    "tool_definitions",
    "skill_packages",
    "agent_threads",
    "agent_chat_runs",
    "agent_run_requests",
    "agent_chat_events",
    "agent_approvals",
    "agent_publish_approvals",
)

PLATFORM_DDL_SQL = """
CREATE TABLE IF NOT EXISTS agent_drafts (
    agent_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL DEFAULT 1,
    spec JSONB NOT NULL,
    spec_sha256 TEXT NOT NULL,
    updated_by TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS agent_versions (
    agent_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    spec JSONB NOT NULL,
    spec_sha256 TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'staging',
    owner TEXT NOT NULL DEFAULT '',
    risk_level TEXT NOT NULL DEFAULT 'low',
    change_note TEXT NOT NULL DEFAULT '',
    published_by TEXT NOT NULL DEFAULT '',
    yaml_commit_sha TEXT NOT NULL DEFAULT '',
    deprecated BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (agent_id, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_agent_versions_spec_sha ON agent_versions (agent_id, spec_sha256);
CREATE INDEX IF NOT EXISTS idx_agent_versions_id_version ON agent_versions (agent_id, version DESC);
CREATE TABLE IF NOT EXISTS runtime_assistants (
    assistant_id TEXT PRIMARY KEY,
    graph_id TEXT NOT NULL DEFAULT 'agent_factory',
    config JSONB NOT NULL DEFAULT '{}',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS tool_definitions (
    tool_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    kind TEXT NOT NULL DEFAULT 'http',
    name TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    input_schema JSONB NOT NULL DEFAULT '{}',
    spec JSONB NOT NULL DEFAULT '{}',
    origin TEXT NOT NULL DEFAULT 'http',
    credential_ref TEXT NOT NULL DEFAULT '',
    credential_header TEXT NOT NULL DEFAULT 'Authorization',
    credential_prefix TEXT NOT NULL DEFAULT 'Bearer ',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tool_id, version)
);
CREATE TABLE IF NOT EXISTS skill_packages (
    skill_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    name TEXT NOT NULL,
    description TEXT NOT NULL,
    files JSONB NOT NULL DEFAULT '{}',
    sha256 TEXT NOT NULL,
    created_by TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (skill_id, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_skill_packages_sha ON skill_packages (skill_id, sha256);
CREATE TABLE IF NOT EXISTS agent_threads (
    thread_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    agent_version INTEGER NOT NULL,
    user_id TEXT NOT NULL DEFAULT '',
    scene_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    meta JSONB NOT NULL DEFAULT '{}',
    spec_snapshot JSONB NOT NULL DEFAULT '{}',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_agent_threads_user_updated ON agent_threads (user_id, updated_at DESC);
CREATE TABLE IF NOT EXISTS agent_chat_runs (
    run_id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    agent_version INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    request_id TEXT NOT NULL,
    input JSONB NOT NULL DEFAULT '{}',
    error TEXT NOT NULL DEFAULT '',
    total_tokens BIGINT NOT NULL DEFAULT 0,
    cost_usd NUMERIC NOT NULL DEFAULT 0,
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_agent_chat_runs_active_thread ON agent_chat_runs (thread_id) WHERE status IN ('pending', 'running');
CREATE UNIQUE INDEX IF NOT EXISTS uq_agent_chat_runs_thread_request ON agent_chat_runs (thread_id, request_id);
CREATE INDEX IF NOT EXISTS idx_agent_chat_runs_thread_created ON agent_chat_runs (thread_id, created_at DESC);
CREATE TABLE IF NOT EXISTS agent_run_requests (
    request_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_agent_run_requests_run ON agent_run_requests (run_id);
CREATE TABLE IF NOT EXISTS agent_chat_events (
    run_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    thread_id TEXT NOT NULL,
    type TEXT NOT NULL,
    data JSONB NOT NULL DEFAULT '{}',
    ts TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_agent_chat_events_thread_seq ON agent_chat_events (thread_id, seq);
CREATE TABLE IF NOT EXISTS agent_approvals (
    lg_interrupt_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    approver_role TEXT NOT NULL DEFAULT 'dept_manager',
    action_requests JSONB NOT NULL DEFAULT '[]',
    review_configs JSONB NOT NULL DEFAULT '[]',
    payload JSONB NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending',
    decisions JSONB,
    request_id TEXT,
    lease_until TIMESTAMPTZ,
    resolved_by TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_agent_approvals_request_id ON agent_approvals (request_id);
CREATE INDEX IF NOT EXISTS idx_agent_approvals_status_created ON agent_approvals (status, created_at);
CREATE TABLE IF NOT EXISTS agent_publish_approvals (
    publish_approval_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    base_revision INTEGER NOT NULL DEFAULT 0,
    target_status TEXT NOT NULL DEFAULT 'staging',
    spec JSONB NOT NULL,
    spec_sha256 TEXT NOT NULL,
    change_note TEXT NOT NULL DEFAULT '',
    approver_comment TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    request_id TEXT,
    lease_until TIMESTAMPTZ,
    version INTEGER,
    requested_by TEXT NOT NULL DEFAULT '',
    resolved_by TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_at TIMESTAMPTZ
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_agent_publish_approvals_request_id ON agent_publish_approvals (request_id) WHERE request_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_agent_publish_approvals_status_created ON agent_publish_approvals (status, created_at);

ALTER TABLE agent_versions ADD COLUMN IF NOT EXISTS deprecated BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE agent_drafts ADD COLUMN IF NOT EXISTS updated_by TEXT NOT NULL DEFAULT '';
ALTER TABLE agent_threads ADD COLUMN IF NOT EXISTS meta JSONB NOT NULL DEFAULT '{}';
ALTER TABLE agent_threads ADD COLUMN IF NOT EXISTS spec_snapshot JSONB NOT NULL DEFAULT '{}';
ALTER TABLE agent_chat_runs ADD COLUMN IF NOT EXISTS total_tokens BIGINT NOT NULL DEFAULT 0;
ALTER TABLE agent_chat_runs ADD COLUMN IF NOT EXISTS cost_usd NUMERIC NOT NULL DEFAULT 0;
ALTER TABLE agent_approvals ADD COLUMN IF NOT EXISTS payload JSONB NOT NULL DEFAULT '{}';
ALTER TABLE agent_publish_approvals ADD COLUMN IF NOT EXISTS approver_comment TEXT NOT NULL DEFAULT '';
"""

TABLE_COLUMNS: dict[str, tuple[str, ...]] = {
    "agent_drafts": ("agent_id", "revision", "spec", "spec_sha256", "updated_by", "created_at", "updated_at"),
    "agent_versions": (
        "agent_id",
        "version",
        "spec",
        "spec_sha256",
        "status",
        "owner",
        "risk_level",
        "change_note",
        "published_by",
        "yaml_commit_sha",
        "deprecated",
        "created_at",
    ),
    "runtime_assistants": ("assistant_id", "graph_id", "config", "created_at"),
    "agent_threads": (
        "thread_id",
        "agent_id",
        "agent_version",
        "user_id",
        "scene_id",
        "title",
        "status",
        "meta",
        "spec_snapshot",
        "created_at",
        "updated_at",
    ),
    "agent_chat_runs": (
        "run_id",
        "thread_id",
        "agent_id",
        "agent_version",
        "status",
        "request_id",
        "input",
        "error",
        "total_tokens",
        "cost_usd",
        "started_at",
        "finished_at",
        "created_at",
    ),
    "agent_run_requests": ("request_id", "run_id", "thread_id", "kind", "created_at"),
    "agent_chat_events": ("run_id", "seq", "thread_id", "type", "data", "ts"),
    "agent_approvals": (
        "lg_interrupt_id",
        "run_id",
        "thread_id",
        "agent_id",
        "approver_role",
        "action_requests",
        "review_configs",
        "payload",
        "status",
        "decisions",
        "request_id",
        "lease_until",
        "resolved_by",
        "created_at",
        "resolved_at",
    ),
}


_JSON_COLS = frozenset({"spec", "config", "meta", "spec_snapshot", "input", "data", "action_requests", "review_configs", "payload", "decisions"})


def row_to_dict(table: str, row: tuple[Any, ...] | None) -> dict[str, Any] | None:
    """Convert a positional row of `table` to a typed dict with JSON/ISO/float values."""
    if row is None:
        return None
    out: dict[str, Any] = {}
    for col, val in zip(TABLE_COLUMNS[table], row, strict=True):
        if isinstance(val, (datetime, date)):
            out[col] = val.isoformat()
        elif isinstance(val, Decimal):
            out[col] = float(val)
        elif isinstance(val, str) and col in _JSON_COLS:
            out[col] = json.loads(val)
        else:
            out[col] = val
    return out
