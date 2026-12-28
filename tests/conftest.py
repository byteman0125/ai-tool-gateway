import asyncio
import os
import subprocess
import sys

import asyncpg
import httpx
import pytest

from tests.servers import Server

GATEWAY_PORT = 8100
STUBS_PORT = 9100


def reset_database() -> None:
    async def truncate() -> None:
        connection = await asyncpg.connect(os.environ["DATABASE_URL"])
        try:
            await connection.execute("TRUNCATE tools, agent_permissions, rate_limit_state, calls, audit_log")
            await connection.execute("UPDATE audit_head SET seq = 0, hash = repeat('0', 64) WHERE id = 1")
        finally:
            await connection.close()

    asyncio.run(truncate())


@pytest.fixture(scope="session")
def stubs_url():
    server = Server("stubs.main:app", STUBS_PORT)
    server.start()
    try:
        yield server.url
    finally:
        server.stop()


@pytest.fixture(scope="session")
def gateway():
    if "DATABASE_URL" not in os.environ:
        pytest.skip("DATABASE_URL is not set, so there is no Postgres to test against")
    subprocess.run([sys.executable, "-m", "app.migrate"], check=True)
    server = Server("app.main:app", GATEWAY_PORT)
    server.start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture(scope="session")
def gateway_url(gateway):
    return gateway.url


@pytest.fixture
def api(gateway, stubs_url):
    """A client for the gateway, with an empty database and fresh stub counters."""
    reset_database()
    httpx.post(f"{stubs_url}/reset")
    with httpx.Client(base_url=gateway.url, headers={"X-Agent-Id": "agent-1"}, timeout=30.0) as client:
        yield client
