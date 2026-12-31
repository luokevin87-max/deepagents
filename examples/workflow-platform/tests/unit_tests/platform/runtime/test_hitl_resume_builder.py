"""Pure unit tests for `build_resume_command` validation and structure contract."""

from __future__ import annotations

import copy
from typing import Any

import pytest
from langgraph.types import Command

from workflow_platform.platform.resume_builder import ResumeValidationError, build_resume_command

_LID_A = "a" * 32
_LID_B = "b" * 32
_ALL = ["approve", "edit", "reject", "respond"]


def _interrupt(
    lid: str = _LID_A,
    count: int = 1,
    allowed: list[str] | None = None,
    *,
    include_reviews: bool = True,
) -> dict[str, Any]:
    actions = [{"name": "ops_pay", "args": {"amount": 10 * (i + 1)}} for i in range(count)]
    cfg: dict[str, Any] = {"action_requests": actions, "id": lid}
    if include_reviews:
        reviews = []
        for act in actions:
            item: dict[str, Any] = {"action_name": act["name"], "allowed_decisions": list(allowed or _ALL)}
            reviews.append(item)
        cfg["review_configs"] = reviews
    return cfg


def test_single_interrupt_two_actions_all_approve_exact_shape() -> None:
    item = _interrupt(count=2)
    cmd = build_resume_command([item], {_LID_A: [{"type": "approve"}, {"type": "approve"}]})
    assert isinstance(cmd, Command)
    assert cmd.resume == {
        _LID_A: {"decisions": [{"type": "approve"}, {"type": "approve"}]},
    }
    inner = cmd.resume[_LID_A]
    assert set(inner) == {"decisions"}
    assert isinstance(inner["decisions"], list)


def test_single_interrupt_edit_plus_reject_normalized() -> None:
    item = _interrupt(count=2)
    decisions = [
        {"type": "edit", "edited_action": {"name": "ops_pay", "args": {"amount": 999, "memo": "x"}}},
        {"type": "reject", "message": "预算不足"},
    ]
    cmd = build_resume_command([item], {_LID_A: decisions})
    assert cmd.resume == {
        _LID_A: {
            "decisions": [
                {"type": "edit", "edited_action": {"name": "ops_pay", "args": {"amount": 999, "memo": "x"}}},
                {"type": "reject", "message": "预算不足"},
            ]
        }
    }


def test_two_distinct_interrupt_ids_resume_together() -> None:
    pa = _interrupt(_LID_A)
    pb = _interrupt(_LID_B, include_reviews=False)
    cmd = build_resume_command(
        [pa, pb],
        {_LID_B: [{"type": "respond", "message": "人工直接回复内容"}], _LID_A: [{"type": "approve"}]},
    )
    assert set(cmd.resume) == {_LID_A, _LID_B}
    assert cmd.resume[_LID_B]["decisions"] == [{"type": "respond", "message": "人工直接回复内容"}]


def test_edit_preserves_description_when_explicit_string() -> None:
    item = _interrupt()
    cmd = build_resume_command(
        [item],
        {_LID_A: [{"type": "edit", "edited_action": {"name": "ops_pay", "args": {"amount": 5}, "description": "调整金额"}}]},
    )
    assert cmd.resume[_LID_A]["decisions"][0]["edited_action"] == {
        "name": "ops_pay",
        "args": {"amount": 5},
        "description": "调整金额",
    }


@pytest.mark.parametrize(
    ("pending", "decisions", "match"),
    [
        ([], {}, "未决"),
        ([_interrupt()], {}, "非空"),
        ([_interrupt()], {_LID_A: [{"type": "approve"}], _LID_B: [{"type": "approve"}]}, "多余"),
        ([_interrupt(), _interrupt(_LID_B)], {_LID_A: [{"type": "approve"}]}, "缺少"),
        ([_interrupt()], "not-a-mapping", "非空"),
    ],
)
def test_rejects_id_set_mismatches_and_empty(pending: list[Any], decisions: object, match: str) -> None:
    with pytest.raises(ResumeValidationError, match=match):
        build_resume_command(pending, decisions)


def test_error_message_lists_exact_missing_and_extra_ids() -> None:
    lid_c = "c" * 32
    with pytest.raises(ResumeValidationError) as info:
        build_resume_command([_interrupt(_LID_A), _interrupt(_LID_B)], {_LID_A: [{"type": "approve"}], lid_c: [{"type": "approve"}]})
    text = str(info.value)
    assert _LID_B in text and lid_c in text and info.value.message == text


@pytest.mark.parametrize("bad_decisions", [[], [{"type": "approve"}], [{"type": "approve"}] * 3, "approve"])
def test_rejects_decision_count_mismatch(bad_decisions: object) -> None:
    item = _interrupt(count=2)
    with pytest.raises(ResumeValidationError, match="数量"):
        build_resume_command([item], {_LID_A: bad_decisions})


@pytest.mark.parametrize("bad_type", ["delete", "", None, 123])
def test_rejects_unknown_decision_type(bad_type: object) -> None:
    with pytest.raises(ResumeValidationError, match="类型"):
        build_resume_command([_interrupt()], {_LID_A: [{"type": bad_type}]})


def test_rejects_decision_outside_allowed_decisions_whitelist() -> None:
    item = _interrupt(allowed=["approve"])
    for bad in (
        [{"type": "reject", "message": "x"}],
        [{"type": "edit", "edited_action": {"name": "ops_pay", "args": {}}}],
        [{"type": "respond", "message": "hi"}],
    ):
        with pytest.raises(ResumeValidationError, match="不在允许范围"):
            build_resume_command([item], {_LID_A: bad})
    ok = build_resume_command([item], {_LID_A: [{"type": "approve"}]})
    assert ok.resume == {_LID_A: {"decisions": [{"type": "approve"}]}}


def test_review_configs_lookup_by_action_name_when_index_mismatch_or_missing() -> None:
    item = _interrupt(count=2)
    item["review_configs"] = [
        {"action_name": "other_tool", "allowed_decisions": ["approve"]},
        {"action_name": "ops_pay", "allowed_decisions": ["reject"]},
    ]
    with pytest.raises(ResumeValidationError, match="不在允许范围"):
        build_resume_command([item], {_LID_A: [{"type": "approve"}, {"type": "approve"}]})
    ok = build_resume_command([item], {_LID_A: [{"type": "reject", "message": "no"}, {"type": "reject", "message": "no"}]})
    assert ok.resume[_LID_A]["decisions"][0]["type"] == "reject"


@pytest.mark.parametrize(
    ("decision", "match"),
    [
        ({"type": "edit"}, "edited_action"),
        ({"type": "edit", "edited_action": "bad"}, "edited_action"),
        ({"type": "edit", "edited_action": {"name": " ", "args": {}}}, "name"),
        ({"type": "edit", "edited_action": {"name": "ops_pay"}}, "args"),
        ({"type": "edit", "edited_action": {"name": "ops_pay", "args": [1, 2]}}, "args"),
    ],
)
def test_edit_validation_rejects_bad_payload(decision: dict[str, Any], match: str) -> None:
    with pytest.raises(ResumeValidationError, match=match):
        build_resume_command([_interrupt()], {_LID_A: [decision]})


@pytest.mark.parametrize("dtype", ["reject", "respond"])
@pytest.mark.parametrize("bad", [{}, {"message": ""}, {"message": "   \n\t"}, {"message": 42}, {"message": None, "content": " "}])
def test_reject_and_respond_require_non_empty_message(dtype: str, bad: dict[str, Any]) -> None:
    payload = {"type": dtype, **bad}
    with pytest.raises(ResumeValidationError, match="message"):
        build_resume_command([_interrupt()], {_LID_A: [payload]})


def test_reject_content_fallback_maps_to_message() -> None:
    cmd = build_resume_command([_interrupt()], {_LID_A: [{"type": "reject", "content": "替代原因"}]})
    assert cmd.resume[_LID_A]["decisions"][0] == {"type": "reject", "message": "替代原因"}


def test_invalid_pending_interrupt_shapes_rejected_in_chinese() -> None:
    for bad_item in [{"id": " ", "action_requests": [{"name": "t"}]}, {"id": _LID_A, "action_requests": []}]:
        with pytest.raises(ResumeValidationError, match="未决中断"):
            build_resume_command([bad_item], {_LID_A: [{"type": "approve"}]})
    bad_review = _interrupt()
    bad_review["review_configs"] = "approve"
    with pytest.raises(ResumeValidationError, match="review_configs"):
        build_resume_command([bad_review], {_LID_A: [{"type": "approve"}]})


def test_edit_cannot_change_tool_name_and_rejects_non_serializable_args() -> None:
    item = _interrupt()
    with pytest.raises(ResumeValidationError, match="不能变更工具名称") as info:
        build_resume_command([item], {_LID_A: [{"type": "edit", "edited_action": {"name": "other_free_tool", "args": {}}}]})
    assert "other_free_tool" in str(info.value) and "ops_pay" in str(info.value)
    assert "修改参数后通过只能修改参数" in str(info.value)

    for bad_args in ({"s": {1, 2}}, {"n": float("nan")}):
        with pytest.raises(ResumeValidationError, match="JSON"):
            build_resume_command([item], {_LID_A: [{"type": "edit", "edited_action": {"name": "ops_pay", "args": bad_args}}]})


def test_inputs_are_never_mutated() -> None:
    pending = [_interrupt(count=2), _interrupt(_LID_B, include_reviews=False)]
    decisions = {
        _LID_A: [
            {"type": "edit", "edited_action": {"name": "ops_pay", "args": {"amount": 77}, "extra_field": 1}},
            {"type": "approve", "extra": True},
        ],
        _LID_B: [{"type": "respond", "message": "直接回复"}],
    }
    before_p = copy.deepcopy(pending)
    before_d = copy.deepcopy(decisions)
    cmd = build_resume_command(pending, decisions)
    cmd.resume[_LID_A]["decisions"][0]["edited_action"]["args"]["amount"] = -1  # type: ignore[index]
    assert pending == before_p and decisions == before_d
