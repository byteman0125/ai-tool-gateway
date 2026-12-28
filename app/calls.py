"""The HTTP side of a call: the checks, admission, and answering repeated requests."""

import asyncio
import hashlib
import json
import logging
import time
import uuid
from typing import Any, NamedTuple

import asyncpg
from fastapi import APIRouter, Request, Response
from referencing.exceptions import Unresolvable

from app import audit
from app.config import Settings
from app.errors import ApiError
from app.execution import Call, LostLease, attempt_seconds, finish, lease_seconds, longest_call_seconds, run_attempts, to_json
from app.policy import is_permitted, take_rate_limit_place
from app.registry import get_tool
from app.validation import find_schema_problems

log = logging.getLogger("gateway.calls")
router = APIRouter()

MAX_KEY_LENGTH = 255
# How a repeated request waits for the call that is still running.
POLL_SECONDS = 0.05
WAIT_MARGIN_SECONDS = 1.0
REPLAY_HEADERS = {"X-Idempotent-Replay": "true"}

# The unique (agent_id, idempotency_key) pair makes the database decide who was first.
# A second request with the same key waits here until the first one commits or rolls back.
# The call starts with a lease, so it can be recovered even if this process dies at once.
INSERT_CALL = """
INSERT INTO calls (id, agent_id, tool_name, idempotency_key, input_hash, input, state,
                   lease_token, lease_expires_at, request_id)
VALUES ($1, $2, $3, $4, $5, $6, 'running',
        $7, clock_timestamp() + make_interval(secs => $8::float8), $9)
ON CONFLICT (agent_id, idempotency_key) DO NOTHING
RETURNING id
"""


class Admission(NamedTuple):
    call_id: str
    lease_token: uuid.UUID | None  # None for a repeat of an earlier call


def read_agent_id(request: Request) -> str:
    agent_id = request.headers.get("x-agent-id", "").strip()
    if not agent_id:
        raise ApiError(401, "missing_agent_id", "Send your agent ID in the X-Agent-Id header.")
    return agent_id


def read_idempotency_key(request: Request) -> str | None:
    key = request.headers.get("idempotency-key")
    if key is None:
        return None
    key = key.strip()
    # An empty key is refused, not ignored: the caller believes the call is protected.
    if not key or len(key) > MAX_KEY_LENGTH:
        raise ApiError(400, "invalid_idempotency_key", f"Idempotency-Key must be 1 to {MAX_KEY_LENGTH} characters long.")
    return key


def read_input(raw_body: bytes) -> Any:
    try:
        body = json.loads(raw_body)
    except (ValueError, RecursionError) as error:
        raise ApiError(400, "invalid_json", "The request body is not valid JSON.") from error
    if not isinstance(body, dict) or "input" not in body:
        raise ApiError(
            422,
            "invalid_input",
            'The body must be a JSON object with an "input" field.',
            {"fields": [{"path": "input", "problem": "is required"}]},
        )
    return body["input"]


def hash_input(tool_input: Any) -> str:
    canonical = json.dumps(tool_input, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def admit(
    pool: asyncpg.Pool, settings: Settings, agent_id: str, tool: dict[str, Any], key: str | None, tool_input: Any, request_id: str
) -> Admission:
    """Claim the idempotency key and a rate-limit place together, or neither.

    Both happen in one transaction. A request that is refused here leaves nothing behind,
    so its key is still free and it has used no place.
    """
    call_id = uuid.uuid4()
    lease_token = uuid.uuid4()
    input_hash = hash_input(tool_input)
    async with pool.acquire() as connection, connection.transaction():
        inserted = await connection.fetchval(
            INSERT_CALL, call_id, agent_id, tool["name"], key, input_hash, tool_input,
            lease_token, lease_seconds(tool, settings), request_id,
        )  # fmt: skip
        if inserted is None:
            earlier = await connection.fetchrow(
                "SELECT id, tool_name, input_hash FROM calls WHERE agent_id = $1 AND idempotency_key = $2", agent_id, key
            )
            if earlier["tool_name"] != tool["name"] or earlier["input_hash"] != input_hash:
                raise ApiError(422, "idempotency_key_reused", "This Idempotency-Key was already used for a different call.")
            # A repeat of an earlier call. It runs nothing, so it takes no rate-limit place.
            return Admission(str(earlier["id"]), None)

        retry_after = await take_rate_limit_place(
            connection, agent_id, tool["name"], settings.rate_limit_per_minute, settings.rate_limit_window_seconds
        )
        if retry_after is not None:
            # Leaving the block with an error rolls back the insert above.
            raise ApiError(
                429,
                "rate_limited",
                f"Rate limit reached: {settings.rate_limit_per_minute} calls per "
                f"{settings.rate_limit_window_seconds:g} seconds for this agent and tool.",
                {"retry_after_seconds": retry_after},
                {"Retry-After": str(retry_after)},
            )
    return Admission(str(call_id), lease_token)


async def record_refusal(pool: asyncpg.Pool, request: Request, tool_name: str, refusal: ApiError) -> None:
    """A refused call gets an audit record too. The input is left out: it was never accepted."""
    fields = {
        "agent_id": request.headers.get("x-agent-id", "").strip()[:MAX_KEY_LENGTH] or None,
        "tool": tool_name[:MAX_KEY_LENGTH],
        "error_code": refusal.code,
        "status": refusal.status,
        "request_id": request.state.request_id,
    }
    async with pool.acquire() as connection, connection.transaction():
        await audit.append(connection, "call_refused", fields)


async def replay(pool: asyncpg.Pool, settings: Settings, tool: dict[str, Any], call_id: str) -> Response:
    """Answer a repeated request with the stored response of the earlier call, waiting if it is still running."""
    # Long enough for the call to be taken over after a crash and then run in full.
    longest_wait = (
        longest_call_seconds(tool, settings)
        + attempt_seconds(tool)
        + settings.lease_margin_seconds
        + settings.sweep_interval_seconds
        + WAIT_MARGIN_SECONDS
    )
    deadline = time.monotonic() + longest_wait
    while True:
        # Read from the database, not from memory, so this also works after a restart.
        row = await pool.fetchrow("SELECT state, response_status, response_body FROM calls WHERE id = $1", uuid.UUID(call_id))
        if row["state"] != "running":
            return Response(row["response_body"], row["response_status"], REPLAY_HEADERS, "application/json")
        if time.monotonic() >= deadline:
            body = {"call_id": call_id, "state": "running", "tool": tool["name"]}
            return Response(to_json(body), 202, REPLAY_HEADERS, "application/json")
        await asyncio.sleep(POLL_SECONDS)


@router.post("/tools/{name}/calls")
async def run_tool(name: str, request: Request) -> Response:
    started = time.perf_counter()
    pool = request.app.state.pool
    settings = request.app.state.settings
    try:
        agent_id = read_agent_id(request)
        key = read_idempotency_key(request)
        tool_input = read_input(await request.body())

        tool = await get_tool(pool, name)
        if tool is None:
            raise ApiError(404, "unknown_tool", f"No tool named {name!r} is registered.")
        # Before the schema check, so an agent without permission learns nothing about the tool.
        if not await is_permitted(pool, agent_id, name):
            raise ApiError(403, "not_permitted", f"This agent may not call {name!r}.")

        try:
            problems = find_schema_problems(tool["input_schema"], tool_input)
        except Unresolvable as error:
            # Fail closed: input that can't be checked is not sent to the tool.
            raise ApiError(
                500, "invalid_tool_schema", f"The input schema of {name!r} has a reference that can't be resolved."
            ) from error
        if problems:
            raise ApiError(422, "invalid_input", f"The input does not match the schema of {name!r}.", {"fields": problems})

        # Last of the checks, so a call refused above uses neither its key nor a rate-limit place.
        admission = await admit(pool, settings, agent_id, tool, key, tool_input, request.state.request_id)
    except ApiError as refusal:
        await record_refusal(pool, request, name, refusal)
        raise
    if admission.lease_token is None:
        log.info("repeated request answered from the stored call", extra={"data": {"tool": name, "call_id": admission.call_id}})
        return await replay(pool, settings, tool, admission.call_id)

    # No transaction is open while the tool runs, so a slow tool holds no locks.
    call = Call(admission.call_id, admission.lease_token, tool, tool_input, request.state.request_id)
    tool_started = time.perf_counter()
    try:
        outcome = await run_attempts(request.app.state, call)
        tool_ms = (time.perf_counter() - tool_started) * 1000
        payload = await finish(pool, call, outcome)
    except LostLease:
        # This process was too slow and another one took the call over. Answer with its result.
        log.warning("lost the lease on a call", extra={"data": {"tool": name, "call_id": call.id}})
        return await replay(pool, settings, tool, call.id)

    log.info(
        "tool call finished",
        extra={
            "data": {
                "tool": name,
                "agent_id": agent_id,
                "call_id": call.id,
                "outcome": outcome.state,
                "attempts": outcome.attempts,
                # tool_ms covers every attempt and the waits between them.
                "tool_ms": round(tool_ms, 1),
                "gateway_ms": round((time.perf_counter() - started) * 1000 - tool_ms, 1),
            }
        },
    )
    return Response(payload, outcome.status, media_type="application/json")


@router.get("/calls/{call_id}")
async def read_call(call_id: str, request: Request) -> Response:
    agent_id = read_agent_id(request)
    unknown = ApiError(404, "unknown_call", "This agent has no call with that ID.")
    try:
        parsed_id = uuid.UUID(call_id)
    except ValueError as error:
        raise unknown from error
    row = await request.app.state.pool.fetchrow(
        "SELECT agent_id, tool_name, state, attempts, response_body FROM calls WHERE id = $1", parsed_id
    )
    # Another agent's call looks the same as no call at all.
    if row is None or row["agent_id"] != agent_id:
        raise unknown
    if row["response_body"] is None:
        body = {"call_id": str(parsed_id), "state": row["state"], "tool": row["tool_name"], "attempts": row["attempts"]}
        return Response(to_json(body), media_type="application/json")
    return Response(row["response_body"], media_type="application/json")
