"""Live integration test for module-level `uvicorn ...:app` env config and lock.

Requires `WORKFLOW_PLATFORM_TEST_PG_DSN` targeting `workflow_t22`. Verifies that the
exact compose-style module `app` reads environment variables into real Postgres and
that a second uvicorn process with `SINGLE_INSTANCE_LOCK=true` is rejected.
"""

from __future__ import annotations

import contextlib
import os
import signal
import socket
import subprocess
import sys
import time
import uuid
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from io import BufferedWriter
from pathlib import Path

import httpx
import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict

from workflow_platform.ir.template_data import INVOICE_APPROVAL_TEMPLATE_IR

DSN = os.environ.get("WORKFLOW_PLATFORM_TEST_PG_DSN", "")
PKG_ROOT = Path(__file__).resolve().parents[2]


def _allowed_dsn() -> bool:
    if not DSN:
        return False
    try:
        with psycopg.connect(DSN, connect_timeout=3) as conn:
            conn.execute("SELECT 1")
        return conninfo_to_dict(DSN).get("dbname") == "workflow_t22"
    except psycopg.Error:
        return False


pytestmark = pytest.mark.skipif(not _allowed_dsn(), reason="Set WORKFLOW_PLATFORM_TEST_PG_DSN to reachable workflow_t22")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _child_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "WORKFLOW_PLATFORM_DATABASE_URL", "WEB_CONCURRENCY")}
    env.update(
        {
            "DATABASE_URL": DSN,
            "CHECKPOINTER_MODE": "postgres",
            "SINGLE_INSTANCE_LOCK": "true",
            "UVICORN_WORKERS": "1",
        }
    )
    return env


def _spawn(port: int, log_path: Path) -> tuple[subprocess.Popen[bytes], BufferedWriter]:
    log_file = log_path.open("wb")
    proc = subprocess.Popen(  # noqa: S603 - fixed python -m uvicorn command
        [
            sys.executable,
            "-m",
            "uvicorn",
            "workflow_platform.server.app:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--workers",
            "1",
        ],
        cwd=str(PKG_ROOT),
        env=_child_env(),
        stdout=log_file,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    return proc, log_file


def _stop_group(proc: subprocess.Popen[bytes], log_file: BufferedWriter) -> None:
    if proc.poll() is None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=10)
    log_file.close()


def _wait_ready(port: int, proc: subprocess.Popen[bytes], log_path: Path, timeout_s: float = 60.0) -> None:
    deadline = time.monotonic() + timeout_s
    with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=2.0) as client:
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                text = log_path.read_text(encoding="utf-8", errors="replace")[-4000:]
                msg = f"uvicorn 提前退出 ({proc.returncode}): {text}"
                raise AssertionError(msg)
            try:
                if client.get("/api/v1/health").status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.2)
    msg = f"uvicorn {port} 在 {timeout_s}s 内未就绪: {log_path.read_text(errors='replace')[-2000:]}"
    raise AssertionError(msg)


def test_module_app_reads_env_into_postgres_and_second_uvicorn_rejected(tmp_path: Path) -> None:
    """Module `app` persists drafts/audit to PG and refuses a second locked uvicorn."""
    prefix = f"t22_envapp_{uuid.uuid4().hex[:10]}"
    wf_id = f"{prefix}_wf"
    port1, port2 = _free_port(), _free_port()
    log1, log2 = tmp_path / "uvicorn1.log", tmp_path / "uvicorn2.log"
    proc1, fh1 = _spawn(port1, log1)
    proc2: subprocess.Popen[bytes] | None = None
    fh2: BufferedWriter | None = None
    try:
        _wait_ready(port1, proc1, log1)
        with httpx.Client(base_url=f"http://127.0.0.1:{port1}", timeout=10.0) as client:
            created = client.post(
                "/api/v1/workflows",
                json={"workflow_id": wf_id, "title": "环境变量集成测试", "draft_ir": INVOICE_APPROVAL_TEMPLATE_IR},
                headers={"X-User-Id": "env_tester", "X-User-Role": "publisher", "X-Request-ID": f"{prefix}-req"},
            )
            assert created.status_code == 200, created.text

        # Direct SQL proof that draft landed in Postgres workflow_t22, not InMemoryStorage.
        with psycopg.connect(DSN) as conn:
            row = conn.execute("SELECT revision, updated_by FROM workflow_drafts WHERE workflow_id=%s", (wf_id,)).fetchone()
        assert row is not None and int(row[0]) == 1 and row[1] == "env_tester"

        deadline = time.monotonic() + 5.0
        audit_rows: list[object] = []
        with httpx.Client(base_url=f"http://127.0.0.1:{port1}", timeout=5.0) as client:
            while time.monotonic() < deadline:
                resp = client.get("/api/v1/audit-events", params={"target_id": wf_id}, headers={"X-User-Role": "admin"})
                assert resp.status_code == 200
                audit_rows = resp.json()["events"]
                if audit_rows:
                    break
                time.sleep(0.1)
        assert any(ev["action"] == "draft.create" and ev["actor_id"] == "env_tester" for ev in audit_rows)

        # Start a second uvicorn with identical lock-enabled env: must exit non-zero with lock message.
        proc2, fh2 = _spawn(port2, log2)
        try:
            code2 = proc2.wait(timeout=15)
        except subprocess.TimeoutExpired:
            msg = "第二个 uvicorn 未被单实例锁拒绝, 15s 后仍在运行"
            raise AssertionError(msg) from None
        assert code2 != 0
        log_text = log2.read_text(encoding="utf-8", errors="replace")
        assert "advisory lock" in log_text, log_text[-3000:]

        # First process remains healthy after rejecting the second.
        assert httpx.get(f"http://127.0.0.1:{port1}/api/v1/health", timeout=3.0).status_code == 200
    finally:
        if proc2 is not None and fh2 is not None:
            _stop_group(proc2, fh2)
        _stop_group(proc1, fh1)
        with psycopg.connect(DSN) as conn:
            conn.execute("DELETE FROM audit_events WHERE target_id=%s", (wf_id,))
            conn.execute("DELETE FROM workflow_drafts WHERE workflow_id=%s", (wf_id,))
            conn.commit()
        for port in (port1, port2):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.settimeout(1.0)
                assert sock.connect_ex(("127.0.0.1", port)) != 0, f"端口 {port} 仍有进程监听"
