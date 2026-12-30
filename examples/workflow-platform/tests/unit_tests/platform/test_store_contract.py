"""Observable contract tests for in-memory store, PG parity, DDL, and paths."""

from __future__ import annotations

import asyncio
import inspect
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from workflow_platform.platform.store_base import (
    AgentDraftConflictError,
    AgentRunConflictError,
    AgentStoreNotFoundError,
    PlatformStore,
    ThreadBusyError,
)
from workflow_platform.platform.store_memory import InMemoryPlatformStore
from workflow_platform.platform.store_paths import (
    ANONYMOUS_USER_ID,
    NS_SCENES,
    NS_SKILLS,
    skill_store_key,
    skill_store_path_in_source,
    skill_virtual_source,
    user_mem_namespace,
)
from workflow_platform.platform.store_pg import PLATFORM_DDL_SQL, PLATFORM_TABLE_NAMES, PlatformStorePG


def _public_async_methods(cls: type) -> set[str]:
    return {name for name, member in inspect.getmembers(cls, predicate=inspect.iscoroutinefunction) if not name.startswith("_")}


def test_pg_and_memory_public_async_method_sets_match() -> None:
    pg = _public_async_methods(PlatformStorePG)
    mem = _public_async_methods(InMemoryPlatformStore)
    assert pg == mem
    assert "execute_tx" not in pg and "init" in pg and "save_draft" in pg


def test_ddl_contains_11_tables_partial_unique_and_no_bigserial_cursor() -> None:
    assert len(PLATFORM_TABLE_NAMES) == 11 and len(set(PLATFORM_TABLE_NAMES)) == 11
    assert "DROP " not in PLATFORM_DDL_SQL.upper() and "ALTER TABLE" in PLATFORM_DDL_SQL
    for table in PLATFORM_TABLE_NAMES:
        assert f"CREATE TABLE IF NOT EXISTS {table}" in PLATFORM_DDL_SQL
        assert "ALTER TABLE" in PLATFORM_DDL_SQL
    assert "WHERE status IN ('pending', 'running')" in PLATFORM_DDL_SQL
    assert "uq_agent_chat_runs_thread_request" in PLATFORM_DDL_SQL
    block = PLATFORM_DDL_SQL.split("CREATE TABLE IF NOT EXISTS agent_chat_events", 1)[1].split(");", 1)[0]
    assert "PRIMARY KEY (run_id, seq)" in block
    assert "BIGSERIAL" not in block.upper() and "SERIAL" not in block.upper()


def test_store_path_formulas_exact() -> None:
    assert NS_SKILLS == ("agent_platform", "skills")
    assert NS_SCENES == ("agent_platform", "scene_mem")
    assert skill_store_key("sk1", 2, "my-skill", "/SKILL.md") == "/sk1/v2/my-skill/SKILL.md"
    assert skill_virtual_source("sk1", 2) == "/skills/sk1/v2/"
    assert skill_store_path_in_source("my-skill", "/SKILL.md") == "my-skill/SKILL.md"
    with pytest.raises(ValueError, match="相对文件路径"):
        skill_store_key("sk1", 1, "my-skill", "../escape")
    with pytest.raises(ValueError, match="相对文件路径"):
        skill_store_key("sk1", 1, "my-skill", "a\\b")
    rt1 = SimpleNamespace(context={"user_id": "u1"})
    rt2 = SimpleNamespace(context=SimpleNamespace(user_id="u2"))
    rt3 = SimpleNamespace(context={})
    assert user_mem_namespace(rt1) == ("agent_platform", "user_mem", "u1")
    assert user_mem_namespace(rt2) == ("agent_platform", "user_mem", "u2")
    assert user_mem_namespace(rt3) == ("agent_platform", "user_mem", ANONYMOUS_USER_ID)


async def test_draft_optimistic_lock_atomic_and_crud() -> None:
    store = InMemoryPlatformStore()
    await store.init()
    draft = await store.create_draft(agent_id="agent_a", spec={"model": "m1"}, updated_by="u1")
    assert draft["revision"] == 1 and draft["spec_sha256"]
    draft["spec"]["model"] = "mutated"
    assert (await store.get_draft("agent_a"))["spec"]["model"] == "m1"

    results = await asyncio.gather(
        store.save_draft(agent_id="agent_a", spec={"model": "m2"}, expected_revision=1),
        store.save_draft(agent_id="agent_a", spec={"model": "m3"}, expected_revision=1),
        return_exceptions=True,
    )
    ok = [r for r in results if isinstance(r, dict)]
    conflicts = [r for r in results if isinstance(r, AgentDraftConflictError)]
    assert len(ok) == 1 and ok[0]["revision"] == 2 and len(conflicts) == 1
    assert len(await store.list_drafts()) == 1
    with pytest.raises(AgentStoreNotFoundError):
        await store.save_draft(agent_id="missing", spec={}, expected_revision=1)
    await store.delete_draft("agent_a")
    assert await store.get_draft("agent_a") is None
    await store.close()


async def test_versions_immutable_sha_idempotent_and_status_only() -> None:
    store = InMemoryPlatformStore()
    v1 = await store.insert_agent_version(agent_id="a1", version=1, spec={"model": "m"}, change_note="one")
    v2 = await store.insert_agent_version(agent_id="a1", version=2, spec={"model": "m2"})
    again = await store.insert_agent_version(agent_id="a1", version=99, spec={"model": "m"}, status="production")
    assert again["version"] == 1 and again["status"] == "staging"
    with pytest.raises(AgentDraftConflictError):
        await store.insert_agent_version(agent_id="a1", version=2, spec={"model": "different"})

    updated = await store.update_agent_version_status("a1", 2, "deprecated")
    assert updated["spec"] == {"model": "m2"} and updated["deprecated"] is True
    assert (await store.get_latest_agent_version("a1", include_deprecated=True))["version"] == 2
    assert (await store.get_latest_agent_version("a1", include_deprecated=False))["version"] == 1
    assert len(await store.list_agent_versions("a1", include_deprecated=False)) == 1
    assert v1["spec"] == {"model": "m"} and v2["spec"] == {"model": "m2"}


async def test_threads_assistants_runs_events_requests_and_approvals() -> None:
    store = InMemoryPlatformStore()
    await store.create_agent_thread(thread_id="th1", agent_id="a1", agent_version=1, user_id="u1")
    await store.touch_agent_thread("th1")
    assert (await store.list_agent_threads(user_id="u1", limit=10))[0]["thread_id"] == "th1"

    asst = await store.upsert_runtime_assistant(assistant_id="as1", config={"agent_id": "a1", "agent_version": 1})
    assert asst["graph_id"] == "agent_factory"
    assert len(await store.list_runtime_assistants()) == 1
    await store.delete_runtime_assistant("as1")
    assert await store.get_runtime_assistant("as1") is None

    run = await store.create_chat_run(run_id="r1", thread_id="th1", agent_id="a1", agent_version=1, request_id="req1")
    same = await store.create_chat_run(run_id="r_other", thread_id="th1", agent_id="a1", agent_version=1, request_id="req1")
    assert same["run_id"] == run["run_id"]
    with pytest.raises(ThreadBusyError):
        await store.create_chat_run(run_id="r2", thread_id="th1", agent_id="a1", agent_version=1, request_id="req2")

    assert await store.update_chat_run_status("r1", "interrupted") is True
    assert await store.get_chat_run("r1") and (await store.get_chat_run("r1"))["finished_at"] is None
    run2 = await store.create_chat_run(run_id="r2", thread_id="th1", agent_id="a1", agent_version=1, request_id="req2")
    assert run2["run_id"] == "r2"
    assert len(await store.list_chat_runs(thread_id="th1", status="pending")) == 1

    won = await asyncio.gather(
        store.update_chat_run_status("r1", "running", expected_status="interrupted"),
        store.update_chat_run_status("r1", "cancelled", expected_status="interrupted"),
    )
    assert sorted(won) == [False, True]
    assert await store.get_chat_run_by_request("th1", "req2")

    e2 = await store.append_chat_event(run_id="r1", seq=2, thread_id="th1", event_type="b", data={"v": 2})
    await store.append_chat_event(run_id="r1", seq=1, thread_id="th1", event_type="a", data={"v": 1})
    assert [e["seq"] for e in await store.list_chat_events("r1", after_seq=0)] == [1, 2]
    assert await store.list_chat_events("r1", after_seq=1, limit=1) == [e2]
    assert set(e2) == {"run_id", "seq", "type", "data", "ts"}

    req = await store.insert_agent_run_request(request_id="req2", run_id="r2", thread_id="th1", kind="resume")
    assert (await store.get_agent_run_request("req2"))["run_id"] == req["run_id"] == "r2"
    again = await store.insert_agent_run_request(request_id="req2", run_id="other", thread_id="th1", kind="new")
    assert again["run_id"] == "r2"

    ap = await store.insert_agent_approval({"lg_interrupt_id": "abc123", "run_id": "r1", "thread_id": "th1", "agent_id": "a1"})
    assert ap["status"] == "pending"
    assert (await store.update_agent_approval("abc123", status="resuming", expected_status="pending")) is True
    assert (await store.update_agent_approval("abc123", status="approved", expected_status="pending")) is False
    assert (await store.update_agent_approval("abc123", status="approved", expected_status="resuming", decisions=[{"type": "approve"}])) is True
    assert (await store.get_agent_approval("abc123"))["status"] == "approved"
    assert len(await store.list_agent_approvals(status="approved")) == 1
    await exercise_atomic_resume_contract(store)


async def exercise_atomic_resume_contract(store: PlatformStore) -> None:
    await store.create_agent_thread(thread_id="th_c", agent_id="a1", agent_version=1)
    await store.create_chat_run(run_id="run_c", thread_id="th_c", agent_id="a1", agent_version=1, request_id="new_c")
    assert await store.update_chat_run_status("run_c", "interrupted", expected_status="pending") is True
    for iid in ("ic1", "ic2"):
        row = await store.insert_agent_approval(
            {
                "lg_interrupt_id": iid,
                "run_id": "run_c",
                "thread_id": "th_c",
                "agent_id": "a1",
                "action_requests": [{"tool": iid}],
                "review_configs": [{"tool": "pay"}],
                "payload": {"p": iid},
                "decisions": None,
                "lease_until": None,
                "resolved_by": "",
                "resolved_at": None,
            }
        )
        assert row["payload"] == {"p": iid} and row["action_requests"] == [{"tool": iid}]
    pk_again = await store.insert_agent_approval(
        {
            "lg_interrupt_id": "ic1",
            "run_id": "run_c",
            "thread_id": "th_c",
            "agent_id": "a1",
            "payload": {"p": "other"},
        }
    )
    assert pk_again["payload"] == {"p": "ic1"}

    with pytest.raises((AgentDraftConflictError, AgentStoreNotFoundError)):
        await store.claim_chat_resume(run_id="run_c", thread_id="th_c", request_id="partial", lg_interrupt_ids=["ic1"])
    assert (await store.get_chat_run("run_c"))["status"] == "interrupted"
    assert all(r["status"] == "pending" for r in await store.list_agent_approvals(run_id="run_c"))

    results = await asyncio.gather(
        store.claim_chat_resume(run_id="run_c", thread_id="th_c", request_id="req_a", lg_interrupt_ids=["ic1", "ic2"]),
        store.claim_chat_resume(run_id="run_c", thread_id="th_c", request_id="req_b", lg_interrupt_ids=["ic1", "ic2"]),
        return_exceptions=True,
    )
    wins = [r for r in results if isinstance(r, dict)]
    busy = [r for r in results if isinstance(r, ThreadBusyError)]
    assert len(wins) == 1 and len(busy) == 1 and wins[0]["idempotent"] is False
    winner_req = wins[0]["approvals"][0]["request_id"]
    assert (await store.get_chat_run("run_c"))["status"] == "running"
    assert len(wins[0]["approvals"]) == 2 and all(a["status"] == "resuming" and a["lease_until"] for a in wins[0]["approvals"])

    replay = await store.claim_chat_resume(run_id="run_c", thread_id="th_c", request_id=winner_req, lg_interrupt_ids=["ic1", "ic2"])
    assert replay["idempotent"] is True and replay["run"]["status"] == "running"
    with pytest.raises(AgentDraftConflictError):
        await store.claim_chat_resume(run_id="other_run", thread_id="th_c", request_id=winner_req, lg_interrupt_ids=["ic1", "ic2"])
    with pytest.raises(ThreadBusyError):
        await store.claim_chat_resume(run_id="run_c", thread_id="th_c", request_id="req_loser2", lg_interrupt_ids=["ic1", "ic2"])

    released = await store.release_chat_resume_claim("run_c", winner_req)
    assert released == 2
    assert (await store.get_chat_run("run_c"))["status"] == "interrupted"
    assert all(
        a["status"] == "pending" and a["lease_until"] is None and a["resolved_at"] is None for a in await store.list_agent_approvals(run_id="run_c")
    )
    assert await store.get_agent_run_request(winner_req) is None

    reclaim = await store.claim_chat_resume(run_id="run_c", thread_id="th_c", request_id=winner_req, lg_interrupt_ids=["ic1", "ic2"])
    assert reclaim["idempotent"] is False
    assert await store.release_chat_resume_claim("run_c", winner_req, restore_interrupted=True) == 2

    await _check_claim_reap_and_consistency_edges(store)


async def _check_claim_reap_and_consistency_edges(store: PlatformStore) -> None:
    past = datetime.now(UTC) - timedelta(seconds=10)
    assert await store.update_agent_approval("ic1", status="resuming", expected_status="pending", request_id="exp_l", lease_until=past) is True
    assert await store.reap_expired_agent_approval_leases() >= 1
    ic1_after = await store.get_agent_approval("ic1")
    assert ic1_after["status"] == "pending" and ic1_after["lease_until"] is None

    future = datetime.now(UTC) + timedelta(seconds=300)
    await store.update_agent_approval("ic2", status="resuming", expected_status="pending", request_id="tmp_l", lease_until=future)
    await store.update_agent_approval("ic2", status="pending", expected_status="resuming", lease_until=None)
    assert (await store.get_agent_approval("ic2"))["lease_until"] is None

    assert await store.cancel_pending_agent_approvals("run_c", resolved_by="tester") == 2
    assert await store.cancel_pending_agent_approvals("run_c") == 0
    cancelled_rows = await store.list_agent_approvals(run_id="run_c", status="cancelled")
    assert len(cancelled_rows) == 2 and all(r["resolved_at"] and r["resolved_by"] == "tester" for r in cancelled_rows)

    await store.create_chat_run(run_id="run_dup", thread_id="th_dup", agent_id="a1", agent_version=1, request_id="rd1")
    with pytest.raises(AgentRunConflictError):
        await store.create_chat_run(run_id="run_dup", thread_id="th_other", agent_id="a1", agent_version=1, request_id="rd2")
    assert await store.update_chat_run_status("run_dup", "cancelled") is True
    first_finished = (await store.get_chat_run("run_dup"))["finished_at"]
    assert first_finished is not None
    assert await store.update_chat_run_status("run_dup", "failed") is True
    assert (await store.get_chat_run("run_dup"))["finished_at"] == first_finished

    env = await store.append_chat_event(run_id="run_c", seq=1, thread_id="th_c", event_type="run.started", data={"k": 1})
    listed = await store.list_chat_events("run_c", 0)
    assert len(listed) == 1 and set(listed[0]) == {"run_id", "seq", "type", "data", "ts"}
    assert set(env) == set(listed[0]) and datetime.fromisoformat(listed[0]["ts"])

    inserted_first = await store.insert_agent_approval(
        {
            "lg_interrupt_id": "req_u1",
            "run_id": "run_other",
            "thread_id": "th_c",
            "agent_id": "a1",
            "request_id": "uniq_req",
        }
    )
    assert inserted_first["lg_interrupt_id"] == "req_u1"
    duplicate_pk = await store.insert_agent_approval(
        {"lg_interrupt_id": "req_u1", "run_id": "run_other", "thread_id": "th_c", "agent_id": "a1", "request_id": "other_req"}
    )
    assert duplicate_pk["request_id"] == "uniq_req"
    second_same_req = await store.insert_agent_approval(
        {
            "lg_interrupt_id": "req_u2",
            "run_id": "run_other",
            "thread_id": "th_c",
            "agent_id": "a1",
            "request_id": "uniq_req",
        }
    )
    assert second_same_req["request_id"] == "uniq_req"

    await _check_shared_request_resolve(store)
    await _check_reap_end_to_end_retry(store)


async def _check_reap_end_to_end_retry(store: PlatformStore) -> None:
    await store.create_agent_thread(thread_id="th_reap", agent_id="a1", agent_version=1)
    await store.create_chat_run(run_id="run_reap", thread_id="th_reap", agent_id="a1", agent_version=1, request_id="req_reap_new")
    await store.insert_agent_run_request(request_id="req_reap_new", run_id="run_reap", thread_id="th_reap", kind="new")
    assert await store.update_chat_run_status("run_reap", "interrupted", expected_status="pending")
    for iid in ("ireap1", "ireap2"):
        await store.insert_agent_approval(
            {
                "lg_interrupt_id": iid,
                "run_id": "run_reap",
                "thread_id": "th_reap",
                "agent_id": "a1",
                "action_requests": [{"name": "tool_b", "args": {}}],
            }
        )
    claim = await store.claim_chat_resume(
        run_id="run_reap", thread_id="th_reap", request_id="req_reap_claim", lg_interrupt_ids=["ireap1", "ireap2"], lease_seconds=10
    )
    assert claim["idempotent"] is False
    with pytest.raises(AgentDraftConflictError):
        await store.claim_chat_resume(run_id="run_reap", thread_id="th_reap", request_id="req_reap_new", lg_interrupt_ids=["ireap1", "ireap2"])
    future_now = datetime.now(UTC) + timedelta(seconds=120)
    assert await store.reap_expired_agent_approval_leases(now=future_now) >= 2
    run_after = await store.get_chat_run("run_reap")
    assert run_after is not None and run_after["status"] == "interrupted"
    assert await store.get_agent_run_request("req_reap_claim") is None
    for iid in ("ireap1", "ireap2"):
        row = await store.get_agent_approval(iid)
        assert row is not None and row["status"] == "pending" and row["lease_until"] is None
    retry = await store.claim_chat_resume(run_id="run_reap", thread_id="th_reap", request_id="req_reap_retry", lg_interrupt_ids=["ireap1", "ireap2"])
    assert retry["idempotent"] is False
    assert await store.release_chat_resume_claim("run_reap", "req_reap_retry") == 2


async def _check_shared_request_resolve(store: PlatformStore) -> None:
    await store.create_agent_thread(thread_id="th_s", agent_id="a1", agent_version=1)
    await store.create_chat_run(run_id="run_shared", thread_id="th_s", agent_id="a1", agent_version=1, request_id="req_shared_new")
    assert await store.update_chat_run_status("run_shared", "interrupted", expected_status="pending")
    for iid in ("ish1", "ish2"):
        await store.insert_agent_approval(
            {
                "lg_interrupt_id": iid,
                "run_id": "run_shared",
                "thread_id": "th_s",
                "agent_id": "a1",
                "action_requests": [{"name": "tool_a", "args": {}}],
                "request_id": "batch_req_seed",
            }
        )
    claim = await store.claim_chat_resume(run_id="run_shared", thread_id="th_s", request_id="batch_req_shared", lg_interrupt_ids=["ish1", "ish2"])
    assert claim["idempotent"] is False and len(claim["approvals"]) == 2
    for iid in ("ish1", "ish2"):
        ok = await store.update_agent_approval(
            iid,
            status="approved",
            expected_status="resuming",
            decisions=[{"type": "approve"}],
            request_id="batch_req_shared",
            resolved_by="tester",
        )
        assert ok is True
    rows = [await store.get_agent_approval(iid) for iid in ("ish1", "ish2")]
    assert all(r is not None and r["status"] == "approved" and r["request_id"] == "batch_req_shared" for r in rows)


async def test_protocol_has_no_tx_lock_or_pool() -> None:
    forbidden = {"execute_tx", "transaction_lock", "pg_pool"}
    assert not (forbidden & set(PlatformStore.__dict__.keys()))
    assert not (forbidden & _public_async_methods(InMemoryPlatformStore))


def test_closed_pg_store_rejects_crud_without_reopening() -> None:
    pg = PlatformStorePG("postgresql://postgres:postgres@127.0.0.1:1/closed_test")
    with pytest.raises(RuntimeError, match="已关闭"):
        asyncio.run(_close_and_use(pg))


async def _close_and_use(pg: PlatformStorePG) -> None:
    await pg.close()
    await pg.list_runtime_assistants()
