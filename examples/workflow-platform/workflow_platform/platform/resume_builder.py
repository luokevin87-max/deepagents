"""HITL resume Command builder skeleton owned by batch B1."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from langgraph.types import Command


def build_resume_command(
    pending_interrupts: Sequence[Mapping[str, Any]],
    resume_decisions: Mapping[str, Sequence[Mapping[str, Any]]],
) -> Command:
    """Validate pending interrupt IDs/decisions and build a resume `Command`."""
    _ = (pending_interrupts, resume_decisions)
    msg = "build_resume_command 尚未实现(由 B1 填充)"
    raise NotImplementedError(msg)
