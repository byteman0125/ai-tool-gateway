import asyncio
import json
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, TypeVar

import asyncpg
import httpx

from app.calls import hash_input

T = TypeVar("T")

ECHO_SCHEMA = {
    "type": "object",
    "properties": {"message": {"type": "string"}},
    "required": ["message"],
    "additionalProperties": False,
}
ALL_FILTERS = ["size_limit", "url_guard", "injection_check", "pii_masking", "untrusted_output"]


def echo_tool(stubs_url: str, **changes) -> dict:
    return {"url": f"{stubs_url}/echo", "input_schema": ECHO_SCHEMA, "risk_level": "read", "safe_to_resend": True, **changes}


def allow(api: httpx.Client, agent: str, *tools: str) -> None:
    api.put(f"/agents/{agent}/permissions", json={"tools": list(tools)}).raise_for_status()


def register_echo(api: httpx.Client, stubs_url: str, **changes) -> None:
    """Register the echo tool and let agent-1 call it."""
    api.put("/tools/echo", json=echo_tool(stubs_url, **changes)).raise_for_status()
    allow(api, "agent-1", "echo")


def call_echo(api: httpx.Client, agent: str = "agent-1", tool: str = "echo", message: str = "hello") -> httpx.Response:
    return api.post(f"/tools/{tool}/calls", json={"input": {"message": message}}, headers={"X-Agent-Id": agent})


def register_slow(api: httpx.Client, stubs_url: str, seconds: float, slow_config: dict | None = None, **changes) -> None:
    """Register the slow tool, make it take exactly this long, and let agent-1 call it."""
    tool = {"url": f"{stubs_url}/slow", "input_schema": ECHO_SCHEMA, "risk_level": "read", "safe_to_resend": True, **changes}
    api.put("/tools/slow", json=tool).raise_for_status()
    allow(api, "agent-1", "slow")
    config = {"min_seconds": seconds, "max_seconds": seconds, **(slow_config or {})}
    httpx.post(f"{stubs_url}/config/slow", json=config).raise_for_status()


def register_flaky(api: httpx.Client, stubs_url: str, flaky_config: dict, **changes) -> None:
    """Register the flaky tool, set how it fails, and let agent-1 call it."""
    tool = {"url": f"{stubs_url}/flaky", "input_schema": ECHO_SCHEMA, "risk_level": "read", "safe_to_resend": True, **changes}
    api.put("/tools/flaky", json=tool).raise_for_status()
    allow(api, "agent-1", "flaky")
    httpx.post(f"{stubs_url}/config/flaky", json=flaky_config).raise_for_status()


def insert_running_call(
    agent: str,
    tool: str,
    key: str | None,
    tool_input: dict,
    lease_seconds: float = 3600,
    attempts: int = 0,
    attempt_in_flight: bool = False,
) -> str:
    """Put a running call straight into the database, as a gateway process would have left it.

    The default lease is an hour, which looks like a live owner that never finishes.
    A negative lease looks like an owner that died.
    """
    call_id = str(uuid.uuid4())

    async def insert() -> None:
        connection = await asyncpg.connect(os.environ["DATABASE_URL"])
        try:
            await connection.execute(
                "INSERT INTO calls (id, agent_id, tool_name, idempotency_key, input_hash, input, state, "
                "                   lease_token, lease_expires_at, attempts, attempt_in_flight, request_id) "
                "VALUES ($1, $2, $3, $4, $5, $6::jsonb, 'running', "
                "        $7, clock_timestamp() + make_interval(secs => $8::float8), $9, $10, 'test-request')",
                call_id, agent, tool, key, hash_input(tool_input), json.dumps(tool_input),
                str(uuid.uuid4()), lease_seconds, attempts, attempt_in_flight,
            )  # fmt: skip
        finally:
            await connection.close()

    asyncio.run(insert())
    return call_id


def database(sql: str, *values) -> list[dict]:
    """Run one statement straight on Postgres, as someone with database access would."""

    async def run() -> list[dict]:
        connection = await asyncpg.connect(os.environ["DATABASE_URL"])
        try:
            return [dict(row) for row in await connection.fetch(sql, *values)]
        finally:
            await connection.close()

    return asyncio.run(run())


def audit_records() -> list[dict]:
    """Every audit record, oldest first, with its text parsed."""
    return [{"seq": row["seq"], **json.loads(row["record"])} for row in database("SELECT seq, record FROM audit_log ORDER BY seq")]


def stub_history(stubs_url: str, tool: str) -> list[dict]:
    return httpx.get(f"{stubs_url}/history/{tool}").json()["requests"]


def stub_stats(stubs_url: str, tool: str) -> dict:
    return httpx.get(f"{stubs_url}/stats").json()[tool]


def echo_stats(stubs_url: str) -> dict:
    return stub_stats(stubs_url, "echo")


def wait_until(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() >= deadline:
            raise AssertionError(f"condition was still false after {timeout} s")
        time.sleep(0.02)


def echo_requests(stubs_url: str) -> int:
    return echo_stats(stubs_url)["requests"]


def error_of(response: httpx.Response) -> dict:
    return response.json()["error"]


def field_paths(response: httpx.Response) -> list[str]:
    return [field["path"] for field in error_of(response)["details"]["fields"]]


def fire_at_once(count: int, send: Callable[[int], T]) -> list[T]:
    """Run send(0..count-1) on separate threads that are all released at the same moment."""
    barrier = threading.Barrier(count)

    def wait_then_send(index: int) -> T:
        barrier.wait()
        return send(index)

    with ThreadPoolExecutor(max_workers=count) as threads:
        return list(threads.map(wait_then_send, range(count)))
