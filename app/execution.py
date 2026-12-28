"""Running a call: attempts, retries, leases, and recovery after a crash.

A running call belongs to one gateway process, shown by lease_token, until
lease_expires_at. That process renews the lease before every attempt and every wait.
If it dies, the lease runs out, and the sweeper of any gateway process takes the call
over and brings it to a final state.
"""

import asyncio
import json
import logging
import random
import uuid
from typing import Any, NamedTuple

import asyncpg
import httpx

from app import audit
from app.config import Settings
from app.errors import error_body
from app.masking import mask_personal_data
from app.registry import get_tool
from app.retries import backoff_delay, longest_total_delay

log = logging.getLogger("gateway.execution")

# The gateway waits a little longer than the deadline it gives the tool.
GATEWAY_GRACE_SECONDS = 0.5
# A taken-over call gets this long to load its tool and start its first attempt.
TAKEOVER_SECONDS = 5.0

# Every write to a running call checks lease_token. If another process has taken the
# call over, the write changes no row, and this process stops working on the call.
START_ATTEMPT = """
UPDATE calls
SET attempts = $3, attempt_in_flight = true,
    lease_expires_at = clock_timestamp() + make_interval(secs => $4::float8)
WHERE id = $1 AND state = 'running' AND lease_token = $2
"""

END_ATTEMPT = """
UPDATE calls
SET attempt_in_flight = false,
    lease_expires_at = clock_timestamp() + make_interval(secs => $3::float8)
WHERE id = $1 AND state = 'running' AND lease_token = $2
"""

FINISH_CALL = """
UPDATE calls
SET state = $3, attempts = $4, attempt_in_flight = false,
    response_status = $5, response_body = $6, finished_at = clock_timestamp()
WHERE id = $1 AND state = 'running' AND lease_token = $2
RETURNING agent_id, input, created_at, finished_at
"""

# SKIP LOCKED lets several gateway processes sweep at once without waiting for each other,
# and the new token makes the old owner's later writes fail.
CLAIM_EXPIRED_CALL = """
UPDATE calls
SET lease_token = $1, lease_expires_at = clock_timestamp() + make_interval(secs => $2::float8)
WHERE id = (
    SELECT id FROM calls
    WHERE state = 'running' AND (lease_expires_at IS NULL OR lease_expires_at < clock_timestamp())
    ORDER BY lease_expires_at NULLS FIRST
    LIMIT 1
    FOR UPDATE SKIP LOCKED
)
RETURNING id, tool_name, input, attempts, attempt_in_flight, request_id
"""


class LostLease(Exception):
    """Another gateway process has taken this call over."""


class Attempt(NamedTuple):
    """What one attempt told the gateway about the tool.

    succeeded   the tool answered 200 with an output
    refused     the tool answered 4xx: sending the same request again can't help
    not_done    the tool did nothing: it answered 5xx, or the request never left
    unknown     no answer came back, so the tool may or may not have done the work
    bad_answer  the tool answered, but not in the agreed shape
    """

    kind: str
    detail: str = ""
    output: Any = None
    tool_status: int | None = None


class Outcome(NamedTuple):
    state: str
    status: int
    body: dict[str, Any]
    attempts: int


class Call(NamedTuple):
    """A running call and the lease this process holds on it."""

    id: str
    lease_token: uuid.UUID
    tool: dict[str, Any]
    tool_input: Any
    request_id: str


def to_json(body: dict[str, Any]) -> str:
    return json.dumps(body, separators=(",", ":"), ensure_ascii=False)


def attempt_seconds(tool: dict[str, Any]) -> float:
    return tool["timeout_ms"] / 1000 + GATEWAY_GRACE_SECONDS


def lease_seconds(tool: dict[str, Any], settings: Settings) -> float:
    return attempt_seconds(tool) + settings.lease_margin_seconds


def longest_call_seconds(tool: dict[str, Any], settings: Settings) -> float:
    """The longest a call to this tool can run: every attempt timing out, plus the longest waits between them."""
    waits = longest_total_delay(settings.retry_max_attempts, settings.retry_base_delay_seconds, settings.retry_max_delay_seconds)
    return settings.retry_max_attempts * attempt_seconds(tool) + waits


def failure(call: Call, code: str, message: str, details: dict[str, Any]) -> Outcome:
    body = error_body(code, message, details, call.request_id)
    body.update({"call_id": call.id, "state": "failed", "tool": call.tool["name"], "attempts": details["attempts"]})
    return Outcome("failed", 502, body, details["attempts"])


async def write_as_owner(pool: asyncpg.Pool, statement: str, call: Call, *values: Any) -> None:
    result = await pool.execute(statement, uuid.UUID(call.id), call.lease_token, *values)
    if result != "UPDATE 1":
        raise LostLease(call.id)


async def send_to_tool(client: httpx.AsyncClient, call: Call, attempt_number: int) -> Attempt:
    tool = call.tool
    headers = {
        # The same on every attempt of a call, so the tool can recognise a repeat.
        "Idempotency-Key": call.id,
        "X-Attempt": str(attempt_number),
        "X-Request-Id": call.request_id,
        "X-Tool-Timeout-Ms": str(tool["timeout_ms"]),
    }
    try:
        # One deadline for the whole attempt. httpx's own timeouts only limit each step.
        async with asyncio.timeout(attempt_seconds(tool)):
            response = await client.post(tool["url"], json={"input": call.tool_input}, headers=headers, timeout=None)
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
        # No connection was made, so the request never reached the tool.
        return Attempt("not_done", "connection_error")
    except TimeoutError:
        return Attempt("unknown", "timeout")
    except httpx.HTTPError:
        # The request was sent and the connection broke before a full answer arrived.
        return Attempt("unknown", "connection_dropped")

    status = response.status_code
    if 500 <= status <= 599:
        # The tool contract says a 5xx means nothing was done.
        return Attempt("not_done", f"http_{status}")
    if 400 <= status <= 499:
        return Attempt("refused", f"http_{status}", tool_status=status)
    if status == 200:
        try:
            return Attempt("succeeded", output=response.json()["output"])
        except (ValueError, KeyError, TypeError):
            pass
    return Attempt("bad_answer", "invalid_response")


async def run_attempts(app_state: Any, call: Call, first_attempt: int = 1, may_have_executed: bool = False) -> Outcome:
    """Call the tool, retrying with a growing wait, until it succeeds or there is no point in going on."""
    settings: Settings = app_state.settings
    pool: asyncpg.Pool = app_state.pool
    name = call.tool["name"]

    for number in range(first_attempt, settings.retry_max_attempts + 1):
        # Recorded before the request is sent. If this process dies now, the next owner
        # knows that attempt `number` may have reached the tool.
        await write_as_owner(pool, START_ATTEMPT, call, number, lease_seconds(call.tool, settings))
        attempt = await send_to_tool(app_state.http, call, number)

        if attempt.kind == "succeeded":
            body = {"call_id": call.id, "state": "succeeded", "tool": name, "result": attempt.output}
            body.update({"attempts": number, "filter_actions": []})
            return Outcome("succeeded", 200, body, number)
        if attempt.kind == "refused":
            details = {"attempts": number, "tool_status": attempt.tool_status}
            return failure(call, "tool_rejected", f"The tool {name!r} refused the call.", details)
        if attempt.kind in ("unknown", "bad_answer"):
            may_have_executed = True
        if attempt.kind == "bad_answer":
            break
        if attempt.kind == "unknown" and not call.tool["safe_to_resend"]:
            # A timeout says nothing about whether the work was done, and this tool can't
            # recognise a repeat. Sending again could do the work twice, so stop here.
            details = {"attempts": number, "last_error": attempt.detail, "may_have_executed": True}
            return failure(call, "outcome_unknown", f"The tool {name!r} did not answer, and it is not safe to send again.", details)
        if number < settings.retry_max_attempts:
            delay = backoff_delay(number, settings.retry_base_delay_seconds, settings.retry_max_delay_seconds, random.random())
            # The attempt's outcome is now known, and the lease has to cover the wait as well.
            await write_as_owner(pool, END_ATTEMPT, call, delay + settings.lease_margin_seconds)
            await asyncio.sleep(delay)

    details = {"attempts": number, "last_error": attempt.detail, "may_have_executed": may_have_executed}
    return failure(call, "tool_failed", f"The tool {name!r} failed.", details)


async def finish(pool: asyncpg.Pool, call: Call, outcome: Outcome) -> str:
    """Store the final result. Returns the exact text stored, which is also what the agent is sent."""
    payload = to_json(outcome.body)
    # The final state and its audit record are one transaction, so after a crash they can't
    # disagree. The audit chain's lock is taken last and held only until this commits.
    async with pool.acquire() as connection, connection.transaction():
        row = await connection.fetchrow(
            FINISH_CALL, uuid.UUID(call.id), call.lease_token, outcome.state, outcome.attempts, outcome.status, payload
        )
        if row is None:
            raise LostLease(call.id)
        record = {
            "call_id": call.id,
            "agent_id": row["agent_id"],
            "tool": call.tool["name"],
            # Masked before it is hashed: masking later would change the record and break the chain.
            # The tool's result is left out, because masking can't find names.
            "input": mask_personal_data(row["input"]),
            "state": outcome.state,
            "error_code": outcome.body["error"]["code"] if outcome.state == "failed" else None,
            "attempts": outcome.attempts,
            "started_at": row["created_at"].isoformat(),
            "finished_at": row["finished_at"].isoformat(),
            "request_id": call.request_id,
        }
        await audit.append(connection, "call_finished", record)
    return payload


async def recover(app_state: Any, row: asyncpg.Record, lease_token: uuid.UUID) -> None:
    """Bring a call whose owner died to a final state."""
    settings: Settings = app_state.settings
    tool = await get_tool(app_state.pool, row["tool_name"])
    attempts = row["attempts"]
    # True if the old owner died between sending a request and recording its answer.
    outcome_unknown = row["attempt_in_flight"]
    call = Call(str(row["id"]), lease_token, tool or {"name": row["tool_name"]}, row["input"], row["request_id"] or "recovered")
    name = row["tool_name"]
    log.info("taking over a call whose lease expired", extra={"data": {"call_id": call.id, "tool": name, "attempts": attempts}})

    try:
        if tool is None:
            details = {"attempts": attempts, "last_error": "tool_not_registered", "may_have_executed": outcome_unknown}
            outcome = failure(call, "tool_failed", f"The tool {name!r} is no longer registered.", details)
        elif outcome_unknown and not tool["safe_to_resend"]:
            # The same rule as for a timeout: the tool may have done the work and can't recognise a repeat.
            details = {"attempts": attempts, "last_error": "gateway_restarted", "may_have_executed": True}
            outcome = failure(call, "outcome_unknown", f"The gateway stopped while {name!r} was running, and it is not safe to send again.", details)
        elif attempts >= settings.retry_max_attempts:
            # The attempt that was cut off counts, so a call that crashes the gateway can't loop for ever.
            details = {"attempts": attempts, "last_error": "gateway_restarted", "may_have_executed": outcome_unknown}
            outcome = failure(call, "tool_failed", f"The tool {name!r} failed.", details)
        else:
            outcome = await run_attempts(app_state, call, first_attempt=attempts + 1, may_have_executed=outcome_unknown)
        await finish(app_state.pool, call, outcome)
        log.info("taken-over call finished", extra={"data": {"call_id": call.id, "tool": name, "outcome": outcome.state}})
    except LostLease:
        log.warning("lost the lease on a taken-over call", extra={"data": {"call_id": call.id}})
    except Exception:
        # The call stays running. Its lease will expire and a later sweep will try again.
        log.exception("recovery failed", extra={"data": {"call_id": call.id}})


async def sweep_forever(app_state: Any) -> None:
    """Every so often, take over running calls whose lease has expired."""
    settings: Settings = app_state.settings
    recoveries: set[asyncio.Task] = set()
    while True:
        await asyncio.sleep(settings.sweep_interval_seconds)
        try:
            while True:
                lease_token = uuid.uuid4()
                row = await app_state.pool.fetchrow(CLAIM_EXPIRED_CALL, lease_token, settings.lease_margin_seconds + TAKEOVER_SECONDS)
                if row is None:
                    break
                # Each recovery runs on its own, so one slow tool does not hold up the others.
                task = asyncio.create_task(recover(app_state, row, lease_token))
                recoveries.add(task)
                task.add_done_callback(recoveries.discard)
        except Exception as error:
            log.warning("sweep failed: %r", error)
