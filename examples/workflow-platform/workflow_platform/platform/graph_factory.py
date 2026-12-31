"""Agent graph assembly and caching for DeepAgents specifications."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from deepagents import create_deep_agent
from deepagents.backends import CompositeBackend, StateBackend, StoreBackend
from deepagents.middleware.loop_guard import create_model_call_limit_middleware, create_tool_call_limit_middleware
from deepagents.middleware.memory import MemoryMiddleware
from deepagents.middleware.no_progress import NoProgressMiddleware
from deepagents.middleware.scene_memory import SceneMemoryMiddleware
from deepagents.middleware.subagents import SubAgentMiddleware
from langchain.agents.middleware import TodoListMiddleware
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.tools import BaseTool
from pydantic import BaseModel

from workflow_platform.cross_track.guards import BudgetGuardMiddleware
from workflow_platform.platform.delegation import DEFAULT_MAX_DEPTH, check_subagent_topology
from workflow_platform.platform.memory_usage_mw import MemoryUsageReporterMiddleware
from workflow_platform.platform.model_gateway_settings import load_runtime_gateway_config
from workflow_platform.platform.model_resolver import get_runtime_gateway_config, resolve_chat_model
from workflow_platform.platform.spec import AgentSpec, SubAgentSpec, spec_sha256, validate_agent_spec
from workflow_platform.platform.store_paths import NS_SKILLS, skill_virtual_source, user_mem_namespace
from workflow_platform.platform.tool_store import get_tool_store

if TYPE_CHECKING:
    from langgraph.graph.state import CompiledStateGraph
    from langgraph.store.base import BaseStore

    from workflow_platform.cross_track.guards import RunTrackerRegistry
    from workflow_platform.platform.bootstrap import AgentPlatformContext
    from workflow_platform.platform.spec import SkillBinding, ToolBinding

_GENERAL_PURPOSE_NAME = "general-purpose"
_MIN_PIN_VERSION = 1


def build_composite_backend(*, store: BaseStore, skill_store_backend: StoreBackend, user_mem_backend: StoreBackend) -> CompositeBackend:
    """Build the `CompositeBackend` routing only `/skills/` and `/memories/` to shared Store."""
    _ = store
    return CompositeBackend(
        default=StateBackend(),
        routes={
            "/skills/": skill_store_backend,
            "/memories/": user_mem_backend,
        },
    )


def _skill_sources(skills: list[SkillBinding]) -> list[str] | None:
    sources = [skill_virtual_source(s.skill_id, s.skill_version) for s in skills]
    return sources or None


def _interrupt_dict(raw: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(raw, dict) or not raw:
        return {}
    return {k: (v.model_dump(mode="json") if isinstance(v, BaseModel) else v) for k, v in raw.items()}


def _interrupt_map(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    result = _interrupt_dict(raw)
    return result or None


def _member_skill_sources(member: SubAgentSpec, base: AgentSpec | None) -> list[str]:
    if base is not None:
        return _skill_sources(list(base.skills)) or []
    if member.skills is None:
        return []
    return _skill_sources(list(member.skills)) or []


def _model_limits(
    run_limit: int,
    tool_limit: int,
    no_progress: int,
    registry: RunTrackerRegistry,
) -> list[Any]:
    items: list[Any] = [
        create_model_call_limit_middleware(run_limit=run_limit, exit_behavior="end"),
        create_tool_call_limit_middleware(run_limit=tool_limit),
    ]
    if no_progress > 0:
        items.append(NoProgressMiddleware(threshold=no_progress))
    items.append(BudgetGuardMiddleware(registry=registry, reservation_tokens=20.0))
    return items


class AgentGraphFactory:
    """Builds and caches DeepAgents graphs for validated `AgentSpec` objects."""

    def __init__(self, ctx: AgentPlatformContext) -> None:
        """Bind the shared platform context (store, checkpointer, memory, budget registry)."""
        self.ctx = ctx
        self._cache: dict[str, CompiledStateGraph] = {}

    def clear_cache(self) -> None:
        """Drop compiled graphs so gateway config changes take effect on the next run."""
        self._cache.clear()

    async def _build_tools(self, bindings: list[ToolBinding]) -> list[BaseTool]:
        tool_store = get_tool_store(self.ctx)
        tools: list[BaseTool] = []
        for binding in bindings:
            built = await tool_store.build_tool(tool_id=binding.tool_id, version=binding.tool_version)
            if not isinstance(built, BaseTool):
                msg = f"工具装配未返回有效工具实例: {binding.tool_id}"
                raise TypeError(msg)
            tools.append(built)
        return tools

    def _main_middleware(self, spec: AgentSpec, composite_backend: CompositeBackend) -> list[Any]:
        registry = self.ctx.budget_registry
        middleware: list[Any] = [TodoListMiddleware()]
        if spec.memory_enabled:
            middleware.append(
                MemoryMiddleware(
                    backend=composite_backend,
                    sources=list(spec.memory_files) or ["/memories/AGENTS.md"],
                    max_lines=spec.memory_injection_max_lines,
                    max_bytes=spec.memory_injection_max_bytes,
                    add_cache_control=True,
                )
            )
        middleware.extend(_model_limits(spec.model_call_run_limit, spec.tool_call_run_limit, spec.no_progress_threshold, registry))
        middleware.append(
            MemoryUsageReporterMiddleware(
                budget_registry=registry,
                model_call_run_limit=spec.model_call_run_limit,
                tool_call_run_limit=spec.tool_call_run_limit,
            )
        )
        if spec.scene_memory.enabled:
            middleware.append(self._scene_middleware(spec))
        return middleware

    def _scene_middleware(self, spec: AgentSpec) -> SceneMemoryMiddleware:
        sm = spec.scene_memory
        return SceneMemoryMiddleware(
            store=self.ctx.scene_memory_store,
            backend=self.ctx.scene_memory_store.backend,
            agent_id=spec.agent_id,
            default_scene_id=spec.agent_id,
            suspect_failure_threshold=sm.suspect_failure_threshold,
            stale_after_runs=sm.stale_after_runs,
            playbook_format=sm.playbook_format,
            enable_distill=False,
            enable_playbook=sm.enable_playbook,
        )

    def _model_for(self, model_name: str) -> BaseChatModel:
        factory = self.ctx.extras.get("chat_model_factory")
        if not callable(factory):
            return resolve_chat_model(model_name)

        def _factory(name: str) -> BaseChatModel | None:
            value = factory(name)
            return value if isinstance(value, BaseChatModel) else None

        return resolve_chat_model(model_name, model_factory=_factory)

    async def _referenced_spec(self, agent_id: str, version: int | None) -> AgentSpec:
        """Load the immutable pinned version spec (never draft, never latest)."""
        if isinstance(version, bool) or not isinstance(version, int) or version < _MIN_PIN_VERSION:
            msg = f"引用成员 {agent_id} 必须指定固定的正整数版本 ref_agent_version"
            raise ValueError(msg)
        if self.ctx.relational is None:
            msg = f"无法读取引用成员 {agent_id} 的版本配置: 关系存储未初始化"
            raise ValueError(msg)
        row = await self.ctx.relational.get_agent_version(agent_id, version)
        if row is None or not isinstance(row.get("spec"), dict):
            msg = f"引用成员 {agent_id} 的固定版本 v{version} 不存在或未发布"
            raise ValueError(msg)
        return validate_agent_spec(row["spec"])

    def _member_identity(self, member: SubAgentSpec, base: AgentSpec | None) -> tuple[str, str, str]:
        """Resolve `(name, description, system_prompt)` with stable routing names.

        Reference members use `alias_name` or `ref_agent_id` as the runtime `name`
        (so the model `task` `subagent_type` argument is a stable identifier rather
        than a localized title), and description from the frozen `base.description`
        or `base.title`. Inline members use `alias_name or name` for runtime routing.
        """
        if base is not None and member.ref_agent_id:
            name = member.alias_name or member.ref_agent_id
            desc = member.description or base.description or base.title or name
            return name, desc, member.system_prompt or base.system_prompt or desc
        name = member.alias_name or member.name or "subagent"
        desc = member.description or name
        return name, desc, member.system_prompt or desc

    async def _member_tools(self, member: SubAgentSpec, base: AgentSpec | None, main_tools: list[BaseTool]) -> list[BaseTool]:
        """Build the member tool whitelist without defaulting to the full tool catalog.

        Inline members with explicit `member.tools` (including `[]`) build exactly
        those pinned tools; `member.tools is None` inherits a copy of the supervisor
        whitelist (`main_tools`). Reference members use the frozen `base.tools` pin
        list when non-empty and otherwise fall back to a copy of `main_tools`.
        """
        if base is not None:
            return await self._build_tools(list(base.tools)) if base.tools else list(main_tools)
        if member.tools is not None:
            return await self._build_tools(list(member.tools))
        return list(main_tools)

    def _member_model(self, member: SubAgentSpec, base: AgentSpec | None, main_model: BaseChatModel) -> BaseChatModel:
        override = member.model or (base.model if base is not None else None)
        return self._model_for(override) if override else main_model

    def _member_middleware(
        self,
        member: SubAgentSpec,
        base: AgentSpec | None,
        spec: AgentSpec,
    ) -> list[Any]:
        """Member guardrails (limits, no-progress, shared budget guard); no personal memory MW.

        Limit priority: explicit member limit -> frozen `base` limit (for reference
        members) -> supervisor limit. `BudgetGuardMiddleware` shares `ctx.budget_registry`
        so supervisor and subagents merge token/cost usage into one run budget.
        """
        model_limit = (
            member.model_call_run_limit
            if member.model_call_run_limit is not None
            else (base.model_call_run_limit if base else spec.model_call_run_limit)
        )
        tool_limit = (
            member.tool_call_run_limit if member.tool_call_run_limit is not None else (base.tool_call_run_limit if base else spec.tool_call_run_limit)
        )
        np_default = base.no_progress_threshold if base else spec.no_progress_threshold
        no_progress = member.no_progress_threshold if member.no_progress_threshold is not None else np_default
        return _model_limits(model_limit, tool_limit, no_progress, self.ctx.budget_registry)

    async def _nested_subagent_middleware(
        self,
        base: AgentSpec,
        member: SubAgentSpec,
        spec: AgentSpec,
        member_model: BaseChatModel,
        main_tools: list[BaseTool],
        *,
        depth: int,
        ref_stack: tuple[str, ...],
    ) -> SubAgentMiddleware:
        """Build a controlled nested `SubAgentMiddleware` for B's pinned `subagents`.

        `SubAgentMiddleware` is constructed directly (not via `create_deep_agent`), so the
        kernel never auto-injects an unguarded default `general-purpose`: B's `task` tool
        whitelist is strictly B's own nested members, each carrying its own guardrail
        middleware (including `BudgetGuardMiddleware` on the shared registry).
        """
        nested_specs: list[dict[str, Any]] = []
        child_stack = (*ref_stack, member.ref_agent_id or "")
        for child in base.subagents:
            if child.ref_agent_id and child.ref_agent_id in child_stack:
                msg = f"子代理委派拓扑校验未通过: 检测到循环引用 {child.ref_agent_id}"
                raise ValueError(msg)
            nested_specs.append(await self._member_spec(child, spec, member_model, main_tools, depth=depth + 1, ref_stack=child_stack))
        return SubAgentMiddleware(backend=StateBackend(), subagents=cast("Any", nested_specs))

    async def _member_spec(
        self,
        member: SubAgentSpec,
        spec: AgentSpec,
        main_model: BaseChatModel,
        main_tools: list[BaseTool],
        *,
        depth: int = 1,
        ref_stack: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """Assemble one explicit isolated subagent dict from inline or frozen pinned spec.

        Explicit keys always present: `name`, `description`, `system_prompt`, `tools`,
        `model`, `interrupt_on`, `skills` (pinned skill virtual dirs or `[]`), `mode`
        (`"isolated"`), and `middleware`. Personal `MemoryMiddleware` is never attached.
        Reference members with pinned nested `subagents` additionally receive a
        controlled `SubAgentMiddleware` so B can delegate to C at runtime.
        """
        if depth > DEFAULT_MAX_DEPTH:
            msg = f"子代理委派嵌套深度超过上限 {DEFAULT_MAX_DEPTH}: 成员 {member.alias_name or member.name or member.ref_agent_id}"
            raise ValueError(msg)
        base = await self._referenced_spec(member.ref_agent_id, member.ref_agent_version) if member.ref_agent_id else None
        name, desc, prompt = self._member_identity(member, base)
        raw_interrupt = member.interrupt_on if member.interrupt_on is not None else (base.interrupt_on if base else {})
        member_model = self._member_model(member, base, main_model)
        middleware = self._member_middleware(member, base, spec)
        if base is not None and base.subagents:
            middleware.append(await self._nested_subagent_middleware(base, member, spec, member_model, main_tools, depth=depth, ref_stack=ref_stack))
        return {
            "name": name,
            "description": desc,
            "system_prompt": prompt,
            "tools": await self._member_tools(member, base, main_tools),
            "model": member_model,
            "interrupt_on": _interrupt_dict(raw_interrupt),
            "skills": _member_skill_sources(member, base),
            "mode": "isolated",
            "middleware": middleware,
        }

    def _general_purpose_spec(self, spec: AgentSpec, main_model: BaseChatModel, main_tools: list[BaseTool]) -> dict[str, Any]:
        """Controlled `general-purpose` override replacing the kernel unguarded default."""
        return {
            "name": _GENERAL_PURPOSE_NAME,
            "description": "通用受控子代理, 仅使用主管工具白名单与相同预算护栏执行受限子任务。",
            "system_prompt": "你是受控通用子代理, 请使用受限工具完成任务并返回简洁结论。",
            "tools": list(main_tools),
            "model": main_model,
            "interrupt_on": _interrupt_dict(spec.interrupt_on),
            "skills": [],
            "mode": "isolated",
            "middleware": _model_limits(spec.model_call_run_limit, spec.tool_call_run_limit, spec.no_progress_threshold, self.ctx.budget_registry),
        }

    async def _subagents(
        self,
        spec: AgentSpec,
        model: BaseChatModel,
        tools: list[BaseTool],
    ) -> list[dict[str, Any]]:
        """Always return business members plus exactly one guarded `general-purpose`."""
        items = [await self._member_spec(m, spec, model, tools) for m in (spec.subagents or [])]
        items.append(self._general_purpose_spec(spec, model, tools))
        return items

    async def _check_topology_or_raise(self, spec: AgentSpec) -> None:
        if not spec.subagents:
            return
        # Runtime compilation follows immutable pinned snapshots even if a pinned
        # reference version later became offline/deprecated (pin never drifts).
        topo_issues = await check_subagent_topology(self.ctx, spec, include_inactive=True)
        if topo_issues:
            detail = "; ".join(f"{item['field']}: {item['message_zh']}" for item in topo_issues[:5])
            msg = f"子代理委派拓扑校验未通过: {detail}"
            raise ValueError(msg)

    async def get_graph(self, spec: AgentSpec, *, cache_key: str | None = None) -> CompiledStateGraph:
        """Return cached or newly compiled `create_deep_agent` graph for `spec`."""
        before_gateway = get_runtime_gateway_config()
        await load_runtime_gateway_config(self.ctx)
        if get_runtime_gateway_config() != before_gateway:
            self._cache.clear()
        validated = validate_agent_spec(spec)
        key = cache_key or spec_sha256(validated)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        await self._check_topology_or_raise(validated)
        model = self._model_for(validated.model)
        skill_backend = StoreBackend(store=self.ctx.store, namespace=lambda _rt: NS_SKILLS)
        user_mem_backend = StoreBackend(store=self.ctx.store, namespace=user_mem_namespace)
        composite_backend = build_composite_backend(
            store=self.ctx.store,
            skill_store_backend=skill_backend,
            user_mem_backend=user_mem_backend,
        )
        tools = await self._build_tools(validated.tools)
        subagents = await self._subagents(validated, model, tools)
        compiled = create_deep_agent(
            model=model,
            tools=tools,
            system_prompt=validated.system_prompt,
            middleware=self._main_middleware(validated, composite_backend),
            subagents=cast("Any", subagents),
            skills=_skill_sources(validated.skills),
            backend=composite_backend,
            interrupt_on=cast("Any", _interrupt_map(validated.model_dump(mode="json").get("interrupt_on"))),
            store=self.ctx.store,
            checkpointer=self.ctx.checkpointer,
            name=validated.agent_id,
        )
        self._cache[key] = compiled
        return compiled
