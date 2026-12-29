"""Pydantic models for the flat-DAG Workflow IR (`schema_version: "1.0"`)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

SUPPORTED_NODE_TYPES = frozenset({"start", "agent", "tool", "assign", "condition", "approval", "parallel_fork", "parallel_join", "subgraph", "end"})
SUPPORTED_VALUE_TYPES = frozenset({"constant", "ref", "template"})
TYPE_COMPAT: dict[str, set[str]] = {
    "integer": {"integer", "number"},
    "number": {"number"},
    "string": {"string"},
    "boolean": {"boolean"},
    "object": {"object"},
    "array": {"array"},
}


def type_list(value: object) -> list[str]:
    """Normalize JSON Schema `type` string or list into a string list."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, str)]
    return []


class FlowValue(BaseModel):
    """One `IFlowValue` binding: `constant`, `ref`, or `template` only."""

    model_config = ConfigDict(extra="allow")

    type: str
    content: Any = None


class IRNode(BaseModel):
    """A single node in the flat DAG."""

    model_config = ConfigDict(extra="allow")

    id: str
    type: str
    config: dict[str, Any] = Field(default_factory=dict)
    output_schema: dict[str, Any] | None = None
    ui: dict[str, Any] | None = None

    def display_name(self) -> str:
        """Return Chinese-friendly node title for reports and events."""
        raw = self.config.get("title")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
        return self.id


class IREdge(BaseModel):
    """A directed edge; linear MVP nodes use default (handle-less) ports."""

    model_config = ConfigDict(extra="allow")

    id: str
    source: str
    target: str
    source_handle: str | None = None


class WorkflowIR(BaseModel):
    """Top-level flat-DAG workflow intermediate representation."""

    model_config = ConfigDict(extra="allow")

    schema_version: str = "1.0"
    workflow_id: str
    title: str = ""
    description: str = ""
    input_schema: dict[str, Any] = Field(default_factory=dict)
    output_schema: dict[str, Any] = Field(default_factory=dict)
    nodes: list[IRNode] = Field(default_factory=list)
    edges: list[IREdge] = Field(default_factory=list)
    limits: dict[str, Any] = Field(default_factory=dict)
    ui: dict[str, Any] = Field(default_factory=dict)


class ValidationIssue(BaseModel):
    """One structured validation finding with Chinese business guidance."""

    code: str
    severity: str = "error"
    node_id: str | None = None
    field_path: str | None = None
    message_zh: str
    suggestion_zh: str = ""


class ValidationReport(BaseModel):
    """Aggregated validation result."""

    valid: bool
    issues: list[ValidationIssue] = Field(default_factory=list)


class WorkflowIRValidationError(ValueError):
    """Raised when compiling an IR that failed validation."""

    def __init__(self, report: ValidationReport) -> None:
        """Initialize with the structured report attached."""
        self.report = report
        summary = "; ".join(item.message_zh for item in report.issues[:5])
        super().__init__(f"工作流定义校验未通过:{summary}")
