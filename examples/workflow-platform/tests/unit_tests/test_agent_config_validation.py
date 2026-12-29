"""Offline validation tests for agent node Chinese form fields (ticket 17)."""

from __future__ import annotations

import copy

import pytest
from fastapi.testclient import TestClient

from workflow_platform.ir.template_data import INVOICE_TEMPLATE_IR
from workflow_platform.ir.validate import validate_workflow
from workflow_platform.limits import MAX_AGENT_INSTRUCTIONS_CHARS, MAX_AGENT_MODEL_CALLS, MAX_AGENT_TOOL_CALLS
from workflow_platform.server import create_app


def _agent_node(ir: dict) -> dict:
    return next(node for node in ir["nodes"] if node["type"] == "agent")


def _validate_with_agent_patch(**patch: object):
    ir = copy.deepcopy(INVOICE_TEMPLATE_IR)
    node = _agent_node(ir)
    node["config"].update(patch)
    return validate_workflow(ir)


def test_agent_instructions_and_limits_are_optional_and_valid_when_in_range() -> None:
    report = _validate_with_agent_patch(
        instructions="  只提取发票要素,不要编造字段  ",
        limits={"model_call_run_limit": 8, "tool_call_run_limit": 20},
    )
    assert report.valid is True
    assert report.issues == []


@pytest.mark.parametrize("bad", [0, -1, MAX_AGENT_MODEL_CALLS + 1, 1.5, "8", True])
def test_agent_model_call_limit_rejects_out_of_range_values(bad: object) -> None:
    report = _validate_with_agent_patch(limits={"model_call_run_limit": bad})
    assert report.valid is False
    issue = next(item for item in report.issues if item.code == "agent_limit_invalid")
    assert issue.node_id == "extract_invoice"
    assert issue.field_path == "config.limits.model_call_run_limit"
    assert "模型调用" in issue.message_zh or "model_call_run_limit" in issue.message_zh
    assert str(MAX_AGENT_MODEL_CALLS) in issue.message_zh


@pytest.mark.parametrize("bad", [0, -2, MAX_AGENT_TOOL_CALLS + 1, 2.5, "20", False])
def test_agent_tool_call_limit_rejects_out_of_range_values(bad: object) -> None:
    report = _validate_with_agent_patch(limits={"tool_call_run_limit": bad})
    assert report.valid is False
    issue = next(item for item in report.issues if item.code == "agent_limit_invalid")
    assert issue.field_path == "config.limits.tool_call_run_limit"
    assert str(MAX_AGENT_TOOL_CALLS) in issue.message_zh


def test_agent_limits_reject_non_object_unknown_keys_and_bad_instructions() -> None:
    not_object = _validate_with_agent_patch(limits=[8])
    assert not_object.valid is False
    assert any(item.code == "agent_limits_invalid" and item.field_path == "config.limits" for item in not_object.issues)

    unknown_key = _validate_with_agent_patch(limits={"max_loops": 3})
    assert unknown_key.valid is False
    assert any(item.code == "agent_limit_unknown" and item.field_path == "config.limits.max_loops" for item in unknown_key.issues)

    bad_type = _validate_with_agent_patch(instructions=123)
    assert bad_type.valid is False
    assert any(item.code == "agent_instructions_invalid" and item.field_path == "config.instructions" for item in bad_type.issues)

    too_long = _validate_with_agent_patch(instructions="要" * (MAX_AGENT_INSTRUCTIONS_CHARS + 1))
    assert too_long.valid is False
    assert any(item.code == "agent_instructions_too_long" and item.field_path == "config.instructions" for item in too_long.issues)


def test_registries_endpoint_exposes_schema_and_role_catalog_for_chinese_forms() -> None:
    with TestClient(create_app()) as client:
        payload = client.get("/api/v1/registries").json()
    agent = next(item for item in payload["agents"] if item["agent_ref"] == "invoice_extractor")
    assert agent["input_schema"]["required"] == ["invoice_no", "amount"]
    assert agent["input_schema"]["properties"]["amount"]["title"] == "发票金额"
    tool = next(item for item in payload["tools"] if item["tool_id"] == "invoice_verify")
    assert tool["input_schema"]["properties"]["invoice_no"]["type"] == "string"
    assert tool["version"] == "1.0.0"
    roles = {item["approver_role"]: item for item in payload["approver_roles"]}
    assert roles["finance_lead"]["label"] == "财务主管"
    assert roles["finance_lead"]["approvers"]
