import asyncio
import logging
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from app import audit, calls, policy, registry
from app.config import load_settings
from app.db import create_pool
from app.errors import install_error_handlers
from app.execution import sweep_forever
from app.observability import RequestContextMiddleware, setup_logging

setup_logging()
log = logging.getLogger("gateway")


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.settings = load_settings()
    app.state.pool = await create_pool(app.state.settings.database_url)
    app.state.http = httpx.AsyncClient()
    sweeper = asyncio.create_task(sweep_forever(app.state))
    yield
    sweeper.cancel()
    await app.state.http.aclose()
    await app.state.pool.close()


app = FastAPI(title="Agent Tool Gateway", lifespan=lifespan)
app.add_middleware(RequestContextMiddleware)
install_error_handlers(app)
app.include_router(registry.router)
app.include_router(policy.router)
app.include_router(calls.router)
app.include_router(audit.router)


@app.get("/health")
async def health():
    try:
        async with asyncio.timeout(2):
            await app.state.pool.fetchval("SELECT 1")
    except Exception as error:
        log.warning("health check could not reach Postgres: %r", error)
        return JSONResponse({"status": "unavailable"}, status_code=503)
    return {"status": "ok"}
