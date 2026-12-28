import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from tests.helpers import (
    allow,
    call_echo,
    echo_stats,
    echo_tool,
    error_of,
    fire_at_once,
    insert_running_call,
    register_echo,
    register_slow,
    stub_stats,
    wait_until,
)
from tests.servers import running_server

UNREACHABLE_TOOL = {"url": "http://127.0.0.1:1/tool", "input_schema": {}, "risk_level": "read", "safe_to_resend": True}


def call_with_key(api: httpx.Client, key: str, tool: str = "echo", message: str = "hello", agent: str = "agent-1") -> httpx.Response:
    headers = {"X-Agent-Id": agent, "Idempotency-Key": key}
    return api.post(f"/tools/{tool}/calls", json={"input": {"message": message}}, headers=headers)


# --- The same key means the same call -----------------------------------------


def test_same_key_after_the_call_finished_gets_the_same_response_and_the_tool_runs_once(api, stubs_url):
    register_echo(api, stubs_url)

    first = call_with_key(api, "key-1")
    second = call_with_key(api, "key-1")

    assert first.status_code == 200
    assert (second.status_code, second.content) == (200, first.content)
    assert echo_stats(stubs_url)["executions"] == 1
    assert "X-Idempotent-Replay" not in first.headers
    assert second.headers["X-Idempotent-Replay"] == "true"


def test_same_key_while_the_first_call_is_still_running_waits_and_gets_the_same_response(api, stubs_url):
    register_slow(api, stubs_url, seconds=1.0)

    with ThreadPoolExecutor(max_workers=2) as threads:
        first_future = threads.submit(call_with_key, api, "key-1", "slow")
        wait_until(lambda: stub_stats(stubs_url, "slow")["in_flight"] == 1)
        second_sent_at = time.monotonic()
        second = call_with_key(api, "key-1", "slow")
        second_took = time.monotonic() - second_sent_at
        first = first_future.result()
    third = call_with_key(api, "key-1", "slow")

    assert first.status_code == 200
    assert (second.status_code, second.content) == (200, first.content)
    assert (third.status_code, third.content) == (200, first.content)
    assert second_took > 0.3, "the second request should wait for the first call, not answer early"
    slow = stub_stats(stubs_url, "slow")
    assert (slow["requests"], slow["executions"]) == (1, 1)


def test_twenty_requests_with_one_key_at_the_same_moment_run_the_tool_once(api, stubs_url):
    register_slow(api, stubs_url, seconds=0.5)

    responses = fire_at_once(20, lambda _: call_with_key(api, "key-1", "slow"))

    assert {response.status_code for response in responses} == {200}
    assert len({response.content for response in responses}) == 1
    assert stub_stats(stubs_url, "slow")["executions"] == 1


def test_stored_response_is_still_returned_after_a_gateway_restart(api, gateway, stubs_url):
    register_echo(api, stubs_url)
    first = call_with_key(api, "key-1")

    gateway.restart()
    second = call_with_key(api, "key-1")

    assert (second.status_code, second.content) == (200, first.content)
    assert echo_stats(stubs_url)["executions"] == 1


def test_a_failed_call_is_stored_and_repeated_too(api):
    api.put("/tools/unreachable", json=UNREACHABLE_TOOL)
    allow(api, "agent-1", "unreachable")

    first = call_with_key(api, "key-1", "unreachable")
    second = call_with_key(api, "key-1", "unreachable")

    assert first.status_code == 502
    body = first.json()
    assert (body["state"], body["tool"], body["attempts"]) == ("failed", "unreachable", 3)
    assert error_of(first)["code"] == "tool_failed"
    assert (second.status_code, second.content) == (502, first.content)
    assert second.headers["X-Idempotent-Replay"] == "true"


# --- What counts as the same call ---------------------------------------------


def test_same_key_with_different_input_is_refused_and_the_first_call_stays(api, stubs_url):
    register_echo(api, stubs_url)
    first = call_with_key(api, "key-1", message="one")

    different = call_with_key(api, "key-1", message="two")

    assert different.status_code == 422
    assert error_of(different)["code"] == "idempotency_key_reused"
    assert echo_stats(stubs_url)["executions"] == 1
    assert call_with_key(api, "key-1", message="one").content == first.content


def test_same_key_for_a_different_tool_is_refused(api, stubs_url):
    api.put("/tools/echo", json=echo_tool(stubs_url))
    api.put("/tools/other", json=echo_tool(stubs_url))
    allow(api, "agent-1", "echo", "other")
    call_with_key(api, "key-1", tool="echo")

    response = call_with_key(api, "key-1", tool="other")

    assert response.status_code == 422
    assert error_of(response)["code"] == "idempotency_key_reused"
    assert echo_stats(stubs_url)["executions"] == 1


def test_each_agent_has_its_own_keys(api, stubs_url):
    register_echo(api, stubs_url)
    allow(api, "agent-2", "echo")

    first = call_with_key(api, "shared-key", agent="agent-1", message="from one")
    second = call_with_key(api, "shared-key", agent="agent-2", message="from two")

    assert (first.status_code, second.status_code) == (200, 200)
    assert first.json()["call_id"] != second.json()["call_id"]
    assert echo_stats(stubs_url)["executions"] == 2


def test_without_a_key_every_request_is_a_new_call(api, stubs_url):
    register_echo(api, stubs_url)

    first = call_echo(api)
    second = call_echo(api)

    assert first.json()["call_id"] != second.json()["call_id"]
    assert echo_stats(stubs_url)["executions"] == 2


@pytest.mark.parametrize("bad_key", ["", "k" * 256])
def test_an_empty_or_very_long_key_is_refused(api, stubs_url, bad_key):
    register_echo(api, stubs_url)

    response = call_with_key(api, bad_key)

    assert response.status_code == 400
    assert error_of(response)["code"] == "invalid_idempotency_key"
    assert echo_stats(stubs_url)["executions"] == 0


# --- Keys, refusals and the rate limit ----------------------------------------


def test_repeats_do_not_use_up_the_rate_limit(api, stubs_url):
    register_echo(api, stubs_url)
    for _ in range(30):
        assert call_with_key(api, "key-1").status_code == 200

    # Thirty requests but one call, so nine more new calls still fit in the limit of ten.
    assert [call_echo(api).status_code for _ in range(10)] == [200] * 9 + [429]
    assert echo_stats(stubs_url)["executions"] == 10


def test_a_request_refused_for_bad_input_does_not_use_up_its_key(api, stubs_url):
    register_echo(api, stubs_url)
    headers = {"Idempotency-Key": "key-1"}

    refused = api.post("/tools/echo/calls", json={"input": {"message": 123}}, headers=headers)
    accepted = api.post("/tools/echo/calls", json={"input": {"message": "now valid"}}, headers=headers)

    assert refused.status_code == 422
    assert error_of(refused)["code"] == "invalid_input"
    assert accepted.status_code == 200
    assert "X-Idempotent-Replay" not in accepted.headers


def test_a_rate_limited_request_does_not_use_up_its_key(api, stubs_url):
    register_echo(api, stubs_url)
    one_call_per_window = {"RATE_LIMIT_PER_MINUTE": "1", "RATE_LIMIT_WINDOW_SECONDS": "1.5"}

    with running_server("app.main:app", 8104, one_call_per_window) as url, httpx.Client(base_url=url) as quick:
        assert call_with_key(quick, "key-a").status_code == 200
        refused = call_with_key(quick, "key-b")
        time.sleep(1.7)
        accepted = call_with_key(quick, "key-b")

    assert refused.status_code == 429
    assert accepted.status_code == 200
    assert "X-Idempotent-Replay" not in accepted.headers
    assert echo_stats(stubs_url)["executions"] == 2


# --- A call that never finishes, and reading a call ----------------------------


def test_a_repeat_of_a_call_that_never_finishes_waits_then_gets_a_202_with_the_call_id(api, stubs_url):
    register_echo(api, stubs_url, timeout_ms=300)
    stuck_id = insert_running_call("agent-1", "echo", "key-stuck", {"message": "hello"})

    started = time.monotonic()
    response = call_with_key(api, "key-stuck")
    waited = time.monotonic() - started

    assert response.status_code == 202
    assert response.json() == {"call_id": stuck_id, "state": "running", "tool": "echo"}
    # It waits as long as the call could take even if it had to be taken over after a crash:
    # 3 attempts of 0.8 s and 0.75 s of waits, plus one more attempt, the lease margin, a sweep and 1 s.
    assert 7.5 <= waited <= 12
    assert echo_stats(stubs_url)["executions"] == 0
    assert api.get(f"/calls/{stuck_id}").json() == {"call_id": stuck_id, "state": "running", "tool": "echo", "attempts": 0}


def test_a_finished_call_can_be_read_by_its_agent_only(api, stubs_url):
    register_echo(api, stubs_url)
    created = call_echo(api)
    call_id = created.json()["call_id"]

    mine = api.get(f"/calls/{call_id}")
    someone_elses = api.get(f"/calls/{call_id}", headers={"X-Agent-Id": "agent-2"})

    assert (mine.status_code, mine.content) == (200, created.content)
    assert someone_elses.status_code == 404
    assert error_of(someone_elses)["code"] == "unknown_call"


@pytest.mark.parametrize("call_id", ["00000000-0000-0000-0000-000000000000", "not-a-call-id"])
def test_reading_a_call_that_does_not_exist_is_a_404(api, call_id):
    response = api.get(f"/calls/{call_id}")

    assert response.status_code == 404
    assert error_of(response)["code"] == "unknown_call"


def test_reading_a_call_needs_an_agent_id(api, gateway_url):
    response = httpx.get(f"{gateway_url}/calls/00000000-0000-0000-0000-000000000000")

    assert response.status_code == 401


def test_a_null_input_is_stored_like_any_other(api, stubs_url):
    api.put("/tools/anything", json=echo_tool(stubs_url, input_schema={}))
    allow(api, "agent-1", "anything")
    headers = {"Idempotency-Key": "key-null"}

    first = api.post("/tools/anything/calls", json={"input": None}, headers=headers)
    second = api.post("/tools/anything/calls", json={"input": None}, headers=headers)

    # The echo stub only takes objects, so the call fails at the tool, but the gateway must not crash.
    assert first.status_code == 502
    assert (second.status_code, second.content) == (502, first.content)
