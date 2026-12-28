"""Crash safety: a gateway process is killed in the middle of a call, with no chance to clean up."""

import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from tests.helpers import (
    echo_stats,
    error_of,
    insert_running_call,
    register_echo,
    register_flaky,
    register_slow,
    stub_stats,
    wait_until,
)
from tests.servers import Server, running_server

# Short times so the tests don't have to wait long for a lease to expire.
FAST = {"LEASE_MARGIN_SECONDS": "0.5", "SWEEP_INTERVAL_SECONDS": "0.2"}


@pytest.fixture
def crashing_gateway(api):
    server = Server("app.main:app", 8105, FAST)
    server.start()
    try:
        yield server
    finally:
        server.stop()


def send(url: str, tool: str, key: str) -> httpx.Response | None:
    """Call a tool. Returns None if the gateway died before it answered."""
    headers = {"X-Agent-Id": "agent-1", "Idempotency-Key": key}
    try:
        return httpx.post(f"{url}/tools/{tool}/calls", json={"input": {"message": "hello"}}, headers=headers, timeout=60)
    except httpx.HTTPError:
        return None


def kill_during_the_call(gateway: Server, tool: str, key: str, tool_has_started) -> None:
    with ThreadPoolExecutor(max_workers=1) as threads:
        cut_off = threads.submit(send, gateway.url, tool, key)
        wait_until(tool_has_started)
        gateway.kill()
        assert cut_off.result() is None, "the caller should have lost its connection"


def call_state(api: httpx.Client, call_id: str) -> str:
    return api.get(f"/calls/{call_id}").json()["state"]


# --- Killed while the tool was working (the brief's check 5) ---------------------


def test_a_call_cut_off_by_a_crash_is_sent_again_to_a_safe_tool_and_the_work_is_done_once(api, stubs_url, crashing_gateway):
    register_slow(api, stubs_url, seconds=2, slow_config={"work_first": True}, timeout_ms=1000)

    kill_during_the_call(crashing_gateway, "slow", "key-crash", lambda: stub_stats(stubs_url, "slow")["executions"] == 1)
    crashing_gateway.start()
    after = send(crashing_gateway.url, "slow", "key-crash")

    assert after.status_code == 200
    assert (after.json()["state"], after.json()["attempts"]) == ("succeeded", 2)
    slow = stub_stats(stubs_url, "slow")
    # Two requests reached the tool, with the same call ID, and it did the work once.
    assert (slow["requests"], slow["executions"]) == (2, 1)


def test_a_call_cut_off_by_a_crash_is_not_sent_again_to_a_tool_that_is_not_safe(api, stubs_url, crashing_gateway):
    register_slow(api, stubs_url, seconds=2, slow_config={"work_first": True}, timeout_ms=1000, safe_to_resend=False)

    kill_during_the_call(crashing_gateway, "slow", "key-crash", lambda: stub_stats(stubs_url, "slow")["executions"] == 1)
    crashing_gateway.start()
    after = send(crashing_gateway.url, "slow", "key-crash")

    assert after.status_code == 502
    assert error_of(after)["code"] == "outcome_unknown"
    assert error_of(after)["details"] == {"attempts": 1, "last_error": "gateway_restarted", "may_have_executed": True}
    assert after.json()["state"] == "failed"
    time.sleep(1.0)
    slow = stub_stats(stubs_url, "slow")
    assert (slow["requests"], slow["executions"]) == (1, 1)


def test_a_crash_during_the_wait_between_retries_goes_on_retrying_even_a_tool_that_is_not_safe(api, stubs_url):
    # The first attempt got a 500, so it is known that nothing was done. Then the gateway dies while waiting.
    register_flaky(api, stubs_url, {"failure_rate": 0, "fail_next": 1, "failure_kind": "error"}, safe_to_resend=False)
    gateway = Server("app.main:app", 8105, {**FAST, "RETRY_BASE_DELAY_SECONDS": "4"})
    gateway.start()
    try:
        with ThreadPoolExecutor(max_workers=1) as threads:
            cut_off = threads.submit(send, gateway.url, "flaky", "key-crash")
            wait_until(lambda: stub_stats(stubs_url, "flaky")["requests"] == 1)
            time.sleep(0.5)
            gateway.kill()
            assert cut_off.result() is None
        gateway.start()
        after = send(gateway.url, "flaky", "key-crash")
    finally:
        gateway.stop()

    assert after.status_code == 200
    assert after.json()["attempts"] == 2
    flaky = stub_stats(stubs_url, "flaky")
    assert (flaky["requests"], flaky["executions"]) == (2, 1)


# --- Calls found in the database with an expired lease ----------------------------


def test_a_call_whose_owner_died_before_sending_anything_is_run(api, stubs_url):
    register_echo(api, stubs_url, safe_to_resend=False)
    call_id = insert_running_call("agent-1", "echo", None, {"message": "hello"}, lease_seconds=-1)

    wait_until(lambda: call_state(api, call_id) != "running", timeout=10)

    finished = api.get(f"/calls/{call_id}").json()
    assert (finished["state"], finished["attempts"], finished["result"]) == ("succeeded", 1, {"message": "hello"})
    assert echo_stats(stubs_url)["executions"] == 1


def test_a_call_that_was_cut_off_on_its_last_attempt_is_not_sent_again(api, stubs_url):
    register_flaky(api, stubs_url, {"failure_rate": 0})
    call_id = insert_running_call("agent-1", "flaky", None, {"message": "hello"}, lease_seconds=-1, attempts=3, attempt_in_flight=True)

    wait_until(lambda: call_state(api, call_id) != "running", timeout=10)

    finished = api.get(f"/calls/{call_id}").json()
    assert finished["state"] == "failed"
    assert finished["error"]["code"] == "tool_failed"
    assert finished["error"]["details"] == {"attempts": 3, "last_error": "gateway_restarted", "may_have_executed": True}
    # The cut-off attempt counts, so a call that kills the gateway every time can't go round for ever.
    assert stub_stats(stubs_url, "flaky")["requests"] == 0


# --- A live call is never taken over -----------------------------------------------


def test_a_second_gateway_leaves_a_call_alone_while_its_owner_is_alive(api, stubs_url, crashing_gateway):
    register_slow(api, stubs_url, seconds=1.5)

    with ThreadPoolExecutor(max_workers=1) as threads:
        running = threads.submit(send, crashing_gateway.url, "slow", "key-live")
        wait_until(lambda: stub_stats(stubs_url, "slow")["in_flight"] == 1)
        with running_server("app.main:app", 8106, FAST):
            response = running.result()

    assert response.status_code == 200
    assert response.json()["attempts"] == 1
    assert stub_stats(stubs_url, "slow")["requests"] == 1


def test_a_call_that_retries_for_longer_than_one_lease_is_not_taken_over(api, stubs_url, crashing_gateway):
    # Each attempt times out after 0.8 s and its lease lasts 1.3 s, but the whole call takes about 3 s.
    # The tool takes 8 s, far longer than the call, so no attempt can catch it finishing.
    register_slow(api, stubs_url, seconds=8, slow_config={"ignore_deadline": True}, timeout_ms=300)

    response = send(crashing_gateway.url, "slow", "key-long")
    time.sleep(1.0)

    assert response.status_code == 502
    assert error_of(response)["details"] == {"attempts": 3, "last_error": "timeout", "may_have_executed": True}
    # Exactly three requests: the sweeper never mistook the call for an abandoned one.
    assert stub_stats(stubs_url, "slow")["requests"] == 3
    assert "X-Idempotent-Replay" not in response.headers
