"""Offline unit tests for startup recovery, D2 sync-runner timeouts, cancel, and D4 compose."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import MemorySaver

from workflow_platform.ir.template_data import INVOICE_APPROVAL_TEMPLATE_IR, INVOICE_TEMPLATE_IR
from workflow_platform.recovery import reconcile_runs_on_startup
from workflow_platform.registry import AgentTemplate, ToolDefinition, default_tool_registry
from workflow_platform.server import PlatformSettings, create_app
from workflow_platform.storage.base import utc_now_iso
from workflow_platform.storage.memory import InMemoryStorage

if TYPE_CHECKING:
    import pytest

_INVOICE_INPUT = {"invoice_no": "INV-REC-1", "amount": 80000, "seller": "供应商"}


class _FakeCheckpointer:
    def __init__(self, *, present: bool = True) -> None:
        self.present = present

    async def aget_tuple(self, config: dict[str, Any]) -> object | None:
        return {"checkpoint": True} if self.present else None


def _run_record(run_id: str, *, status: str, node_states: dict[str, Any] | None = None) -> dict[str, Any]:
    now = utc_now_iso()
    return {
        "run_id": run_id,
        "thread_id": f"thread-{run_id}",
        "workflow_id": "wf_rec_unit",
        "status": status,
        "input_json": {},
        "output_json": None,
        "error": None,
        "node_states": node_states or {},
        "ir_snapshot": None,
        "interrupt_id": None,
        "started_at": now,
        "updated_at": now,
        "finished_at": None,
    }


def _interrupt_record(
    iid: str,
    run_id: str,
    *,
    node_id: str = "approval_1",
    status: str = "pending",
    created_at: str = "2026-01-01T00:00:00+00:00",
    launch: bool = False,
) -> dict[str, Any]:
    return {
        "interrupt_id": iid,
        "run_id": run_id,
        "node_id": node_id,
        "title": "审批",
        "approver_role": "finance_lead",
        "payload": {"approval_kind": "workflow_launch"} if launch else {},
        "status": status,
        "created_at": created_at,
        "resume_started_at": utc_now_iso() if status == "resuming" else None,
    }


def _wait_status(client: TestClient, run_id: str, wanted: tuple[str, ...], timeout: float = 10.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        last = client.get(f"/api/v1/runs/{run_id}").json()
        if last.get("status") in wanted:
            return last
        time.sleep(0.03)
    msg = f"run {run_id} did not reach {wanted}: {last}"
    raise AssertionError(msg)


async def test_reconcile_orphan_running_and_pending_fail_with_events() -> None:
    """Orphan `running`/`pending` without open interrupts fail with `run.failed` and clean node states."""
    storage = InMemoryStorage()
    await storage.create_run(_run_record("r_run", status="running", node_states={"a": {"status": "running"}, "b": {"status": "succeeded"}}))
    await storage.create_run(_run_record("r_pend", status="pending", node_states={"a": {"status": "pending"}}))
    stats = await reconcile_runs_on_startup(storage, _FakeCheckpointer())  # type: ignore[arg-type]
    assert stats == {"running_failed": 2, "resumable_restored": 0}
    for rid in ("r_run", "r_pend"):
        run = await storage.get_run(rid)
        assert run and run["status"] == "failed" and run["finished_at"]
        assert "interrupted_by_restart" in run["error"]
        assert all(v["status"] != "running" for v in run["node_states"].values())
        events = await storage.list_events(rid)
        assert any(e["type"] == "run.failed" for e in events)


async def test_reconcile_requires_checkpoint_and_preserves_only_existing_node_keys() -> None:
    """Missing checkpoint fails; fake `workflow_launch` never injected into `node_states`."""
    storage = InMemoryStorage()
    await storage.create_run(_run_record("r_missing_ckpt", status="interrupted", node_states={"approval_1": {"status": "waiting"}}))
    await storage.create_interrupt(_interrupt_record("i_missing", "r_missing_ckpt"))
    await storage.create_run(_run_record("r_fake_launch", status="running", node_states={"phase_a": {"status": "running"}}))
    await storage.create_interrupt(_interrupt_record("i_fake_launch", "r_fake_launch", node_id="workflow_launch", status="resuming", launch=True))

    stats = await reconcile_runs_on_startup(storage, _FakeCheckpointer(present=False))  # type: ignore[arg-type]
    assert stats["running_failed"] == 1 and stats["resumable_restored"] == 1
    missing = await storage.get_run("r_missing_ckpt")
    assert missing and missing["status"] == "failed" and "checkpoint_missing" in missing["error"]
    assert (await storage.list_interrupts(run_id="r_missing_ckpt"))[0]["status"] == "cancelled"

    fake = await storage.get_run("r_fake_launch")
    assert fake and fake["status"] == "interrupted"
    assert set(fake["node_states"].keys()) == {"phase_a"}  # no fake `workflow_launch` key injected
    # External launch approval is resumable from storage and its lease resets to pending.
    assert (await storage.get_interrupt("i_fake_launch"))["status"] == "pending"


async def test_reconcile_orders_multiple_open_interrupts_and_recovers_fresh_resuming_lease() -> None:
    """Multiple open interrupts use stable created_at order and fresh resuming leases reset."""
    storage = InMemoryStorage()
    await storage.create_run(
        _run_record("r_multi", status="running", node_states={"approval_1": {"status": "running"}, "approval_2": {"status": "running"}})
    )
    await storage.create_interrupt(
        _interrupt_record("i_late", "r_multi", node_id="approval_2", status="resuming", created_at="2026-01-02T00:00:00+00:00")
    )
    await storage.create_interrupt(
        _interrupt_record("i_early", "r_multi", node_id="approval_1", status="resuming", created_at="2026-01-01T00:00:00+00:00")
    )
    stats = await reconcile_runs_on_startup(storage, _FakeCheckpointer(present=True))  # type: ignore[arg-type]
    assert stats["resumable_restored"] == 1
    run = await storage.get_run("r_multi")
    assert run and run["status"] == "interrupted" and run["interrupt_id"] == "i_early"
    assert (await storage.get_interrupt("i_late"))["status"] == "pending"


def test_startup_lifespan_reconcile_and_resume_from_memory_checkpoint() -> None:
    """Simulate crash mid-resume: next startup restores pending interrupt and real resume succeeds."""
    storage = InMemoryStorage()
    checkpointer = MemorySaver()
    app1 = create_app(settings=PlatformSettings(single_instance_lock=True), storage=storage, checkpointer=checkpointer)
    with TestClient(app1) as client:
        run_id = client.post("/api/v1/workflows/invoice_approval/runs", json={"input": _INVOICE_INPUT}).json()["run_id"]
        detail = _wait_status(client, run_id, ("interrupted",))
        extract_before = detail["node_states"]["extract_invoice"].get("exec_count", 0)
        iid = client.get("/api/v1/interrupts", params={"status": "pending", "run_id": run_id}).json()["interrupts"][0]["interrupt_id"]

    # Simulate crash after claim while lease is still fresh.
    async def _simulate_crash() -> None:
        await storage.claim_interrupt(iid, decision="approve", comment="重启前已提交", request_id="crash-req-1", lease_seconds=3600)
        await storage.update_run(run_id, status="running")

    asyncio.run(_simulate_crash())
    app2 = create_app(settings=PlatformSettings(single_instance_lock=True), storage=storage, checkpointer=checkpointer)
    with TestClient(app2) as client:
        restored = client.get(f"/api/v1/runs/{run_id}").json()
        assert restored["status"] == "interrupted"
        iids = client.get("/api/v1/interrupts", params={"status": "pending", "run_id": run_id}).json()["interrupts"]
        assert [i["interrupt_id"] for i in iids] == [iid]
        resumed = client.post(
            f"/api/v1/runs/{run_id}/interrupts/{iid}/resume",
            json={"decision": "approve", "comment": "重启后继续", "request_id": "req-after-restart"},
            headers={"X-User-Role": "finance_lead"},
        )
        assert resumed.status_code == 200, resumed.text
        final = _wait_status(client, run_id, ("succeeded", "failed"))
        assert final["status"] == "succeeded", final
        assert final["node_states"]["extract_invoice"].get("exec_count", 0) == extract_before


def test_memory_saver_restart_without_checkpoint_marks_interrupted_failed() -> None:
    """Real Postgres-like persistent storage + fresh MemorySaver cannot fake-recover graph interrupts."""
    storage = InMemoryStorage()
    with TestClient(create_app(settings=PlatformSettings(single_instance_lock=True), storage=storage, checkpointer=MemorySaver())) as client1:
        run_id = client1.post("/api/v1/workflows/invoice_approval/runs", json={"input": _INVOICE_INPUT}).json()["run_id"]
        _wait_status(client1, run_id, ("interrupted",))
    # Same storage but a brand new empty MemorySaver (simulates non-persistent checkpointer restart).
    with TestClient(create_app(settings=PlatformSettings(single_instance_lock=True), storage=storage, checkpointer=MemorySaver())) as client2:
        detail = client2.get(f"/api/v1/runs/{run_id}").json()
        assert detail["status"] == "failed" and "checkpoint_missing" in detail["error"]
        assert client2.get("/api/v1/interrupts", params={"status": "pending", "run_id": run_id}).json()["interrupts"] == []


async def test_d2_sync_agent_and_tool_runners_do_not_block_event_loop() -> None:
    """Sync `time.sleep` runners run via `asyncio.to_thread` and yield to concurrent tasks."""
    ticks = 0
    running = True

    async def ticker() -> None:
        nonlocal ticks
        while running:
            ticks += 1
            await asyncio.sleep(0.01)

    def blocking_agent(_inputs: dict[str, Any]) -> dict[str, Any]:
        time.sleep(0.35)
        return {"ok": True}

    def blocking_tool(_inputs: dict[str, Any]) -> dict[str, Any]:
        time.sleep(0.35)
        return {"ok": True}

    tpl = AgentTemplate("sync_a", "同步助手", {"type": "object"}, {"type": "object"}, blocking_agent)
    tool = ToolDefinition("sync_t", "同步工具", {"type": "object"}, {"type": "object"}, runner=blocking_tool)
    task = asyncio.create_task(ticker())
    t0 = time.monotonic()
    assert await tpl.run({}) == {"ok": True}
    assert await tool.run({}) == {"ok": True}
    running = False
    await task
    elapsed = time.monotonic() - t0
    assert ticks >= 20  # loop was not frozen for the ~700ms of thread sleeps
    assert elapsed < 2.0


def test_d2_graph_node_timeout_sync_blocking_tool_and_concurrent_health() -> None:
    """Node `timeout_seconds=0.2` fails a sync sleeping tool quickly while `/health` stays fast."""

    def slow_sync(_inputs: dict[str, Any]) -> dict[str, Any]:
        time.sleep(1.6)
        return {"done": True}

    registry = default_tool_registry()
    registry.register(ToolDefinition("slow_sync_tool", "慢同步工具", {"type": "object"}, {"type": "object"}, runner=slow_sync, timeout_seconds=0.2))
    ir = json.loads(json.dumps(INVOICE_TEMPLATE_IR))
    sibling_ir = json.loads(json.dumps(INVOICE_TEMPLATE_IR))
    sibling_ir["limits"] = {"run_timeout_seconds": 20, "max_node_executions": 50}
    tool_node = next(n for n in ir["nodes"] if n["type"] == "tool")
    tool_node["config"].update(tool_id="slow_sync_tool", timeout_seconds=0.2, inputs={})
    ir["limits"] = {"run_timeout_seconds": 20, "max_node_executions": 50}

    with TestClient(create_app(tool_registry=registry)) as client:
        t0 = time.monotonic()
        run_id = client.post(
            "/api/v1/workflows/sync_timeout_wf/runs", json={"ir": ir, "input": {"invoice_no": "A", "amount": 1, "seller": "S"}}
        ).json()["run_id"]
        sibling_run_id = client.post(
            "/api/v1/workflows/sync_fast_sibling_wf/runs",
            json={"ir": sibling_ir, "input": {"invoice_no": "B", "amount": 2, "seller": "S"}},
        ).json()["run_id"]
        sibling_detail = _wait_status(client, sibling_run_id, ("succeeded",), timeout=5.0)
        assert sibling_detail["status"] == "succeeded"
        time.sleep(0.05)
        health_times = []
        for _ in range(5):
            h0 = time.monotonic()
            assert client.get("/api/v1/health").status_code == 200
            health_times.append(time.monotonic() - h0)
        detail = _wait_status(client, run_id, ("failed",), timeout=5.0)
        elapsed = time.monotonic() - t0
        assert elapsed < 1.5
        assert max(health_times) < 0.3
        assert "超时" in (detail["error"] or "") or "timeout" in (detail["error"] or "").lower()


def test_running_cancel_fast_and_interrupted_cancel_voids_interrupt_with_sse() -> None:
    """Running cancel <5s with live `run.cancelled` SSE; interrupted cancel voids pending todo."""
    slow_started = threading.Event()

    async def slow_runner(_inputs: dict[str, Any]) -> dict[str, Any]:
        slow_started.set()
        await asyncio.sleep(30)
        return {"ok": True}

    registry = default_tool_registry()
    registry.register(ToolDefinition("cancel_slow_tool", "慢工具", {"type": "object"}, {"type": "object"}, runner=slow_runner, timeout_seconds=60.0))
    ir = json.loads(json.dumps(INVOICE_TEMPLATE_IR))
    tool_node = next(n for n in ir["nodes"] if n["type"] == "tool")
    tool_node["config"].update(tool_id="cancel_slow_tool", inputs={})

    with TestClient(create_app(tool_registry=registry, sse_heartbeat_interval=0.05)) as client:
        run_id = client.post("/api/v1/workflows/cancel_wf/runs", json={"ir": ir, "input": {"invoice_no": "A", "amount": 1, "seller": "S"}}).json()[
            "run_id"
        ]
        assert slow_started.wait(timeout=3.0)
        events_seen: list[str] = []

        def watch() -> None:
            with client.stream("GET", f"/api/v1/runs/{run_id}/stream") as stream:
                for line in stream.iter_lines():
                    if line.startswith("event: "):
                        events_seen.extend([line[7:]])

        watcher = threading.Thread(target=watch, daemon=True)
        watcher.start()
        time.sleep(0.05)
        t0 = time.monotonic()
        resp = client.post(f"/api/v1/runs/{run_id}/cancel")
        assert resp.status_code == 200 and resp.json()["status"] == "cancelled"
        assert time.monotonic() - t0 < 5.0
        watcher.join(timeout=3.0)
        assert not watcher.is_alive() and "run.cancelled" in events_seen

        approval_ir = json.loads(json.dumps(INVOICE_APPROVAL_TEMPLATE_IR))
        rid2 = client.post("/api/v1/workflows/cancel_wf2/runs", json={"ir": approval_ir, "input": _INVOICE_INPUT}).json()["run_id"]
        _wait_status(client, rid2, ("interrupted",))
        assert client.post(f"/api/v1/runs/{rid2}/cancel").status_code == 200
        assert client.get("/api/v1/interrupts", params={"status": "pending", "run_id": rid2}).json()["interrupts"] == []
        stored_types = [e["type"] for e in asyncio.run(client.app.state.storage.list_events(rid2))]
        assert stored_types.count("run.cancelled") == 1


def test_d4_compose_single_replica_healthcheck_and_restart_policy() -> None:
    """Compose file pins 1 replica, single uvicorn worker, urllib healthcheck, and restart."""
    path = Path(__file__).resolve().parents[2] / "deploy" / "docker-compose.single.yml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    svc = doc["services"]["workflow-platform"]
    assert svc["deploy"]["replicas"] == 1
    assert svc["restart"] == "unless-stopped"
    assert svc["healthcheck"]["test"] and "urllib.request" in " ".join(svc["healthcheck"]["test"])
    assert "/api/v1/health" in " ".join(svc["healthcheck"]["test"])
    cmd = svc["command"]
    assert "--workers" in cmd and cmd[cmd.index("--workers") + 1] == "1"
    env_map = svc["environment"]
    assert ":?" in str(env_map["DATABASE_URL"])
    assert env_map["CHECKPOINTER_MODE"] == "postgres"
    assert env_map["SINGLE_INSTANCE_LOCK"] == "true"


def test_platform_settings_from_env_and_create_app_default_pure(monkeypatch: pytest.MonkeyPatch) -> None:
    """`from_env` parses DATABASE_URL/CHECKPOINTER_MODE/SINGLE_INSTANCE_LOCK; `create_app()` ignores env."""
    env_keys = (
        "DATABASE_URL",
        "WORKFLOW_PLATFORM_DATABASE_URL",
        "CHECKPOINTER_MODE",
        "WORKFLOW_PLATFORM_CHECKPOINTER_MODE",
        "SINGLE_INSTANCE_LOCK",
        "WORKFLOW_PLATFORM_SINGLE_INSTANCE_LOCK",
    )
    for key in env_keys:
        monkeypatch.delenv(key, raising=False)
    empty_cfg = PlatformSettings.from_env()
    assert empty_cfg == PlatformSettings(checkpointer_mode="memory", database_url=None, single_instance_lock=False)

    dsn = "postgresql://postgres:postgres@127.0.0.1:55432/workflow_t22"
    monkeypatch.setenv("DATABASE_URL", dsn)
    monkeypatch.delenv("SINGLE_INSTANCE_LOCK", raising=False)
    pg_cfg = PlatformSettings.from_env()
    assert pg_cfg.database_url == dsn and pg_cfg.checkpointer_mode == "postgres" and pg_cfg.single_instance_lock is True

    monkeypatch.setenv("SINGLE_INSTANCE_LOCK", "off")
    assert PlatformSettings.from_env().single_instance_lock is False
    monkeypatch.setenv("SINGLE_INSTANCE_LOCK", "YES")
    assert PlatformSettings.from_env().single_instance_lock is True
    monkeypatch.setenv("CHECKPOINTER_MODE", "memory")
    assert PlatformSettings.from_env().checkpointer_mode == "memory"

    # Explicit create_app() without settings never reads env even when DATABASE_URL is set.
    with TestClient(create_app()) as client:
        assert isinstance(client.app.state.storage, InMemoryStorage)
        assert client.get("/api/v1/health").status_code == 200
    # Explicit settings with database_url keep single_instance_lock default False.
    explicit_cfg = PlatformSettings(database_url=dsn)
    assert explicit_cfg.single_instance_lock is False


def test_default_lifespan_does_not_run_destructive_reconcile_without_flag() -> None:
    """With default `single_instance_lock=False`, pre-existing running rows are not mass-failed."""
    storage = InMemoryStorage()
    asyncio.run(storage.create_run(_run_record("keep_running_row", status="running", node_states={"n": {"status": "running"}})))
    with TestClient(create_app(storage=storage)) as client:
        assert client.get("/api/v1/runs/keep_running_row").json()["status"] == "running"
