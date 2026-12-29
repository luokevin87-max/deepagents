"""Live Postgres integration tests for dynamic workflow assets, interrupts, and runs."""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from collections import Counter
from typing import TYPE_CHECKING, Any, Self

import psycopg
import pytest
from fastapi.testclient import TestClient
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from workflow_platform.server import PlatformSettings, create_app
from workflow_platform.storage.base import InterruptConflictError

if TYPE_CHECKING:
    from collections.abc import Sequence

    from langchain_core.callbacks import CallbackManagerForLLMRun
    from langchain_core.messages import BaseMessage

DSN = os.environ.get("WORKFLOW_PLATFORM_TEST_PG_DSN") or "postgresql://postgres:postgres@127.0.0.1:55432/workflow_t20"


def _pg_reachable() -> bool:
    try:
        with psycopg.connect(DSN, connect_timeout=3) as conn:
            conn.execute("SELECT 1")
    except psycopg.Error:
        return False
    else:
        return True


pytestmark = pytest.mark.skipif(not _pg_reachable(), reason=f"Postgres not reachable at configured DSN ({DSN})")


class _ChildModel(BaseChatModel):
    def __init__(self, calls: Counter[str]) -> None:
        super().__init__()
        self._calls = calls

    @property
    def _llm_type(self) -> str:
        return "pg-hitl-child"

    def bind_tools(self, tools: Sequence[object], **kwargs: object) -> Self:
        del tools, kwargs
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: object,
    ) -> ChatResult:
        del stop, run_manager, kwargs
        names = [str(m.name) for m in messages if m.type == "tool"]
        self._calls["model"] += 1
        if "work" not in names:
            msg = AIMessage(
                content="",
                tool_calls=[{"name": "work", "args": {"q": "x"}, "id": "pg_call_work_1"}],
                usage_metadata={"input_tokens": 12, "output_tokens": 5, "total_tokens": 17},
                response_metadata={"model_name": "pg-child-model"},
            )
        elif "sensitive_write" not in names:
            msg = AIMessage(
                content="",
                tool_calls=[{"name": "sensitive_write", "args": {"path": "reports/a.txt"}, "id": "pg_call_sens_1"}],
                usage_metadata={"input_tokens": 18, "output_tokens": 6, "total_tokens": 24},
                response_metadata={"model_name": "pg-child-model"},
            )
        else:
            msg = AIMessage(
                content="pg child done",
                usage_metadata={"input_tokens": 8, "output_tokens": 3, "total_tokens": 11},
                response_metadata={"model_name": "pg-child-model"},
            )
        return ChatResult(generations=[ChatGeneration(message=msg)])


def _subagents(calls: Counter[str]) -> list[dict[str, Any]]:
    @tool
    def work(q: str) -> str:
        """Read-only lookup tool."""
        calls["work"] += 1
        return f"ok:{q}"

    @tool
    def sensitive_write(path: str) -> str:
        """Sensitive write requiring HITL approval."""
        calls["sensitive_write"] += 1
        return f"wrote:{path}"

    return [
        {
            "name": "analyst",
            "description": "pg analyst",
            "model": _ChildModel(calls),
            "tools": [work, sensitive_write],
            "interrupt_on": {"sensitive_write": True},
        }
    ]


def _script(name: str, extra: str = "") -> str:
    return f"""const meta = {{ name: "{name}", description: "pg dyn", phases: ["准备", "执行"] }};
phase("准备");
const r = await task({{ description: "do", subagentType: "analyst" }});
phase("执行");
return {{ r: r{extra} }};
"""


def _wait_status(client: TestClient, run_id: str, wanted: str, timeout: float = 15.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    detail: dict[str, Any] = {}
    while time.monotonic() < deadline:
        detail = client.get(f"/api/v1/runs/{run_id}").json()
        if detail.get("status") == wanted:
            return detail
        if detail.get("status") == "failed":
            pytest.fail(f"run failed unexpectedly: {detail}")
        time.sleep(0.05)
    pytest.fail(f"run {run_id} did not reach {wanted}: {detail}")


SQL_INT_ROW = (
    "SELECT node_id, status, approver_role, payload->>'approval_kind', payload->>'langgraph_interrupt_id' FROM interrupts WHERE interrupt_id=%s"
)


def _launch_and_runtime_pause(client: TestClient, name: str) -> tuple[str, str, str]:
    run = client.post(f"/api/v1/dynamic-workflows/{name}/runs", json={"input": {"u": 1}, "version": 1}).json()
    rid = run["run_id"]
    assert run["status"] == "interrupted" and run["asset_version"] == 1 and run["root_run_id"] == rid
    launch_iid = run["interrupt_id"]
    with psycopg.connect(DSN) as conn:
        assert conn.execute(SQL_INT_ROW, (launch_iid,)).fetchone() == ("workflow_launch", "pending", "dept_manager", "workflow_launch", None)
        link_row = conn.execute(
            "SELECT run_id, langgraph_interrupt_id, approval_kind FROM dynamic_interrupt_meta WHERE interrupt_id=%s",
            (launch_iid,),
        ).fetchone()
        assert link_row == (rid, None, "workflow_launch")

    approved_launch = client.post(
        f"/api/v1/runs/{rid}/interrupts/{launch_iid}/resume",
        json={"decision": "approve", "comment": "ship", "request_id": "pg-launch-1"},
    )
    assert approved_launch.status_code == 200, approved_launch.text
    assert approved_launch.json()["status"] == "interrupted"
    _wait_status(client, rid, "interrupted")

    pending_rt = client.get(f"/api/v1/interrupts?status=pending&run_id={rid}").json()["interrupts"]
    assert len(pending_rt) == 1
    return rid, pending_rt[0]["interrupt_id"], pending_rt[0]["payload"]["langgraph_interrupt_id"]


def test_postgres_dynamic_immutable_assets_and_interrupt_rows() -> None:
    name = f"pgdyn_{uuid.uuid4().hex[:10]}"
    calls: Counter[str] = Counter()
    settings = PlatformSettings(checkpointer_mode="postgres", database_url=DSN)
    app = create_app(settings, subagents=_subagents(calls))
    with TestClient(app) as client:
        assert isinstance(client.app.state.checkpointer, AsyncPostgresSaver)
        s1 = _script(name)
        body = {"script": s1, "owner": "pg-owner", "risk": "high", "approved": True}
        v1 = client.post("/api/v1/dynamic-workflows", json=body)
        assert v1.status_code == 200, v1.text
        v1_data = v1.json()
        assert v1_data["version"] == 1 and v1_data["approval_required"] is True
        v1_idem = client.post("/api/v1/dynamic-workflows", json=body).json()
        assert v1_idem["version"] == 1

        s2 = _script(name, ", v: 2")
        v2_data = client.post("/api/v1/dynamic-workflows", json={**body, "script": s2}).json()
        assert v2_data["version"] == 2

        with psycopg.connect(DSN) as conn:
            rows = conn.execute("SELECT version, script, sha256 FROM dynamic_workflow_assets WHERE name=%s ORDER BY version", (name,)).fetchall()
            assert len(rows) == 2 and rows[0][1] == s1 and rows[1][1] == s2
            assert rows[0][2] != rows[1][2]

        # Run pinned to version 1: launch approval interrupt persisted in Postgres tables.
        assert calls["model"] == 0
        rid, rt_iid, lg_id = _launch_and_runtime_pause(client, name)
        assert calls["work"] == 1 and calls["sensitive_write"] == 0
        with psycopg.connect(DSN) as conn:
            rt_row = conn.execute(SQL_INT_ROW, (rt_iid,)).fetchone()
            assert rt_row[0] != "workflow_launch"
            assert rt_row[1] == "pending" and rt_row[2] == "finance_lead"
            assert rt_row[3] == "interrupt" and rt_row[4] == lg_id and lg_id
            meta_row = conn.execute(
                "SELECT approval_kind, langgraph_interrupt_id FROM dynamic_interrupt_meta WHERE interrupt_id=%s",
                (rt_iid,),
            ).fetchone()
            assert meta_row == ("interrupt", lg_id)

        # Concurrent resume against PostgresStorage: exactly one wins and executes side effect once.
        async def _race() -> list[Any]:
            mgr = client.app.state.dynamic_runner
            return await asyncio.gather(
                mgr.resume_run(rid, rt_iid, decision="approve", request_id="pg-race-a"),
                mgr.resume_run(rid, rt_iid, decision="approve", request_id="pg-race-b"),
                return_exceptions=True,
            )

        results = client.portal.call(_race)
        assert sum(isinstance(r, dict) for r in results) == 1
        assert sum(isinstance(r, InterruptConflictError) for r in results) == 1
        final = client.get(f"/api/v1/runs/{rid}").json()
        assert final["status"] == "succeeded"
        assert calls["work"] == 1 and calls["sensitive_write"] == 1

        with psycopg.connect(DSN) as conn:
            assert conn.execute("SELECT status FROM runs WHERE run_id=%s", (rid,)).fetchone() == ("succeeded",)
            run_meta = conn.execute("SELECT root_run_id, total_tokens, cost_usd FROM dynamic_run_meta WHERE run_id=%s", (rid,)).fetchone()
            assert run_meta[0] == rid and run_meta[1] > 0 and run_meta[2] > 0
            cost_rows = conn.execute("SELECT run_id, settled, total_tokens FROM dynamic_root_costs WHERE root_run_id=%s", (rid,)).fetchall()
            assert len(cost_rows) == 1 and cost_rows[0][0] == rid and cost_rows[0][1] is True and cost_rows[0][2] > 0
            resolved = conn.execute("SELECT status, decision FROM interrupts WHERE interrupt_id=%s", (rt_iid,)).fetchone()
            assert resolved == ("resolved", "approve")


def test_postgres_dynamic_launch_reject_and_parent_lineage() -> None:
    name = f"pgrej_{uuid.uuid4().hex[:10]}"
    calls: Counter[str] = Counter()
    settings = PlatformSettings(checkpointer_mode="postgres", database_url=DSN)
    app = create_app(settings, subagents=_subagents(calls))
    with TestClient(app) as client:
        reg = client.post("/api/v1/dynamic-workflows", json={"script": _script(name), "owner": "pg", "risk": "medium", "approved": True})
        assert reg.status_code == 200, reg.text

        run = client.post(f"/api/v1/dynamic-workflows/{name}/runs", json={"input": {}}).json()
        rid = run["run_id"]
        rej = client.post(
            f"/api/v1/runs/{rid}/interrupts/{run['interrupt_id']}/resume",
            json={"decision": "reject", "comment": "denied", "request_id": f"rej-{rid[:6]}"},
        )
        assert rej.status_code == 200 and rej.json()["status"] == "cancelled"
        assert rej.json()["error"].startswith("启动审批已驳回")
        with psycopg.connect(DSN) as conn:
            assert conn.execute("SELECT status FROM runs WHERE run_id=%s", (rid,)).fetchone() == ("cancelled",)
            assert conn.execute("SELECT status, decision FROM interrupts WHERE interrupt_id=%s", (run["interrupt_id"],)).fetchone() == (
                "resolved",
                "reject",
            )
            cost = conn.execute("SELECT settled FROM dynamic_root_costs WHERE root_run_id=%s", (rid,)).fetchone()
            assert cost == (True,)

        # Parent (unpaused override) and child share root_run_id persisted in Postgres.
        parent = client.post(f"/api/v1/dynamic-workflows/{name}/runs", json={"input": {}, "require_launch_approval": False}).json()
        parent_id = parent["run_id"]
        parent_detail = client.get(f"/api/v1/runs/{parent_id}").json()
        assert parent_detail["root_run_id"] == parent_id

        child_resp = client.post(
            f"/api/v1/dynamic-workflows/{name}/runs",
            json={"input": {}, "require_launch_approval": False, "parent_run_id": parent_id},
        )
        assert child_resp.status_code == 200, child_resp.text
        child_id = child_resp.json()["run_id"]
        assert child_resp.json()["root_run_id"] == parent_id and child_resp.json()["parent_run_id"] == parent_id
        with psycopg.connect(DSN) as conn:
            row = conn.execute("SELECT parent_run_id, root_run_id FROM dynamic_run_meta WHERE run_id=%s", (child_id,)).fetchone()
            assert row == (parent_id, parent_id)
