import hashlib

import pytest

from app.audit import GENESIS_HASH, record_hash
from app.masking import mask_personal_data
from tests.helpers import (
    allow,
    audit_records,
    call_echo,
    database,
    echo_tool,
    fire_at_once,
    insert_running_call,
    register_echo,
    register_flaky,
    wait_until,
)


def verify(api) -> dict:
    response = api.get("/audit/verify")
    assert response.status_code == 200
    return response.json()


def make_calls(api, count: int) -> None:
    for number in range(count):
        assert call_echo(api, message=f"call {number}").status_code == 200


# --- What is recorded ---------------------------------------------------------------


def test_a_finished_call_is_recorded_with_who_what_and_how_it_ended(api, stubs_url):
    register_echo(api, stubs_url)

    response = call_echo(api, message="hello")

    [record] = audit_records()
    assert record["event"] == "call_finished"
    assert record["call_id"] == response.json()["call_id"]
    assert (record["agent_id"], record["tool"], record["input"]) == ("agent-1", "echo", {"message": "hello"})
    assert (record["state"], record["error_code"], record["attempts"]) == ("succeeded", None, 1)
    assert record["started_at"] <= record["finished_at"] <= record["at"]
    assert record["request_id"] == response.headers["X-Request-Id"]
    assert "result" not in record


def test_a_failed_call_is_recorded_with_its_error_and_attempt_count(api, stubs_url):
    register_flaky(api, stubs_url, {"failure_rate": 1, "failure_kind": "error"})

    call_echo(api, tool="flaky")

    [record] = audit_records()
    assert (record["state"], record["error_code"], record["attempts"]) == ("failed", "tool_failed", 3)


def test_refused_calls_are_recorded_with_the_reason(api, stubs_url):
    api.put("/tools/echo", json=echo_tool(stubs_url))
    call_echo(api, tool="no-such-tool")
    call_echo(api, agent="stranger")
    allow(api, "agent-1", "echo")
    api.post("/tools/echo/calls", json={"input": {"message": 123}})
    for _ in range(11):
        call_echo(api)

    refusals = [(r["agent_id"], r["tool"], r["error_code"], r["status"]) for r in audit_records() if r["event"] == "call_refused"]
    assert refusals == [
        ("agent-1", "no-such-tool", "unknown_tool", 404),
        ("stranger", "echo", "not_permitted", 403),
        ("agent-1", "echo", "invalid_input", 422),
        ("agent-1", "echo", "rate_limited", 429),
    ]
    assert verify(api) == {"status": "ok", "records": 14, "problems": []}


def test_emails_and_phone_numbers_are_masked_before_the_record_is_stored(api, stubs_url):
    register_echo(api, stubs_url)

    call_echo(api, message="Reach Ada at ada.lovelace@example.test or +44 20 7946 0958 about order 12345.")

    stored_text = database("SELECT record FROM audit_log")[0]["record"]
    assert "ada.lovelace@example.test" not in stored_text
    assert "7946" not in stored_text
    assert audit_records()[0]["input"] == {"message": "Reach Ada at [email] or [phone] about order 12345."}


def test_a_call_finished_by_crash_recovery_is_recorded_too(api, stubs_url):
    register_echo(api, stubs_url)
    call_id = insert_running_call("agent-1", "echo", None, {"message": "hello"}, lease_seconds=-1)

    wait_until(lambda: api.get(f"/calls/{call_id}").json()["state"] != "running", timeout=10)

    assert [(record["call_id"], record["state"]) for record in audit_records()] == [(call_id, "succeeded")]


# --- The chain ------------------------------------------------------------------------


def test_each_record_stores_the_hash_of_the_one_before_it(api, stubs_url):
    register_echo(api, stubs_url)
    make_calls(api, 3)

    rows = database("SELECT seq, record, prev_hash, hash, hash_version FROM audit_log ORDER BY seq")

    assert [row["seq"] for row in rows] == [1, 2, 3]
    assert [row["prev_hash"] for row in rows] == [GENESIS_HASH, rows[0]["hash"], rows[1]["hash"]]
    for row in rows:
        text = f"{row['hash_version']}\n{row['seq']}\n{row['prev_hash']}\n{row['record']}"
        assert row["hash"] == hashlib.sha256(text.encode()).hexdigest()
    assert verify(api) == {"status": "ok", "records": 3, "problems": []}


def test_an_empty_log_verifies_as_ok(api):
    assert verify(api) == {"status": "ok", "records": 0, "problems": []}


def test_fifty_calls_at_the_same_moment_still_make_one_unbroken_chain(api, stubs_url):
    api.put("/tools/echo", json=echo_tool(stubs_url))
    agents = [f"agent-{number}" for number in range(5)]
    for agent in agents:
        allow(api, agent, "echo")

    statuses = fire_at_once(50, lambda index: call_echo(api, agent=agents[index % 5]).status_code)

    assert statuses == [200] * 50
    rows = database("SELECT seq, prev_hash FROM audit_log ORDER BY seq")
    assert [row["seq"] for row in rows] == list(range(1, 51))
    assert len({row["prev_hash"] for row in rows}) == 50, "no two records may follow the same predecessor"
    assert verify(api) == {"status": "ok", "records": 50, "problems": []}
    assert database("SELECT count(*) AS finished FROM calls WHERE state = 'succeeded'")[0]["finished"] == 50


# --- Tampering, done straight in Postgres (the brief's checks 6 and 7) -----------------


def test_an_edited_record_is_reported(api, stubs_url):
    register_echo(api, stubs_url)
    make_calls(api, 5)

    database("UPDATE audit_log SET record = replace(record, 'call 2', 'call X') WHERE seq = 3")

    assert verify(api) == {"status": "broken", "records": 5, "problems": [{"seq": 3, "problem": "edited"}]}


def test_an_edited_record_is_reported_even_if_its_hash_was_recalculated(api, stubs_url):
    register_echo(api, stubs_url)
    make_calls(api, 5)
    [row] = database("SELECT seq, record, prev_hash, hash_version FROM audit_log WHERE seq = 3")
    forged_text = row["record"].replace("call 2", "call X")
    forged_hash = record_hash(row["hash_version"], row["seq"], row["prev_hash"], forged_text)

    database("UPDATE audit_log SET record = $1, hash = $2 WHERE seq = 3", forged_text, forged_hash)

    # Record 3 now looks right on its own, but record 4 still points at the old hash.
    assert verify(api) == {"status": "broken", "records": 5, "problems": [{"seq": 3, "problem": "edited"}]}


def test_the_newest_record_edited_with_a_recalculated_hash_is_reported(api, stubs_url):
    register_echo(api, stubs_url)
    make_calls(api, 3)
    [row] = database("SELECT seq, record, prev_hash, hash_version FROM audit_log WHERE seq = 3")
    forged_text = row["record"].replace("call 2", "call X")

    database(
        "UPDATE audit_log SET record = $1, hash = $2 WHERE seq = 3",
        forged_text,
        record_hash(row["hash_version"], row["seq"], row["prev_hash"], forged_text),
    )

    assert verify(api) == {"status": "broken", "records": 3, "problems": [{"seq": 3, "problem": "edited"}]}


@pytest.mark.parametrize("column", ["prev_hash", "hash"])
def test_a_changed_hash_column_is_reported(api, stubs_url, column):
    register_echo(api, stubs_url)
    make_calls(api, 4)

    database(f"UPDATE audit_log SET {column} = repeat('f', 64) WHERE seq = 2")

    result = verify(api)
    assert result["status"] == "broken"
    assert {"seq": 2, "problem": "edited"} in result["problems"]


def test_a_deleted_record_is_reported_as_missing(api, stubs_url):
    register_echo(api, stubs_url)
    make_calls(api, 5)

    database("DELETE FROM audit_log WHERE seq = 3")

    assert verify(api) == {"status": "broken", "records": 4, "problems": [{"seq": 3, "problem": "missing"}]}


def test_deleting_the_newest_records_is_reported_too(api, stubs_url):
    register_echo(api, stubs_url)
    make_calls(api, 5)

    database("DELETE FROM audit_log WHERE seq >= 4")

    assert verify(api) == {
        "status": "broken",
        "records": 3,
        "problems": [{"seq": 4, "problem": "missing"}, {"seq": 5, "problem": "missing"}],
    }


def test_several_problems_are_all_listed(api, stubs_url):
    register_echo(api, stubs_url)
    make_calls(api, 6)

    database("UPDATE audit_log SET record = record || ' ' WHERE seq = 2")
    database("DELETE FROM audit_log WHERE seq = 4")

    assert verify(api)["problems"] == [{"seq": 2, "problem": "edited"}, {"seq": 4, "problem": "missing"}]


def test_the_chain_goes_on_working_after_tampering_was_found(api, stubs_url):
    register_echo(api, stubs_url)
    make_calls(api, 3)
    database("DELETE FROM audit_log WHERE seq = 2")

    make_calls(api, 2)

    assert verify(api) == {"status": "broken", "records": 4, "problems": [{"seq": 2, "problem": "missing"}]}


# --- Reading the log and the helpers ----------------------------------------------------


def test_records_can_be_read_in_order_a_page_at_a_time(api, stubs_url):
    register_echo(api, stubs_url)
    make_calls(api, 5)

    first = api.get("/audit", params={"limit": 2}).json()
    second = api.get("/audit", params={"limit": 2, "after_seq": first["next_after_seq"]}).json()
    rest = api.get("/audit", params={"after_seq": second["next_after_seq"]}).json()

    assert [record["seq"] for record in first["records"]] == [1, 2]
    assert [record["seq"] for record in second["records"]] == [3, 4]
    assert [record["input"]["message"] for record in rest["records"]] == ["call 4"]
    assert rest["next_after_seq"] == 5


def test_hash_changes_when_any_part_of_a_record_changes():
    original = record_hash(1, 7, "a" * 64, '{"event":"call_finished"}')

    assert original != record_hash(2, 7, "a" * 64, '{"event":"call_finished"}')
    assert original != record_hash(1, 8, "a" * 64, '{"event":"call_finished"}')
    assert original != record_hash(1, 7, "b" * 64, '{"event":"call_finished"}')
    assert original != record_hash(1, 7, "a" * 64, '{"event":"call_finished" }')


def test_masking_reaches_every_string_at_any_depth_and_leaves_other_values_alone():
    masked = mask_personal_data(
        {
            "customer": {"email": "grace.hopper@example.test", "phones": ["(020) 7946-0018", "+1 202-555-0143"]},
            "order": 12345678901,
            "note": "Short numbers like 2026 or 12345 stay.",
            "paid": True,
        }
    )

    assert masked == {
        "customer": {"email": "[email]", "phones": ["[phone]", "[phone]"]},
        "order": 12345678901,
        "note": "Short numbers like 2026 or 12345 stay.",
        "paid": True,
    }
