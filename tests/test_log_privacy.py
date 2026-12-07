"""The data.go.kr serviceKey never reaches the logs (httpx logs request URLs at INFO). Offline."""

import logging

import httpx
import pytest

import backend.app.main  # noqa: F401  (importing the app applies the API's logging setup)
from backend.app.core.logging_setup import QUIET_LOGGERS, quiet_http_loggers
from backend.app.models.domain import Location
from mcp_server import server
from mcp_server.providers import LiveProvider
from tests.test_live_provider import FAKE_KEY, Upstream

PATIENT = Location(name="patient", lat=36.99, lon=127.93)


async def live_calls() -> None:
    """One ER and one pharmacy lookup against a mocked data.go.kr (sample XML, no network)."""
    provider = LiveProvider(er_key=FAKE_KEY, pharmacy_key=FAKE_KEY,
                            transport=httpx.MockTransport(Upstream().handler))
    await provider.get_er_beds("Chungju", near=PATIENT)
    await provider.get_pharmacies(PATIENT)


def leaks(records: list[logging.LogRecord]) -> list[str]:
    texts = [f"{r.name}: {r.getMessage()} {r.args!r}" for r in records]
    return [t for t in texts if "serviceKey" in t or FAKE_KEY in t or "fake%2Bkey" in t]


@pytest.fixture
def http_log_levels():
    """Restore the httpx/httpcore levels after a test changes them."""
    saved = {name: logging.getLogger(name).level for name in QUIET_LOGGERS}
    yield
    for name, level in saved.items():
        logging.getLogger(name).setLevel(level)


@pytest.mark.asyncio
async def test_no_log_record_contains_the_service_key(caplog, http_log_levels):
    quiet_http_loggers()
    with caplog.at_level(logging.DEBUG):  # root at DEBUG: anything not filtered would be captured
        await live_calls()
    assert leaks(caplog.records) == []


@pytest.mark.asyncio
async def test_without_the_setup_httpx_would_leak_the_key(caplog, http_log_levels):
    """Proves the test above can fail: with httpx at INFO the URL with ?serviceKey= is logged."""
    logging.getLogger("httpx").setLevel(logging.INFO)
    with caplog.at_level(logging.DEBUG):
        await live_calls()
    assert leaks(caplog.records)


def test_api_startup_quiets_http_loggers():
    for name in QUIET_LOGGERS:
        assert logging.getLogger(name).getEffectiveLevel() >= logging.WARNING


def test_mcp_server_startup_quiets_http_loggers(monkeypatch, http_log_levels):
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.DEBUG)

    class Dummy:
        def run(self, *args, **kwargs):
            pass
    monkeypatch.setattr(server, "build_server", lambda: Dummy())
    monkeypatch.setattr(server, "load_env", lambda: None)  # never read the real .env (keys) in tests
    server.main()
    for name in QUIET_LOGGERS:
        assert logging.getLogger(name).level == logging.WARNING
