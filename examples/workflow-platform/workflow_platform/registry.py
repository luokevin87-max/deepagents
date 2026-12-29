"""Pre-registered agent templates and business tools for the platform."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from langchain_core.language_models import BaseChatModel
    from langchain_core.tools import BaseTool

RunnerFn = Callable[[Mapping[str, Any]], Mapping[str, Any] | Awaitable[Mapping[str, Any]]]


def runner_accepts_playbook(runner: Callable[..., object]) -> bool:
    """Return True when `runner` explicitly declares a `playbook_context` parameter."""
    try:
        params = inspect.signature(runner).parameters
    except (TypeError, ValueError):
        return False
    param = params.get("playbook_context")
    return param is not None and param.kind in (param.KEYWORD_ONLY, param.POSITIONAL_OR_KEYWORD)


@dataclass(frozen=True)
class AgentTemplate:
    """Pre-reviewed agent template selectable by `agent` nodes via `agent_ref`."""

    agent_ref: str
    title: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    runner: RunnerFn
    timeout_seconds: float = 120.0
    model: BaseChatModel | None = None
    tools: tuple[BaseTool, ...] = ()

    async def run(self, inputs: Mapping[str, Any], *, playbook_context: str | None = None) -> dict[str, Any]:
        """Execute template runner, optionally passing `playbook_context` when supported.

        `playbook_context` is forwarded only when `runner` explicitly declares
        that parameter; ordinary fixture runners are called with `inputs` alone.
        """
        result: object
        if playbook_context is not None and runner_accepts_playbook(self.runner):
            runner_call = cast("Callable[..., object]", self.runner)
            result = runner_call(dict(inputs), playbook_context=playbook_context)
        else:
            result = self.runner(dict(inputs))
        if inspect.isawaitable(result):
            result = await result
        if not isinstance(result, Mapping):
            msg = f"AI 助手「{self.title}」返回格式不是对象(dict),无法写入输出变量"
            raise TypeError(msg)
        return dict(result)


@dataclass(frozen=True)
class ToolDefinition:
    """Whitelist-registered business tool definition."""

    tool_id: str
    title: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    runner: RunnerFn
    version: str = "1.0.0"
    side_effect: str = "read"
    timeout_seconds: float = 30.0
    extra: dict[str, Any] = field(default_factory=dict)

    async def run(self, inputs: Mapping[str, Any]) -> dict[str, Any]:
        """Execute registered tool handler and require a dict result."""
        result = self.runner(dict(inputs))
        if inspect.isawaitable(result):
            result = await result
        if not isinstance(result, Mapping):
            msg = f"工具「{self.title}」返回格式不是对象(dict)"
            raise TypeError(msg)
        return dict(result)

    @classmethod
    def from_base_tool(
        cls,
        tool: BaseTool,
        *,
        title: str,
        input_schema: dict[str, Any],
        output_schema: dict[str, Any],
        side_effect: str = "read",
        version: str = "1.0.0",
        timeout_seconds: float = 30.0,
    ) -> ToolDefinition:
        """Wrap a LangChain `BaseTool` into a whitelisted tool definition."""

        async def _invoke(args: Mapping[str, Any]) -> Mapping[str, Any]:
            raw = await tool.ainvoke(dict(args))
            return raw if isinstance(raw, Mapping) else {"result": raw}

        return cls(
            tool_id=tool.name,
            title=title,
            input_schema=input_schema,
            output_schema=output_schema,
            runner=_invoke,
            version=version,
            side_effect=side_effect,
            timeout_seconds=timeout_seconds,
        )


class AgentRegistry:
    """In-process registry of approved agent templates."""

    def __init__(self, templates: list[AgentTemplate] | None = None) -> None:
        """Index templates by `agent_ref`."""
        self._items: dict[str, AgentTemplate] = {t.agent_ref: t for t in (templates or [])}

    def register(self, template: AgentTemplate) -> None:
        """Add or replace one agent template."""
        self._items[template.agent_ref] = template

    def get(self, agent_ref: str) -> AgentTemplate | None:
        """Look up a template by `agent_ref`."""
        return self._items.get(agent_ref)

    def names(self) -> set[str]:
        """Return registered `agent_ref` identifiers."""
        return set(self._items)

    def catalog(self) -> list[dict[str, Any]]:
        """Return JSON-safe catalog for frontend dropdowns."""
        return [
            {
                "agent_ref": t.agent_ref,
                "title": t.title,
                "input_schema": t.input_schema,
                "output_schema": t.output_schema,
                "timeout_seconds": t.timeout_seconds,
                "model_driven": t.model is not None,
            }
            for t in self._items.values()
        ]


class ToolRegistry:
    """In-process whitelist registry of approved business tools."""

    def __init__(self, tools: list[ToolDefinition] | None = None) -> None:
        """Index tool definitions by `tool_id`."""
        self._items: dict[str, ToolDefinition] = {t.tool_id: t for t in (tools or [])}

    def register(self, definition: ToolDefinition) -> None:
        """Add or replace one tool definition."""
        self._items[definition.tool_id] = definition

    def get(self, tool_id: str) -> ToolDefinition | None:
        """Look up a tool definition by `tool_id`."""
        return self._items.get(tool_id)

    def names(self) -> set[str]:
        """Return registered `tool_id` identifiers."""
        return set(self._items)

    def catalog(self) -> list[dict[str, Any]]:
        """Return JSON-safe catalog for frontend forms."""
        return [
            {
                "tool_id": t.tool_id,
                "version": t.version,
                "title": t.title,
                "input_schema": t.input_schema,
                "output_schema": t.output_schema,
                "side_effect": t.side_effect,
                "timeout_seconds": t.timeout_seconds,
            }
            for t in self._items.values()
        ]


def _run_invoice_extractor(inputs: Mapping[str, Any]) -> dict[str, Any]:
    """Deterministic offline fixture for the invoice extraction template."""
    raw_amount = inputs.get("amount", 0)
    amount = float(raw_amount) if isinstance(raw_amount, (int, float, str)) else 0.0
    if amount.is_integer():
        amount_value: int | float = int(amount)
    else:
        amount_value = amount
    invoice_no = str(inputs.get("invoice_no") or "INV-DEMO-001")
    seller = str(inputs.get("seller") or "示例供应商")
    return {
        "invoice_no": invoice_no,
        "amount": amount_value,
        "seller": seller,
        "category": "办公费用",
    }


_HIGH_RISK_AMOUNT_THRESHOLD = 50000


def _run_invoice_verify(inputs: Mapping[str, Any]) -> dict[str, Any]:
    """Deterministic offline fixture for the invoice verification tool."""
    invoice_no = str(inputs.get("invoice_no") or "")
    amount = inputs.get("amount", 0)
    numeric_amount = float(amount) if isinstance(amount, (int, float)) else 0.0
    verified = bool(invoice_no) and not invoice_no.startswith("INVALID")
    return {
        "invoice_no": invoice_no,
        "verified": verified,
        "risk_level": "low" if verified and numeric_amount < _HIGH_RISK_AMOUNT_THRESHOLD else "high",
    }


def default_agent_registry() -> AgentRegistry:
    """Build the default pre-registered agent templates (offline-friendly)."""
    return AgentRegistry(
        [
            AgentTemplate(
                agent_ref="invoice_extractor",
                title="发票要素提取员",
                input_schema={
                    "type": "object",
                    "properties": {
                        "invoice_no": {"type": "string", "title": "发票号码"},
                        "amount": {"type": "number", "title": "发票金额"},
                        "seller": {"type": "string", "title": "销售方"},
                    },
                    "required": ["invoice_no", "amount"],
                },
                output_schema={
                    "type": "object",
                    "properties": {
                        "invoice_no": {"type": "string", "title": "发票号码"},
                        "amount": {"type": "number", "title": "发票金额"},
                        "seller": {"type": "string", "title": "销售方"},
                        "category": {"type": "string", "title": "费用类别"},
                    },
                },
                runner=_run_invoice_extractor,
            )
        ]
    )


class ApproverRoleRegistry:
    """In-process registry mapping `approver_role` codes to eligible approvers."""

    def __init__(self, roles: Mapping[str, list[str]] | None = None) -> None:
        """Index role codes to their non-empty approver user id lists."""
        self._roles: dict[str, list[str]] = {code: list(users) for code, users in (roles or {}).items()}

    def approvers_for(self, role: str) -> list[str]:
        """Return eligible approver ids for a role (empty when unknown)."""
        return list(self._roles.get(role, []))

    def roles(self) -> set[str]:
        """Return configured role codes."""
        return set(self._roles)

    def catalog(self) -> list[dict[str, Any]]:
        """Return JSON-safe role catalog for dropdowns and registries API."""
        labels = {"finance_lead": "财务主管", "dept_manager": "部门经理", "general_manager": "总经理"}
        return [{"approver_role": code, "label": labels.get(code, code), "approvers": list(users)} for code, users in sorted(self._roles.items())]


def default_approver_registry() -> ApproverRoleRegistry:
    """Build default approver role registry with pre-assigned business users."""
    return ApproverRoleRegistry(
        {
            "finance_lead": ["user_finance_zhang", "user_finance_wang"],
            "dept_manager": ["user_dept_li"],
            "general_manager": ["user_gm_chen"],
        }
    )


def default_tool_registry() -> ToolRegistry:
    """Build the default whitelist tool registry (offline-friendly)."""
    return ToolRegistry(
        [
            ToolDefinition(
                tool_id="invoice_verify",
                title="发票真伪查验",
                input_schema={
                    "type": "object",
                    "properties": {
                        "invoice_no": {"type": "string", "title": "发票号码"},
                        "amount": {"type": "number", "title": "发票金额"},
                    },
                    "required": ["invoice_no"],
                },
                output_schema={
                    "type": "object",
                    "properties": {
                        "invoice_no": {"type": "string"},
                        "verified": {"type": "boolean", "title": "查验通过"},
                        "risk_level": {"type": "string", "title": "风险等级"},
                    },
                },
                runner=_run_invoice_verify,
            )
        ]
    )
