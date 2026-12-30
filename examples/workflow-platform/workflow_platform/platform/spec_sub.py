"""Sub-models and shared validators for the agent configuration contract."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationInfo, field_validator, model_validator

AGENT_ID_PATTERN = r"^[a-z][a-z0-9_-]{1,63}$"
MEMBER_NAME_PATTERN = r"^[a-z][a-z0-9_-]{0,63}$"
_SKILL_NAME_MAX = 64

_NON_BLANK = "字段值不能为空"
_AGENT_ID_RULE = "需以小写字母开头, 仅含小写字母、数字、下划线或连字符, 长度 2 到 64 位"


class StrictModel(BaseModel):
    """Base model rejecting undeclared fields."""

    model_config = ConfigDict(extra="forbid")


def is_valid_skill_name(name: str) -> bool:
    """Return True when `name` satisfies the kernel SkillsMiddleware naming rule."""
    if not name or len(name) > _SKILL_NAME_MAX or name.startswith("-") or name.endswith("-") or "--" in name:
        return False
    return all(c == "-" or (c.isalpha() and c.islower()) or c.isdigit() for c in name)


def _require_text(value: str) -> str:
    if not value.strip():
        raise ValueError(_NON_BLANK)
    return value


class ToolBinding(StrictModel):
    """Pinned tool version reference."""

    tool_id: str = Field(min_length=1)
    tool_version: int = Field(ge=1)

    @field_validator("tool_id")
    @classmethod
    def _check_tool_id(cls, value: str) -> str:
        """Validate non-blank tool id."""
        return _require_text(value)


class SkillBinding(StrictModel):
    """Pinned skill package version reference."""

    skill_id: str = Field(min_length=1)
    skill_version: int = Field(ge=1)

    @field_validator("skill_id")
    @classmethod
    def _check_skill_id(cls, value: str) -> str:
        """Validate non-blank skill id."""
        return _require_text(value)


class InterruptReviewConfig(StrictModel):
    """Allowed human review decisions for a gated tool."""

    allowed_decisions: list[Literal["approve", "edit", "reject", "respond"]] = Field(min_length=1)


class SubAgentSpec(StrictModel):
    """Inline or version-pinned referenced subagent specification."""

    name: str | None = None
    description: str | None = None
    system_prompt: str | None = None
    tools: list[ToolBinding] | None = None
    skills: list[SkillBinding] | None = None
    model: str | None = None
    interrupt_on: dict[str, StrictBool | InterruptReviewConfig] | None = None
    model_call_run_limit: int | None = Field(default=None, ge=1)
    tool_call_run_limit: int | None = Field(default=None, ge=1)
    no_progress_threshold: int | None = Field(default=None, ge=0)
    ref_agent_id: str | None = None
    ref_agent_version: int | None = Field(default=None, ge=1)
    alias_name: str | None = None
    mode: Literal["isolated"] = "isolated"

    @field_validator("name", "description", "system_prompt", "model", "alias_name")
    @classmethod
    def _check_optional_text(cls, value: str | None, info: ValidationInfo) -> str | None:
        """Reject blank optional text fields and invalid alias identifiers."""
        if value is None:
            return None
        if not value.strip():
            msg = f"{info.field_name} 不能为空或纯空白"
            raise ValueError(msg)
        if info.field_name == "alias_name" and not re.fullmatch(MEMBER_NAME_PATTERN, value):
            msg = "alias_name 格式不合法, 须以小写字母开头且仅含小写字母, 数字, 下划线或连字符"
            raise ValueError(msg)
        return value

    @model_validator(mode="after")
    def _check_shape(self) -> SubAgentSpec:
        """Enforce exactly one of inline or reference subagent forms."""
        if self.ref_agent_id is not None:
            self._check_reference()
        else:
            self._check_inline()
        return self

    def _check_reference(self) -> None:
        if not self.ref_agent_id or not re.fullmatch(AGENT_ID_PATTERN, self.ref_agent_id):
            msg = f"引用子代理 ref_agent_id 格式不合法({_AGENT_ID_RULE})"
            raise ValueError(msg)
        if self.ref_agent_version is None:
            msg = "引用子代理必须指定 ref_agent_version 固定版本"
            raise ValueError(msg)
        inline_values = (
            self.name,
            self.description,
            self.system_prompt,
            self.tools,
            self.skills,
            self.model,
            self.interrupt_on,
            self.model_call_run_limit,
            self.tool_call_run_limit,
            self.no_progress_threshold,
        )
        if any(value is not None for value in inline_values):
            msg = "引用子代理不可混用内联字段(name/description/system_prompt/tools/skills/model/interrupt_on 或限额字段)"
            raise ValueError(msg)

    def _check_inline(self) -> None:
        if self.ref_agent_version is not None:
            msg = "内联子代理不可填写 ref_agent_version"
            raise ValueError(msg)
        if self.name is None or not re.fullmatch(MEMBER_NAME_PATTERN, self.name):
            msg = "内联子代理 name 必填且须以小写字母开头, 仅含小写字母、数字、下划线或连字符"
            raise ValueError(msg)
        if self.description is None or not self.description.strip():
            msg = "内联子代理 description 不能为空"
            raise ValueError(msg)
        if self.system_prompt is None or not self.system_prompt.strip():
            msg = "内联子代理 system_prompt 不能为空"
            raise ValueError(msg)


class BudgetCeiling(StrictModel):
    """Optional token and cost ceilings for one agent run."""

    max_total_tokens: int | None = Field(default=None, gt=0)
    max_cost_usd: float | None = Field(default=None, gt=0)

    def non_empty_budget(self) -> dict[str, float | int]:
        """Return only explicitly configured budget values without None entries."""
        result: dict[str, float | int] = {}
        if self.max_total_tokens is not None:
            result["max_total_tokens"] = self.max_total_tokens
        if self.max_cost_usd is not None:
            result["max_cost_usd"] = self.max_cost_usd
        return result


class SceneMemorySpec(StrictModel):
    """Scene memory policy for an agent."""

    enabled: StrictBool = False
    suspect_failure_threshold: int = Field(default=2, ge=1)
    stale_after_runs: int = Field(default=20, ge=1)
    playbook_format: Literal["index", "sections"] = "index"
    enable_distill: StrictBool = False
    enable_playbook: StrictBool = False


class EvalStatus(StrictModel):
    """Evaluation result metadata attached by the internal evaluation callback."""

    result: str = Field(min_length=1)
    at: str = Field(min_length=1)
    source: str = ""

    @field_validator("result", "at")
    @classmethod
    def _check_non_blank(cls, value: str) -> str:
        """Reject whitespace-only evaluation fields."""
        return _require_text(value)
