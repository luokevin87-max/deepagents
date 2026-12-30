"""Dedicated single-worker uvicorn server factory for the D3 load baseline."""

from __future__ import annotations

import argparse
import asyncio
import os
from typing import TYPE_CHECKING, Any

import uvicorn
from psycopg.conninfo import conninfo_to_dict

from workflow_platform.registry import ToolDefinition, default_tool_registry
from workflow_platform.server import PlatformSettings, create_app
from workflow_platform.storage.postgres import PostgresStorage

if TYPE_CHECKING:
    from collections.abc import Mapping

    from fastapi import FastAPI

ALLOWED_LOAD_DB = "workflow_load_test"


def assert_load_database(dsn: str) -> None:
    """Refuse to run load benchmarks against any database other than `workflow_load_test`."""
    dbname = conninfo_to_dict(dsn).get("dbname")
    if dbname != ALLOWED_LOAD_DB:
        msg = f"负载基线只允许连接 {ALLOWED_LOAD_DB}, 当前 DSN 库名为 {dbname!r}"
        raise ValueError(msg)


def create_load_app(dsn: str, *, hold_seconds: float = 90.0) -> FastAPI:
    """Build an app backed by `PostgresStorage` + Postgres checkpointer with a controllable hold tool.

    The hold tool is an async offline runner (`asyncio.sleep`), so 20 concurrent
    runs stay genuinely `running` without blocking the event loop or calling any LLM.
    """
    assert_load_database(dsn)
    registry = default_tool_registry()

    async def hold_runner(inputs: Mapping[str, Any]) -> dict[str, Any]:
        seconds = float(inputs.get("hold_seconds") or hold_seconds)
        await asyncio.sleep(seconds)
        return {"held": True, "hold_seconds": seconds}

    registry.register(
        ToolDefinition(
            tool_id="load_hold_tool",
            title="负载压测可控慢工具",
            input_schema={"type": "object", "properties": {"hold_seconds": {"type": "number"}}},
            output_schema={"type": "object", "properties": {"held": {"type": "boolean"}}},
            runner=hold_runner,
            timeout_seconds=hold_seconds + 60.0,
        )
    )
    pg_storage = PostgresStorage(dsn, use_pool=True)
    return create_app(
        settings=PlatformSettings(checkpointer_mode="postgres", database_url=dsn, single_instance_lock=True),
        storage=pg_storage,
        tool_registry=registry,
        sse_heartbeat_interval=0.5,
    )


def main() -> None:
    """CLI entry point running exactly one uvicorn worker process."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsn", default="postgresql://postgres:postgres@127.0.0.1:55432/workflow_load_test")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--hold-seconds", type=float, default=120.0)
    args = parser.parse_args()
    app = create_load_app(args.dsn, hold_seconds=args.hold_seconds)
    # Ensure child process never inherits reload/worker env toggles.
    os.environ.pop("WEB_CONCURRENCY", None)
    uvicorn.run(app, host=args.host, port=args.port, workers=1, log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
