"""Use case: the LLM jobs with budget, validation and fallback. No FastAPI, no I/O of its own.

Every job runs inside its own budget (LLM_JOB_TIMEOUT_S: triage_assist and chat 2.5 s; any other
job LLM_TIMEOUT_S = 1.5 s; less if RT-105 is near) and is checked before use; on any error, timeout,
empty or invalid output the caller keeps its rule/template result. An HTTP 429 opens a cooldown
(LLM_COOLDOWN_S): until it ends no call is made (outcome cooldown, rules only, no LLM_FALLBACK, no
log line per request; one line when it starts and one when it ends). The rewrite job runs only with
EM_LLM_REWRITE=1. The LLM never lowers a severity or drops 119. Logs only job, outcome and latency
(and a redacted error text), never the user's text or the key.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from time import monotonic, perf_counter

from pydantic import ValidationError

from backend.app.clients.llm_client import SELECT_MAX_IDS, LlmError, get_llm_client
from backend.app.core.config import (
    END_TO_END_S,
    LLM_COOLDOWN_S,
    LLM_JOB_TIMEOUT_S,
    LLM_RESERVE_S,
    LLM_REWRITE_MAX_CHARS,
    LLM_TIMEOUT_S,
    llm_rewrite_enabled,
)
from backend.app.models.enums import Language, LlmOutcome
from backend.app.models.llm import LlmAssist, LlmChat, LlmContext, LlmJob
from backend.app.services import content_safety, request_timing

log = logging.getLogger(__name__)
FAILED = {LlmOutcome.TIMEOUT, LlmOutcome.INVALID, LlmOutcome.ERROR}
# Doses and diagnoses the rewrite must not introduce (services/content_safety.py).
_DOSE = content_safety.DOSE
_DIAGNOSIS = content_safety.DIAGNOSIS


class _Invalid(Exception):
    pass


def enabled() -> bool:
    """True when an LLM is configured (EM_LLM=anthropic or gemini with a key, or a test client)."""
    return get_llm_client().enabled


def job_timeout_s(job: str) -> float:
    """The job's own budget: LLM_JOB_TIMEOUT_S, else the default LLM_TIMEOUT_S."""
    return LLM_JOB_TIMEOUT_S.get(job, LLM_TIMEOUT_S)


def budget_s(job: str = "") -> float:
    """The job's budget, cut so the job ends LLM_RESERVE_S before the RT-105 limit of this request."""
    limit = job_timeout_s(job)
    timing = request_timing.current()
    if timing is None:
        return limit
    return min(limit, END_TO_END_S - LLM_RESERVE_S - timing.elapsed_s())


# --- HTTP 429 cooldown (process-wide) ----------------------------------------------------------------

_clock: Callable[[], float] = monotonic  # tests replace it
_cooldown_until: float | None = None


def cooling_down() -> bool:
    """True while a 429 cooldown is open. The first check after it ran out logs its end once."""
    global _cooldown_until
    if _cooldown_until is None:
        return False
    if _clock() < _cooldown_until:
        return True
    _cooldown_until = None
    log.warning("llm cooldown ended: LLM calls resume")
    return False


def _start_cooldown(job: str) -> None:
    global _cooldown_until
    if _cooldown_until is not None and _clock() < _cooldown_until:
        return  # already open (parallel jobs both got 429): one line only
    _cooldown_until = _clock() + LLM_COOLDOWN_S
    log.warning("llm cooldown %.0f s after HTTP 429 (%s): rules only until it ends", LLM_COOLDOWN_S, job)


def reset_cooldown() -> None:
    """Tests: close the cooldown without a log line."""
    global _cooldown_until
    _cooldown_until = None


def _is_rate_limit(exc: BaseException) -> bool:
    return getattr(exc, "status_code", None) == 429  # LlmError (Gemini) and the Anthropic SDK's errors


async def _run(job: str, call: Callable[[], Awaitable[str]], check: Callable[[str], object]) -> tuple[object, LlmJob]:
    if not enabled():
        return None, LlmJob(outcome=LlmOutcome.OFF)
    if cooling_down():  # rate-limited: rules only, quietly (no error, no LLM_FALLBACK per request)
        request_timing.note_llm(job, None, LlmOutcome.COOLDOWN)
        return None, LlmJob(outcome=LlmOutcome.COOLDOWN)
    budget = budget_s(job)
    t0 = perf_counter()
    value, outcome, error = None, LlmOutcome.OK, None
    if budget <= 0:
        outcome = LlmOutcome.TIMEOUT  # no time left: never start a call that would break RT-105
    else:
        try:
            value = check(await asyncio.wait_for(call(), budget))
        except NotImplementedError:  # the client does not offer this job: as if off, no fallback
            log.info("llm %s off (not offered by the client)", job)
            return None, LlmJob(outcome=LlmOutcome.OFF)
        except TimeoutError:
            outcome = LlmOutcome.TIMEOUT
        except _Invalid:
            outcome = LlmOutcome.INVALID
        except LlmError as exc:  # built by the client from safe parts only (status, redacted provider message)
            error = str(exc)
            log.info("llm %s error %s", job, error)
            outcome = LlmOutcome.ERROR
            if _is_rate_limit(exc):
                _start_cooldown(job)
        except Exception as exc:  # SDK, network: the class name only, never the message
            error = type(exc).__name__
            log.info("llm %s error %s", job, error)
            outcome = LlmOutcome.ERROR
            if _is_rate_limit(exc):
                _start_cooldown(job)
    ms = max(0, round((perf_counter() - t0) * 1000)) if budget > 0 else None
    log.info("llm %s %s %s ms", job, outcome.value, ms)
    request_timing.note_llm(job, ms, outcome)
    return value, LlmJob(outcome=outcome, ms=ms, error=error)


def check_rewrite(text: str, template: str, required: Sequence[str]) -> str:
    """The rewrite is used only if it is non-empty, not too long, keeps every required string
    (facility names, phones, the RED 119 line), mentions 119 like the template, and adds no dose
    and no diagnosis."""
    text = text.strip()
    if not text or len(text) > LLM_REWRITE_MAX_CHARS:
        raise _Invalid
    if any(r not in text for r in required):
        raise _Invalid
    if "119" in template and "119" not in text:
        raise _Invalid
    if _DOSE.search(text) and not _DOSE.search(template):
        raise _Invalid
    if _DIAGNOSIS.search(text) and not _DIAGNOSIS.search(template):
        raise _Invalid
    return text


async def rewrite_advice(template: str, language: Language, required: Sequence[str] = ()) -> tuple[str, LlmJob]:
    """(advice to show, job). The template comes back on any failure, and without EM_LLM_REWRITE=1
    (default: no call, outcome off; the template is already validated)."""
    if not llm_rewrite_enabled():
        return template, LlmJob(outcome=LlmOutcome.OFF)
    text, job = await _run(
        "rewrite",
        lambda: get_llm_client().rewrite_advice(template, language),
        lambda out: check_rewrite(out, template, required),
    )
    return (text if isinstance(text, str) else template), job


def parse_context(raw: str) -> LlmContext:
    try:
        return LlmContext.model_validate(json.loads(raw))
    except (ValueError, ValidationError):  # json.JSONDecodeError is a ValueError
        raise _Invalid from None


async def extract_context(query: str, language: Language) -> tuple[LlmContext | None, LlmJob]:
    """(time/place the LLM read from the query, or None, job). The caller fills only what the rules
    did not find; a place is a known place id, never coordinates."""
    ctx, job = await _run("extract", lambda: get_llm_client().extract_context(query, language), parse_context)
    return (ctx if isinstance(ctx, LlmContext) else None), job


def parse_selection(raw: str, allowed: Sequence[str], steps: Sequence[str]) -> list[str]:
    """Strict: a JSON list of ids (or {"ids": [...]}) with 1..SELECT_MAX_IDS distinct ids, all from
    allowed, at least one of them a step. Anything else is invalid."""
    try:
        data = json.loads(raw)
    except ValueError:
        raise _Invalid from None
    if isinstance(data, dict) and set(data) == {"ids"}:
        data = data["ids"]
    if not isinstance(data, list) or not all(isinstance(i, str) for i in data):
        raise _Invalid
    if not 1 <= len(data) <= SELECT_MAX_IDS or len(set(data)) != len(data):
        raise _Invalid
    if not set(data) <= set(allowed) or not set(data) & set(steps):
        raise _Invalid
    return data


async def select_items(query: str, language: Language, items: Sequence[tuple[str, str]],
                       steps: Sequence[str]) -> tuple[list[str] | None, LlmJob]:
    """(ids the LLM picked from items, or None, job). The caller keeps the full entry on None."""
    allowed = [item_id for item_id, _ in items]
    ids, job = await _run(
        "select",
        lambda: get_llm_client().select_items(query, language, list(items)),
        lambda out: parse_selection(out, allowed, steps),
    )
    return (ids if isinstance(ids, list) else None), job


CHAT_MAX_CHARS = 400


def parse_chat(raw: str) -> LlmChat:
    """Strict JSON {"medical", "reply"}. A non-medical reply must be non-empty, short, and carry no
    dose and no diagnosis; a medical answer needs no reply."""
    try:
        chat = LlmChat.model_validate(json.loads(raw))
    except (ValueError, ValidationError):
        raise _Invalid from None
    if chat.medical:
        return chat
    reply = chat.reply.strip()
    if not reply or len(reply) > CHAT_MAX_CHARS or _DOSE.search(reply) or _DIAGNOSIS.search(reply):
        raise _Invalid
    return chat.model_copy(update={"reply": reply})


async def chat_reply(query: str, language: Language) -> tuple[LlmChat | None, LlmJob]:
    """(medical or not + reply, or None on any failure, job). The caller triages on None or medical."""
    chat, job = await _run("chat", lambda: get_llm_client().chat(query, language), parse_chat)
    return (chat if isinstance(chat, LlmChat) else None), job


def parse_assist(raw: str) -> LlmAssist:
    """Strict JSON {"category", "severity", "danger_signs", "language"}: known category, RED/AMBER/GREEN,
    a real boolean, a known language, no extra keys. Anything else is invalid (and ignored)."""
    try:
        return LlmAssist.model_validate_json(raw.strip())
    except (ValueError, ValidationError):
        raise _Invalid from None


async def triage_assist(query: str, language: Language) -> tuple[LlmAssist | None, LlmJob]:
    """(the LLM's triage hint, or None on any failure, job). The caller merges it into the rules
    result with classifier_service.merge_assist; on None the rules stand alone."""
    hint, job = await _run("triage_assist", lambda: get_llm_client().triage_assist(query, language), parse_assist)
    return (hint if isinstance(hint, LlmAssist) else None), job
