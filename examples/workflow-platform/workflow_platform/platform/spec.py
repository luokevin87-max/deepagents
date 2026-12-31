"""AgentSpec model and structured Chinese validation helpers."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any, Literal, TypedDict

from pydantic import Field, StrictBool, ValidationError, field_validator

from workflow_platform.platform.spec_sub import (
    AGENT_ID_PATTERN,
    BudgetCeiling,
    EvalStatus,
    InterruptReviewConfig,
    SceneMemorySpec,
    SkillBinding,
    StrictModel,
    SubAgentSpec,
    ToolBinding,
    is_valid_skill_name,
)

__all__ = [
    "AGENT_ID_PATTERN",
    "AgentSpec",
    "AgentSpecValidationError",
    "BudgetCeiling",
    "EvalStatus",
    "InterruptReviewConfig",
    "SceneMemorySpec",
    "SkillBinding",
    "SpecIssue",
    "SubAgentSpec",
    "ToolBinding",
    "check_agent_spec",
    "is_valid_skill_name",
    "spec_sha256",
    "validate_agent_spec",
]


class SpecIssue(TypedDict):
    """One structured validation issue with a field path and Chinese message."""

    field: str
    message_zh: str
    code: str


class AgentSpecValidationError(ValueError):
    """Raised when an AgentSpec payload fails contract validation."""

    def __init__(self, issues: list[SpecIssue]) -> None:
        """Store structured issues and build a concise Chinese exception message."""
        self.issues = issues
        msg = "; ".join(f"{item['field'] or '配置'}: {item['message_zh']}" for item in issues[:5]) or "配置校验失败"
        super().__init__(msg)


class AgentSpec(StrictModel):
    """Frozen configuration contract for a DeepAgents platform agent."""

    agent_id: str = Field(pattern=AGENT_ID_PATTERN)
    runtime_kind: Literal["deepagents"] = "deepagents"
    title: str = Field(min_length=1, max_length=128)
    description: str = Field(default="", max_length=2000)
    domain: str = Field(default="", max_length=64)
    business_owner: str = ""
    tech_owner: str = ""
    risk_level: Literal["low", "medium", "high"] = "low"
    approval_required: StrictBool | None = None
    eval_status: EvalStatus | None = None
    model: str = Field(min_length=1, max_length=200)
    system_prompt: str = Field(min_length=1, max_length=20000)
    tools: list[ToolBinding] = Field(default_factory=list)
    skills: list[SkillBinding] = Field(default_factory=list)
    subagents: list[SubAgentSpec] = Field(default_factory=list)
    memory_enabled: StrictBool = True
    memory_files: list[str] = Field(default_factory=lambda: ["/memories/AGENTS.md"])
    memory_injection_max_lines: int = Field(default=200, ge=1)
    memory_injection_max_bytes: int = Field(default=25000, ge=1)
    scene_memory: SceneMemorySpec = Field(default_factory=SceneMemorySpec)
    model_call_run_limit: int = Field(default=10, ge=1)
    tool_call_run_limit: int = Field(default=20, ge=1)
    no_progress_threshold: int = Field(default=3, ge=0)
    budget_ceiling: BudgetCeiling | None = None
    interrupt_on: dict[str, StrictBool | InterruptReviewConfig] = Field(default_factory=dict)

    @field_validator("title", "model", "system_prompt")
    @classmethod
    def _non_blank(cls, value: str) -> str:
        """Reject blank titles, models, and prompts."""
        if not value.strip():
            msg = "该字段不能为空"
            raise ValueError(msg)
        return value

    @field_validator("memory_files")
    @classmethod
    def _memory_paths(cls, value: list[str]) -> list[str]:
        """Require memory files to live under the `/memories/` route."""
        for item in value:
            if not item.startswith("/memories/") or len(item) <= len("/memories/"):
                msg = "memory_files 中的路径必须以 /memories/ 开头"
                raise ValueError(msg)
        return value

    @field_validator("tools")
    @classmethod
    def _unique_tools(cls, value: list[ToolBinding]) -> list[ToolBinding]:
        """Reject duplicate tool ids."""
        ids = [item.tool_id for item in value]
        if len(ids) != len(set(ids)):
            msg = "tools 中存在重复的 tool_id"
            raise ValueError(msg)
        return value

    @field_validator("skills")
    @classmethod
    def _unique_skills(cls, value: list[SkillBinding]) -> list[SkillBinding]:
        """Reject duplicate skill ids."""
        ids = [item.skill_id for item in value]
        if len(ids) != len(set(ids)):
            msg = "skills 中存在重复的 skill_id"
            raise ValueError(msg)
        return value

    @field_validator("subagents")
    @classmethod
    def _unique_members(cls, value: list[SubAgentSpec]) -> list[SubAgentSpec]:
        """Reject duplicate subagent member names."""
        names = [item.alias_name or item.name or item.ref_agent_id or "" for item in value]
        if len(names) != len(set(names)):
            msg = "subagents 中存在重复的子代理成员名称"
            raise ValueError(msg)
        return value


_EXACT_ISSUE_MESSAGES = {
    "missing": "该字段为必填项",
    "string_too_short": "不能为空",
    "too_short": "不能为空",
    "string_too_long": "长度超出上限",
    "too_long": "长度超出上限",
    "literal_error": "取值不在允许范围内",
    "greater_than_equal": "数值不能小于下限",
    "greater_than": "数值必须大于 0",
    "extra_forbidden": "不支持该字段(内联与引用不可混用或字段未定义)",
    "int_type": "类型不正确, 应为整数",
    "int_parsing": "类型不正确, 应为整数",
    "bool_type": "类型不正确, 应为布尔值",
    "bool_parsing": "类型不正确, 应为布尔值",
}


def _issue_message(error: Mapping[str, Any]) -> str:
    code = str(error.get("type") or "")
    ctx = error.get("ctx") if isinstance(error.get("ctx"), Mapping) else {}
    raw_error = ctx.get("error") if isinstance(ctx, Mapping) else None
    if code == "value_error" and raw_error is not None:
        return str(raw_error)
    if code in _EXACT_ISSUE_MESSAGES:
        return _EXACT_ISSUE_MESSAGES[code]
    if "pattern" in code:
        return "格式不合法: 须以小写字母开头, 仅含小写字母, 数字, 下划线或连字符, 长度 2 到 64 位"
    if code in ("greater_than", "less_than"):
        return "数值超出允许范围"
    return "字段值不符合契约要求, 请检查类型与取值范围"


def _member_duplicate_issues(raw_members: object) -> list[SpecIssue]:
    if not isinstance(raw_members, list):
        return []
    seen: set[str] = set()
    out: list[SpecIssue] = []
    for idx, item in enumerate(raw_members):
        if not isinstance(item, Mapping):
            continue
        label = item.get("alias_name") or item.get("name") or item.get("ref_agent_id")
        if not isinstance(label, str) or not label.strip():
            continue
        if label in seen:
            out.append(
                SpecIssue(
                    field=f"subagents.{idx}",
                    message_zh=f"成员名称重复: {label} (同一主管下成员最终运行名称须唯一)",
                    code="subagent_duplicate_name",
                )
            )
        seen.add(label)
    return out


def check_agent_spec(payload: Mapping[str, Any] | AgentSpec) -> tuple[AgentSpec | None, list[SpecIssue]]:
    """Validate a payload and return `(spec, issues)` without English stack traces."""
    if isinstance(payload, AgentSpec):
        return payload, []
    try:
        return AgentSpec.model_validate(dict(payload)), []
    except ValidationError as exc:
        issues = [
            SpecIssue(
                field=".".join(str(part) for part in error["loc"]),
                message_zh=_issue_message(error),
                code=str(error["type"]),
            )
            for error in exc.errors()
        ]
        dup_issues = _member_duplicate_issues(payload.get("subagents"))
        if dup_issues:
            issues = [i for i in issues if not (i["field"] == "subagents" and i["code"] == "value_error")] + dup_issues
        return None, issues


def validate_agent_spec(payload: Mapping[str, Any] | AgentSpec) -> AgentSpec:
    """Return a validated `AgentSpec` or raise `AgentSpecValidationError`."""
    spec, issues = check_agent_spec(payload)
    if spec is None:
        raise AgentSpecValidationError(issues)
    return spec


def spec_sha256(spec: AgentSpec | Mapping[str, Any]) -> str:
    """Return canonical JSON SHA-256 of the normalized AgentSpec."""
    model = spec if isinstance(spec, AgentSpec) else AgentSpec.model_validate(dict(spec))
    canonical = json.dumps(model.model_dump(mode="json"), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
