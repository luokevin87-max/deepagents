"""Tests for immutable versions, optimistic locking, permissions, and module APIs (ticket 16)."""

from __future__ import annotations

import copy
import json
import time
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient

from workflow_platform.ir.template_data import INVOICE_APPROVAL_TEMPLATE_IR, INVOICE_TEMPLATE_IR
from workflow_platform.ir.validate import compute_ir_sha256
from workflow_platform.server import create_app
from workflow_platform.storage import DraftConflictError, InMemoryStorage

if TYPE_CHECKING:
    from collections.abc import Callable

BASE_RUN_INPUT = {"invoice_no": "INV-2026-900", "amount": 96000, "seller": "测试供应商"}


def _approval_ir(workflow_id: str) -> dict[str, Any]:
    ir = copy.deepcopy(INVOICE_APPROVAL_TEMPLATE_IR)
    ir["workflow_id"] = workflow_id
    end = next(n for n in ir["nodes"] if n["id"] == "end")
    end["config"]["outputs"]["version_marker"] = {"type": "constant", "content": "v1"}
    return ir


def _v2_variant(base: dict[str, Any]) -> dict[str, Any]:
    ir = copy.deepcopy(base)
    end = next(n for n in ir["nodes"] if n["id"] == "end")
    end["config"]["outputs"]["version_marker"]["content"] = "v2"
    approved = next(n for n in ir["nodes"] if n["id"] == "approved_summary")
    approved["config"]["values"]["result"]["content"] = "approved_v2"
    return ir


def _two_branch_ir() -> dict[str, Any]:
    ir = copy.deepcopy(INVOICE_APPROVAL_TEMPLATE_IR)
    node = next(n for n in ir["nodes"] if n["id"] == "amount_check")
    node["config"]["branches"].append(
        {
            "handle": "medium",
            "label": "中额发票",
            "combinator": "and",
            "conditions": [
                {
                    "left": {"type": "ref", "content": ["extract_invoice", "amount"]},
                    "op": "gte",
                    "right": {"type": "constant", "content": 10000},
                },
            ],
        },
    )
    return ir


def _wait_run_status(client: TestClient, run_id: str, wanted: tuple[str, ...], timeout: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    detail: dict[str, Any] = {}
    while time.monotonic() < deadline:
        detail = client.get(f"/api/v1/runs/{run_id}").json()
        if detail.get("status") in wanted:
            return detail
        if detail.get("status") == "failed":
            pytest.fail(f"Run failed unexpectedly: {detail}")
        time.sleep(0.01)
    pytest.fail(f"Run did not reach {wanted}: {detail}")


def _read_sse_until(client: TestClient, run_id: str, stop_types: set[str], last_event_id: int = 0) -> list[dict[str, Any]]:
    headers = {"Last-Event-ID": str(last_event_id)}
    envelopes: list[dict[str, Any]] = []
    with client.stream("GET", f"/api/v1/runs/{run_id}/stream", headers=headers) as resp:
        assert resp.status_code == 200
        for line in resp.iter_lines():
            if line.startswith("data: "):
                env = json.loads(line[len("data: ") :])
                envelopes.append(env)
                if env["type"] in stop_types:
                    break
    return envelopes


def _sse_until_interrupt(client: TestClient, run_id: str) -> tuple[str, int, list[dict[str, Any]]]:
    events = _read_sse_until(client, run_id, {"interrupt"})
    interrupt_envs = [e for e in events if e["type"] == "interrupt"]
    assert len(interrupt_envs) == 1
    return interrupt_envs[0]["data"]["interrupt_id"], int(interrupt_envs[0]["seq"]), events


# ---------------------------------------------------------------------------
# A2: canonical logical hash
# ---------------------------------------------------------------------------


def test_a2_ir_sha256_ignores_ui_ordering_and_workflow_id_version() -> None:
    base = _two_branch_ir()
    base_hash = compute_ir_sha256(base)

    moved = copy.deepcopy(base)
    moved["workflow_id"] = "another_workflow_id"
    moved["version"] = "v99"
    moved["ui"] = {"positions": {"start": {"x": 999, "y": -50}}, "extra": True}
    moved["nodes"].reverse()
    moved["edges"].reverse()
    for node in moved["nodes"]:
        node["ui"] = {"position": {"x": 1234, "y": 567}}
    assert compute_ir_sha256(moved) == base_hash


@pytest.mark.parametrize(
    "mutate",
    [
        lambda ir: next(n for n in ir["nodes"] if n["id"] == "amount_check")["config"]["branches"][0]["conditions"][0]["right"].update(content=88000),
        lambda ir: next(n for n in ir["nodes"] if n["id"] == "amount_check")["config"]["branches"].reverse(),
        lambda ir: ir["edges"].pop(),
        lambda ir: ir["edges"].append({"id": "edge_extra_end", "source": "verify_invoice", "target": "auto_summary"}),
        lambda ir: next(n for n in ir["nodes"] if n["id"] == "finance_approval")["config"].update(approver_role="general_manager"),
        lambda ir: ir.update(title="新的业务标题"),
    ],
    ids=["threshold", "branch_order", "remove_edge", "add_edge", "approver_role", "title"],
)
def test_a2_ir_sha256_changes_on_logic_changes(mutate: Callable[[dict[str, Any]], object]) -> None:
    base = _two_branch_ir()
    changed = copy.deepcopy(base)
    mutate(changed)
    assert compute_ir_sha256(changed) != compute_ir_sha256(base)


# ---------------------------------------------------------------------------
# Draft optimistic locking + permissions (A6, B6, C3)
# ---------------------------------------------------------------------------


def test_a6_draft_optimistic_lock_and_permission_gates() -> None:
    with TestClient(create_app()) as client:
        wf_id = "a6_perm_draft"
        viewer_put = client.put(
            f"/api/v1/workflows/{wf_id}/draft",
            json={"draft_ir": INVOICE_TEMPLATE_IR, "expected_revision": 0},
            headers={"X-Permissions": "run", "X-User-Id": "viewer1"},
        )
        assert viewer_put.status_code == 403
        assert "edit" in viewer_put.json()["detail"]

        role_viewer = client.put(
            f"/api/v1/workflows/{wf_id}/draft",
            json={"draft_ir": INVOICE_TEMPLATE_IR},
            headers={"X-User-Role": "viewer"},
        )
        assert role_viewer.status_code == 403

        saved = client.put(
            f"/api/v1/workflows/{wf_id}/draft",
            json={"draft_ir": INVOICE_TEMPLATE_IR},
            headers={"X-Permissions": "edit", "X-User-Id": "editor1"},
        )
        assert saved.status_code == 200
        assert saved.json()["revision"] == 1
        assert saved.json()["updated_by"] == "editor1"

        # Two tabs both holding revision 1: A saves -> revision 2, B stale save -> 409.
        tab_a = client.put(
            f"/api/v1/workflows/{wf_id}/draft",
            json={"draft_ir": {**INVOICE_TEMPLATE_IR, "title": "A 的修改"}, "expected_revision": 1},
            headers={"X-Permissions": "edit", "X-User-Id": "tabA"},
        )
        assert tab_a.status_code == 200 and tab_a.json()["revision"] == 2
        tab_b = client.put(
            f"/api/v1/workflows/{wf_id}/draft",
            json={"draft_ir": {**INVOICE_TEMPLATE_IR, "title": "B 的修改"}, "expected_revision": 1},
            headers={"X-Permissions": "edit", "X-User-Id": "tabB"},
        )
        assert tab_b.status_code == 409
        assert "revision" in tab_b.json()["detail"]
        latest = client.get(f"/api/v1/workflows/{wf_id}/draft").json()
        assert latest["draft_ir"]["title"] == "A 的修改" and latest["revision"] == 2

        create_denied = client.post(
            "/api/v1/workflows",
            json={"workflow_id": "a6_new_wf", "draft_ir": INVOICE_TEMPLATE_IR},
            headers={"X-User-Role": "viewer"},
        )
        assert create_denied.status_code == 403
        create_ok = client.post(
            "/api/v1/workflows",
            json={"workflow_id": "a6_new_wf", "draft_ir": INVOICE_TEMPLATE_IR},
            headers={"X-User-Role": "editor"},
        )
        assert create_ok.status_code == 200 and create_ok.json()["revision"] == 1


def test_a6_c3_publish_permissions_immutability_and_validation() -> None:
    with TestClient(create_app()) as client:
        wf_id = "c3_publish_wf"
        # Draft does not exist -> publish 404.
        missing = client.post(f"/api/v1/workflows/{wf_id}/publish", json={})
        assert missing.status_code == 404

        draft_ir = _approval_ir(wf_id)
        put = client.put(f"/api/v1/workflows/{wf_id}/draft", json={"draft_ir": draft_ir, "expected_revision": 0})
        assert put.status_code == 200

        # Only edit permission (or editor role) cannot publish (C3 / A6).
        only_edit = client.post(
            f"/api/v1/workflows/{wf_id}/publish",
            json={"expected_revision": 1},
            headers={"X-Permissions": "edit,run", "X-User-Id": "editor_only"},
        )
        assert only_edit.status_code == 403
        editor_role = client.post(
            f"/api/v1/workflows/{wf_id}/publish",
            json={"expected_revision": 1},
            headers={"X-User-Role": "editor"},
        )
        assert editor_role.status_code == 403

        # Invalid expected_revision -> 409.
        stale_pub = client.post(
            f"/api/v1/workflows/{wf_id}/publish",
            json={"expected_revision": 99},
            headers={"X-User-Role": "publisher"},
        )
        assert stale_pub.status_code == 409

        # Normal publisher saves + publishes -> v1 with published_by from X-User-Id.
        v1_resp = client.post(
            f"/api/v1/workflows/{wf_id}/publish",
            json={"expected_revision": 1, "change_note": "首次上线"},
            headers={"X-User-Role": "publisher", "X-User-Id": "publisher_zhang"},
        )
        assert v1_resp.status_code == 200, v1_resp.text
        v1 = v1_resp.json()
        assert v1["version"] == 1 and v1["version_label"] == "v1"
        assert v1["published_by"] == "publisher_zhang" and v1["change_note"] == "首次上线"
        assert v1["deprecated"] is False and v1["validation_report"]["valid"] is True
        v1_snapshot = copy.deepcopy(v1["ir_snapshot"])
        v1_sha = v1["ir_sha256"]
        assert v1_sha == compute_ir_sha256(draft_ir)

        # Idempotent re-publish with unchanged logic returns v1 again.
        idem = client.post(f"/api/v1/workflows/{wf_id}/publish", json={"expected_revision": 1}).json()
        assert idem["version"] == 1 and idem["idempotent"] is True

        # Mutate draft logic -> publish produces v2 and leaves v1 untouched (C3).
        v2_ir = _v2_variant(draft_ir)
        put2 = client.put(
            f"/api/v1/workflows/{wf_id}/draft",
            json={"draft_ir": v2_ir, "expected_revision": 1},
        )
        assert put2.status_code == 200 and put2.json()["revision"] == 2
        v2_resp = client.post(f"/api/v1/workflows/{wf_id}/publish", json={"expected_revision": 2})
        assert v2_resp.status_code == 200
        v2 = v2_resp.json()
        assert v2["version"] == 2 and v2["version_label"] == "v2" and v2["ir_sha256"] != v1_sha

        v1_read = client.get(f"/api/v1/workflows/{wf_id}/versions/1")
        assert v1_read.status_code == 200
        assert v1_read.json()["ir_snapshot"] == v1_snapshot and v1_read.json()["ir_sha256"] == v1_sha
        v1_label_read = client.get(f"/api/v1/workflows/{wf_id}/versions/v1").json()
        assert v1_label_read["version"] == 1
        assert client.get(f"/api/v1/workflows/{wf_id}/versions/99").status_code == 404

        listed = client.get(f"/api/v1/workflows/{wf_id}/versions").json()
        assert [item["version"] for item in listed["versions"]] == [2, 1]
        assert listed["latest_version"] == 2

        # Invalid IR cannot be published -> 422 with Chinese validation report.
        bad_ir = copy.deepcopy(v2_ir)
        bad_ir["nodes"] = [n for n in bad_ir["nodes"] if n["id"] != "end"]
        bad_ir["edges"] = [e for e in bad_ir["edges"] if e["target"] != "end" and e["source"] != "end"]
        client.put(f"/api/v1/workflows/{wf_id}/draft", json={"draft_ir": bad_ir, "expected_revision": 2})
        invalid_pub = client.post(f"/api/v1/workflows/{wf_id}/publish", json={"expected_revision": 3})
        assert invalid_pub.status_code == 422
        assert invalid_pub.json()["validation_report"]["valid"] is False
        assert client.get(f"/api/v1/workflows/{wf_id}/versions").json()["latest_version"] == 2


async def test_c3_storage_version_api_surface_and_deprecate_flag_only() -> None:
    storage = InMemoryStorage()
    await storage.init()
    ir = _approval_ir("storage_immutable_wf")
    await storage.save_draft(workflow_id="storage_immutable_wf", title="v1", draft_ir=ir, expected_revision=None)

    assert not hasattr(storage, "update_version")
    assert not hasattr(storage, "delete_version")
    assert not hasattr(storage, "delete_draft")

    v1 = await storage.create_version(
        workflow_id="storage_immutable_wf",
        ir_snapshot=ir,
        ir_sha256=compute_ir_sha256(ir),
        published_by="tester",
    )
    assert v1["version"] == 1 and v1["version_label"] == "v1"
    v1["ir_snapshot"]["title"] = "外部篡改"  # mutating returned copy must not affect storage
    fetched = await storage.get_version("storage_immutable_wf", 1)
    assert fetched is not None and fetched["ir_snapshot"]["title"] == ir["title"]

    with pytest.raises(DraftConflictError):
        await storage.create_version(
            workflow_id="storage_immutable_wf",
            ir_snapshot=ir,
            ir_sha256="x",
            published_by="tester",
            expected_revision=99,
        )

    ir2 = _v2_variant(ir)
    await storage.save_draft(workflow_id="storage_immutable_wf", title="v2", draft_ir=ir2, expected_revision=1)
    v2 = await storage.create_version(
        workflow_id="storage_immutable_wf",
        ir_snapshot=ir2,
        ir_sha256=compute_ir_sha256(ir2),
        published_by="tester",
        expected_revision=2,
    )
    assert v2["version"] == 2

    deprecated = await storage.deprecate_version("storage_immutable_wf", 2)
    assert deprecated is not None and deprecated["deprecated"] is True
    assert deprecated["ir_snapshot"] == v2["ir_snapshot"] and deprecated["ir_sha256"] == v2["ir_sha256"]
    latest = await storage.get_latest_version("storage_immutable_wf")
    assert latest is not None and latest["version"] == 1
    latest_incl = await storage.get_latest_version("storage_immutable_wf", include_deprecated=True)
    assert latest_incl is not None and latest_incl["version"] == 2
    active_only = await storage.list_versions("storage_immutable_wf", include_deprecated=False)
    assert [item["version"] for item in active_only] == [1]


# ---------------------------------------------------------------------------
# Modules API + permission + C6 draft isolation
# ---------------------------------------------------------------------------


def test_a6_modules_listing_and_published_only_runs() -> None:
    with TestClient(create_app()) as client:
        draft_only_id = "unpublished_draft_module"
        client.put(f"/api/v1/workflows/{draft_only_id}/draft", json={"draft_ir": _approval_ir(draft_only_id)})

        pub_id = "published_invoice_module"
        v1_ir = _approval_ir(pub_id)
        client.put(f"/api/v1/workflows/{pub_id}/draft", json={"draft_ir": v1_ir})

        # Never-published draft run via modules is rejected (404), never runs draft.
        draft_only_run = client.post(f"/api/v1/modules/{draft_only_id}/runs", json={"input": BASE_RUN_INPUT})
        assert draft_only_run.status_code == 404
        assert "发布" in draft_only_run.json()["detail"]

        no_run_perm = client.post(
            f"/api/v1/modules/{draft_only_id}/runs",
            json={"input": BASE_RUN_INPUT},
            headers={"X-Permissions": "edit,publish"},
        )
        assert no_run_perm.status_code == 403

        pub_resp = client.post(f"/api/v1/workflows/{pub_id}/publish", json={"change_note": "上线"})
        assert pub_resp.status_code == 200

        modules_resp = client.get("/api/v1/modules")
        assert modules_resp.status_code == 200
        modules = modules_resp.json()["modules"]
        ids = [m["module_id"] for m in modules]
        assert pub_id in ids and draft_only_id not in ids
        item = next(m for m in modules if m["module_id"] == pub_id)
        assert item["workflow_id"] == pub_id and item["mode"] == "workflow"
        assert item["version"] == 1 and item["input_schema"]["required"] == ["invoice_no", "amount"]
        assert "acl" in item and "title" in item

        # Invalid input against published input_schema -> 422.
        bad_input = client.post(f"/api/v1/modules/{pub_id}/runs", json={"input": {"invoice_no": "X", "amount": "not-a-number"}})
        assert bad_input.status_code == 422
        missing_required = client.post(f"/api/v1/modules/{pub_id}/runs", json={"input": {"amount": 10}})
        assert missing_required.status_code == 422

        # Non-existent explicit version -> 404; unpublishable workflow path run mode=published also 404.
        assert client.post(f"/api/v1/modules/{pub_id}/runs", json={"input": BASE_RUN_INPUT, "version": 99}).status_code == 404
        assert (
            client.post(
                f"/api/v1/workflows/{draft_only_id}/runs",
                json={"mode": "published", "input": BASE_RUN_INPUT},
            ).status_code
            == 404
        )

        # C6: change draft after publish; module run still executes published v1 snapshot.
        draft_v2 = _v2_variant(v1_ir)
        put = client.put(f"/api/v1/workflows/{pub_id}/draft", json={"draft_ir": draft_v2, "expected_revision": 1})
        assert put.status_code == 200
        started = client.post(
            f"/api/v1/modules/{pub_id}/runs",
            json={"input": BASE_RUN_INPUT},
            headers={"X-User-Role": "editor"},  # editor has run but not publish
        )
        assert started.status_code == 200
        body = started.json()
        assert body["mode"] == "published" and body["version"] == 1
        assert body["ir_sha256"] == compute_ir_sha256(v1_ir)
        run_detail = _wait_run_status(client, body["run_id"], ("interrupted",))
        assert run_detail["mode"] == "published" and run_detail["version"] == 1
        assert run_detail["ir_snapshot"] == v1_ir or compute_ir_sha256(run_detail["ir_snapshot"]) == compute_ir_sha256(v1_ir)

        # Deprecated latest version is skipped for module default run.
        client.post(f"/api/v1/workflows/{pub_id}/versions/1/deprecate", json={"deprecated": True})
        mods_after = client.get("/api/v1/modules").json()["modules"]
        assert pub_id not in [m["module_id"] for m in mods_after]
        assert client.post(f"/api/v1/modules/{pub_id}/runs", json={"input": BASE_RUN_INPUT}).status_code == 404
        # Explicit version pin on deprecated snapshot still works for reproducibility.
        pinned_old = client.post(f"/api/v1/modules/{pub_id}/runs", json={"input": BASE_RUN_INPUT, "version": "v1"})
        assert pinned_old.status_code == 200 and pinned_old.json()["version"] == 1


# ---------------------------------------------------------------------------
# C4: old run pinned to v1 resumes on v1 graph after v2 publish
# ---------------------------------------------------------------------------


def test_c4_old_run_resumes_on_v1_graph_after_v2_publish() -> None:
    with TestClient(create_app()) as client:
        wf_id = "c4_version_pin_wf"
        v1_ir = _approval_ir(wf_id)
        client.put(f"/api/v1/workflows/{wf_id}/draft", json={"draft_ir": v1_ir})
        v1_pub = client.post(f"/api/v1/workflows/{wf_id}/publish", json={"expected_revision": 1}).json()
        assert v1_pub["version"] == 1

        started_v1 = client.post(
            f"/api/v1/workflows/{wf_id}/runs",
            json={"mode": "published", "input": BASE_RUN_INPUT},
        )
        assert started_v1.status_code == 200
        run_v1 = started_v1.json()
        assert run_v1["mode"] == "published" and run_v1["version"] == 1

        iid_v1, seq_v1, _ = _sse_until_interrupt(client, run_v1["run_id"])
        _wait_run_status(client, run_v1["run_id"], ("interrupted",))

        # Modify post-approval logic and publish v2 while v1 run is paused at approval.
        v2_ir = _v2_variant(v1_ir)
        put2 = client.put(f"/api/v1/workflows/{wf_id}/draft", json={"draft_ir": v2_ir, "expected_revision": 1})
        assert put2.status_code == 200 and put2.json()["revision"] == 2
        v2_pub = client.post(f"/api/v1/workflows/{wf_id}/publish", json={"expected_revision": 2}).json()
        assert v2_pub["version"] == 2 and v2_pub["ir_sha256"] != v1_pub["ir_sha256"]

        # Resume old v1 run: still follows v1 graph and endpoint output structure.
        resumed_v1 = client.post(
            f"/api/v1/runs/{run_v1['run_id']}/interrupts/{iid_v1}/resume",
            json={"decision": "approve", "comment": "同意", "request_id": "c4-req-v1"},
        )
        assert resumed_v1.status_code == 200, resumed_v1.text
        body_v1 = resumed_v1.json()
        assert body_v1["status"] == "succeeded"
        assert body_v1["version"] == 1 and body_v1["mode"] == "published"
        assert body_v1["ir_sha256"] == v1_pub["ir_sha256"]
        assert body_v1["node_outputs"]["approved_summary"]["result"] == "approved"
        assert body_v1["output"]["version_marker"] == "v1"
        assert body_v1["output"]["branch"] == "high" and body_v1["output"]["amount"] == 96000

        # SSE replay with Last-Event-ID from interrupt seq shows pinned run completing cleanly.
        replay = _read_sse_until(client, run_v1["run_id"], {"run.completed", "run.failed"}, last_event_id=seq_v1)
        assert replay[0]["type"] == "run.resumed" and replay[-1]["type"] == "run.completed"
        assert replay[-1]["data"]["output"]["version_marker"] == "v1"

        # New published-mode run defaults to latest active version v2 and executes v2 graph.
        started_v2 = client.post(
            f"/api/v1/workflows/{wf_id}/runs",
            json={"mode": "published", "input": BASE_RUN_INPUT},
        )
        assert started_v2.status_code == 200 and started_v2.json()["version"] == 2
        iid_v2, _, _ = _sse_until_interrupt(client, started_v2.json()["run_id"])
        resumed_v2 = client.post(
            f"/api/v1/runs/{started_v2.json()['run_id']}/interrupts/{iid_v2}/resume",
            json={"decision": "approve", "comment": "同意", "request_id": "c4-req-v2"},
        ).json()
        assert resumed_v2["version"] == 2 and resumed_v2["ir_sha256"] == v2_pub["ir_sha256"]
        assert resumed_v2["node_outputs"]["approved_summary"]["result"] == "approved_v2"
        assert resumed_v2["output"]["version_marker"] == "v2"

        # Explicit version pin runs v1 even when latest is v2.
        started_pin_v1 = client.post(
            f"/api/v1/workflows/{wf_id}/runs",
            json={"mode": "published", "version": 1, "input": BASE_RUN_INPUT},
        ).json()
        assert started_pin_v1["version"] == 1
        detail_pin = _wait_run_status(client, started_pin_v1["run_id"], ("interrupted",))
        assert detail_pin["ir_sha256"] == v1_pub["ir_sha256"]
        assert client.post(f"/api/v1/runs/{started_pin_v1['run_id']}/cancel").status_code == 200


def test_draft_run_pins_start_snapshot_and_records_mode_and_revision() -> None:
    with TestClient(create_app()) as client:
        wf_id = "draft_pin_wf"
        ir_v1 = _approval_ir(wf_id)
        client.put(f"/api/v1/workflows/{wf_id}/draft", json={"draft_ir": ir_v1})
        started = client.post(f"/api/v1/workflows/{wf_id}/runs", json={"input": BASE_RUN_INPUT})
        assert started.status_code == 200 and started.json()["mode"] == "draft"
        run_id = started.json()["run_id"]
        iid, _, _ = _sse_until_interrupt(client, run_id)

        # Modify draft while draft run is paused; old draft run resumes on original snapshot.
        ir_v2 = _v2_variant(ir_v1)
        client.put(f"/api/v1/workflows/{wf_id}/draft", json={"draft_ir": ir_v2, "expected_revision": 1})
        resumed = client.post(
            f"/api/v1/runs/{run_id}/interrupts/{iid}/resume",
            json={"decision": "approve", "comment": "ok", "request_id": "draft-pin-1"},
        ).json()
        assert resumed["status"] == "succeeded" and resumed["mode"] == "draft" and resumed["version"] is None
        assert resumed["draft_revision"] == 1
        assert resumed["output"]["version_marker"] == "v1"
        assert resumed["node_outputs"]["approved_summary"]["result"] == "approved"


# ---------------------------------------------------------------------------
# C5: third-party 4-endpoint closed loop (no FlowGram / draft APIs touched)
# ---------------------------------------------------------------------------


def _third_party_module_workflow(client: TestClient, module_id: str, run_input: dict[str, Any], decision: str) -> dict[str, Any]:
    """Simulate an external business client using ONLY the 4 module/SSE/resume HTTP APIs.

    Steps: `GET /modules` -> `POST /modules/{module_id}/runs` -> `GET /runs/{run_id}/stream`
    -> `POST /runs/{run_id}/interrupts/{interrupt_id}/resume` -> SSE replay (`Last-Event-ID`)
    -> optional `GET /runs/{run_id}` status check. Never touches draft or canvas structures.
    """
    listed = client.get("/api/v1/modules", headers={"X-Permissions": "run"})
    assert listed.status_code == 200
    modules = listed.json()["modules"]
    match = [m for m in modules if m["module_id"] == module_id]
    assert len(match) == 1 and match[0]["mode"] == "workflow"
    assert match[0]["version"] == 1

    started = client.post(
        f"/api/v1/modules/{module_id}/runs",
        json={"input": run_input},
        headers={"X-Permissions": "run"},
    )
    assert started.status_code == 200, started.text
    handle = started.json()
    assert handle["version"] == 1 and "thread_id" in handle and "run_id" in handle
    run_id = handle["run_id"]

    interrupt_events = _read_sse_until(client, run_id, {"interrupt"})
    interrupt_env = next(e for e in interrupt_events if e["type"] == "interrupt")
    interrupt_id = interrupt_env["data"]["interrupt_id"]
    assert interrupt_env["data"]["approver_role"] == "finance_lead"
    assert interrupt_env["data"]["payload"]["invoice_no"] == run_input["invoice_no"]
    last_seq = int(interrupt_env["seq"])

    resumed = client.post(
        f"/api/v1/runs/{run_id}/interrupts/{interrupt_id}/resume",
        json={"decision": decision, "comment": "外部系统审批意见", "request_id": f"ext-{run_id}"},
    )
    assert resumed.status_code == 200, resumed.text

    tail_events = _read_sse_until(client, run_id, {"run.completed", "run.failed", "run.cancelled"}, last_event_id=last_seq)
    types = [e["type"] for e in tail_events]
    assert "run.resumed" in types and types[-1] == "run.completed", types
    assert "run.failed" not in types and "run.cancelled" not in types

    status_resp = client.get(f"/api/v1/runs/{run_id}")
    assert status_resp.status_code == 200 and status_resp.json()["status"] == "succeeded"
    detail = status_resp.json()
    detail["completed_event_output"] = tail_events[-1]["data"]["output"]
    return detail


@pytest.mark.parametrize(
    ("decision", "expected_result"),
    [("approve", "approved"), ("reject", "rejected")],
)
def test_c5_external_third_party_module_closed_loop(decision: str, expected_result: str) -> None:
    with TestClient(create_app()) as client:
        module_id = f"c5_external_invoice_{decision}"
        ir = _approval_ir(module_id)
        client.put(f"/api/v1/workflows/{module_id}/draft", json={"draft_ir": ir})
        client.post(f"/api/v1/workflows/{module_id}/publish", json={"change_note": "发票审批模块上线"})

        run_input = {"invoice_no": f"INV-EXT-{decision}", "amount": 128000, "seller": "外部供应商"}
        detail = _third_party_module_workflow(client, module_id, run_input, decision)
        output = detail["completed_event_output"]
        assert output == detail["output"]
        assert output["invoice_no"] == run_input["invoice_no"]
        assert output["amount"] == run_input["amount"]
        assert output["branch"] == "high"
        assert output["verified"] is True
        summary_node = "approved_summary" if decision == "approve" else "rejected_summary"
        assert detail["node_outputs"][summary_node]["result"] == expected_result
