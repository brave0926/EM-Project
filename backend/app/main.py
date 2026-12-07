"""Composition root: builds the app, owns the shared MCP client, maps client errors to HTTP."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from backend.app.clients.mcp_client import McpClientError, get_mcp_client
from backend.app.controllers import (
    demo_chaos_controller,
    facilities_er_controller,
    facilities_pharmacy_controller,
    health_controller,
    metrics_controller,
    otc_controller,
    triage_controller,
    triage_stream_controller,
)
from backend.app.core.config import FRONTEND_DIR, demo_chaos_enabled, settings
from backend.app.core.logging_setup import quiet_http_loggers

quiet_http_loggers()  # httpx would log request URLs (keys in query strings) at INFO

MCP_ERROR_STATUS = {"UNAVAILABLE": 503, "TIMEOUT": 504, "TOOL_ERROR": 502, "BAD_RESPONSE": 502}


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    yield  # the MCP client connects lazily on first use, so the app starts even if MCP is down
    await get_mcp_client().aclose()


async def mcp_error_handler(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, McpClientError)
    return JSONResponse(status_code=MCP_ERROR_STATUS[exc.code], content={"error": exc.code, "detail": str(exc)})


app = FastAPI(title=settings.title, description=settings.description, version=settings.version, lifespan=lifespan)
app.add_exception_handler(McpClientError, mcp_error_handler)
app.include_router(health_controller.router, tags=["Health"])
app.include_router(triage_controller.router, tags=["Triage"])
app.include_router(triage_stream_controller.router, tags=["Triage"])
app.include_router(facilities_er_controller.router, tags=["Facilities"])
app.include_router(facilities_pharmacy_controller.router, tags=["Facilities"])
app.include_router(otc_controller.router, tags=["OTC"])
app.include_router(metrics_controller.router, tags=["Metrics"])
# Demo only: 404 unless EM_DEMO_CHAOS=1 (checked per request); listed in Swagger only when on at start.
app.include_router(demo_chaos_controller.router, tags=["Demo"], include_in_schema=demo_chaos_enabled())
# Last: the page at / (same origin as the API, so no CORS); API routes and /docs match first.
app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")
