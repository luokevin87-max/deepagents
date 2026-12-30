"""Six publish gate validation skeleton owned by batch B2."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

    from workflow_platform.platform.spec import AgentSpec


from typing import NotRequired, TypedDict


class GateResult(TypedDict):
    """One publish gate evaluation result."""

    gate: str
    name_zh: str
    passed: bool
    message_zh: str
    fixable_action: NotRequired[str]


def run_publish_gates(
    spec: AgentSpec,
    target_status: str,
    *,
    approver_comment: str = "",
    owner_directory: Sequence[str] = (),
    known_graph_ids: Sequence[str] = (),
) -> list[GateResult]:
    """Evaluate all six publish gates; implemented by B2."""
    _ = (spec, target_status, approver_comment, owner_directory, known_graph_ids)
    msg = "run_publish_gates 尚未实现(由 B2 填充)"
    raise NotImplementedError(msg)
