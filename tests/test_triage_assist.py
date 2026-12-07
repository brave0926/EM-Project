"""Triage assist (N5b): the LLM's hint may raise the rules' severity (AMBER at most without danger signs)
or fill an OTHER category, never lower anything; the rules event is streamed first. Offline fakes only."""

import asyncio
import json

import httpx
import pytest

from backend.app.clients.llm_client import GeminiLlm, LlmClient, set_llm_client
from backend.app.models.domain import TriageResult
from backend.app.models.enums import Category, Language, LlmOutcome, Notice, Severity
from backend.app.models.llm import LlmAssist
from backend.app.services import classifier_service, llm_service

AMBER = "Severe burn and a cut on my hand, near Chungju Station"  # rules: burn AMBER, ambiguous (burn + cut)
GREEN = "sore throat"  # rules: minor GREEN, short
CONFIDENT = "Severe burn on my hand, near Chungju Station, 2 AM"  # rules: burn AMBER, one keyword, normal length
OTHER = "I touched the hot stove and my skin hurts, near City Hall"  # rules: other AMBER
RED = "He is unconscious, not breathing, near Chungju Station"  # rules: critical RED


def hint(category="other", severity="AMBER", danger_signs=False, language="en", **extra):
    return json.dumps({"category": category, "severity": severity, "danger_signs": danger_signs,
                       "language": language, **extra})


class AssistLlm(LlmClient):
    """Fake: triage_assist answers `answer` after `delay` s; the other jobs give neutral answers."""

    def __init__(self, answer, delay=0.0):
        self.answer, self.delay, self.calls = answer, delay, 0

    async def triage_assist(self, query, language):
        self.calls += 1
        await asyncio.sleep(self.delay)
        return self.answer

    async def rewrite_advice(self, advice, language):
        return advice

    async def extract_context(self, query, language):
        return json.dumps({"time": None, "place": None})

    async def select_items(self, query, language, items):
        return json.dumps({"ids": [items[0][0]]})


@pytest.fixture
def assist():
    def install(answer, delay=0.0):
        fake = AssistLlm(answer, delay)
        set_llm_client(fake)
        return fake
    return install


async def triage(api, query):
    async with api() as client:
        response = await client.post("/api/triage", json={"query": query})
    assert response.status_code == 200
    return response.json()


async def stream(api, query):
    async with api() as client:
        response = await client.post("/api/triage/stream", json={"query": query})
    events = []
    for block in response.text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines())
        events.append((lines["event"], json.loads(lines["data"])))
    return events


# --- the merge policy (pure) ------------------------------------------------------------------------

def rules(category, severity):
    return TriageResult(category=category, severity=severity, call_119=severity is Severity.RED)


def model(**kwargs):
    return LlmAssist.model_validate_json(hint(**kwargs))


@pytest.mark.parametrize(("rule", "answer", "expected"), [
    ((Category.BURN, Severity.AMBER), {"category": "burn", "severity": "GREEN"}, (Category.BURN, Severity.AMBER)),
    ((Category.BURN, Severity.AMBER), {"category": "burn", "severity": "RED"}, (Category.BURN, Severity.AMBER)),
    ((Category.BURN, Severity.AMBER), {"category": "burn", "severity": "RED", "danger_signs": True},
     (Category.BURN, Severity.RED)),
    ((Category.MINOR, Severity.GREEN), {"category": "minor", "severity": "AMBER"}, (Category.MINOR, Severity.AMBER)),
    ((Category.MINOR, Severity.GREEN), {"category": "minor", "severity": "RED"}, (Category.MINOR, Severity.AMBER)),
    ((Category.MINOR, Severity.GREEN), {"category": "minor", "severity": "GREEN", "danger_signs": True},
     (Category.MINOR, Severity.GREEN)),  # danger_signs only unlock RED when the model says RED
    ((Category.OTHER, Severity.AMBER), {"category": "burn", "severity": "GREEN"}, (Category.BURN, Severity.AMBER)),
    ((Category.OTHER, Severity.AMBER), {"category": "other", "severity": "AMBER"}, (Category.OTHER, Severity.AMBER)),
    ((Category.FEVER, Severity.AMBER), {"category": "burn", "severity": "AMBER"}, (Category.FEVER, Severity.AMBER)),
    ((Category.CRITICAL, Severity.RED), {"category": "minor", "severity": "GREEN"}, (Category.CRITICAL, Severity.RED)),
])
def test_merge_policy(rule, answer, expected):
    merged = classifier_service.merge_assist(rules(*rule), model(**answer))
    assert (merged.category, merged.severity) == expected
    assert merged.call_119 is (merged.severity is Severity.RED)


def test_model_never_lowers_any_rules_severity():
    for rule_sev in Severity:
        for model_sev in ("RED", "AMBER", "GREEN"):
            for danger in (False, True):
                merged = classifier_service.merge_assist(
                    rules(Category.BURN, rule_sev), model(category="burn", severity=model_sev, danger_signs=danger))
                rank = {Severity.GREEN: 0, Severity.AMBER: 1, Severity.RED: 2}
                assert rank[merged.severity] >= rank[rule_sev]
                if merged.severity is Severity.RED and rule_sev is not Severity.RED:
                    assert danger and model_sev == "RED"


@pytest.mark.parametrize("raw", [
    "not json",
    "",
    '```json\n' + hint() + '\n```',
    hint(severity="red"),  # lowercase
    hint(severity="CRITICAL"),
    hint(category="stroke"),  # not a known category
    hint(language="de"),
    hint(danger_signs="true"),  # a string, not a boolean
    hint(danger_signs=1),
    hint(extra="x"),
    json.dumps({"category": "burn", "severity": "AMBER", "language": "en"}),  # missing danger_signs
    json.dumps(["burn", "AMBER", False, "en"]),
])
def test_invalid_answers_are_rejected(raw):
    with pytest.raises(llm_service._Invalid):
        llm_service.parse_assist(raw)


# --- through the graph: the five required cases -------------------------------------------------------

@pytest.mark.asyncio
async def test_model_green_rules_amber_gives_amber(api, assist):
    fake = assist(hint(category="burn", severity="GREEN"))
    body = await triage(api, AMBER)
    assert fake.calls == 1 and body["severity"] == "amber" and body["category"] == "burn"
    assert Notice.LLM_FALLBACK not in body["notices"]


@pytest.mark.asyncio
async def test_model_red_without_danger_sign_rules_amber_gives_amber(api, assist):
    assist(hint(category="burn", severity="RED", danger_signs=False))
    body = await triage(api, AMBER)
    assert body["severity"] == "amber" and body["call_119"] is False and body["pharmacies"]


@pytest.mark.asyncio
async def test_rules_other_model_burn_gives_burn(api, assist):
    assist(hint(category="burn", severity="AMBER"))
    body = await triage(api, OTHER)
    assert body["category"] == "burn" and body["severity"] == "amber"
    assert body["first_aid"]["entry"] == "burn"  # the workers run on the refined triage


@pytest.mark.asyncio
async def test_invalid_json_gives_rules_only(api, assist):
    assist("{not json")
    body = await triage(api, OTHER)
    assert body["category"] == "other" and body["severity"] == "amber"
    assert Notice.LLM_FALLBACK in body["notices"]


@pytest.mark.asyncio
async def test_timeout_gives_rules_only(api, assist):
    assist(hint(category="burn", severity="RED", danger_signs=True), delay=5)
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    body = await triage(api, OTHER)
    assert loop.time() - t0 < 3
    assert body["category"] == "other" and body["severity"] == "amber"
    assert Notice.LLM_FALLBACK in body["notices"]


# --- more graph and stream behaviour --------------------------------------------------------------

@pytest.mark.asyncio
async def test_model_red_with_danger_sign_raises_to_red(api, assist):
    assist(hint(category="burn", severity="RED", danger_signs=True))
    body = await triage(api, AMBER)
    assert body["severity"] == "red" and body["call_119"] is True
    assert body["pharmacies"] == [] and body["at_time"] is None  # the RED route: 119 first, no pharmacy
    assert "119" in body["advice"]


@pytest.mark.asyncio
async def test_model_amber_raises_green(api, assist):
    assist(hint(category="minor", severity="AMBER"))
    body = await triage(api, GREEN)
    assert body["severity"] == "amber" and body["category"] == "minor"


@pytest.mark.asyncio
async def test_rules_red_is_not_asked(api, assist):
    fake = assist(hint(category="minor", severity="GREEN"))
    body = await triage(api, RED)
    assert fake.calls == 0 and body["severity"] == "red" and body["call_119"] is True


@pytest.mark.asyncio
async def test_stream_sends_rules_first_then_refined(api, assist):
    assist(hint(category="burn", severity="RED", danger_signs=True))
    events = await stream(api, OTHER)
    triages = [d for n, d in events if n == "triage"]
    assert [n for n, _ in events][0] == "triage"
    assert len(triages) == 2
    first, refined = triages
    assert (first["category"], first["severity"], first["refined"]) == ("other", "amber", False)
    assert (refined["category"], refined["severity"], refined["refined"]) == ("burn", "red", True)
    assert refined["prompt_119"] and refined["call_119"] is True
    done = events[-1][1]
    assert "refined" in done["stages"] and done["stages"]["triage"] <= done["stages"]["refined"]
    assert done["llm"]["assist_ms"] is not None and done["llm"]["outcome"] == "ok"
    assert "pharmacy" not in [n for n, _ in events]


@pytest.mark.asyncio
async def test_stream_no_second_event_when_nothing_changes(api, assist):
    assist(hint(category="burn", severity="GREEN"))
    events = await stream(api, AMBER)
    assert [n for n, _ in events].count("triage") == 1


@pytest.mark.asyncio
async def test_stream_timeout_keeps_the_rules_and_ttft(api, assist):
    assist(hint(category="burn", severity="RED", danger_signs=True), delay=5)
    events = await stream(api, OTHER)
    names = [n for n, _ in events]
    assert names.count("triage") == 1 and events[0][1]["t_ms"] < 1500  # RT-101 not held up by the model
    assert any(n == "notice" and d["notice"] == Notice.LLM_FALLBACK for n, d in events)
    assert events[-1][1]["llm"]["outcome"] == "timeout"


@pytest.mark.asyncio
async def test_metrics_count_assist(api, assist):
    assist(hint(category="burn", severity="AMBER"))
    await triage(api, OTHER)
    async with api() as client:
        body = (await client.get("/metrics", params={"recent": 1})).json()
    assert body["llm"]["assist_ms"]["count"] == 1 and body["recent"][0]["llm_assist_ms"] is not None
    assert "stove" not in json.dumps(body).lower()


@pytest.mark.asyncio
async def test_client_without_the_job_is_off_not_fallback():
    class Old(LlmClient):
        async def rewrite_advice(self, advice, language):
            return advice
    set_llm_client(Old())
    hint_, job = await llm_service.triage_assist(OTHER, Language.EN)
    assert hint_ is None and job.outcome is LlmOutcome.OFF


@pytest.mark.asyncio
async def test_gemini_triage_assist(api):
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        text = hint(category="burn", severity="AMBER")
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": text}]},
                                                         "finishReason": "STOP"}]})
    set_llm_client(GeminiLlm(api_key="k-test", model="gemini-3.6-flash", transport=httpx.MockTransport(handler)))
    hint_, job = await llm_service.triage_assist(OTHER, Language.EN)
    assert job.outcome is LlmOutcome.OK and hint_.category is Category.BURN
    schema = sent[0]["generationConfig"]["responseJsonSchema"]
    assert schema["properties"]["severity"]["enum"] == ["RED", "AMBER", "GREEN"]
