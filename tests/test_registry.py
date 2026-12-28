import json
import time

import httpx
import pytest

from tests.helpers import (
    ALL_FILTERS,
    ECHO_SCHEMA,
    allow,
    echo_requests,
    echo_tool,
    error_of,
    field_paths,
    register_echo,
)
from tests.servers import running_server

# --- Registering and listing -------------------------------------------------


def test_registered_tool_is_stored_with_defaults_and_listed(api, stubs_url):
    assert api.get("/tools").json() == {"tools": []}

    response = api.put("/tools/echo", json=echo_tool(stubs_url))

    assert response.status_code == 200
    stored = response.json()
    assert stored == {
        "name": "echo",
        "url": f"{stubs_url}/echo",
        "input_schema": ECHO_SCHEMA,
        "output_schema": None,
        "filters": ALL_FILTERS,
        "risk_level": "read",
        "safe_to_resend": True,
        "timeout_ms": 5000,
        "max_in_flight": 5,
    }
    assert api.get("/tools").json() == {"tools": [stored]}


def test_registering_the_same_name_again_replaces_the_tool(api, stubs_url):
    api.put("/tools/echo", json=echo_tool(stubs_url))

    response = api.put("/tools/echo", json=echo_tool(stubs_url, risk_level="write", max_in_flight=20, filters=["size_limit"]))

    assert response.status_code == 200
    tools = api.get("/tools").json()["tools"]
    assert len(tools) == 1
    assert (tools[0]["risk_level"], tools[0]["max_in_flight"], tools[0]["filters"]) == ("write", 20, ["size_limit"])


def test_tools_are_listed_in_name_order(api, stubs_url):
    for name in ("zebra", "apple", "mango"):
        api.put(f"/tools/{name}", json=echo_tool(stubs_url))

    assert [tool["name"] for tool in api.get("/tools").json()["tools"]] == ["apple", "mango", "zebra"]


@pytest.mark.parametrize("missing", ["url", "input_schema", "risk_level", "safe_to_resend"])
def test_registration_without_a_required_field_is_refused(api, stubs_url, missing):
    tool = echo_tool(stubs_url)
    del tool[missing]

    response = api.put("/tools/echo", json=tool)

    assert response.status_code == 422
    assert error_of(response)["code"] == "invalid_request"
    assert field_paths(response) == [missing]
    assert api.get("/tools").json() == {"tools": []}


@pytest.mark.parametrize(
    ("changes", "wrong_field"),
    [
        ({"risk_level": "dangerous"}, "risk_level"),
        ({"input_schema": {"type": "strin"}}, "input_schema"),
        ({"output_schema": {"type": 7}}, "output_schema"),
        ({"url": "ftp://example.test/tool"}, "url"),
        ({"filters": ["no_such_filter"]}, "filters.0"),
        ({"timeout_ms": 0}, "timeout_ms"),
        ({"max_in_flight": -1}, "max_in_flight"),
        ({"safe_to_resent": True}, "safe_to_resent"),
    ],
)
def test_registration_with_a_wrong_field_is_refused(api, stubs_url, changes, wrong_field):
    response = api.put("/tools/echo", json=echo_tool(stubs_url, **changes))

    assert response.status_code == 422
    assert error_of(response)["code"] == "invalid_request"
    assert field_paths(response) == [wrong_field]
    assert api.get("/tools").json() == {"tools": []}


def test_tool_name_with_unsafe_characters_is_refused(api, stubs_url):
    response = api.put("/tools/Not%20A%20Name", json=echo_tool(stubs_url))

    assert response.status_code == 422
    assert error_of(response)["code"] == "invalid_request"


def test_registration_with_broken_json_is_a_400(api):
    response = api.put("/tools/echo", content=b"{not json", headers={"Content-Type": "application/json"})

    assert response.status_code == 400
    assert error_of(response)["code"] == "invalid_json"


def test_registered_tools_survive_a_gateway_restart(api, gateway, stubs_url):
    register_echo(api, stubs_url)

    gateway.restart()

    assert [tool["name"] for tool in api.get("/tools").json()["tools"]] == ["echo"]
    assert api.post("/tools/echo/calls", json={"input": {"message": "still here"}}).status_code == 200


# --- Calling a tool ----------------------------------------------------------


def test_valid_call_reaches_the_tool_and_returns_its_output(api, stubs_url):
    register_echo(api, stubs_url)

    response = api.post("/tools/echo/calls", json={"input": {"message": "hello"}})

    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "succeeded"
    assert body["tool"] == "echo"
    assert body["result"] == {"message": "hello"}
    assert body["attempts"] == 1
    assert len(body["call_id"]) == 36
    assert echo_requests(stubs_url) == 1


@pytest.mark.parametrize(
    ("bad_input", "wrong_field"),
    [
        ({"message": 123}, "message"),
        ({}, "message"),
        ({"message": "hi", "surprise": 1}, "(input)"),
        ("just text", "(input)"),
        (None, "(input)"),
    ],
)
def test_input_that_fails_the_schema_is_refused_and_the_tool_is_never_called(api, stubs_url, bad_input, wrong_field):
    register_echo(api, stubs_url)

    response = api.post("/tools/echo/calls", json={"input": bad_input})

    assert response.status_code == 422
    assert error_of(response)["code"] == "invalid_input"
    assert field_paths(response) == [wrong_field]
    assert echo_requests(stubs_url) == 0

    # The counter does move for a good call, so the zero above means something.
    assert api.post("/tools/echo/calls", json={"input": {"message": "ok"}}).status_code == 200
    assert echo_requests(stubs_url) == 1


def test_missing_field_is_reported_as_required(api, stubs_url):
    register_echo(api, stubs_url)

    response = api.post("/tools/echo/calls", json={"input": {}})

    assert error_of(response)["details"]["fields"] == [{"path": "message", "problem": "is required"}]


def test_call_to_an_unregistered_tool_is_a_404(api):
    response = api.post("/tools/nothing-here/calls", json={"input": {}})

    assert response.status_code == 404
    assert error_of(response)["code"] == "unknown_tool"


def test_call_without_an_agent_id_is_a_401(api, gateway_url, stubs_url):
    register_echo(api, stubs_url)

    response = httpx.post(f"{gateway_url}/tools/echo/calls", json={"input": {"message": "hello"}})

    assert response.status_code == 401
    assert error_of(response)["code"] == "missing_agent_id"
    assert echo_requests(stubs_url) == 0


def test_call_with_broken_json_is_a_400(api, stubs_url):
    register_echo(api, stubs_url)

    response = api.post("/tools/echo/calls", content=b"{not json", headers={"Content-Type": "application/json"})

    assert response.status_code == 400
    assert error_of(response)["code"] == "invalid_json"
    assert echo_requests(stubs_url) == 0


def test_call_body_without_an_input_field_is_refused(api, stubs_url):
    register_echo(api, stubs_url)

    response = api.post("/tools/echo/calls", json={"message": "hello"})

    assert response.status_code == 422
    assert error_of(response)["code"] == "invalid_input"
    assert field_paths(response) == ["input"]
    assert echo_requests(stubs_url) == 0


def test_schema_with_a_reference_that_cannot_be_resolved_fails_closed(api, stubs_url):
    register_echo(api, stubs_url, input_schema={"$ref": "http://127.0.0.1:1/schema.json"})

    response = api.post("/tools/echo/calls", json={"input": {"message": "hello"}})

    assert response.status_code == 500
    assert error_of(response)["code"] == "invalid_tool_schema"
    assert echo_requests(stubs_url) == 0


def test_tool_that_cannot_be_reached_gives_a_502_not_a_crash(api):
    nothing_listens_here = {"url": "http://127.0.0.1:1/tool", "input_schema": {}, "risk_level": "read", "safe_to_resend": True}
    api.put("/tools/unreachable", json=nothing_listens_here)
    allow(api, "agent-1", "unreachable")

    response = api.post("/tools/unreachable/calls", json={"input": {}})

    assert response.status_code == 502
    assert error_of(response)["code"] == "tool_failed"
    assert error_of(response)["details"] == {"attempts": 3, "last_error": "connection_error", "may_have_executed": False}


# --- Request IDs and logs ----------------------------------------------------


def test_request_id_from_the_caller_is_returned_in_header_and_error_body(api):
    response = api.post("/tools/nothing-here/calls", json={"input": {}}, headers={"X-Request-Id": "review-123"})

    assert response.headers["X-Request-Id"] == "review-123"
    assert response.json()["request_id"] == "review-123"


def test_request_id_is_generated_when_missing_or_unsafe(api):
    missing = api.get("/tools")
    unsafe = api.post("/tools/nothing-here/calls", json={"input": {}}, headers={"X-Request-Id": "bad id!"})

    assert len(missing.headers["X-Request-Id"]) == 32
    assert unsafe.headers["X-Request-Id"] != "bad id!"
    assert unsafe.json()["request_id"] == unsafe.headers["X-Request-Id"]


def test_unknown_path_uses_the_same_error_shape(api):
    response = api.get("/no-such-path")

    assert response.status_code == 404
    assert error_of(response)["code"] == "not_found"
    assert response.json()["request_id"] == response.headers["X-Request-Id"]


def test_each_call_writes_json_log_lines_with_the_request_id_and_tool_latency(api, stubs_url, tmp_path):
    register_echo(api, stubs_url)
    log_path = tmp_path / "gateway.log"

    # A second gateway whose output goes to a file, so the test can read what it logged.
    with open(log_path, "wb") as log_file, running_server("app.main:app", 8102, stdout=log_file) as url:
        httpx.post(
            f"{url}/tools/echo/calls",
            json={"input": {"message": "hello"}},
            headers={"X-Agent-Id": "agent-1", "X-Request-Id": "log-check-1"},
        )
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and log_path.read_text().count("log-check-1") < 2:
            time.sleep(0.05)

    # Every line must parse as JSON, not only the ones this test looks at.
    lines = [json.loads(text) for text in log_path.read_text().splitlines()]
    by_message = {line["message"]: line for line in lines if line["request_id"] == "log-check-1"}
    tool_line = by_message["tool call finished"]
    assert tool_line["request_id"] == "log-check-1"
    assert tool_line["tool"] == "echo"
    assert tool_line["outcome"] == "succeeded"
    assert tool_line["tool_ms"] >= 0
    assert tool_line["gateway_ms"] >= 0
    request_line = by_message["request"]
    assert (request_line["method"], request_line["path"], request_line["status"]) == ("POST", "/tools/echo/calls", 200)
