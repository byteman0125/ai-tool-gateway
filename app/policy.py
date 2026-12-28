from datetime import timedelta
from typing import Annotated, Any

import asyncpg
from fastapi import APIRouter, Path, Request
from pydantic import BaseModel, ConfigDict, Field

from app.errors import ApiError

AgentId = Annotated[str, Path(min_length=1, max_length=128)]

# Sliding window. Lock the agent-tool row, drop admissions older than the window, and if
# fewer than the limit remain, record now() as a fresh admission.
LOCK_SQL = "SELECT hits FROM rate_limit_state WHERE agent_id = $1 AND tool_name = $2 FOR UPDATE"
RECORD_SQL = """
INSERT INTO rate_limit_state AS state (agent_id, tool_name, hits)
VALUES ($1, $2, ARRAY[now()])
ON CONFLICT (agent_id, tool_name) DO UPDATE
    SET hits = (now() || state.hits)[1:$3::int]
"""


class PermissionsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tools: list[str] = Field(max_length=1000)


router = APIRouter()


@router.put("/agents/{agent_id}/permissions")
async def set_permissions(agent_id: AgentId, permissions: PermissionsIn, request: Request) -> dict[str, Any]:
    tools = sorted(set(permissions.tools))
    async with request.app.state.pool.acquire() as connection, connection.transaction():
        # One change at a time per agent, so two simultaneous updates can't mix their lists.
        await connection.execute("SELECT pg_advisory_xact_lock(hashtext($1::text))", agent_id)
        known = await connection.fetch("SELECT name FROM tools WHERE name = ANY($1::text[])", tools)
        unknown = sorted(set(tools) - {row["name"] for row in known})
        if unknown:
            raise ApiError(404, "unknown_tool", f"Not registered: {', '.join(unknown)}.", {"tools": unknown})
        await connection.execute("DELETE FROM agent_permissions WHERE agent_id = $1", agent_id)
        await connection.execute(
            "INSERT INTO agent_permissions (agent_id, tool_name) SELECT $1::text, unnest($2::text[])", agent_id, tools
        )
    return {"agent_id": agent_id, "tools": tools}


async def is_permitted(pool: asyncpg.Pool, agent_id: str, tool_name: str) -> bool:
    return await pool.fetchval(
        "SELECT EXISTS (SELECT 1 FROM agent_permissions WHERE agent_id = $1 AND tool_name = $2)", agent_id, tool_name
    )


async def take_rate_limit_place(
    connection: asyncpg.Connection, agent_id: str, tool_name: str, limit: int, window_seconds: float
) -> int | None:
    """Return None if the call is admitted, or the number of seconds to wait if it is not."""
    row = await connection.fetchrow(LOCK_SQL, agent_id, tool_name)
    now = await connection.fetchval("SELECT now()")
    cutoff = now - timedelta(seconds=window_seconds)
    recent = [hit for hit in (row["hits"] if row and row["hits"] else []) if hit > cutoff]
    if len(recent) < limit:
        await connection.execute(RECORD_SQL, agent_id, tool_name, limit)
        return None
    oldest = min(recent)
    wait = (oldest + timedelta(seconds=window_seconds) - now).total_seconds()
    return max(1, int(wait) + 1)
