"""Uvicorn app factory for Ticket 21 cross-track headless E2E (deterministic fake models)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Self

if TYPE_CHECKING:
    from fastapi import FastAPI

from fastapi import Request  # noqa: TC002 - FastAPI resolves Request route annotations at runtime
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, SystemMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool

from workflow_platform.server import PlatformSettings, create_app

ASSET_NAME = "e2e_dyn_cross_track"
STATE: dict[str, Any] = {"work_calls": 0, "write_calls": 0, "system_prompts": []}


def _usage(content: str = "", tool_calls: list[dict[str, Any]] | None = None, tokens: int = 36) -> AIMessage:
    return AIMessage(
        content=content,
        tool_calls=tool_calls or [],
        usage_metadata={"input_tokens": tokens - 10, "output_tokens": 10, "total_tokens": tokens},
        response_metadata={"model_name": "e2e-fake-model"},
    )


class _FnModel(BaseChatModel):
    fn: object = None

    def __init__(self, fn) -> None:
        super().__init__(fn=fn)

    @property
    def _llm_type(self) -> str:
        return "e2e-cross-track-fn"

    def bind_tools(self, tools: object, **kwargs: object) -> Self:
        del tools, kwargs
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs: object) -> ChatResult:
        del stop, run_manager, kwargs
        return ChatResult(generations=[ChatGeneration(message=self.fn(list(messages)))])


def _system_text(messages: list) -> str:
    return "\n".join(str(m.content) for m in messages if isinstance(m, SystemMessage))


def _child_reply(messages: list) -> AIMessage:
    STATE["system_prompts"] = [*STATE["system_prompts"][-39:], _system_text(messages)]
    human_text = "\n".join(str(m.content) for m in messages if m.type == "human")
    names = [str(m.name) for m in messages if m.type == "tool"]
    if "起草要素整理" in human_text:
        if "work" not in names:
            return _usage(tool_calls=[{"name": "work", "args": {"q": "e2e-facts"}, "id": "e2e_work_1"}])
        return _usage("draft phase completed", tokens=30)
    if "sensitive_write" not in names:
        return _usage(tool_calls=[{"name": "sensitive_write", "args": {"path": "e2e/out.txt"}, "id": "e2e_sens_1"}], tokens=44)
    return _usage("exec phase completed", tokens=36)


def _draft_script() -> str:
    return (
        f'const meta = {{ name: "{ASSET_NAME}", description: "E2E cross-track", phases: ["起草", "执行"] }};\n'
        'phase("起草");\n'
        'const a = await task({ description: "起草要素整理", subagentType: "analyst" });\n'
        'phase("执行");\n'
        'const b = await task({ description: "执行敏感写入", subagentType: "analyst" });\n'
        "return { a, b };\n"
    )


def _fake_draft_model(_system_prompt: str, _user_prompt: str) -> str:
    return f"```javascript\n{_draft_script()}```"


def _register_test_support(app: FastAPI) -> None:
    @app.post("/e2e/test-support/seed-playbook")
    async def seed_playbook(request: Request) -> dict[str, bool]:
        body = await request.json()
        scene_id = str(body["scene_id"])
        marker = str(body["marker"])
        await app.state.memory_bridge.store.aconsolidate(
            scene_id,
            playbook_format="sections",
            distiller=lambda _payload: {"steps": [marker]},
        )
        return {"ok": True}

    @app.get("/e2e/test-support/observations")
    async def observations() -> dict[str, Any]:
        return {
            "work_calls": STATE["work_calls"],
            "write_calls": STATE["write_calls"],
            "system_prompts": list(STATE["system_prompts"]),
        }


def build_app() -> FastAPI:
    @tool
    def work(q: str) -> str:
        """Read-only lookup used by E2E analyst phase 1."""
        STATE["work_calls"] += 1
        return f"lookup:{q}"

    @tool
    def sensitive_write(path: str) -> str:
        """Write action requiring HITL approval in E2E phase 2."""
        STATE["write_calls"] += 1
        return f"wrote:{path}"

    subagents = [
        {
            "name": "analyst",
            "description": "E2E analyst subagent",
            "model": _FnModel(_child_reply),
            "tools": [work, sensitive_write],
            "interrupt_on": {"sensitive_write": True},
        }
    ]
    app = create_app(
        PlatformSettings(),
        subagents=subagents,
        draft_model=_fake_draft_model,
        model_call_run_limit=8,
        tool_call_run_limit=8,
        no_progress_threshold=4,
    )
    _register_test_support(app)
    return app
