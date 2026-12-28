"""Mounted `SubagentPanel` tests for workflow grouping and stage progress."""

from __future__ import annotations

from textual.app import App, ComposeResult
from textual.widgets import Static

from deepagents_code.tui.widgets.subagent_panel import SubagentPanel
from deepagents_code.tui.widgets.workflow_panel import workflow_stage_key


class _PanelApp(App[None]):
    def compose(self) -> ComposeResult:
        yield SubagentPanel(id="panel")


def _plain(widget: Static) -> str:
    rendered = widget.render()
    plain = getattr(rendered, "plain", None)
    return plain if isinstance(plain, str) else str(rendered)


def _start(sub_id: str) -> dict:
    return {
        "type": "subagent",
        "phase": "start",
        "id": sub_id,
        "eval_id": "tool-call-1",
        "subagent_type": "reviewer",
        "description": "work",
        "label": sub_id,
    }


def _done(sub_id: str) -> dict:
    return {
        "type": "subagent",
        "phase": "complete",
        "id": sub_id,
        "eval_id": "tool-call-1",
        "duration_ms": 10,
    }


def _error(sub_id: str, message: str) -> dict:
    return {
        "type": "subagent",
        "phase": "error",
        "id": sub_id,
        "eval_id": "tool-call-1",
        "duration_ms": 10,
        "error": message,
    }


async def test_declared_phases_render_immediately_including_unstarted() -> None:
    app = _PanelApp()
    async with app.run_test() as pilot:
        panel = app.query_one("#panel", SubagentPanel)
        panel.register_workflow_group(
            workflow_id="wf-A",
            workflow_name="invoice-audit",
            declared_phases=["scan", "verify", "report"],
        )
        await pilot.pause()

        statuses = [
            panel._phases[workflow_stage_key("wf-A", title)].stage_status
            for title in ("scan", "verify", "report")
        ]
        assert statuses == ["pending", "pending", "pending"]
        left = _plain(panel.query_one("#subagent-phases", Static))
        assert left.count("not started") == 3
        right = _plain(panel.query_one("#subagent-agents", Static))
        assert "Not started (declared phase)" in right
        header = _plain(panel.query_one("#subagent-header-summary", Static))
        assert "invoice-audit" in header
        assert "0/3 stages" in header


async def test_subagents_group_by_workflow_stage_and_advance_forward() -> None:
    app = _PanelApp()
    async with app.run_test() as pilot:
        panel = app.query_one("#panel", SubagentPanel)
        panel.register_workflow_group(
            workflow_id="wf-A",
            workflow_name="audit",
            declared_phases=["scan", "verify", "report"],
        )
        panel.on_workflow_phase_event(
            {
                "type": "workflow_phase",
                "workflow_id": "wf-A",
                "workflow_name": "audit",
                "phase": "scan",
            }
        )
        panel.set_workflow_event_context("wf-A", "audit")
        panel.on_subagent_event(_start("s1"))
        panel.on_subagent_event(_done("s1"))
        panel.set_workflow_event_context(None)
        await pilot.pause()

        scan_phase = panel._phases[workflow_stage_key("wf-A", "scan")]
        assert "s1" in scan_phase.records
        assert scan_phase.records["s1"].status == "done"
        assert scan_phase.stage_status == "running"

        panel.on_workflow_phase_event(
            {
                "type": "workflow_phase",
                "workflow_id": "wf-A",
                "workflow_name": "audit",
                "phase": "verify",
            }
        )
        panel.set_workflow_event_context("wf-A", "audit")
        panel.on_subagent_event(_start("s2"))
        panel.on_subagent_event(_error("s2", "verifier blew up"))
        panel.set_workflow_event_context(None)
        await pilot.pause()

        verify_phase = panel._phases[workflow_stage_key("wf-A", "verify")]
        assert "s2" in verify_phase.records
        assert "s2" not in scan_phase.records
        assert scan_phase.stage_status == "done"
        assert verify_phase.stage_status == "error"
        report_phase = panel._phases[workflow_stage_key("wf-A", "report")]
        assert report_phase.stage_status == "pending"
        assert "not started" in _plain(panel.query_one("#subagent-phases", Static))

        panel.finalize_workflow_group("wf-A", outcome="error", error="verifier blew up")
        await pilot.pause()
        assert verify_phase.stage_status == "error"
        assert verify_phase.stage_error is not None
        assert "verifier blew up" in verify_phase.stage_error
        assert report_phase.stage_status == "pending"
        assert "failed" in _plain(panel.query_one("#subagent-phases", Static))


async def test_concurrent_workflows_stay_isolated_on_completion() -> None:
    app = _PanelApp()
    async with app.run_test() as pilot:
        panel = app.query_one("#panel", SubagentPanel)
        for wf_id in ("wf-A", "wf-B"):
            panel.register_workflow_group(
                workflow_id=wf_id,
                workflow_name=f"flow-{wf_id}",
                declared_phases=["one", "two"],
            )
            panel.on_workflow_phase_event(
                {
                    "type": "workflow_phase",
                    "workflow_id": wf_id,
                    "workflow_name": f"flow-{wf_id}",
                    "phase": "one",
                }
            )
            panel.on_workflow_subagent_event(
                _start(f"sub-{wf_id}"), workflow_id=wf_id, workflow_name=f"flow-{wf_id}"
            )

        panel.finalize_workflow_group("wf-A", outcome="success")
        await pilot.pause()

        key_a = workflow_stage_key("wf-A", "one")
        key_b = workflow_stage_key("wf-B", "one")
        assert panel._phases[key_a].stage_status == "done"
        assert panel._phases[key_b].stage_status == "running"
        assert panel._phases[key_b].records["sub-wf-B"].status == "running"
