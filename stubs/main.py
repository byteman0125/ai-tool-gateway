"""Stub tools for testing the gateway. All data is fake.

Each tool keeps counters, and the slow and flaky tools remember Idempotency-Keys:
a key they have already worked on returns the saved output and does no work again.
"""

import asyncio
import random
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from typing import Any, Awaitable, Callable, Literal

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field, model_validator

app = FastAPI(title="Stub tools")

TOOL_NAMES = ("echo", "slow", "flaky")
HISTORY_LIMIT = 500


@dataclass
class Counters:
    requests: int = 0  # HTTP requests received
    executions: int = 0  # times the tool did its work
    in_flight: int = 0
    peak_in_flight: int = 0


class SlowSettings(BaseModel):
    min_seconds: float = Field(default=1.0, ge=0)
    max_seconds: float = Field(default=10.0, ge=0)
    # False: stop at the gateway's deadline and answer 504, having done nothing.
    ignore_deadline: bool = False
    # True: do the work at once, then make the first answer late.
    work_first: bool = False

    @model_validator(mode="after")
    def min_is_not_above_max(self) -> "SlowSettings":
        if self.min_seconds > self.max_seconds:
            raise ValueError("min_seconds must not be greater than max_seconds")
        return self


class FlakySettings(BaseModel):
    failure_rate: float = Field(default=0.3, ge=0, le=1)
    # The next N requests fail for certain, whatever failure_rate says.
    fail_next: int = Field(default=0, ge=0)
    # error: answer 500 before doing anything. drop: do the work, then cut the connection.
    # reject: answer 400. mixed: error or drop, picked at random.
    failure_kind: Literal["error", "drop", "reject", "mixed"] = "mixed"


class State:
    def __init__(self) -> None:
        self.stats = {name: Counters() for name in TOOL_NAMES}
        self.slow = SlowSettings()
        self.flaky = FlakySettings()
        self.saved: dict[str, dict[str, Any]] = {name: {} for name in TOOL_NAMES}
        self.working: dict[str, dict[str, asyncio.Future]] = {name: {} for name in TOOL_NAMES}
        self.history: dict[str, list[dict[str, Any]]] = {name: [] for name in TOOL_NAMES}


state = State()


@contextmanager
def counted(tool: str, request: Request):
    counters = state.stats[tool]
    counters.requests += 1
    counters.in_flight += 1
    counters.peak_in_flight = max(counters.peak_in_flight, counters.in_flight)
    entry = {"key": request.headers.get("idempotency-key"), "attempt": request.headers.get("x-attempt"), "at": time.time()}
    state.history[tool] = [*state.history[tool], entry][-HISTORY_LIMIT:]
    try:
        yield counters
    finally:
        counters.in_flight -= 1


async def once_per_key(tool: str, key: str | None, work: Callable[[], Awaitable[Any]]) -> tuple[Any, bool]:
    """Do the work once for each Idempotency-Key. Returns the output and whether this request did the work."""
    if key is None:
        return await work(), True
    if key in state.saved[tool]:
        return state.saved[tool][key], False
    if key in state.working[tool]:
        # A repeat that arrives mid-work waits for the first request. It does not answer 409.
        return await asyncio.shield(state.working[tool][key]), False
    future: asyncio.Future = asyncio.get_running_loop().create_future()
    state.working[tool][key] = future
    try:
        output = await work()
    except BaseException:
        future.cancel()
        raise
    finally:
        state.working[tool].pop(key, None)
    state.saved[tool][key] = output
    future.set_result(output)
    return output, True


class DroppedConnection(Response):
    """Promise a long body, send one byte and stop, so the server cuts the connection."""

    async def __call__(self, scope, receive, send) -> None:
        headers = [(b"content-type", b"application/json"), (b"content-length", b"1000")]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body", "body": b"{", "more_body": False})


class ToolRequest(BaseModel):
    input: dict


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/stats")
async def get_stats():
    return {name: asdict(counters) for name, counters in state.stats.items()}


@app.get("/history/{tool}")
async def get_history(tool: str):
    return {"requests": state.history.get(tool, [])}


@app.post("/reset")
async def reset():
    global state
    state = State()
    return {"status": "reset"}


@app.post("/config/slow")
async def configure_slow(new_settings: SlowSettings):
    state.slow = new_settings
    return state.slow


@app.post("/config/flaky")
async def configure_flaky(new_settings: FlakySettings):
    state.flaky = new_settings
    return state.flaky


@app.post("/echo")
async def echo(body: ToolRequest, request: Request):
    with counted("echo", request) as counters:
        counters.executions += 1
        return {"output": body.input}


@app.post("/slow")
async def slow(body: ToolRequest, request: Request):
    with counted("slow", request) as counters:
        settings = state.slow
        key = request.headers.get("idempotency-key")
        delay = random.uniform(settings.min_seconds, settings.max_seconds)
        deadline = float(request.headers.get("x-tool-timeout-ms", "inf")) / 1000

        async def work_now():
            counters.executions += 1
            return body.input

        async def work_after_the_delay():
            await asyncio.sleep(delay)
            counters.executions += 1
            return body.input

        if settings.work_first:
            output, did_the_work = await once_per_key("slow", key, work_now)
            if did_the_work:
                await asyncio.sleep(delay)
            return {"output": output}
        if delay > deadline and not settings.ignore_deadline:
            await asyncio.sleep(deadline)
            return JSONResponse({"error": "deadline passed, nothing was done"}, status_code=504)
        output, _ = await once_per_key("slow", key, work_after_the_delay)
        return {"output": output}


def next_flaky_failure() -> str | None:
    settings = state.flaky
    if settings.fail_next > 0:
        settings.fail_next -= 1
    elif random.random() >= settings.failure_rate:
        return None
    return random.choice(["error", "drop"]) if settings.failure_kind == "mixed" else settings.failure_kind


@app.post("/flaky")
async def flaky(body: ToolRequest, request: Request):
    with counted("flaky", request) as counters:
        failure = next_flaky_failure()
        if failure == "error":
            return JSONResponse({"error": "flaky tool failed, nothing was done"}, status_code=500)
        if failure == "reject":
            return JSONResponse({"error": "flaky tool refused the request"}, status_code=400)

        async def work():
            counters.executions += 1
            return body.input

        output, _ = await once_per_key("flaky", request.headers.get("idempotency-key"), work)
        if failure == "drop":
            return DroppedConnection()
        return {"output": output}
