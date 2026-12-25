"""`CallLimitConfig` validation and middleware construction."""

import pytest
from langchain.agents.middleware import ModelCallLimitMiddleware, ToolCallLimitMiddleware

from workflow_platform.limits import CallLimitConfig


def test_defaults_build_end_behavior_model_limit() -> None:
    model_mw, tool_mw = CallLimitConfig(model_run_limit=3, tool_run_limit=5).to_middleware()
    assert isinstance(model_mw, ModelCallLimitMiddleware)
    assert isinstance(tool_mw, ToolCallLimitMiddleware)
    assert model_mw.run_limit == 3
    assert model_mw.exit_behavior == "end"
    assert tool_mw.run_limit == 5
    assert tool_mw.exit_behavior == "error"


def test_model_exit_behavior_error_is_passed_through() -> None:
    model_mw, tool_mw = CallLimitConfig(
        model_run_limit=2,
        tool_run_limit=2,
        model_exit_behavior="error",
    ).to_middleware()
    assert model_mw.exit_behavior == "error"
    assert tool_mw.exit_behavior == "error"


@pytest.mark.parametrize("bad", [0, -1, None, "3", 1.5, True])
def test_rejects_non_positive_or_non_integer_limits(bad: object) -> None:
    with pytest.raises(ValueError, match="model_run_limit"):
        CallLimitConfig(model_run_limit=bad, tool_run_limit=1)
    with pytest.raises(ValueError, match="tool_run_limit"):
        CallLimitConfig(model_run_limit=1, tool_run_limit=bad)


@pytest.mark.parametrize("bad", ["continue", "explode", ""])
def test_rejects_unsafe_exit_behavior(bad: str) -> None:
    with pytest.raises(ValueError, match="continue"):
        CallLimitConfig(model_run_limit=1, tool_run_limit=1, model_exit_behavior=bad)
