from typing import Annotated, Any, Literal

import asyncpg
from fastapi import APIRouter, Path, Request
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator

FilterName = Literal["size_limit", "url_guard", "injection_check", "pii_masking", "untrusted_output"]
ALL_FILTERS: list[FilterName] = ["size_limit", "url_guard", "injection_check", "pii_masking", "untrusted_output"]
DEFAULT_MAX_IN_FLIGHT = 5

ToolName = Annotated[str, Path(pattern=r"^[a-z0-9][a-z0-9_-]{0,62}$")]

TOOL_COLUMNS = "name, url, input_schema, output_schema, filters, risk_level, safe_to_resend, timeout_ms, max_in_flight"

UPSERT_TOOL = f"""
INSERT INTO tools ({TOOL_COLUMNS})
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
ON CONFLICT (name) DO UPDATE SET
    url = EXCLUDED.url,
    input_schema = EXCLUDED.input_schema,
    output_schema = EXCLUDED.output_schema,
    filters = EXCLUDED.filters,
    risk_level = EXCLUDED.risk_level,
    safe_to_resend = EXCLUDED.safe_to_resend,
    timeout_ms = EXCLUDED.timeout_ms,
    max_in_flight = EXCLUDED.max_in_flight,
    updated_at = now()
RETURNING {TOOL_COLUMNS}
"""


class ToolIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: HttpUrl
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None = None
    # No defaults for the next two: whoever registers a tool must say how risky it is.
    risk_level: Literal["read", "write", "destructive"]
    safe_to_resend: bool
    filters: list[FilterName] = ALL_FILTERS
    timeout_ms: int | None = Field(default=None, gt=0, le=600_000)
    max_in_flight: int = Field(default=DEFAULT_MAX_IN_FLIGHT, gt=0, le=1000)

    @field_validator("input_schema", "output_schema")
    @classmethod
    def must_be_a_json_schema(cls, schema: dict[str, Any] | None) -> dict[str, Any] | None:
        if schema is not None:
            try:
                Draft202012Validator.check_schema(schema)
            except SchemaError as error:
                raise ValueError(f"not a valid JSON Schema: {error.message}") from error
        return schema


router = APIRouter()


@router.put("/tools/{name}")
async def register_tool(name: ToolName, tool: ToolIn, request: Request) -> dict[str, Any]:
    default_timeout_ms = int(request.app.state.settings.tool_timeout_seconds * 1000)
    row = await request.app.state.pool.fetchrow(
        UPSERT_TOOL,
        name,
        str(tool.url),
        tool.input_schema,
        tool.output_schema,
        tool.filters,
        tool.risk_level,
        tool.safe_to_resend,
        tool.timeout_ms or default_timeout_ms,
        tool.max_in_flight,
    )
    return dict(row)


@router.get("/tools")
async def list_tools(request: Request) -> dict[str, Any]:
    rows = await request.app.state.pool.fetch(f"SELECT {TOOL_COLUMNS} FROM tools ORDER BY name")
    return {"tools": [dict(row) for row in rows]}


async def get_tool(pool: asyncpg.Pool, name: str) -> dict[str, Any] | None:
    row = await pool.fetchrow(f"SELECT {TOOL_COLUMNS} FROM tools WHERE name = $1", name)
    return dict(row) if row else None
