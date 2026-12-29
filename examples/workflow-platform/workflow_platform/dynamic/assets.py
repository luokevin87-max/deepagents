"""Immutable dynamic workflow asset registration service."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from langchain_quickjs import (
    WorkflowValidationError,
    arun_workflow,
    extract_workflow_subagent_types,
    parse_workflow_meta,
    validate_workflow_script,
)

from workflow_platform.cross_track.guards import quickjs_budget, tighten_budget
from workflow_platform.cross_track.hitl_guard import concurrent_hitl_issue, serial_hitl_error_message
from workflow_platform.storage.base import utc_now_iso

if TYPE_CHECKING:
    from collections.abc import Sequence

    from workflow_platform.storage.dynamic_assets import DynamicPlatformStore

VALID_RISKS = frozenset({"low", "medium", "high"})
DEFAULT_LAUNCH_ROLE = "dept_manager"
DEFAULT_INTERRUPT_ROLE = "finance_lead"
ASSET_BUDGET: dict[str, Any] = {"vm_timeout": 3.0, "max_tasks": 200}


class AssetRegistrationError(ValueError):
    """Raised when script static validation or dry-run fails registration."""

    def __init__(self, detail: str, issues: list[dict[str, Any]]) -> None:
        """Store Chinese summary and structured issues."""
        super().__init__(detail)
        self.issues = issues


def _validate_metadata_fields(script: str, owner: str, risk: str, *, approved: bool) -> None:
    if not approved:
        msg = "动态工作流资产必须经过人工批准 (approved=true) 才能登记"
        raise PermissionError(msg)
    if not isinstance(owner, str) or not owner.strip():
        msg = "owner(负责人)必须是非空字符串"
        raise ValueError(msg)
    if risk not in VALID_RISKS:
        msg = f"risk(风险等级)必须是 low/medium/high 之一, 收到 {risk!r}"
        raise ValueError(msg)
    if not isinstance(script, str) or not script.strip():
        msg = "script(工作流脚本)不能为空"
        raise ValueError(msg)


async def register_dynamic_asset(
    store: DynamicPlatformStore,
    *,
    script: str,
    owner: str,
    risk: str,
    allowed_subagents: Sequence[str],
    approved: bool,
    name: str | None = None,
    approval_required: bool = True,
    launch_approver_role: str = DEFAULT_LAUNCH_ROLE,
    interrupt_approver_role: str = DEFAULT_INTERRUPT_ROLE,
    created_by: str = "local-user",
    budget: Mapping[str, Any] | None = None,
    hitl_subagent_types: Sequence[str] = (),
) -> dict[str, Any]:
    """Validate metadata, static rules, and dry-run before immutable storage.

    Idempotent for identical `(name, sha256)`; otherwise creates a new monotonic
    version. Old versions are never modified or deleted.
    """
    _validate_metadata_fields(script, owner, risk, approved=approved)
    clean_name = name.strip() if name and name.strip() else None
    allowed = sorted(set(allowed_subagents))
    try:
        meta = validate_workflow_script(script, expected_name=clean_name, allowed_subagents=allowed)
    except WorkflowValidationError as exc:
        issue = {
            "line": int(getattr(exc, "line", 1) or 1),
            "rule": str(getattr(exc, "rule", "static_validation") or "static_validation"),
            "message": str(exc),
            "expected": getattr(exc, "expected", None),
        }
        msg = f"动态脚本静态校验未通过: {exc}"
        raise AssetRegistrationError(msg, [issue]) from exc
    hitl_issue = concurrent_hitl_issue(script, hitl_subagent_types)
    if hitl_issue:
        raise ValueError(serial_hitl_error_message(hitl_issue))
    if clean_name is not None and meta["name"] != clean_name:
        msg = f"资产 name ({clean_name}) 必须与脚本 meta.name ({meta['name']}) 一致"
        raise ValueError(msg)
    envelope = await arun_workflow(
        script,
        None,
        {**ASSET_BUDGET, **quickjs_budget(tighten_budget(None, budget))},
        expected_name=meta["name"],
        allowed_subagents=allowed,
        dry_run=True,
    )
    if envelope.get("outcome") != "success" or envelope.get("task_count") != 0:
        err = envelope.get("error") or {}
        issue = {
            "line": int(err.get("line", 1) or 1) if isinstance(err, Mapping) else 1,
            "rule": str((err.get("rule") or err.get("type") or "dry_run") if isinstance(err, Mapping) else "dry_run"),
            "message": str(err.get("message") or "干跑未成功") if isinstance(err, Mapping) else str(err),
            "expected": err.get("expected") if isinstance(err, Mapping) else None,
        }
        msg = f"动态脚本干跑未通过: {issue['message']}"
        raise AssetRegistrationError(msg, [issue])
    parsed_meta = dict(parse_workflow_meta(script))
    raw_roster = extract_workflow_subagent_types(script)
    roster = sorted({str(item) for item in raw_roster if isinstance(item, str) and item})
    sha256 = hashlib.sha256(script.encode("utf-8")).hexdigest()
    record: dict[str, Any] = {
        "asset_id": f"{meta['name']}@pending",
        "name": meta["name"],
        "version": 0,
        "script": script,
        "sha256": sha256,
        "meta": parsed_meta,
        "roster": roster,
        "owner": owner.strip(),
        "risk": risk,
        "approval_required": bool(approval_required),
        "launch_approver_role": launch_approver_role or DEFAULT_LAUNCH_ROLE,
        "interrupt_approver_role": interrupt_approver_role or DEFAULT_INTERRUPT_ROLE,
        "budget": dict(budget) if budget is not None else None,
        "created_by": created_by or "local-user",
        "created_at": utc_now_iso(),
    }
    asset, _created = await store.save_asset(record)
    return asset
