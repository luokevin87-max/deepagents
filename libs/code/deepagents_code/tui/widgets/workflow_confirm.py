"""Approval modal for `/workflow run`, `/workflow resume`, and draft saves."""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

from textual.binding import Binding, BindingType
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Static

from deepagents_code.unicode_security import sanitize_control_chars
from deepagents_code.workflow_plan import format_workflow_plan

if TYPE_CHECKING:
    from collections.abc import Mapping

    from textual.app import ComposeResult


class WorkflowLaunchConfirmScreen(ModalScreen[bool]):
    """Show declared `meta.phases` and subagent roster before dispatching.

    Dismisses with `True` only on explicit confirmation (`Enter`/`y`).
    `Esc`/`n` dismiss with `False` so unapproved workflows never dispatch.
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("enter", "confirm", "Approve and run", show=False, priority=True),
        Binding("y", "confirm", "Approve and run", show=False, priority=True),
        Binding("escape", "cancel", "Cancel", show=False, priority=True),
        Binding("n", "cancel", "Cancel", show=False, priority=True),
    ]

    CSS = """
    WorkflowLaunchConfirmScreen {
        align: center middle;
    }

    WorkflowLaunchConfirmScreen > Vertical {
        width: 76;
        max-width: 94%;
        height: auto;
        max-height: 85%;
        background: $surface;
        border: solid $warning;
        padding: 1 2;
    }

    WorkflowLaunchConfirmScreen .wf-confirm-title {
        text-style: bold;
        color: $warning;
        text-align: center;
        margin-bottom: 1;
    }

    WorkflowLaunchConfirmScreen .wf-confirm-scroll {
        height: auto;
        max-height: 24;
        margin-bottom: 1;
    }

    WorkflowLaunchConfirmScreen .wf-confirm-body {
        height: auto;
        color: $text;
    }

    WorkflowLaunchConfirmScreen .wf-confirm-help {
        height: 1;
        color: $text-muted;
        text-style: italic;
        text-align: center;
    }
    """

    def __init__(
        self,
        plan: Mapping[str, object],
        *,
        heading: str | None = None,
        title: str | None = None,
        help_text: str | None = None,
        extra_text: str | None = None,
    ) -> None:
        """Initialize confirmation modal from a launch, resume, or draft plan.

        Args:
            plan: Plan mapping produced by `build_workflow_launch_plan`.
            heading: Optional heading shown above phases (e.g. for resume).
            title: Optional modal title override (e.g. draft save approval).
            help_text: Optional keybinding hint override.
            extra_text: Optional extra body text (e.g. draft script preview).
        """
        super().__init__()
        raw = format_workflow_plan(plan, heading=heading)
        if extra_text:
            raw = f"{raw}\n\n{extra_text[:12_000]}"
        self._body_text = "\n".join(
            sanitize_control_chars(line, max_length=400) for line in raw.splitlines()
        )
        title_name = sanitize_control_chars(
            str(plan.get("workflow_name") or "workflow"), max_length=64
        )
        self._title = title or f"Approve workflow '{title_name}' before starting?"
        self._help_text = help_text or (
            "Enter/y: approve once and run · Esc/n: do not run (no dispatches)"
        )

    def compose(self) -> ComposeResult:
        """Compose title, scrollable plan body, and keybinding hint.

        Yields:
            Vertical container holding title, body scroll, and help hint.
        """
        with Vertical():
            yield Static(
                self._title,
                classes="wf-confirm-title",
                markup=False,
            )
            with VerticalScroll(classes="wf-confirm-scroll"):
                yield Static(
                    self._body_text,
                    classes="wf-confirm-body",
                    markup=False,
                )
            yield Static(
                self._help_text,
                classes="wf-confirm-help",
                markup=False,
            )

    def action_confirm(self) -> None:
        """Approve the displayed plan once."""
        self.dismiss(True)

    def action_cancel(self) -> None:
        """Cancel the launch without dispatching anything."""
        self.dismiss(False)
