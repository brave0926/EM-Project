"""GeminiLlm (EM_LLM=gemini): plain HTTPS adapter, tested offline with httpx.MockTransport (no network).

The same services, validation, budget and LLM_FALLBACK apply as for AnthropicLlm; these tests check
the adapter's request (key in the header only, message text only) and how it reads answers."""

import asyncio
import json

import httpx
import pytest

from backend.app.clients.llm_client import GeminiLlm, LlmError, NoLlm, build_llm_client, set_llm_client
from backend.app.models.enums import Language, LlmOutcome, Notice
from backend.app.services import llm_service

KEY = "AIza-test-secret-456"
QUERY = "Severe burn on my hand, 2 AM"


def answer(text, finish="STOP", thought=None):
    parts = ([{"text": thought, "thought": True}] if thought else []) + [{"text": text}]
    return {"candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": finish}]}


class Server:
    """Fake generateContent endpoint: reply(request) -> httpx.Response; keeps every request."""

    def __init__(self, reply):
        self.reply, self.requests = reply, []

    async def handler(self, request):
        self.requests.append(request)
        result = self.reply(request)
        if asyncio.iscoroutine(result):
            result = await result
        return result

    def client(self, model="gemini-3.6-flash", thinking="minimal"):
        return GeminiLlm(api_key=KEY, model=model, thinking=thinking, transport=httpx.MockTransport(self.handler))


def json_reply(payload, status=200):
    return lambda request: httpx.Response(status, json=payload)


@pytest.fixture
def gemini():
    """install(reply, **client kwargs) -> Server: a GeminiLlm on a MockTransport becomes the app's LLM."""
    def install(reply, **kwargs):
        server = Server(reply)
        set_llm_client(server.client(**kwargs))
        return server
    return install


# --- valid answers for every job -------------------------------------------------------------------

@pytest.mark.asyncio
async def test_valid_extract(gemini):
    server = gemini(json_reply(answer('{"time": "02:00", "place": "city_hall"}', thought="thinking...")))
    ctx, job = await llm_service.extract_context(QUERY, Language.EN)
    assert job.outcome is LlmOutcome.OK and ctx.place == "city_hall" and ctx.time == "02:00"
    request = server.requests[0]
    assert request.url.path == "/v1beta/models/gemini-3.6-flash:generateContent"
    body = json.loads(request.content)
    assert body["generationConfig"]["responseMimeType"] == "application/json"
    assert body["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "minimal"}


@pytest.mark.asyncio
async def test_valid_rewrite_chat_and_select(gemini, monkeypatch):
    monkeypatch.setenv("EM_LLM_REWRITE", "1")
    template = "Go to Chungju Hospital, 043-000-0000.\nNot medical advice."
    gemini(json_reply(answer("Stay calm. Go to Chungju Hospital, 043-000-0000.\nNot medical advice.")))
    text, job = await llm_service.rewrite_advice(template, Language.EN, ["Chungju Hospital", "043-000-0000"])
    assert job.outcome is LlmOutcome.OK and text.startswith("Stay calm.")

    gemini(json_reply(answer('{"medical": false, "reply": "Sunny today! Do you need help?"}')))
    chat, job = await llm_service.chat_reply("what's the weather", Language.EN)
    assert job.outcome is LlmOutcome.OK and chat.medical is False

    server = gemini(json_reply(answer('{"ids": ["cool"]}')))
    ids, job = await llm_service.select_items(QUERY, Language.EN, [("cool", "Cool it"), ("cover", "Cover it")], ["cool"])
    assert job.outcome is LlmOutcome.OK and ids == ["cool"]
    schema = json.loads(server.requests[0].content)["generationConfig"]["responseJsonSchema"]
    assert schema["properties"]["ids"]["items"]["enum"] == ["cool", "cover"]


# --- invalid, wrong id, timeout, errors ------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["not json", '{"time": "2 AM", "place": null}', '{"time": null, "place": "seoul"}',
                                  '{"time": null, "place": null, "extra": 1}'])
async def test_invalid_json_is_ignored(gemini, text):
    gemini(json_reply(answer(text)))
    ctx, job = await llm_service.extract_context(QUERY, Language.EN)
    assert ctx is None and job.outcome is LlmOutcome.INVALID


@pytest.mark.asyncio
async def test_wrong_id_is_ignored(gemini):
    gemini(json_reply(answer('{"ids": ["made_up"]}')))
    ids, job = await llm_service.select_items(QUERY, Language.EN, [("cool", "Cool it")], ["cool"])
    assert ids is None and job.outcome is LlmOutcome.INVALID


@pytest.mark.asyncio
async def test_timeout_is_cut_at_the_budget(gemini):
    async def slow(request):
        await asyncio.sleep(5)
        return httpx.Response(200, json=answer('{"time": null, "place": null}'))
    gemini(slow)
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    ctx, job = await llm_service.extract_context(QUERY, Language.EN)
    assert ctx is None and job.outcome is LlmOutcome.TIMEOUT and loop.time() - t0 < 2.0  # extract budget 1.5 s


@pytest.mark.asyncio
async def test_http_timeout_counts_as_timeout(gemini):
    def raise_timeout(request):
        raise httpx.ReadTimeout("slow", request=request)
    gemini(raise_timeout)
    _, job = await llm_service.extract_context(QUERY, Language.EN)
    assert job.outcome is LlmOutcome.TIMEOUT


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [
    json_reply({"error": {"message": "API key not valid"}}, status=400),
    json_reply({"error": {"message": "quota"}}, status=429),
    json_reply({"promptFeedback": {"blockReason": "SAFETY"}}),
    json_reply(answer("", finish="SAFETY")),
    json_reply(answer('{"time": nu', finish="MAX_TOKENS")),
    json_reply({"candidates": []}),
    lambda request: httpx.Response(200, text="<html>"),
])
async def test_unusable_answers_are_errors(gemini, reply):
    _, job = await llm_service.extract_context(QUERY, Language.EN)  # NoLlm: off
    assert job.outcome is LlmOutcome.OFF
    gemini(reply)
    ctx, job = await llm_service.extract_context(QUERY, Language.EN)
    assert ctx is None and job.outcome is LlmOutcome.ERROR


@pytest.mark.asyncio
async def test_fallback_notice_in_a_triage(api, gemini):
    gemini(json_reply({}, status=500))
    async with api() as client:
        body = (await client.post("/api/triage", json={"query": QUERY})).json()
    assert Notice.LLM_FALLBACK in body["notices"] and body["severity"] == "amber"


# --- key, privacy, factory ------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_key_only_in_header_and_only_the_message_is_sent(gemini, caplog):
    server = gemini(json_reply(answer('{"time": null, "place": null}')))
    with caplog.at_level("DEBUG"):
        await llm_service.extract_context(QUERY, Language.EN)
    request = server.requests[0]
    assert request.headers["x-goog-api-key"] == KEY and KEY not in str(request.url)
    body = request.content.decode()
    assert KEY not in body and QUERY in body
    assert "lat" not in json.loads(body)["contents"][0]["parts"][0]["text"]
    assert KEY not in caplog.text and "burn" not in caplog.text.lower()


@pytest.mark.asyncio
async def test_triage_sends_no_coordinates(api, gemini):
    server = gemini(json_reply(answer("x")))  # invalid for every job: content only matters here
    async with api() as client:
        await client.post("/api/triage", json={"query": QUERY, "lat": 36.9912, "lon": 127.9259})
    assert server.requests
    for request in server.requests:
        body = request.content.decode()
        assert "36.99" not in body and "127.92" not in body and KEY not in body


def test_factory_key_missing_means_off(monkeypatch):
    monkeypatch.setenv("EM_LLM", "gemini")
    assert isinstance(build_llm_client(), NoLlm)  # no key -> off, not an error
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-not-used")
    assert isinstance(build_llm_client(), NoLlm)  # the other provider's key does not count
    monkeypatch.setenv("GEMINI_API_KEY", KEY)
    client = build_llm_client()
    assert isinstance(client, GeminiLlm) and client.model == "gemini-3.6-flash"  # no network call made
    monkeypatch.setenv("EM_GEMINI_MODEL", "gemini-3.8-flash")
    monkeypatch.setenv("EM_GEMINI_THINKING", "low")
    client = build_llm_client()
    assert client.model == "gemini-3.8-flash" and client._thinking == "low"
    monkeypatch.setenv("EM_GEMINI_THINKING", "off")
    assert build_llm_client()._thinking is None
    monkeypatch.setenv("EM_GEMINI_MODEL", "../evil?x=")
    assert isinstance(build_llm_client(), NoLlm)


@pytest.mark.asyncio
async def test_no_thinking_config_when_off(gemini):
    server = gemini(json_reply(answer('{"time": null, "place": null}')), thinking=None)
    await llm_service.extract_context(QUERY, Language.EN)
    assert "thinkingConfig" not in json.loads(server.requests[0].content)["generationConfig"]


@pytest.mark.asyncio
async def test_chaos_llm_target_also_fails_gemini(api, gemini, monkeypatch):
    from backend.app.models.chaos import ChaosMode, ChaosTarget
    from backend.app.services import chaos_service
    monkeypatch.setenv("EM_DEMO_CHAOS", "1")
    server = gemini(json_reply(answer('{"time": null, "place": "city_hall"}')))
    chaos_service.set_chaos(ChaosTarget.LLM, ChaosMode.ERROR)
    _, job = await llm_service.extract_context(QUERY, Language.EN)
    assert job.outcome is LlmOutcome.ERROR and server.requests == []  # injected before the call


def test_gemini_text_skips_thoughts():
    from backend.app.clients.llm_client import _gemini_text
    assert _gemini_text(answer("ok", thought="hmm")) == "ok"
    with pytest.raises(LlmError):
        _gemini_text(answer("", thought="hmm"))


# --- why a call failed: status + Google's message, never the key or the sent text ------------------

GOOGLE_ERRORS = {  # status -> (error.status, message as Google writes it)
    400: ("INVALID_ARGUMENT", "API key not valid. Please pass a valid API key."),
    401: ("UNAUTHENTICATED", "Request had invalid authentication credentials."),
    403: ("PERMISSION_DENIED", "Method doesn't allow unregistered callers."),
    404: ("NOT_FOUND", "models/gemini-9-flash is not found for API version v1beta, or is not supported."),
    429: ("RESOURCE_EXHAUSTED", "You exceeded your current quota, please check your plan and billing details."),
}


def google_error(status, echo=""):
    code, message = GOOGLE_ERRORS[status]
    body = {"error": {"code": status, "message": message + echo, "status": code,
                      "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "x"}]}}
    return lambda request: httpx.Response(status, json=body)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", sorted(GOOGLE_ERRORS))
async def test_http_error_shows_status_and_google_message(gemini, caplog, status):
    gemini(google_error(status))
    with caplog.at_level("DEBUG"):
        hint, job = await llm_service.triage_assist(QUERY, Language.EN)
    message = GOOGLE_ERRORS[status][1]
    assert hint is None and job.outcome is LlmOutcome.ERROR
    assert job.error.startswith(f"{status} ") and message[:40] in job.error
    assert f"llm triage_assist error {status} {message[:40]}" in caplog.text
    assert KEY not in caplog.text and KEY not in job.error and "burn" not in caplog.text.lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", sorted(GOOGLE_ERRORS))
async def test_echoed_key_and_text_are_redacted(gemini, caplog, status):
    gemini(google_error(status, echo=f" key={KEY} other=AIzaSyA1234567890abcdefghijklmnop text={QUERY}"))
    with caplog.at_level("DEBUG"):
        _, job = await llm_service.extract_context(QUERY, Language.EN)
    for out in (job.error, caplog.text):
        assert KEY not in out and "AIzaSyA1234567890" not in out and QUERY not in out
    assert "[redacted]" in job.error and len(job.error) <= 4 + 160


@pytest.mark.asyncio
async def test_error_without_json_body_gives_the_status(gemini):
    gemini(lambda request: httpx.Response(502, text="<html>Bad Gateway</html>"))
    _, job = await llm_service.extract_context(QUERY, Language.EN)
    assert job.outcome is LlmOutcome.ERROR and job.error == "502"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", sorted(GOOGLE_ERRORS))
async def test_llm_smoke_gemini_prints_why_and_never_the_key(monkeypatch, capsys, status):
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parent.parent / "scripts" / "llm_smoke.py"
    spec = importlib.util.spec_from_file_location("llm_smoke_under_test", path)
    smoke = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(smoke)
    server = Server(google_error(status, echo=f" key={KEY}"))
    monkeypatch.setattr(smoke, "GeminiLlm", lambda **kw: GeminiLlm(**kw, transport=httpx.MockTransport(server.handler)))
    monkeypatch.setenv("GEMINI_API_KEY", KEY)
    assert await smoke.gemini_chips() == 1  # every job failed
    out = capsys.readouterr().out
    assert f"[{status} {GOOGLE_ERRORS[status][1][:30]}" in out
    assert KEY not in out and server.requests
