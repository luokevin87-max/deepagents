"""Pure HITL resume `Command` builder and approval response projection helpers."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from langgraph.types import Command

from workflow_platform.platform.secrets_redact import extract_env_refs, redact_secret_values
from workflow_platform.redact import mask_sensitive

_ALL_DECISION_TYPES = frozenset({"approve", "edit", "reject", "respond"})
_ALL_DECISION_LIST = ["approve", "edit", "reject", "respond"]


class ResumeValidationError(ValueError):
    """Raised when resume decisions do not match pending interrupts or review configs."""

    def __init__(self, message: str) -> None:
        """Store the Chinese validation reason on `message` and the exception text."""
        self.message = message
        super().__init__(message)


def _fail(message: str) -> ResumeValidationError:
    return ResumeValidationError(message)


def _allowed_for(review_configs: object, index: int, action_name: str) -> frozenset[str]:
    if not isinstance(review_configs, (list, tuple)) or not review_configs:
        return _ALL_DECISION_TYPES
    configs = [c for c in review_configs if isinstance(c, Mapping)]
    if not configs:
        return _ALL_DECISION_TYPES
    chosen: Mapping[str, Any] | None = None
    if index < len(configs):
        candidate = configs[index]
        owner = candidate.get("action_name")
        if owner in (None, "") or owner == action_name:
            chosen = candidate
    if chosen is None:
        for entry in configs:
            if entry.get("action_name") == action_name:
                chosen = entry
                break
    if chosen is None:
        return _ALL_DECISION_TYPES
    allowed = chosen.get("allowed_decisions")
    if isinstance(allowed, (list, tuple)) and len(allowed) > 0:
        return frozenset(str(item) for item in allowed)
    return _ALL_DECISION_TYPES


def _normalize_edit(decision: Mapping[str, Any], lid: str, index: int, expected_name: str) -> dict[str, Any]:
    edited = decision.get("edited_action")
    if not isinstance(edited, Mapping):
        msg = f"中断 {lid} 第 {index + 1} 项 edit 决策缺少 edited_action 对象"
        raise _fail(msg)
    name = edited.get("name")
    if not isinstance(name, str) or not name.strip():
        msg = f"中断 {lid} 第 {index + 1} 项 edit 决策的 edited_action.name 必须是非空字符串"
        raise _fail(msg)
    if name != expected_name:
        msg = f"中断 {lid} 第 {index + 1} 项修改参数后通过只能修改参数，不能变更工具名称 (原工具 {expected_name}, 提交工具 {name})"  # noqa: RUF001 - 指定安全提示文案
        raise _fail(msg)
    args = edited.get("args")
    if not isinstance(args, Mapping):
        msg = f"中断 {lid} 第 {index + 1} 项 edit 决策的 edited_action.args 必须是对象(dict)"
        raise _fail(msg)
    try:
        json.dumps(dict(args), allow_nan=False)
    except (TypeError, ValueError) as exc:
        msg = f"中断 {lid} 第 {index + 1} 项 edit 的 args 必须是可 JSON 序列化的对象"
        raise _fail(msg) from exc
    action_out: dict[str, Any] = {"name": name, "args": dict(args)}
    desc = edited.get("description")
    if isinstance(desc, str):
        action_out["description"] = desc
    return {"type": "edit", "edited_action": action_out}


def _normalize_message_decision(decision: Mapping[str, Any], dtype: str, lid: str, index: int) -> dict[str, Any]:
    raw_msg = decision.get("message")
    if not isinstance(raw_msg, str) or not raw_msg.strip():
        fallback = decision.get("content")
        if raw_msg is None and isinstance(fallback, str):
            raw_msg = fallback
    if not isinstance(raw_msg, str) or not raw_msg.strip():
        msg = f"中断 {lid} 第 {index + 1} 项 {dtype} 决策必须提供非空 message 说明"
        raise _fail(msg)
    return {"type": dtype, "message": raw_msg}


def _normalize_one_decision(
    raw: object,
    allowed: frozenset[str],
    lid: str,
    index: int,
    action_name: str,
) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        msg = f"中断 {lid} 第 {index + 1} 项决策必须是对象"
        raise _fail(msg)
    dtype = raw.get("type")
    if not isinstance(dtype, str) or dtype not in _ALL_DECISION_TYPES:
        msg = f"中断 {lid} 第 {index + 1} 项决策类型非法: {dtype!r}, 仅支持 approve/edit/reject/respond"
        raise _fail(msg)
    if dtype not in allowed:
        msg = f"中断 {lid} 第 {index + 1} 项决策类型 {dtype} 不在允许范围 {sorted(allowed)} 内"
        raise _fail(msg)
    if dtype == "approve":
        return {"type": "approve"}
    if dtype == "edit":
        return _normalize_edit(raw, lid, index, action_name)
    return _normalize_message_decision(raw, dtype, lid, index)


def _validate_pending(pending_interrupts: Sequence[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    if not isinstance(pending_interrupts, (list, tuple)) or not pending_interrupts:
        msg = "当前没有可恢复的未决审批中断"
        raise _fail(msg)
    by_id: dict[str, Mapping[str, Any]] = {}
    for item in pending_interrupts:
        if not isinstance(item, Mapping):
            msg = "未决中断项必须是对象"
            raise _fail(msg)
        lid = item.get("id")
        if not isinstance(lid, str) or not lid.strip():
            msg = "未决中断缺少有效的 id 字符串"
            raise _fail(msg)
        actions = item.get("action_requests")
        if not isinstance(actions, list) or not actions:
            msg = f"未决中断 {lid} 的 action_requests 必须是非空列表"
            raise _fail(msg)
        if "review_configs" in item and item.get("review_configs") is not None and not isinstance(item.get("review_configs"), list):
            msg = f"未决中断 {lid} 的 review_configs 必须是列表"
            raise _fail(msg)
        by_id[lid] = item
    return by_id


def validate_resume_args(
    thread_id: str,
    resume_decisions: Mapping[str, Sequence[Mapping[str, Any]]],
    request_id: str,
) -> str:
    """Validate top-level resume arguments and return trimmed request_id or raise."""
    if not isinstance(thread_id, str) or not thread_id.strip():
        msg = "thread_id 必须是非空字符串"
        raise _fail(msg)
    if not isinstance(request_id, str) or not request_id.strip():
        msg = "request_id 必须是非空字符串幂等键"
        raise _fail(msg)
    if not isinstance(resume_decisions, Mapping) or not resume_decisions:
        msg = "resume_decisions 必须是非空的决策映射"
        raise _fail(msg)
    return request_id.strip()


def approval_resolved_status(decisions: Sequence[Mapping[str, Any]]) -> str:
    """Map a decision list to its approval row status (`approved`/`rejected`/`resolved`)."""
    types = {str(d.get("type") or "") for d in decisions}
    if types and types <= {"approve", "edit"}:
        return "approved"
    if types == {"reject"}:
        return "rejected"
    return "resolved"


def build_resume_command(
    pending_interrupts: Sequence[Mapping[str, Any]],
    resume_decisions: Mapping[str, Sequence[Mapping[str, Any]]],
) -> Command:
    """Validate decisions against pending interrupts and return `Command(resume=...)`.

    The resume payload maps each real interrupt ID to `{"decisions": [...]}` and never
    mutates the caller's inputs.
    """
    pending_by_id = _validate_pending(pending_interrupts)
    if not isinstance(resume_decisions, Mapping) or not resume_decisions:
        msg = "resume_decisions 必须是非空的中断 ID 到决策列表的映射"
        raise _fail(msg)
    expected_ids = set(pending_by_id)
    given_ids = set(resume_decisions.keys())
    missing = sorted(expected_ids - given_ids)
    extra = sorted(given_ids - expected_ids)
    if missing or extra:
        parts: list[str] = []
        if missing:
            parts.append(f"缺少中断决策 ID: {', '.join(missing)}")
        if extra:
            parts.append(f"包含多余或已消费的中断 ID: {', '.join(extra)}")
        msg = "恢复决策必须恰好覆盖全部未决中断 (" + "; ".join(parts) + ")"
        raise _fail(msg)

    normalized: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for lid in sorted(pending_by_id):
        item = pending_by_id[lid]
        actions = item["action_requests"]
        decisions = resume_decisions[lid]
        if not isinstance(decisions, (list, tuple)) or len(decisions) != len(actions) or not decisions:
            msg = f"中断 {lid} 的决策数量必须与 action_requests 数量 ({len(actions)}) 一致且非空"
            raise _fail(msg)
        reviews = item.get("review_configs")
        norm_list: list[dict[str, Any]] = []
        for idx, raw_dec in enumerate(decisions):
            action_name = ""
            action_obj = actions[idx]
            if isinstance(action_obj, Mapping) and isinstance(action_obj.get("name"), str):
                action_name = str(action_obj["name"])
            allowed = _allowed_for(reviews, idx, action_name)
            norm_list.append(_normalize_one_decision(raw_dec, allowed, lid, idx, action_name))
        normalized[lid] = {"decisions": norm_list}
    return Command(resume=normalized)


def _review_allowed_list(review_configs: object, index: int, action_name: str) -> list[str]:
    allowed = _allowed_for(review_configs, index, action_name)
    ordered = [t for t in _ALL_DECISION_LIST if t in allowed]
    return ordered or list(_ALL_DECISION_LIST)


def _safe_json_value(value: object, refs: Sequence[str]) -> object:
    return redact_secret_values(mask_sensitive(value), refs)


def enrich_approval_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Return an approval dict with secret-masked action fields, payload, and decisions."""
    refs = extract_env_refs(row)
    raw_actions = row.get("action_requests")
    safe_raw = _safe_json_value(raw_actions if isinstance(raw_actions, list) else [], refs)
    safe_actions = [a for a in safe_raw if isinstance(a, Mapping)] if isinstance(safe_raw, list) else []
    reviews = row.get("review_configs") if isinstance(row.get("review_configs"), list) else []
    summaries: list[dict[str, Any]] = []
    allowed_per_action: list[list[str]] = []
    for idx, action in enumerate(safe_actions):
        name = str(action.get("name") or "")
        raw_args = action.get("args")
        entry: dict[str, Any] = {"name": name, "args": dict(raw_args) if isinstance(raw_args, Mapping) else {}}
        if isinstance(action.get("description"), str):
            entry["description"] = action["description"]
        summaries.append(entry)
        allowed_per_action.append(_review_allowed_list(reviews, idx, name))
    out = dict(row)
    out["action_requests"] = safe_actions
    out["payload"] = _safe_json_value(row.get("payload") or {}, refs)
    if "decisions" in row and row.get("decisions") is not None:
        out["decisions"] = _safe_json_value(row["decisions"], refs)
    out["action_summaries"] = summaries
    out["allowed_decisions"] = allowed_per_action or list(_ALL_DECISION_LIST)
    return out
