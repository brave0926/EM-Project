"""Fewer Gemini/Claude calls per message (W9): jobs run only when needed, per-job budgets, and a
cooldown after HTTP 429. Offline: fake clients and httpx.MockTransport only."""

import asyncio
import json
import logging

import httpx
import pytest

from backend.app.clients.llm_client import GeminiLlm, LlmClient, LlmError, set_llm_client
from backend.app.core import config
from backend.app.models.enums import Language, LlmOutcome, Notice
from backend.app.services import classifier_service, first_aid_service, llm_service, time_service

CONFIDENT = "Severe burn on my hand, near Chungju Station, 2 AM"  # burn AMBER, place and time parsed
OTHER = "I touched the hot stove and my skin hurts, near City Hall"  # rules: OTHER
GPS = {"lat": 36.99, "lon": 127.93}


class CountingLlm(LlmClient):
    """Valid neutral answers for every job; counts calls; `delay` per job in s."""

    def __init__(self, delay=None, assist_raises=None):
        self.calls = {"rewrite": 0, "extract": 0, "select": 0, "chat": 0, "assist": 0}
        self.delay = delay or {}
        self.assist_raises = assist_raises

    async def _go(self, job):
        self.calls[job] += 1
        await asyncio.sleep(self.delay.get(job, 0))

    async def rewrite_advice(self, advice, language):
        await self._go("rewrite")
        return advice

    async def extract_context(self, query, language):
        await self._go("extract")
        return json.dumps({"time": None, "place": None})

    async def select_items(self, query, language, items):
        await self._go("select")
        return json.dumps({"ids": [items[0][0]]})

    async def chat(self, query, language):
        await self._go("chat")
        return json.dumps({"medical": True, "reply": ""})

    async def triage_assist(self, query, language):
        await self._go("assist")
        if self.assist_raises is not None:
            raise self.assist_raises
        return json.dumps({"category": "other", "severity": "AMBER", "danger_signs": False, "language": "en"})


@pytest.fixture
def counting():
    def install(**kwargs):
        fake = CountingLlm(**kwargs)
        set_llm_client(fake)
        return fake
    return install


async def triage(api, query, **extra):
    async with api() as client:
        response = await client.post("/api/triage", json={"query": query, **extra})
    assert response.status_code == 200
    return response.json()


# --- jobs run only when needed ----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_confident_message_with_gps_calls_only_select(api, counting):
    fake = counting()
    body = await triage(api, CONFIDENT, **GPS)
    assert fake.calls == {"rewrite": 0, "extract": 0, "select": 1, "chat": 0, "assist": 0}
    assert body["severity"] == "amber" and Notice.LLM_FALLBACK not in body["notices"]


@pytest.mark.asyncio
async def test_other_message_asks_the_assist(api, counting):
    fake = counting()
    await triage(api, OTHER, **GPS)
    assert fake.calls["assist"] == 1 and fake.calls["extract"] == 0  # place from GPS, no time word


@pytest.mark.asyncio
@pytest.mark.parametrize(("query", "asked"), [
    ("Severe burn on my hand", False),  # no digit or time word: "now" is right, nothing to extract
    ("Severe burn on my hand, at two in the night", True),  # a time word the rules cannot parse
    ("Severe burn on my hand, 2 AM", False),  # the rules parsed it
])
async def test_extract_only_for_a_time_the_rules_missed(api, counting, query, asked):
    fake = counting()
    await triage(api, query, **GPS)
    assert fake.calls["extract"] == int(asked)


@pytest.mark.asyncio
async def test_extract_when_no_place_found(api, counting):
    fake = counting()
    await triage(api, "Severe burn on my hand")  # no GPS, no known place
    assert fake.calls["extract"] == 1


@pytest.mark.asyncio
async def test_rewrite_off_by_default_on_with_env(api, counting, monkeypatch):
    fake = counting()
    await triage(api, CONFIDENT, **GPS)
    assert fake.calls["rewrite"] == 0
    monkeypatch.setenv("EM_LLM_REWRITE", "1")
    await triage(api, CONFIDENT, **GPS)
    assert fake.calls["rewrite"] == 1


@pytest.mark.asyncio
async def test_select_only_with_several_items(api, counting, monkeypatch):
    fake = counting()
    monkeypatch.setattr(first_aid_service, "SELECT_MIN_ITEMS", 99)  # no entry has that many
    body = await triage(api, CONFIDENT, **GPS)
    assert fake.calls["select"] == 0 and body["first_aid"]["selected_by"] == "kb"


@pytest.mark.asyncio
async def test_chat_only_without_a_health_word(api, counting):
    fake = counting()
    await triage(api, CONFIDENT, **GPS)
    assert fake.calls["chat"] == 0
    await triage(api, "what's the weather")
    assert fake.calls["chat"] == 1


@pytest.mark.parametrize(("query", "needed"), [
    (CONFIDENT, False),
    ("손에 심한 화상, 충주역 근처, 새벽 2시", False),
    (OTHER, True),  # no strong keyword
    ("burn", True),  # short
    ("화상", True),
    ("Severe burn and a cut on my hand, near Chungju Station", True),  # two categories
    ("He is unconscious, not breathing, near Chungju Station", False),  # RED with a category
])
def test_needs_assist(query, needed):
    assert classifier_service.needs_assist(query, classifier_service.classify(query)) is needed


@pytest.mark.parametrize(("text", "hint"), [
    ("burn at two in the night", True), ("в 2 часа ночи", True), ("烧伤 凌晨两点", True), ("새벽 3시", True),
    ("burn near City Hall", False), ("시청 근처 화상", False), ("有一点疼", False), ("сейчас болит внутри", False),
])
def test_mentions_time(text, hint):
    assert time_service.mentions_time(text) is hint


# --- per-job budgets ----------------------------------------------------------------------------------

def test_default_budgets():
    assert config.LLM_TIMEOUT_S == 1.5
    assert llm_service.job_timeout_s("triage_assist") == 2.5 and llm_service.job_timeout_s("chat") == 2.5
    for job in ("extract", "rewrite", "select"):
        assert llm_service.job_timeout_s(job) == config.LLM_TIMEOUT_S
    assert config.LLM_MAX_TIMEOUT_S == 2.5 < config.END_TO_END_S
    assert GeminiLlm(api_key="k", model="gemini-3.6-flash")._http.timeout.read == 2.5  # HTTP allows the longest job


@pytest.mark.asyncio
async def test_each_job_has_its_own_budget(counting, monkeypatch):
    monkeypatch.setattr(llm_service, "LLM_TIMEOUT_S", 0.1)
    monkeypatch.setitem(llm_service.LLM_JOB_TIMEOUT_S, "triage_assist", 0.4)
    counting(delay={"assist": 0.2, "extract": 0.2})
    hint, assist = await llm_service.triage_assist(OTHER, Language.EN)
    ctx, extract = await llm_service.extract_context(OTHER, Language.EN)
    assert assist.outcome is LlmOutcome.OK and hint is not None  # 0.2 s < 0.4 s
    assert extract.outcome is LlmOutcome.TIMEOUT and ctx is None  # 0.2 s > 0.1 s


@pytest.mark.asyncio
async def test_job_budget_still_cut_before_rt105(monkeypatch):
    from backend.app.services import request_timing
    with request_timing.track() as timing:
        monkeypatch.setattr(timing, "elapsed_s", lambda: config.END_TO_END_S - 1.0)
        assert llm_service.budget_s("triage_assist") == pytest.approx(1.0 - config.LLM_RESERVE_S)
        assert llm_service.budget_s("extract") == pytest.approx(1.0 - config.LLM_RESERVE_S)


# --- 429 cooldown -----------------------------------------------------------------------------------

class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(llm_service, "_clock", c)
    return c


def gemini_429():
    requests = []

    async def handler(request):  # yields like a real network call, so parallel jobs overlap
        requests.append(request)
        await asyncio.sleep(0.01)
        return httpx.Response(429, json={"error": {"code": 429, "message": "You exceeded your current quota.",
                                                   "status": "RESOURCE_EXHAUSTED"}})
    set_llm_client(GeminiLlm(api_key="AIza-test-429", model="gemini-3.6-flash",
                             transport=httpx.MockTransport(handler)))
    return requests


@pytest.mark.asyncio
async def test_429_opens_a_cooldown_with_one_line_each_way(api, clock, caplog):
    requests = gemini_429()
    with caplog.at_level(logging.INFO, logger="backend.app.services.llm_service"):
        first = await triage(api, OTHER, **GPS)
        assert Notice.LLM_FALLBACK in first["notices"] and len(requests) == 1  # the 429 itself: one error
        caplog.clear()
        for _ in range(5):  # within the cooldown: no call, rules only, quiet
            body = await triage(api, OTHER, **GPS)
            assert body["category"] == "other" and body["severity"] == "amber"
            assert Notice.LLM_FALLBACK not in body["notices"]
        assert len(requests) == 1
        assert "error" not in caplog.text and "cooldown" not in caplog.text
        clock.t += config.LLM_COOLDOWN_S + 1
        await triage(api, OTHER, **GPS)
    assert len(requests) == 2  # calls resume
    assert caplog.text.count("llm cooldown ended") == 1
    assert "AIza-test-429" not in caplog.text


@pytest.mark.asyncio
async def test_cooldown_start_logged_once_when_parallel_jobs_hit_429(api, clock, caplog):
    requests = gemini_429()
    with caplog.at_level(logging.INFO, logger="backend.app.services.llm_service"):
        await triage(api, "I touched the hot stove, my skin hurts, at two in the night", **GPS)  # extract + assist at once, both 429
    assert len(requests) == 2
    assert caplog.text.count("llm cooldown 30 s after HTTP 429") == 1


@pytest.mark.asyncio
async def test_cooldown_shows_in_done_and_metrics(api, clock):
    gemini_429()
    await triage(api, OTHER, **GPS)
    async with api() as client:
        response = await client.post("/api/triage/stream", json={"query": OTHER, **GPS})
        done = json.loads(response.text.strip().split("\n\n")[-1].split("data: ", 1)[1])
        metrics = (await client.get("/metrics")).json()
    assert done["llm"]["outcome"] == "cooldown" and done["llm"]["assist_ms"] is None
    assert metrics["llm"]["outcomes"]["cooldown"] == 1 and metrics["llm"]["outcomes"]["error"] == 1


@pytest.mark.asyncio
async def test_rate_limit_from_any_client_starts_the_cooldown(counting, clock):
    class RateLimit(Exception):  # shaped like anthropic.RateLimitError
        status_code = 429
    fake = counting(assist_raises=RateLimit())
    _, job = await llm_service.triage_assist(OTHER, Language.EN)
    assert job.outcome is LlmOutcome.ERROR and llm_service.cooling_down()
    _, job = await llm_service.extract_context(OTHER, Language.EN)
    assert job.outcome is LlmOutcome.COOLDOWN and fake.calls["extract"] == 0


@pytest.mark.asyncio
async def test_other_errors_do_not_start_a_cooldown(counting, clock):
    counting(assist_raises=LlmError("500 internal", status_code=500))
    _, job = await llm_service.triage_assist(OTHER, Language.EN)
    assert job.outcome is LlmOutcome.ERROR and not llm_service.cooling_down()
