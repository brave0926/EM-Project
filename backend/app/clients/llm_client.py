"""LLM port and clients. No FastAPI, no mcp_server imports; never logs the key or user text.

Five jobs only: triage_assist (user query -> JSON {"category", "severity", "danger_signs",
"language"}: a hint the rules may take, see classifier_service.merge_assist), chat (user query -> JSON {"medical", "reply"}: is it about health, and a short
reply if it is not), rewrite_advice (template advice -> clearer text, same language),
extract_context (user query -> JSON {"time", "place"}) and select_items (user query + first-aid
item ids from the knowledge base -> JSON {"ids": [...]}, ids only, never text). Clients return raw text; validation,
budgets and fallbacks live in services/llm_service.py.

    EM_LLM=anthropic + ANTHROPIC_API_KEY -> AnthropicLlm (EM_LLM_MODEL, default claude-haiku-5-5)
    EM_LLM=gemini + GEMINI_API_KEY       -> GeminiLlm (EM_GEMINI_MODEL, default gemini-3.6-flash; plain HTTPS)
    anything else                         -> NoLlm (never called; rules and template only)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from abc import ABC, abstractmethod
from typing import Any

import anthropic
import httpx

from backend.app.clients.chaos import get_chaos_store
from backend.app.core.config import (
    LLM_MAX_TIMEOUT_S,
    demo_chaos_enabled,
    gemini_model,
    gemini_thinking,
    llm_mode,
    llm_model,
)
from backend.app.models.chaos import ChaosMode
from backend.app.models.enums import Category, Language
from backend.app.models.llm import KNOWN_PLACES

log = logging.getLogger(__name__)

LANGUAGE_NAMES = {Language.EN: "English", Language.RU: "Russian", Language.ZH: "Simplified Chinese",
                  Language.KO: "Korean"}

REWRITE_SYSTEM = """You rewrite first-aid guidance for a person in an emergency in Chungju, Korea.
Rewrite the text inside <advice> so it is clearer and calmer, in {language}.
Rules:
- Keep every facility name, distance, opening time and phone number exactly as written.
- Keep every instruction to call 119 and keep the last line (the disclaimer) with its meaning.
- Do not add any medical claim, diagnosis, drug, dose or treatment that is not in the text.
- Do not remove warnings.
- At most 600 characters. Output only the rewritten text: no preamble, no markdown."""

EXTRACT_SYSTEM = """Read an emergency message (English, Russian, Chinese or Korean) and return the clock
time and the place it states, as JSON.
- time: the local clock time the message names, as 24-hour "HH:MM" (e.g. "2 AM" -> "02:00"), else null.
- place: one of {places} if the message clearly refers to that place in Chungju, else null.
Never guess: if the message does not state it, use null."""

EXTRACT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "time": {"anyOf": [{"type": "string"}, {"type": "null"}]},
        "place": {"anyOf": [{"type": "string", "enum": list(KNOWN_PLACES)}, {"type": "null"}]},
    },
    "required": ["time", "place"],
    "additionalProperties": False,
}


SELECT_SYSTEM = """You choose which first-aid items from a fixed list fit a person's emergency message.
Return JSON {{"ids": [...]}} with 1 to {max_ids} ids copied exactly from the list, in any order.
Choose only ids that appear in <items>. Never write advice, explanations or new ids."""
SELECT_MAX_IDS = 8


CHAT_SYSTEM = """You are EM-Agent, an emergency assistant for Chungju, Korea. You help people find the
nearest ER and open pharmacy and give first-aid steps.
Decide whether the user's message is about an injury, a sickness, a symptom, someone in danger or any
health problem, or could be. If in doubt, it is medical.
- Medical: return {{"medical": true, "reply": ""}}.
- Not medical: return {{"medical": false, "reply": "..."}} with a short, friendly reply in {language}
  (at most 300 characters) that answers the message naturally, then asks if they need help.
Never give medical advice, a diagnosis, a drug or a dose. No markdown."""

CHAT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"medical": {"type": "boolean"}, "reply": {"type": "string"}},
    "required": ["medical", "reply"],
    "additionalProperties": False,
}


ASSIST_SYSTEM = """You help triage an emergency message (English, Russian, Chinese or Korean) in Chungju, Korea.
Return JSON with:
- category: one of {categories}; "other" if none fits.
- severity: "RED" (life-threatening now), "AMBER" (needs a doctor or an ER soon) or "GREEN" (minor:
  self-care or a pharmacy).
- danger_signs: true only if the message itself states a life-threatening sign (not breathing,
  unconscious, bleeding that will not stop, chest pain, choking, seizure, swelling of the throat or
  tongue, sudden weakness on one side, severe burn over a large area), else false.
- language: the message language, one of en, ru, zh, ko.
Judge only what the message says; never guess. If unsure, use "AMBER"."""

ASSIST_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "category": {"type": "string", "enum": [c.value for c in Category]},
        "severity": {"type": "string", "enum": ["RED", "AMBER", "GREEN"]},
        "danger_signs": {"type": "boolean"},
        "language": {"type": "string", "enum": [lang.value for lang in Language]},
    },
    "required": ["category", "severity", "danger_signs", "language"],
    "additionalProperties": False,
}


def select_schema(ids: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {"ids": {"type": "array", "items": {"type": "string", "enum": ids}}},
        "required": ["ids"],
        "additionalProperties": False,
    }


class LlmError(Exception):
    """The LLM answered but not usably (refusal, no text, HTTP error). Message: a short code, or for an
    HTTP error the status and the provider's error message with the key and the sent text redacted.
    It is logged and printed, so it never holds the key or the request body. status_code: the HTTP
    status for an HTTP error (429 starts the service's cooldown), else None."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class LlmClient(ABC):
    enabled: bool = True  # NoLlm: False -> the services never call it

    @abstractmethod
    async def rewrite_advice(self, advice: str, language: Language) -> str:
        """Return a clearer version of the advice in the same language."""

    async def extract_context(self, query: str, language: Language) -> str:
        """Return JSON text {"time": "HH:MM" | null, "place": <known place> | null}."""
        raise NotImplementedError

    async def select_items(self, query: str, language: Language, items: list[tuple[str, str]]) -> str:
        """Return JSON text {"ids": [...]} (or a plain list) with ids picked from items (id, text)."""
        raise NotImplementedError

    async def chat(self, query: str, language: Language) -> str:
        """Return JSON text {"medical": bool, "reply": str}; reply is empty when medical."""
        raise NotImplementedError

    async def triage_assist(self, query: str, language: Language) -> str:
        """Return JSON text {"category", "severity": RED|AMBER|GREEN, "danger_signs": bool, "language"}.
        A client without this job raises NotImplementedError: the service then skips it (outcome off)."""
        raise NotImplementedError


class NoLlm(LlmClient):
    enabled = False

    async def rewrite_advice(self, advice: str, language: Language) -> str:
        return advice

    async def extract_context(self, query: str, language: Language) -> str:
        return json.dumps({"time": None, "place": None})

    async def select_items(self, query: str, language: Language, items: list[tuple[str, str]]) -> str:
        return json.dumps({"ids": []})

    async def chat(self, query: str, language: Language) -> str:
        return json.dumps({"medical": True, "reply": ""})

    async def triage_assist(self, query: str, language: Language) -> str:
        raise NotImplementedError  # never called: enabled is False


class AnthropicLlm(LlmClient):
    """Claude via the official SDK. No retries; each job's budget is cut by the service (llm_job_timeout_s)."""

    def __init__(self, api_key: str, model: str, timeout_s: float = LLM_MAX_TIMEOUT_S) -> None:
        self.model = model
        self._client = anthropic.AsyncAnthropic(api_key=api_key, max_retries=0, timeout=timeout_s)

    async def rewrite_advice(self, advice: str, language: Language) -> str:
        response = await self._client.messages.create(
            model=self.model,
            max_tokens=800,
            system=REWRITE_SYSTEM.format(language=LANGUAGE_NAMES[language]),
            thinking={"type": "disabled"},
            output_config={"effort": "low"},
            messages=[{"role": "user", "content": f"<advice>\n{advice}\n</advice>"}],
        )
        return _text(response)

    async def extract_context(self, query: str, language: Language) -> str:
        response = await self._client.messages.create(
            model=self.model,
            max_tokens=100,
            system=EXTRACT_SYSTEM.format(places=", ".join(KNOWN_PLACES)),
            thinking={"type": "disabled"},
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": EXTRACT_SCHEMA}},
            messages=[{"role": "user", "content": f"<message lang=\"{language.value}\">\n{query}\n</message>"}],
        )
        return _text(response)

    async def select_items(self, query: str, language: Language, items: list[tuple[str, str]]) -> str:
        listing = "\n".join(f"{item_id}: {text}" for item_id, text in items)
        response = await self._client.messages.create(
            model=self.model,
            max_tokens=200,
            system=SELECT_SYSTEM.format(max_ids=SELECT_MAX_IDS),
            thinking={"type": "disabled"},
            output_config={"effort": "low", "format": {"type": "json_schema",
                                                       "schema": select_schema([i for i, _ in items])}},
            messages=[{"role": "user", "content": f"<message lang=\"{language.value}\">\n{query}\n</message>\n"
                                                  f"<items>\n{listing}\n</items>"}],
        )
        return _text(response)

    async def chat(self, query: str, language: Language) -> str:
        response = await self._client.messages.create(
            model=self.model,
            max_tokens=300,
            system=CHAT_SYSTEM.format(language=LANGUAGE_NAMES[language]),
            thinking={"type": "disabled"},
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": CHAT_SCHEMA}},
            messages=[{"role": "user", "content": f"<message lang=\"{language.value}\">\n{query}\n</message>"}],
        )
        return _text(response)

    async def triage_assist(self, query: str, language: Language) -> str:
        response = await self._client.messages.create(
            model=self.model,
            max_tokens=100,
            system=ASSIST_SYSTEM.format(categories=", ".join(c.value for c in Category)),
            thinking={"type": "disabled"},
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": ASSIST_SCHEMA}},
            messages=[{"role": "user", "content": f"<message lang=\"{language.value}\">\n{query}\n</message>"}],
        )
        return _text(response)

    async def aclose(self) -> None:
        await self._client.close()


def _text(response: Any) -> str:
    if response.stop_reason == "refusal":
        raise LlmError("refusal")
    if response.stop_reason == "max_tokens":
        raise LlmError("max_tokens")  # cut off: incomplete text or JSON
    text = "".join(block.text for block in response.content if block.type == "text")
    if not text.strip():
        raise LlmError("empty")
    return text


GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
_GEMINI_MODEL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")  # goes into the URL path
_API_KEY_LIKE = re.compile(r"AIza[0-9A-Za-z_\-]{20,}")  # Google API key shape
GEMINI_ERROR_MAX_CHARS = 160
_GEMINI_REFUSAL = {"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "IMAGE_SAFETY"}
GEMINI_THINKING_MARGIN = 256  # thinking tokens count against maxOutputTokens


class GeminiLlm(LlmClient):
    """Gemini over plain HTTPS (httpx, generateContent). Same prompts and schemas as AnthropicLlm; the
    key travels only in the x-goog-api-key header (never in the URL, never logged); no retries."""

    def __init__(self, api_key: str, model: str, timeout_s: float = LLM_MAX_TIMEOUT_S, thinking: str | None = "minimal",
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        if not _GEMINI_MODEL_ID.match(model):
            raise ValueError("bad Gemini model id")
        self.model = model
        self._key = api_key  # only to redact it from error messages; sent in the header
        self._thinking = thinking
        self._url = GEMINI_URL.format(model=model)
        self._http = httpx.AsyncClient(timeout=timeout_s, transport=transport,
                                       headers={"x-goog-api-key": api_key, "content-type": "application/json"})

    async def _generate(self, system: str, user: str, max_tokens: int, schema: dict[str, Any] | None = None) -> str:
        config: dict[str, Any] = {"maxOutputTokens": max_tokens}
        if self._thinking:
            config["thinkingConfig"] = {"thinkingLevel": self._thinking}
            config["maxOutputTokens"] = max_tokens + GEMINI_THINKING_MARGIN
        if schema is not None:
            config["responseMimeType"] = "application/json"
            config["responseJsonSchema"] = schema
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": config,
        }
        try:
            response = await self._http.post(self._url, json=body)
        except httpx.TimeoutException:
            raise TimeoutError from None  # the service reports it as a timeout
        if response.status_code != 200:
            sent = [line.strip() for line in user.splitlines()]  # the message (or advice) lines, each on its own
            raise LlmError(_gemini_error(response, secrets=(self._key, *sorted(sent, key=len, reverse=True))),
                           status_code=response.status_code)
        try:
            data = response.json()
        except ValueError:
            raise LlmError("bad_response") from None
        return _gemini_text(data)

    async def rewrite_advice(self, advice: str, language: Language) -> str:
        return await self._generate(REWRITE_SYSTEM.format(language=LANGUAGE_NAMES[language]),
                                    f"<advice>\n{advice}\n</advice>", 800)

    async def extract_context(self, query: str, language: Language) -> str:
        return await self._generate(EXTRACT_SYSTEM.format(places=", ".join(KNOWN_PLACES)),
                                    f"<message lang=\"{language.value}\">\n{query}\n</message>", 100, EXTRACT_SCHEMA)

    async def select_items(self, query: str, language: Language, items: list[tuple[str, str]]) -> str:
        listing = "\n".join(f"{item_id}: {text}" for item_id, text in items)
        return await self._generate(SELECT_SYSTEM.format(max_ids=SELECT_MAX_IDS),
                                    f"<message lang=\"{language.value}\">\n{query}\n</message>\n<items>\n{listing}\n</items>",
                                    200, select_schema([i for i, _ in items]))

    async def chat(self, query: str, language: Language) -> str:
        return await self._generate(CHAT_SYSTEM.format(language=LANGUAGE_NAMES[language]),
                                    f"<message lang=\"{language.value}\">\n{query}\n</message>", 300, CHAT_SCHEMA)

    async def triage_assist(self, query: str, language: Language) -> str:
        return await self._generate(ASSIST_SYSTEM.format(categories=", ".join(c.value for c in Category)),
                                    f"<message lang=\"{language.value}\">\n{query}\n</message>", 100, ASSIST_SCHEMA)

    async def aclose(self) -> None:
        await self._http.aclose()


def _gemini_error(response: httpx.Response, secrets: tuple[str, ...]) -> str:
    """'<status> <Google error.message>', one line, at most GEMINI_ERROR_MAX_CHARS. The key, anything
    shaped like a Google API key and the text that was sent are replaced by [redacted]; only the
    message field is read, never the rest of the body."""
    message = ""
    try:
        data = response.json()
        if isinstance(data, dict) and isinstance(data.get("error"), dict):
            raw = data["error"].get("message")
            message = raw if isinstance(raw, str) else ""
    except ValueError:
        pass
    for secret in secrets:
        if secret and len(secret) >= 4:
            message = message.replace(secret, "[redacted]")
    message = _API_KEY_LIKE.sub("[redacted]", message)
    message = " ".join(message.split())
    if len(message) > GEMINI_ERROR_MAX_CHARS:
        message = message[:GEMINI_ERROR_MAX_CHARS - 3] + "..."
    return f"{response.status_code} {message}".strip()


def _gemini_text(data: Any) -> str:
    """The answer text of a generateContent response (thought parts skipped); LlmError if unusable."""
    if not isinstance(data, dict):
        raise LlmError("bad_response")
    if (data.get("promptFeedback") or {}).get("blockReason"):
        raise LlmError("refusal")
    candidates = data.get("candidates")
    if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
        raise LlmError("empty")
    candidate = candidates[0]
    reason = candidate.get("finishReason")
    if reason in _GEMINI_REFUSAL:
        raise LlmError("refusal")
    if reason == "MAX_TOKENS":
        raise LlmError("max_tokens")  # cut off: incomplete text or JSON
    parts = (candidate.get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought"))
    if not text.strip():
        raise LlmError("empty")
    return text


class ChaosLlmClient(LlmClient):
    """Demo failure injection (/demo/chaos target "llm"). error: raise at once; hang: never answer
    (the service budget cuts it); delay: wait delay_ms, then the real call."""

    def __init__(self, inner: LlmClient) -> None:
        self._inner = inner

    async def _apply(self, call: Any) -> str:
        rule = get_chaos_store().rule("llm")
        if rule is None:
            return await call()
        if rule.mode is ChaosMode.ERROR:
            raise LlmError("injected error (demo chaos)")
        if rule.mode is ChaosMode.HANG:
            await asyncio.sleep(3600)
        await asyncio.sleep((rule.delay_ms or 0) / 1000)
        return await call()

    async def rewrite_advice(self, advice: str, language: Language) -> str:
        return await self._apply(lambda: self._inner.rewrite_advice(advice, language))

    async def extract_context(self, query: str, language: Language) -> str:
        return await self._apply(lambda: self._inner.extract_context(query, language))

    async def select_items(self, query: str, language: Language, items: list[tuple[str, str]]) -> str:
        return await self._apply(lambda: self._inner.select_items(query, language, items))

    async def chat(self, query: str, language: Language) -> str:
        return await self._apply(lambda: self._inner.chat(query, language))

    async def triage_assist(self, query: str, language: Language) -> str:
        return await self._apply(lambda: self._inner.triage_assist(query, language))


def build_llm_client() -> LlmClient:
    """From the environment: AnthropicLlm (EM_LLM=anthropic + ANTHROPIC_API_KEY), GeminiLlm
    (EM_LLM=gemini + GEMINI_API_KEY), else NoLlm. A missing key or a bad model id means NoLlm."""
    mode = llm_mode()
    if mode == "anthropic":
        key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
        if key:
            return AnthropicLlm(api_key=key, model=llm_model())
    elif mode == "gemini":
        key = os.environ.get("GEMINI_API_KEY", "").strip()
        if key:
            try:
                return GeminiLlm(api_key=key, model=gemini_model(), thinking=gemini_thinking())
            except ValueError:
                log.warning("EM_GEMINI_MODEL is not a valid model id: LLM off")
    return NoLlm()


_shared: LlmClient | None = None


def get_llm_client() -> LlmClient:
    """App-wide client (lazy, from the environment). Wrapped for /demo/chaos while an llm rule is
    active (EM_DEMO_CHAOS=1 only); a disabled client is never wrapped, so EM_LLM=off stays off."""
    global _shared
    if _shared is None:
        _shared = build_llm_client()
    if _shared.enabled and demo_chaos_enabled() and get_chaos_store().rule("llm") is not None:
        return ChaosLlmClient(_shared)
    return _shared


def set_llm_client(client: LlmClient | None) -> None:
    """Install a client (tests); None rebuilds from the environment on next use."""
    global _shared
    _shared = client
