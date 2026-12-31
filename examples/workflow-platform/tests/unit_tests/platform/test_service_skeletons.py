"""Signature and placeholder behavior checks for frozen B1/B2 service skeletons."""

from __future__ import annotations

import inspect
from collections.abc import Mapping
from pathlib import Path

import pytest

from workflow_platform.platform.agent_registry_store import AgentRegistryStore
from workflow_platform.platform.bootstrap import AgentPlatformContext
from workflow_platform.platform.chat_service import ChatService
from workflow_platform.platform.chat_store import ChatStore
from workflow_platform.platform.memory_service import MemoryService
from workflow_platform.platform.registry_git import LocalGitRegistry
from workflow_platform.platform.skill_store import SkillStore
from workflow_platform.platform.tool_store import ToolStore


def _dummy(param: inspect.Parameter) -> object:
    if param.default is not inspect.Parameter.empty:
        return param.default
    if param.annotation in (str, "str"):
        return "sample_id"
    if param.annotation in (int, "int"):
        return 1
    if param.annotation in (bool, "bool"):
        return False
    if param.annotation in (Path, "Path"):
        return Path("/")
    return {}


async def _expect_not_implemented(method: object, instance: object) -> None:
    sig = inspect.signature(getattr(instance, method))
    kwargs = {
        name: _dummy(p) for name, p in sig.parameters.items() if p.kind not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
    }
    with pytest.raises(NotImplementedError):
        await getattr(instance, method)(**kwargs)


async def test_chat_service_frozen_stream_contract() -> None:
    ctx = None
    service = ChatService(ctx)  # type: ignore[arg-type]
    params = list(inspect.signature(service.start_run).parameters)
    assert params == ["thread_id", "input_text", "request_id", "user_id"]
    params = list(inspect.signature(service.resume_run).parameters)
    assert params == ["thread_id", "resume_decisions", "request_id", "user_id"]
    assert list(inspect.signature(service.cancel_run).parameters) == ["run_id", "user_id"]
    assert list(inspect.signature(service.get_thread_state).parameters) == ["thread_id"]

    stream = service.subscribe_run_stream("run_x", last_seq=2)
    assert not inspect.iscoroutine(stream)
    with pytest.raises(NotImplementedError, match="尚未实现"):
        await anext(stream.__aiter__())  # type: ignore[attr-defined]
    with pytest.raises(NotImplementedError):
        await service.start_run(thread_id="t", input_text="hi", request_id="r", user_id="u")
    with pytest.raises(NotImplementedError):
        await service.resume_run(thread_id="t", resume_decisions={}, request_id="r", user_id="u")
    with pytest.raises(NotImplementedError):
        await service.cancel_run("r")
    with pytest.raises(NotImplementedError):
        await service.get_thread_state("t")


async def test_empty_service_classes_have_frozen_methods(tmp_path: Path) -> None:
    service = ChatStore(None)  # type: ignore[arg-type]
    expected: dict[type, tuple[str, ...]] = {
        ChatStore: ("create_thread", "get_thread", "append_event", "claim_resume", "release_resume"),
        AgentRegistryStore: ("create_draft", "save_draft", "get_draft", "list_summaries", "insert_published_version"),
        ToolStore: ("register_version", "list_tools", "get_tool_version", "build_tool"),
        SkillStore: ("save_package", "list_packages", "get_version", "write_skill_to_store"),
        MemoryService: ("overview", "get_session", "get_user_memory", "get_scene", "revise_entry", "mark_suspect", "consolidate"),
    }
    instances = {
        ChatStore: service,
        AgentRegistryStore: AgentRegistryStore(None),  # type: ignore[arg-type]
        ToolStore: ToolStore(None),  # type: ignore[arg-type]
        SkillStore: SkillStore(None),  # type: ignore[arg-type]
        MemoryService: MemoryService(None),  # type: ignore[arg-type]
    }
    for cls, names in expected.items():
        instance = instances[cls]
        public_methods = {k for k, v in vars(cls).items() if not k.startswith("_") and inspect.iscoroutinefunction(v)}
        assert set(names) == public_methods, (cls, public_methods)
        for name in names:
            await _expect_not_implemented(name, instance)

    git = LocalGitRegistry(tmp_path / "reg", mode="local_git")
    assert git.mode == "local_git"
    params = inspect.signature(git.commit_agent_version).parameters
    assert list(params) == ["agent_id", "version", "agent_yaml", "config_yaml"]
    assert params["agent_yaml"].kind is inspect.Parameter.KEYWORD_ONLY
    await git.ensure_ready()
    sha = await git.commit_agent_version("a1", 1, agent_yaml="a", config_yaml="c")
    assert len(sha) == 40
    assert Mapping is not None and AgentPlatformContext is not None
