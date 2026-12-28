import asyncio
import os
import time
from concurrent.futures import ThreadPoolExecutor

import asyncpg
import httpx

from app.calls import longest_call_seconds
from app.config import Settings
from app.retries import backoff_delay
from tests.helpers import (
    allow,
    call_echo,
    echo_tool,
    error_of,
    register_flaky,
    register_slow,
    stub_history,
    stub_stats,
    wait_until,
)

UNREACHABLE_AND_NOT_SAFE = {"url": "http://127.0.0.1:1/tool", "input_schema": {}, "risk_level": "write", "safe_to_resend": False}


def call(api: httpx.Client, tool: str, agent: str = "agent-1") -> httpx.Response:
    return call_echo(api, agent=agent, tool=tool)


def calls_still_running() -> int:
    async def count() -> int:
        connection = await asyncpg.connect(os.environ["DATABASE_URL"])
        try:
            return await connection.fetchval("SELECT count(*) FROM calls WHERE state NOT IN ('succeeded', 'failed')")
        finally:
            await connection.close()

    return asyncio.run(count())


# --- The wait between attempts -------------------------------------------------


def test_longest_wait_doubles_with_each_retry_up_to_the_cap():
    longest_waits = [backoff_delay(retry, base=0.25, cap=5, random_value=1.0) for retry in range(1, 7)]

    assert longest_waits == [0.25, 0.5, 1.0, 2.0, 4.0, 5.0]


def test_half_of_each_wait_is_fixed_and_half_is_random():
    assert backoff_delay(3, base=0.25, cap=5, random_value=0.0) == 0.5
    assert backoff_delay(3, base=0.25, cap=5, random_value=1.0) == 1.0


def test_longest_call_time_covers_every_attempt_and_the_waits_between_them():
    settings = Settings("postgresql://unused", 5, 3, 0.25, 5, 10, 60)

    # Three attempts of 1.0 s + 0.5 s grace, then waits of at most 0.25 s and 0.5 s.
    assert longest_call_seconds({"timeout_ms": 1000}, settings) == 3 * 1.5 + 0.25 + 0.5


# --- Failures that are retried -------------------------------------------------


def test_two_failures_then_a_success_are_retried_with_a_growing_wait(api, stubs_url):
    register_flaky(api, stubs_url, {"failure_rate": 0, "fail_next": 2, "failure_kind": "error"})

    response = call(api, "flaky")

    assert response.status_code == 200
    assert response.json()["attempts"] == 3
    requests = stub_history(stubs_url, "flaky")
    assert [request["attempt"] for request in requests] == ["1", "2", "3"]
    assert {request["key"] for request in requests} == {response.json()["call_id"]}
    first_wait = requests[1]["at"] - requests[0]["at"]
    second_wait = requests[2]["at"] - requests[1]["at"]
    # At least the fixed half of 0.25 s, then at least the fixed half of 0.5 s.
    assert first_wait >= 0.125
    assert second_wait >= 0.25
    assert stub_stats(stubs_url, "flaky")["executions"] == 1


def test_a_tool_that_keeps_failing_is_given_up_after_three_attempts(api, stubs_url):
    register_flaky(api, stubs_url, {"failure_rate": 1, "failure_kind": "error"})

    response = call(api, "flaky")

    assert response.status_code == 502
    assert error_of(response)["code"] == "tool_failed"
    assert error_of(response)["details"] == {"attempts": 3, "last_error": "http_500", "may_have_executed": False}
    assert response.json()["state"] == "failed"
    flaky = stub_stats(stubs_url, "flaky")
    assert (flaky["requests"], flaky["executions"]) == (3, 0)


def test_a_refused_connection_is_retried_even_for_a_tool_that_is_not_safe_to_resend(api):
    api.put("/tools/unreachable", json=UNREACHABLE_AND_NOT_SAFE)
    allow(api, "agent-1", "unreachable")

    response = call(api, "unreachable")

    # Nothing was sent, so there is nothing that could be done twice.
    assert error_of(response)["code"] == "tool_failed"
    assert error_of(response)["details"] == {"attempts": 3, "last_error": "connection_error", "may_have_executed": False}


def test_a_tool_that_stops_at_its_deadline_and_answers_504_is_retried(api, stubs_url):
    register_slow(api, stubs_url, seconds=2, timeout_ms=200, safe_to_resend=False)

    response = call(api, "slow")

    assert error_of(response)["code"] == "tool_failed"
    assert error_of(response)["details"] == {"attempts": 3, "last_error": "http_504", "may_have_executed": False}
    slow = stub_stats(stubs_url, "slow")
    assert (slow["requests"], slow["executions"]) == (3, 0)


# --- Failures that are not retried ---------------------------------------------


def test_a_4xx_from_the_tool_is_not_retried(api, stubs_url):
    register_flaky(api, stubs_url, {"failure_rate": 1, "failure_kind": "reject"})

    response = call(api, "flaky")

    assert response.status_code == 502
    assert error_of(response)["code"] == "tool_rejected"
    assert error_of(response)["details"] == {"attempts": 1, "tool_status": 400}
    assert stub_stats(stubs_url, "flaky")["requests"] == 1


def test_a_timeout_on_a_tool_that_is_not_safe_to_resend_stops_with_outcome_unknown(api, stubs_url):
    register_slow(api, stubs_url, seconds=1.5, slow_config={"work_first": True}, timeout_ms=300, safe_to_resend=False)

    response = call(api, "slow")

    assert response.status_code == 502
    assert error_of(response)["code"] == "outcome_unknown"
    assert error_of(response)["details"] == {"attempts": 1, "last_error": "timeout", "may_have_executed": True}
    slow = stub_stats(stubs_url, "slow")
    # The tool did do the work. Sending again would have been a second request for a tool that can't tell.
    assert (slow["requests"], slow["executions"]) == (1, 1)


# --- No answer from a tool that recognises a repeat ------------------------------


def test_a_timeout_after_the_tool_did_the_work_is_sent_again_and_the_work_is_done_once(api, stubs_url):
    register_slow(api, stubs_url, seconds=1.5, slow_config={"work_first": True}, timeout_ms=300)

    response = call(api, "slow")

    assert response.status_code == 200
    assert response.json()["attempts"] == 2
    slow = stub_stats(stubs_url, "slow")
    assert (slow["requests"], slow["executions"]) == (2, 1)
    assert len({request["key"] for request in stub_history(stubs_url, "slow")}) == 1


def test_a_connection_dropped_after_the_work_is_sent_again_and_the_work_is_done_once(api, stubs_url):
    register_flaky(api, stubs_url, {"failure_rate": 0, "fail_next": 1, "failure_kind": "drop"})

    response = call(api, "flaky")

    assert response.status_code == 200
    assert response.json()["attempts"] == 2
    flaky = stub_stats(stubs_url, "flaky")
    assert (flaky["requests"], flaky["executions"]) == (2, 1)


# --- The brief's checks 3 and 4 --------------------------------------------------


def test_thirty_calls_to_a_tool_failing_three_times_in_ten_all_end_as_succeeded_or_failed(api, stubs_url):
    register_flaky(api, stubs_url, {"failure_rate": 0.3})
    agents = ("agent-1", "agent-2", "agent-3")
    for agent in agents:
        allow(api, agent, "flaky")

    responses = [call(api, "flaky", agent) for agent in agents for _ in range(10)]

    assert {response.status_code for response in responses} <= {200, 502}
    assert {response.json()["state"] for response in responses} <= {"succeeded", "failed"}
    assert calls_still_running() == 0
    succeeded = sum(response.status_code == 200 for response in responses)
    flaky = stub_stats(stubs_url, "flaky")
    # Every call that succeeded did its work, and no call did its work more than once.
    assert succeeded <= flaky["executions"] <= 30
    # At a 30% failure rate, 30 calls without a single retry would be a one-in-44,000 event.
    assert flaky["requests"] > 30


def test_a_slow_tool_times_out_while_the_gateway_keeps_answering_other_requests(api, stubs_url):
    register_slow(api, stubs_url, seconds=3, slow_config={"ignore_deadline": True}, timeout_ms=500, safe_to_resend=False)
    api.put("/tools/echo", json=echo_tool(stubs_url))
    allow(api, "agent-1", "slow", "echo")

    with ThreadPoolExecutor(max_workers=1) as threads:
        slow_call = threads.submit(call, api, "slow")
        wait_until(lambda: stub_stats(stubs_url, "slow")["in_flight"] == 1)
        started = time.monotonic()
        health = api.get("/health")
        echo = call(api, "echo")
        others_took = time.monotonic() - started
        slow_response = slow_call.result()

    assert (health.status_code, echo.status_code) == (200, 200)
    assert others_took < 0.5, "other requests must not wait for the slow tool"
    assert slow_response.status_code == 502
    assert error_of(slow_response)["details"]["last_error"] == "timeout"
