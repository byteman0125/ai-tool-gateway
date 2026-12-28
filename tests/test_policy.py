import asyncio
import os
import time

import asyncpg
import httpx

from app.policy import ADMIT_SQL
from tests.helpers import allow, call_echo, echo_requests, echo_stats, echo_tool, error_of, fire_at_once, register_echo
from tests.servers import running_server

# --- Permissions -------------------------------------------------------------


def test_agent_without_permission_gets_a_403_and_the_tool_is_never_called(api, stubs_url):
    api.put("/tools/echo", json=echo_tool(stubs_url))

    response = call_echo(api)

    assert response.status_code == 403
    assert error_of(response)["code"] == "not_permitted"
    assert echo_requests(stubs_url) == 0


def test_permission_is_for_one_agent_and_one_tool(api, stubs_url):
    api.put("/tools/echo", json=echo_tool(stubs_url))
    api.put("/tools/other", json=echo_tool(stubs_url))
    allow(api, "agent-1", "echo")

    assert call_echo(api, agent="agent-1", tool="echo").status_code == 200
    assert call_echo(api, agent="agent-2", tool="echo").status_code == 403
    assert call_echo(api, agent="agent-1", tool="other").status_code == 403


def test_setting_permissions_replaces_the_whole_list(api, stubs_url):
    api.put("/tools/echo", json=echo_tool(stubs_url))
    api.put("/tools/other", json=echo_tool(stubs_url))
    allow(api, "agent-1", "echo", "other")

    response = api.put("/agents/agent-1/permissions", json={"tools": ["other"]})

    assert response.status_code == 200
    assert response.json() == {"agent_id": "agent-1", "tools": ["other"]}
    assert call_echo(api, tool="echo").status_code == 403
    assert call_echo(api, tool="other").status_code == 200


def test_an_empty_list_takes_every_permission_away(api, stubs_url):
    register_echo(api, stubs_url)

    api.put("/agents/agent-1/permissions", json={"tools": []})

    assert call_echo(api).status_code == 403


def test_permission_for_an_unregistered_tool_is_refused_and_nothing_changes(api, stubs_url):
    register_echo(api, stubs_url)

    response = api.put("/agents/agent-1/permissions", json={"tools": ["echo", "ghost"]})

    assert response.status_code == 404
    assert error_of(response)["code"] == "unknown_tool"
    assert error_of(response)["details"] == {"tools": ["ghost"]}
    assert call_echo(api).status_code == 200


def test_agent_without_permission_learns_nothing_about_the_schema(api, stubs_url):
    api.put("/tools/echo", json=echo_tool(stubs_url))

    response = api.post("/tools/echo/calls", json={"input": {"message": 123}})

    assert response.status_code == 403
    assert error_of(response)["details"] == {}


def test_permissions_survive_a_gateway_restart(api, gateway, stubs_url):
    register_echo(api, stubs_url)

    gateway.restart()

    assert call_echo(api, agent="agent-1").status_code == 200
    assert call_echo(api, agent="agent-2").status_code == 403


def test_permissions_must_be_a_list_of_tool_names(api):
    response = api.put("/agents/agent-1/permissions", json={"tools": "echo"})

    assert response.status_code == 422
    assert error_of(response)["code"] == "invalid_request"


# --- Rate limit: 10 calls per minute for each agent and tool ------------------


def test_eleventh_call_in_the_window_is_a_429_that_says_when_to_retry(api, stubs_url):
    register_echo(api, stubs_url)

    first_ten = [call_echo(api).status_code for _ in range(10)]
    eleventh = call_echo(api)

    assert first_ten == [200] * 10
    assert eleventh.status_code == 429
    assert error_of(eleventh)["code"] == "rate_limited"
    retry_after = int(eleventh.headers["Retry-After"])
    assert 1 <= retry_after <= 60
    assert error_of(eleventh)["details"] == {"retry_after_seconds": retry_after}
    assert echo_requests(stubs_url) == 10


def test_fifty_calls_at_the_same_moment_let_exactly_ten_through(api, stubs_url):
    register_echo(api, stubs_url)

    statuses = fire_at_once(50, lambda _: call_echo(api).status_code)

    assert sorted(statuses) == [200] * 10 + [429] * 40
    assert echo_stats(stubs_url)["executions"] == 10


def test_limit_is_counted_separately_for_each_agent_and_each_tool(api, stubs_url):
    api.put("/tools/echo", json=echo_tool(stubs_url))
    api.put("/tools/other", json=echo_tool(stubs_url))
    allow(api, "agent-1", "echo", "other")
    allow(api, "agent-2", "echo")
    for _ in range(10):
        call_echo(api, agent="agent-1", tool="echo")

    assert call_echo(api, agent="agent-1", tool="echo").status_code == 429
    assert call_echo(api, agent="agent-2", tool="echo").status_code == 200
    assert call_echo(api, agent="agent-1", tool="other").status_code == 200


def test_refused_calls_do_not_use_up_the_limit(api, stubs_url):
    register_echo(api, stubs_url)
    for _ in range(15):
        assert api.post("/tools/echo/calls", json={"input": {"message": 123}}).status_code == 422

    assert [call_echo(api).status_code for _ in range(11)] == [200] * 10 + [429]


def test_limit_is_still_right_after_a_gateway_restart(api, gateway, stubs_url):
    register_echo(api, stubs_url)
    assert [call_echo(api).status_code for _ in range(6)] == [200] * 6

    gateway.restart()

    assert [call_echo(api).status_code for _ in range(6)] == [200] * 4 + [429] * 2


def test_the_window_slides_so_places_come_back_as_each_old_call_ages_out(api, stubs_url):
    register_echo(api, stubs_url)
    four_calls_per_three_seconds = {"RATE_LIMIT_PER_MINUTE": "4", "RATE_LIMIT_WINDOW_SECONDS": "3"}

    with running_server("app.main:app", 8103, four_calls_per_three_seconds) as url, httpx.Client(base_url=url) as quick:
        start = time.monotonic()
        first_pair = [call_echo(quick).status_code for _ in range(2)]  # at about 0.0 s
        time.sleep(max(0.0, 1.5 - (time.monotonic() - start)))
        second_pair = [call_echo(quick).status_code for _ in range(2)]  # at about 1.5 s
        when_full = call_echo(quick)
        time.sleep(max(0.0, 3.4 - (time.monotonic() - start)))
        after_the_first_pair_aged_out = [call_echo(quick).status_code for _ in range(3)]  # at about 3.4 s

    assert first_pair + second_pair == [200] * 4
    assert when_full.status_code == 429
    assert int(when_full.headers["Retry-After"]) in (1, 2)
    # Only the two calls from 0.0 s have left the window. A fixed window would have freed all four.
    assert after_the_first_pair_aged_out == [200, 200, 429]


# --- The admission statement itself, straight on the database -----------------


async def on_fifty_connections(work):
    """Open 50 database connections, then run work(connection) on all of them at once."""
    connections = await asyncio.gather(*(asyncpg.connect(os.environ["DATABASE_URL"]) for _ in range(50)))
    try:
        return await asyncio.gather(*(work(connection) for connection in connections))
    finally:
        await asyncio.gather(*(connection.close() for connection in connections))


def test_admission_statement_stays_exact_on_fifty_database_connections(api):
    def admit(connection):
        return connection.fetchval(ADMIT_SQL, "agent-sql", "tool-sql", 10, 60.0)

    results = asyncio.run(on_fifty_connections(admit))

    assert results.count(True) == 10
    assert results.count(None) == 40


def test_a_count_then_insert_limiter_fails_under_the_same_load(api):
    """Control: this load really overlaps, so it would expose a limiter that checks and records in two steps."""

    async def naive_admit(connection):
        count = await connection.fetchval("SELECT count(*) FROM naive_hits")
        await asyncio.sleep(0.05)  # widens the gap between the check and the insert, so the race always shows
        if count < 10:
            await connection.execute("INSERT INTO naive_hits DEFAULT VALUES")
            return True
        return None

    async def run():
        setup = await asyncpg.connect(os.environ["DATABASE_URL"])
        try:
            await setup.execute("DROP TABLE IF EXISTS naive_hits")
            await setup.execute("CREATE TABLE naive_hits (at timestamptz NOT NULL DEFAULT now())")
            return await on_fifty_connections(naive_admit)
        finally:
            await setup.execute("DROP TABLE IF EXISTS naive_hits")
            await setup.close()

    results = asyncio.run(run())

    assert results.count(True) > 10
