"""Concurrent resume race protection: one interrupt_id advances graph at most once."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from fastapi.testclient import TestClient

from workflow_platform.ir.template_data import INVOICE_APPROVAL_TEMPLATE_IR
from workflow_platform.server import create_app


def test_concurrent_double_resume_executes_graph_once() -> None:
    with TestClient(create_app()) as client:
        started = client.post(
            "/api/v1/workflows/invoice_approval/runs",
            json={
                "ir": INVOICE_APPROVAL_TEMPLATE_IR,
                "input": {"invoice_no": "INV-RACE-1", "amount": 120000, "seller": "并发供应商"},
            },
        ).json()
        run_id = started["run_id"]
        for _ in range(200):
            detail: dict[str, Any] = client.get(f"/api/v1/runs/{run_id}").json()
            if detail.get("status") == "interrupted":
                break
        iid = client.get(f"/api/v1/interrupts?status=pending&run_id={run_id}").json()["interrupts"][0]["interrupt_id"]
        url = f"/api/v1/runs/{run_id}/interrupts/{iid}/resume"

        def send(tag: str) -> int:
            resp = client.post(url, json={"decision": "approve", "comment": tag, "request_id": f"race-{tag}"})
            return resp.status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(send, ["a", "b"]))
        assert sorted(statuses) == [200, 409]

        with client.stream("GET", f"/api/v1/runs/{run_id}/stream") as resp:
            events = [json.loads(line[6:]) for line in resp.iter_lines() if line.startswith("data: ")]
        assert sum(1 for e in events if e["type"] == "run.resumed") == 1
        assert sum(1 for e in events if e["type"] == "node.started" and e["data"]["node_id"] == "approved_summary") == 1
        assert sum(1 for e in events if e["type"] == "run.completed") == 1
