import json
from pathlib import Path

import asyncpg

SCHEMA_SQL = (Path(__file__).parent / "schema.sql").read_text(encoding="utf-8")
SCHEMA_LOCK_KEY = 1


async def _use_json_for_jsonb(connection: asyncpg.Connection) -> None:
    await connection.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


async def create_pool(database_url: str) -> asyncpg.Pool:
    # min_size=0 opens no connection yet, so the gateway starts even if Postgres is down.
    return await asyncpg.create_pool(database_url, min_size=0, init=_use_json_for_jsonb)


async def apply_schema(database_url: str) -> None:
    connection = await asyncpg.connect(database_url)
    try:
        async with connection.transaction():
            # Two processes starting together can collide on CREATE TABLE IF NOT EXISTS, so take turns.
            await connection.execute("SELECT pg_advisory_xact_lock($1)", SCHEMA_LOCK_KEY)
            await connection.execute(SCHEMA_SQL)
    finally:
        await connection.close()
