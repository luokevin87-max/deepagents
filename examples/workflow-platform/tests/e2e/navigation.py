"""Shared Playwright SPA navigation helpers for the DeepAgents platform shell.

Helpers click the platform left navigation and module sub-tabs (no full-page
reload, preserving keep-alive component and SSE state) and wait for the legacy
panel root testids to become visible. Safe to call repeatedly.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from playwright.sync_api import expect

if TYPE_CHECKING:
    from playwright.sync_api import Page


def open_flow_designer(page: Page, *, timeout_ms: int = 20000) -> None:
    """Navigate to Orchestration -> Flow Designer and wait for `wf.designer.view`.

    Args:
        page: Playwright synchronous page handle.
        timeout_ms: Maximum wait time in milliseconds for panel visibility.
    """
    page.get_by_test_id("pa.nav.orchestration").click()
    page.get_by_test_id("pa.orchestration.tab.flow").click()
    expect(page.get_by_test_id("wf.designer.view")).to_be_visible(timeout=timeout_ms)


def open_approval_center(page: Page, *, timeout_ms: int = 20000) -> None:
    """Navigate to Governance & Operations and wait for `approval-center.view`.

    Args:
        page: Playwright synchronous page handle.
        timeout_ms: Maximum wait time in milliseconds for panel visibility.
    """
    page.get_by_test_id("pa.nav.governance").click()
    expect(page.get_by_test_id("approval-center.view")).to_be_visible(timeout=timeout_ms)


def open_dynamic_panel(page: Page, *, timeout_ms: int = 20000) -> None:
    """Navigate to Orchestration -> Dynamic Script and wait for `dyn.panel`.

    Args:
        page: Playwright synchronous page handle.
        timeout_ms: Maximum wait time in milliseconds for panel visibility.
    """
    page.get_by_test_id("pa.nav.orchestration").click()
    page.get_by_test_id("pa.orchestration.tab.dynamic").click()
    expect(page.get_by_test_id("dyn.panel")).to_be_visible(timeout=timeout_ms)
