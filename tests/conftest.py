import asyncio

import httpx
import pytest
import pytest_asyncio

from backend.app.clients.chaos import set_chaos_store
from backend.app.clients.fallback_store import FallbackStore, set_fallback_store
from backend.app.clients.llm_client import set_llm_client
from backend.app.clients.mcp_client import McpClient, set_mcp_client
from backend.app.main import app
from mcp_server.providers import MockProvider
from backend.app.services import fallback_service, llm_service, metrics_service, request_timing
from mcp_server.server import build_server


@pytest.fixture(autouse=True)
def fresh_fallback(tmp_path):
    """Every test: an empty fallback store in a temp file and CLOSED breakers."""
    store = FallbackStore(tmp_path / "fallback.db")
    set_fallback_store(store)
    fallback_service.reset_breakers()
    yield store
    set_fallback_store(None)
    fallback_service.reset_breakers()


@pytest.fixture(autouse=True)
def no_llm(monkeypatch):
    """Every test: no real LLM (EM_LLM and the key unset, so NoLlm); tests install fakes."""
    for name in ("EM_LLM", "ANTHROPIC_API_KEY", "EM_LLM_MODEL", "GEMINI_API_KEY", "EM_GEMINI_MODEL", "EM_GEMINI_THINKING",
                 "EM_LLM_REWRITE"):
        monkeypatch.delenv(name, raising=False)
    set_llm_client(None)
    llm_service.reset_cooldown()  # no 429 cooldown carried over between tests
    yield
    set_llm_client(None)
    llm_service.reset_cooldown()


@pytest.fixture(autouse=True)
def no_chaos(monkeypatch):
    """Every test: /demo/chaos off (EM_DEMO_CHAOS unset) with no rules; tests opt in with setenv."""
    monkeypatch.delenv("EM_DEMO_CHAOS", raising=False)
    set_chaos_store(None)
    yield
    set_chaos_store(None)


@pytest.fixture(autouse=True)
def fresh_metrics():
    """Every test: an empty metrics store and a zero fallback counter."""
    metrics_service.set_store(None)
    request_timing.reset_fallback_total()
    yield metrics_service.get_store()
    metrics_service.set_store(None)
    request_timing.reset_fallback_total()


@pytest_asyncio.fixture
async def use_mcp():
    """Factory: use_mcp(**MockProvider kwargs, timeout_s=..., server=...) points the app-wide
    MCP client at an in-process em-mcp-server (or the given server/URL)."""
    clients: list[McpClient] = []

    def make(timeout_s: float = 2.0, server=None, **provider_kwargs) -> McpClient:
        if server is None:
            server = build_server(MockProvider(**({"delay_ms_range": (0, 0), "seed": 1} | provider_kwargs)))
        mcp = McpClient(server, timeout_s=timeout_s)
        clients.append(mcp)
        set_mcp_client(mcp)
        return mcp

    yield make
    for mcp in clients:
        await mcp.aclose()
    set_mcp_client(None)


@pytest_asyncio.fixture
async def api(use_mcp):
    """Factory: same arguments as use_mcp -> httpx client for the app."""

    def make(**kwargs):
        use_mcp(**kwargs)
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    return make


@pytest_asyncio.fixture
async def silent_server_url():
    """URL of a TCP server that accepts connections but never answers (hung em-mcp-server)."""

    async def never_answer(reader, writer):
        await asyncio.sleep(3600)

    server = await asyncio.start_server(never_answer, "127.0.0.1", 0)
    yield f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/mcp"
    server.close()
