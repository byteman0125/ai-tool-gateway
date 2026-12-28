"""The tamper-evident audit log.

Every record stores the hash of the record before it, so the records form a chain.
Editing a record changes its hash; deleting one leaves a gap in the numbers. The
audit_head row holds the newest number and hash, so deleting the newest records
shows too.
"""

import hashlib
import json
from typing import Annotated, Any

import asyncpg
from fastapi import APIRouter, Query, Request

GENESIS_HASH = "0" * 64
HASH_VERSION = 1
MAX_PROBLEMS = 100

router = APIRouter()


def record_hash(version: int, seq: int, prev_hash: str, record: str) -> str:
    return hashlib.sha256(f"{version}\n{seq}\n{prev_hash}\n{record}".encode("utf-8")).hexdigest()


async def append(connection: asyncpg.Connection, event: str, fields: dict[str, Any]) -> int:
    """Add one record to the chain. Must be called inside a transaction, as its last step.

    FOR UPDATE on the head row makes writers take turns, so two records can never follow
    the same predecessor. The lock is held until the caller's transaction commits.
    """
    head = await connection.fetchrow("SELECT seq, hash, clock_timestamp() AS now FROM audit_head WHERE id = 1 FOR UPDATE")
    seq = head["seq"] + 1
    # Sorted keys and fixed separators: the same fields always give the same text.
    record = json.dumps({"event": event, "at": head["now"].isoformat(), **fields}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    new_hash = record_hash(HASH_VERSION, seq, head["hash"], record)
    await connection.execute(
        "INSERT INTO audit_log (seq, record, prev_hash, hash, hash_version) VALUES ($1, $2, $3, $4, $5)",
        seq, record, head["hash"], new_hash, HASH_VERSION,
    )  # fmt: skip
    await connection.execute("UPDATE audit_head SET seq = $1, hash = $2 WHERE id = 1", seq, new_hash)
    return seq


async def verify(pool: asyncpg.Pool) -> dict[str, Any]:
    """Walk the whole chain and list every record that was edited or is missing."""
    problems: list[dict[str, Any]] = []

    def report(seq: int, problem: str) -> None:
        entry = {"seq": seq, "problem": problem}
        if entry not in problems and len(problems) < MAX_PROBLEMS:
            problems.append(entry)

    records = 0
    expected_seq = 1
    previous_hash = GENESIS_HASH
    after_a_gap = False
    # One snapshot for the log and the head, so records added during the walk can't confuse it.
    async with pool.acquire() as connection, connection.transaction(isolation="repeatable_read", readonly=True):
        async for row in connection.cursor("SELECT seq, record, prev_hash, hash, hash_version FROM audit_log ORDER BY seq"):
            records += 1
            while expected_seq < row["seq"]:
                report(expected_seq, "missing")
                expected_seq += 1
                after_a_gap = True
            if record_hash(row["hash_version"], row["seq"], row["prev_hash"], row["record"]) != row["hash"]:
                report(row["seq"], "edited")
            elif not after_a_gap and row["prev_hash"] != previous_hash:
                # This record is consistent with the hash it points back to, so the record before
                # it must have been changed and given a new hash.
                report(row["seq"] - 1 if row["seq"] > 1 else row["seq"], "edited")
            previous_hash = row["hash"]
            expected_seq = row["seq"] + 1
            after_a_gap = False
        head = await connection.fetchrow("SELECT seq, hash FROM audit_head WHERE id = 1")

    # The head remembers the newest record, so deleting from the end is noticed too.
    while expected_seq <= head["seq"]:
        report(expected_seq, "missing")
        expected_seq += 1
        after_a_gap = True
    if not after_a_gap and previous_hash != head["hash"]:
        report(expected_seq - 1, "edited")
    return {"status": "broken" if problems else "ok", "records": records, "problems": problems}


@router.get("/audit/verify")
async def verify_audit(request: Request) -> dict[str, Any]:
    return await verify(request.app.state.pool)


@router.get("/audit")
async def list_audit(
    request: Request,
    after_seq: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    """Records in chain order, starting after a given number. Pass next_after_seq back to read on."""
    rows = await request.app.state.pool.fetch(
        "SELECT seq, record, hash FROM audit_log WHERE seq > $1 ORDER BY seq LIMIT $2", after_seq, limit
    )
    records = []
    for row in rows:
        try:
            fields = json.loads(row["record"])
        except ValueError:
            fields = {"unreadable": True}
        records.append({"seq": row["seq"], "hash": row["hash"], **fields})
    return {"records": records, "next_after_seq": rows[-1]["seq"] if rows else after_seq}
