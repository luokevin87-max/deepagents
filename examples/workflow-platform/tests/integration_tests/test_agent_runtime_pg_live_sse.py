"""Live TCP uvicorn SSE disconnect/reconnect, thread busy 409, and cancel tests on Postgres."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterator

import httpx
import psycopg
import pytest

DSN = os.environ.get("WORKFLOW_PLATFORM_TEST_PG_DSN", "")
ROOT = Path(__file__).resolve().parents[2]


def _pg_available() -> bool:
    if not DSN:
        return False
    try:
        with psycopg.connect(DSN, connect_timeout=3) as conn:
            dbname = str(conn.execute("SELECT current_database()").fetchone()[0])
    except (psycopg.Error, OSError):
        return False
    return dbname == "workflow_t22" or dbname.startswith("workflow_agent_")


_PG_AVAILABLE = _pg_available()
pytestmark = pytest.mark.skipif(not _PG_AVAILABLE, reason="需要可达的 workflow_t22 或 workflow_agent_* Postgres 测试库")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_ready(base_url: str, proc: subprocess.Popen[Any], log_path: Path, timeout: float = 40.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            tail = log_path.read_text(errors="replace")[-4000:]
            msg = f"uvicorn exited early ({proc.returncode}): {tail}"
            raise AssertionError(msg)
        try:
            with httpx.Client(timeout=2.0) as probe:
                resp = probe.get(f"{base_url}/api/v1/agent-runtime/models")
                if resp.status_code == 200:
                    return
        except httpx.HTTPError:
            time.sleep(0.2)
    tail = log_path.read_text(errors="replace")[-4000:]
    msg = f"uvicorn did not become ready in {timeout}s: {tail}"
    raise AssertionError(msg)


def _iter_sse(resp: httpx.Response) -> Iterator[dict[str, Any]]:
    frame: dict[str, Any] = {}
    data_lines: list[str] = []
    for line in resp.iter_lines():
        if line == "":
            if frame or data_lines:
                if data_lines:
                    frame["data"] = json.loads("\n".join(data_lines))
                yield frame
            frame = {}
            data_lines = []
            continue
        if line.startswith(":"):
            continue
        if line.startswith("id:"):
            frame["id"] = int(line[3:].strip())
        elif line.startswith("event:"):
            frame["event"] = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())


def _cleanup_rows(agent_ids: list[str]) -> None:
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute(
            "DELETE FROM agent_chat_events WHERE run_id IN (SELECT run_id FROM agent_chat_runs WHERE agent_id = ANY(%s)) "
            "OR thread_id IN (SELECT thread_id FROM agent_threads WHERE agent_id = ANY(%s))",
            (agent_ids, agent_ids),
        )
        conn.execute("DELETE FROM agent_run_requests WHERE run_id IN (SELECT run_id FROM agent_chat_runs WHERE agent_id = ANY(%s))", (agent_ids,))
        conn.execute("DELETE FROM agent_approvals WHERE agent_id = ANY(%s)", (agent_ids,))
        conn.execute("DELETE FROM agent_chat_runs WHERE agent_id = ANY(%s)", (agent_ids,))
        conn.execute("DELETE FROM agent_threads WHERE agent_id = ANY(%s)", (agent_ids,))
        conn.execute("DELETE FROM agent_drafts WHERE agent_id = ANY(%s)", (agent_ids,))


@pytest.fixture(scope="module")
def live_server() -> Iterator[str]:
    if not _PG_AVAILABLE:
        pytest.skip("PG unavailable")
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    log_dir = Path(tempfile.mkdtemp(prefix="t04_pg_uvicorn_"))
    log_path = log_dir / "uvicorn.log"
    log_fh = log_path.open("wb")
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env.update(
        {
            "DATABASE_URL": DSN,
            "CHECKPOINTER_MODE": "postgres",
            "SINGLE_INSTANCE_LOCK": "true",
            "WORKFLOW_PLATFORM_DATABASE_URL": DSN,
            "WORKFLOW_PLATFORM_CHECKPOINTER_MODE": "postgres",
        }
    )
    proc = subprocess.Popen(  # noqa: S603 - fixed local interpreter uvicorn invocation
        [sys.executable, "-m", "uvicorn", "workflow_platform.server.app:app", "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=str(ROOT),
        env=env,
        stdout=log_fh,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        _wait_ready(base_url, proc, log_path)
        yield base_url
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
        log_fh.close()
        shutil.rmtree(log_dir, ignore_errors=True)


def _create_thread(base_url: str, agent_id: str) -> str:
    with httpx.Client(base_url=base_url, timeout=30.0) as client:
        spec = {
            "agent_id": agent_id,
            "title": "PG SSE 演示",
            "model": "offline-demo",
            "system_prompt": "你是流式演示助手",
            "no_progress_threshold": 0,
        }
        draft = client.post("/api/v1/agents", json={"spec": spec})
        assert draft.status_code == 200, draft.text
        thread = client.post("/api/v1/agent-runtime/threads", json={"agent_id": agent_id, "use_draft": True})
        assert thread.status_code == 200, thread.text
        return str(thread.json()["thread_id"])


def test_agent_runtime_pg_live_disconnect_reconnect_gapless_and_background_finish(live_server: str) -> None:
    agent_id = f"t04_pg_sse_{uuid.uuid4().hex[:10]}"
    tid = _create_thread(live_server, agent_id)
    url = f"/api/v1/agent-runtime/threads/{tid}/runs/stream"
    last_seq = 0
    run_id = ""
    try:
        with httpx.Client(base_url=live_server, timeout=30.0) as client:
            with client.stream("POST", url, json={"input": "你好, 给我一段较长的流式回复", "request_id": uuid.uuid4().hex}) as resp:
                assert resp.status_code == 200
                deltas = 0
                for frame in _iter_sse(resp):
                    if frame.get("event") == "run.started":
                        run_id = str(frame["data"]["run_id"])
                    if frame.get("event") == "message.delta":
                        deltas += 1
                    last_seq = int(frame.get("id") or last_seq)
                    if deltas >= 2:
                        break
            assert run_id and last_seq >= 2

            deadline = time.monotonic() + 20.0
            status = ""
            while time.monotonic() < deadline:
                row = client.get(f"/api/v1/agent-runtime/runs/{run_id}").json()
                status = str(row["status"])
                if status in ("succeeded", "failed", "cancelled"):
                    break
                time.sleep(0.1)
            assert status == "succeeded", f"background did not succeed after client disconnect: {status}"
            stored = client.get(f"/api/v1/agent-runtime/runs/{run_id}/events", params={"after_seq": 0}).json()["events"]
            assert any(e["type"] == "run.completed" for e in stored)
            assert int(stored[-1]["seq"]) > last_seq

            with client.stream("GET", f"/api/v1/agent-runtime/runs/{run_id}/stream", headers={"Last-Event-ID": str(last_seq)}) as resp2:
                assert resp2.status_code == 200
                replay = list(_iter_sse(resp2))
            seqs = [int(f["id"]) for f in replay]
            assert seqs == list(range(last_seq + 1, last_seq + 1 + len(seqs))), (last_seq, seqs)
            assert replay[-1]["event"] == "run.completed"
            assert all(f["data"].get("run_id") in (None, run_id) for f in replay)
    finally:
        _cleanup_rows([agent_id])


def test_agent_runtime_pg_live_concurrent_busy_409_and_cancel_idempotent_fast(live_server: str) -> None:
    agent_id = f"t04_pg_busy_{uuid.uuid4().hex[:10]}"
    tid = _create_thread(live_server, agent_id)
    url = f"/api/v1/agent-runtime/threads/{tid}/runs/stream"
    run_id = ""
    try:
        with httpx.Client(base_url=live_server, timeout=30.0) as client_a, httpx.Client(base_url=live_server, timeout=30.0) as client_b:
            with client_a.stream("POST", url, json={"input": "慢速回复用于并发互斥验证", "request_id": uuid.uuid4().hex}) as resp_a:
                assert resp_a.status_code == 200
                deltas = 0
                reader_a = _iter_sse(resp_a)
                for frame in reader_a:
                    if frame.get("event") == "run.started":
                        run_id = str(frame["data"]["run_id"])
                    if frame.get("event") == "message.delta":
                        deltas += 1
                        break
                assert run_id and deltas >= 1

                busy_resp = client_b.post(url, json={"input": "并发第二请求", "request_id": uuid.uuid4().hex})
                assert busy_resp.status_code == 409, busy_resp.text
                assert "thread_busy" in busy_resp.text and "进行中的" in busy_resp.text

                t0 = time.monotonic()
                cancel1 = client_b.post(f"/api/v1/agent-runtime/runs/{run_id}/cancel")
                elapsed = time.monotonic() - t0
                assert cancel1.status_code == 200 and elapsed < 5.0
                assert cancel1.json()["status"] == "cancelled"

                # Drain remaining stream frames (should end promptly on terminal run.cancelled).
                seen_events = [frame.get("event") for frame in reader_a]
                assert "run.cancelled" in seen_events

            cancel2 = client_b.post(f"/api/v1/agent-runtime/runs/{run_id}/cancel")
            assert cancel2.status_code == 200 and cancel2.json()["idempotent"] is True
            stored = client_b.get(f"/api/v1/agent-runtime/runs/{run_id}/events").json()["events"]
            assert sum(1 for e in stored if e["type"] == "run.cancelled") == 1
            row = client_b.get(f"/api/v1/agent-runtime/runs/{run_id}").json()
            assert row["status"] == "cancelled"

            # Thread is immediately reusable and succeeded run rejects cancel with 409.
            ok_resp = client_b.post(url, json={"input": "取消后重新发起", "request_id": uuid.uuid4().hex})
            assert ok_resp.status_code == 200 and "run.completed" in ok_resp.text
            ok_run_id = ""
            for block in ok_resp.text.split("\n\n"):
                for line in block.splitlines():
                    if line.startswith("data:") and "run_id" in line and not ok_run_id:
                        ok_run_id = json.loads(line[5:].strip())["run_id"]
            conflict = client_b.post(f"/api/v1/agent-runtime/runs/{ok_run_id}/cancel")
            assert conflict.status_code == 409
    finally:
        _cleanup_rows([agent_id])
