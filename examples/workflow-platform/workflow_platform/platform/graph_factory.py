"""Agent graph assembly and caching for DeepAgents specifications."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from deepagents import create_deep_agent
from deepagents.backends import CompositeBackend, StateBackend, StoreBackend
from deepagents.middleware.loop_guard import create_model_call_limit_middleware, create_tool_call_limit_middleware
from deepagents.middleware.memory import MemoryMiddleware
from deepagents.middleware.no_progress import NoProgressMiddleware
from deepagents.middleware.scene_memory import SceneMemoryMiddleware
from langchain.agents.middleware import TodoListMiddleware
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.tools import BaseTool

from workflow_platform.cross_track.guards import BudgetGuardMiddleware
from workflow_platform.platform.memory_usage_mw import MemoryUsageReporterMiddleware
from workflow_platform.platform.model_resolver import resolve_chat_model
from workflow_platform.platform.spec import AgentSpec, SubAgentSpec, spec_sha256, validate_agent_spec
from workflow_platform.platform.store_paths import NS_SKILLS, skill_virtual_source, user_mem_namespace
from workflow_platform.platform.tool_store import get_tool_store

if TYPE_CHECKING:
    from langgraph.graph.state import CompiledStateGraph
    from langgraph.store.base import BaseStore

    from workflow_platform.cross_track.guards import RunTrackerRegistry
    from workflow_platform.platform.bootstrap import AgentPlatformContext
    from workflow_platform.platform.spec import SkillBinding, ToolBinding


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


def _interrupt_map(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or not raw:
        return None
    return dict(raw)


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

    async def _member_fields(
        self,
        member: SubAgentSpec,
    ) -> tuple[str, str, str, str, list[ToolBinding], list[SkillBinding], tuple[int, int, int], dict[str, Any] | None]:
        base: AgentSpec | None = await self._referenced_spec(member.ref_agent_id, member.ref_agent_version) if member.ref_agent_id else None
        name = member.alias_name or member.name or (base.agent_id if base else "subagent")
        desc = member.description or (base.description or base.title if base else f"子代理 {name}")
        prompt = member.system_prompt or (base.system_prompt if base else desc)
        model_name = member.model or (base.model if base else "")
        bindings = member.tools or (base.tools if base else []) or []
        skills = member.skills or (base.skills if base else []) or []
        limits = (
            member.model_call_run_limit or (base.model_call_run_limit if base else 10) or 10,
            member.tool_call_run_limit or (base.tool_call_run_limit if base else 20) or 20,
            member.no_progress_threshold if member.no_progress_threshold is not None else (base.no_progress_threshold if base else 3),
        )
        interrupt_raw = member.interrupt_on if member.interrupt_on is not None else (base.interrupt_on if base else {})
        interrupt_dict = {k: (v if isinstance(v, bool) else v.model_dump(mode="json")) for k, v in (interrupt_raw or {}).items()}
        return name, desc, prompt, model_name, list(bindings), list(skills), limits, interrupt_dict or None

    async def _member_spec(
        self,
        member: SubAgentSpec,
        main_model: BaseChatModel,
        main_tools: list[BaseTool],
    ) -> dict[str, Any]:
        name, desc, prompt, model_name, bindings, skills, limits, interrupt_on = await self._member_fields(member)
        tools = await self._build_tools(bindings) if bindings else list(main_tools)
        payload: dict[str, Any] = {
            "name": name,
            "description": desc,
            "system_prompt": prompt,
            "tools": tools,
            "model": self._model_for(model_name) if model_name else main_model,
            "mode": "isolated",
            "middleware": _model_limits(limits[0], limits[1], limits[2], self.ctx.budget_registry),
        }
        skill_sources = _skill_sources(skills)
        if skill_sources:
            payload["skills"] = skill_sources
        if interrupt_on:
            payload["interrupt_on"] = interrupt_on
        return payload

    async def _referenced_spec(self, agent_id: str, version: int | None) -> AgentSpec:
        if self.ctx.relational is None:
            msg = f"无法读取引用成员 {agent_id} 的版本配置: 关系存储未初始化"
            raise ValueError(msg)
        row = (
            await self.ctx.relational.get_agent_version(agent_id, version)
            if version is not None
            else await self.ctx.relational.get_latest_agent_version(agent_id)
        )
        if row is None or not isinstance(row.get("spec"), dict):
            msg = f"引用成员 {agent_id} 的版本 {version or '最新'} 不存在或未发布"
            raise ValueError(msg)
        return validate_agent_spec(row["spec"])

    async def _subagents(
        self,
        spec: AgentSpec,
        model: BaseChatModel,
        tools: list[BaseTool],
    ) -> list[dict[str, Any]] | None:
        if not spec.subagents:
            return None
        items = [await self._member_spec(m, model, tools) for m in spec.subagents]
        items.append(
            {
                "name": "general-purpose",
                "description": "通用受控子代理, 仅使用主管工具白名单与相同预算护栏执行受限子任务。",
                "system_prompt": "你是受控通用子代理, 请使用受限工具完成任务并返回简洁结论。",
                "tools": list(tools),
                "model": model,
                "mode": "isolated",
                "middleware": _model_limits(
                    spec.model_call_run_limit, spec.tool_call_run_limit, spec.no_progress_threshold, self.ctx.budget_registry
                ),
            }
        )
        return items

    async def get_graph(self, spec: AgentSpec, *, cache_key: str | None = None) -> CompiledStateGraph:
        """Return cached or newly compiled `create_deep_agent` graph for `spec`."""
        validated = validate_agent_spec(spec)
        key = cache_key or spec_sha256(validated)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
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
