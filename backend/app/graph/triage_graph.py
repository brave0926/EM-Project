"""Supervisor graph for triage (LangGraph).

    START -> chat_check -+- not about an injury or sickness ("hi", "what's the weather"): reply -> END
                         +- else: triage -> extract -+- red:   er_worker || first_aid_worker ---------------------+-> advise -> END
                                                     +- other: er_worker || pharmacy_worker || first_aid_worker ---+

triage classifies the query with rules (no network, fast first answer, streamed first). extract
asks the LLM (EM_LLM=anthropic or gemini only) for a time or known place the rules missed, and at the
same time for a triage hint that may only raise the rules' severity (AMBER at most without danger
signs) or fill an OTHER category (classifier_service.merge_assist). advise builds the template and lets the LLM rewrite it, keeping the
template if the rewrite fails validation (LLM_FALLBACK). The workers run in
parallel and reach data only through services -> MCP client. A failed lookup is answered from
the last saved data (FALLBACK_CACHE) or, with nothing saved, adds UNAVAILABLE + NO_DATA instead
of failing the request: severity, advice and the 119 prompt always come back.
"""

from __future__ import annotations

import asyncio
import logging
import operator
import time
from collections.abc import AsyncIterator
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph

from backend.app.core.config import DEFAULT_REGION
from backend.app.models.domain import (
    ERFacility,
    Location,
    LocationSource,
    PharmacyFacility,
    TriageOutcome,
    TriageResult,
)
from backend.app.models.enums import ChatKind, Language, Notice, Severity
from backend.app.models.first_aid import FirstAidCard
from backend.app.services import (
    advice_service,
    chat_service,
    classifier_service,
    er_facility_service,
    first_aid_service,
    language_service,
    llm_service,
    location_service,
    metrics_service,
    otc_service,
    pharmacy_facility_service,
    request_timing,
    time_service,
)

log = logging.getLogger(__name__)
TOP_N = 3  # facilities returned per kind


class TriageState(TypedDict, total=False):
    # input
    query: str
    language: Language | None
    lat: float | None
    lon: float | None
    at_time: str | None
    # filled by the nodes
    chat: ChatKind | None  # small talk: the run ends after chat_check with `advice` = the reply
    requested_time: str | None  # time asked for (request or text); None = now
    triage: TriageResult
    location: Location
    location_source: LocationSource
    er: list[ERFacility]
    pharmacies: list[PharmacyFacility]
    otc: list[str]
    notices: Annotated[list[Notice], operator.add]  # parallel workers append
    first_aid: FirstAidCard | None
    advice: str


async def chat_check(state: TriageState) -> TriageState:
    """Answer like an assistant when the message is not about an injury or sickness; else triage.

    small talk (rules) -> fixed reply. Any emergency, health, distress or body word -> triage.
    Otherwise the LLM decides (medical -> triage, else its reply); it failing -> triage + LLM_FALLBACK.
    No LLM -> UNCLEAR reply asking what happened. Every reply ends with the 119 line."""
    query = state["query"]
    kind = chat_service.detect_chat(query)
    if kind is None and chat_service.needs_triage(query):
        return {"chat": None}
    language = state.get("language") or language_service.detect_language(query)
    if kind is not None:
        return {"chat": kind, "language": language, "advice": chat_service.reply(kind, language)}
    if not llm_service.enabled():
        return {"chat": ChatKind.UNCLEAR, "language": language,
                "advice": chat_service.reply(ChatKind.UNCLEAR, language)}
    chat, job = await llm_service.chat_reply(query, language)
    if chat is None:
        return {"chat": None, "notices": [Notice.LLM_FALLBACK] if job.outcome in llm_service.FAILED else []}
    if chat.medical:
        return {"chat": None}
    return {"chat": ChatKind.GENERAL, "language": language, "advice": chat_service.general_reply(chat.reply, language)}


def after_chat_check(state: TriageState) -> str:
    return END if state.get("chat") is not None else "triage"


async def triage_node(state: TriageState) -> TriageState:
    query = state["query"]
    location, source = location_service.resolve_location(query, state.get("lat"), state.get("lon"))
    at_time = state.get("at_time") or time_service.parse_time(query)
    return {
        "language": state.get("language") or language_service.detect_language(query),
        "triage": classifier_service.classify(query),
        "location": location,
        "location_source": source,
        "at_time": at_time,
        "requested_time": at_time,
        # with an LLM, extract may still find the place: LOCATION_DEFAULT is decided there
        "notices": [Notice.LOCATION_DEFAULT] if source == "default" and not llm_service.enabled() else [],
    }


async def extract_node(state: TriageState) -> TriageState:
    """LLM refinement after the rules answer was streamed (RT-101), both jobs at once, each only when
    needed: extract fills a place the rules did not find or a time the text hints at but the rules
    could not parse (known places only, never coordinates); triage_assist runs only for OTHER, an
    ambiguous or a short message (classifier_service.needs_assist) and may raise the severity or fill
    an OTHER category (merge_assist; never lowers, RED only with danger signs). The workers start
    after this node, so they use the refined triage. Any failure: the rules stand, notice LLM_FALLBACK."""
    if not llm_service.enabled():
        return {}
    rules, query = state["triage"], state["query"]
    need_place = state["location_source"] == "default"  # no request coordinates, no known place in the text
    # a time only if the text hints at one the rules could not parse (else "now" is right)
    need_time = (state.get("at_time") is None and rules.severity is not Severity.RED
                 and time_service.mentions_time(query))
    need_assist = classifier_service.needs_assist(query, rules)  # OTHER, ambiguous or short only
    if not (need_place or need_time or need_assist):
        return {}

    async def skipped() -> tuple[None, None]:
        return None, None

    (ctx, extract_job), (hint, assist_job) = await asyncio.gather(
        llm_service.extract_context(state["query"], state["language"]) if need_place or need_time else skipped(),
        llm_service.triage_assist(state["query"], state["language"]) if need_assist else skipped(),
    )
    failed = any(job is not None and job.outcome in llm_service.FAILED for job in (extract_job, assist_job))
    update: TriageState = {"notices": [Notice.LLM_FALLBACK] if failed else []}
    if need_place and ctx is not None and ctx.place is not None:
        update["location"], update["location_source"] = location_service.known_place(ctx.place), "llm"
    elif need_place:
        update["notices"].append(Notice.LOCATION_DEFAULT)
    if need_time and ctx is not None and ctx.time is not None:
        update["at_time"] = update["requested_time"] = ctx.time
    if hint is not None:
        refined = classifier_service.merge_assist(rules, hint)
        if refined != rules:
            update["triage"] = refined
    return update


def route(state: TriageState) -> list[str]:
    if state["triage"].severity is Severity.RED:
        return ["er_worker", "first_aid_worker"]  # critical: 119 first, skip the pharmacy; minimal guide
    return ["er_worker", "pharmacy_worker", "first_aid_worker"]


async def er_worker(state: TriageState) -> TriageState:
    loc = state["location"]
    try:
        ers, notices = await er_facility_service.find_ers(DEFAULT_REGION, loc.lat, loc.lon)
    except Exception:
        log.warning("er_worker failed", exc_info=True)
        return {"er": [], "notices": [Notice.ER_UNAVAILABLE, Notice.NO_DATA]}
    ers = ers[:TOP_N]  # free beds first, then nearest
    if not any(e.hvec > 0 for e in ers):
        notices.append(Notice.NO_FREE_ER_BEDS)
    return {"er": ers, "notices": notices}


async def pharmacy_worker(state: TriageState) -> TriageState:
    loc = state["location"]
    pharmacies, otc = await asyncio.gather(
        pharmacy_facility_service.find_open_pharmacies(loc.lat, loc.lon, state.get("at_time")),
        otc_service.get_otc_advice(state["triage"].category),
        return_exceptions=True,
    )
    update: TriageState = {"pharmacies": [], "otc": [], "notices": []}
    if isinstance(pharmacies, BaseException):  # gather may also return CancelledError
        log.warning("pharmacy lookup failed", exc_info=pharmacies)
        update["notices"] += [Notice.PHARMACY_UNAVAILABLE, Notice.NO_DATA]
    else:
        update["at_time"], found, notices = pharmacies
        update["pharmacies"] = found[:TOP_N]
        update["notices"] += notices
        if not any(p.is_open for p in found):  # empty, or only closed / unknown hours
            update["notices"].append(Notice.NO_OPEN_PHARMACY)
    if isinstance(otc, BaseException):
        log.warning("otc lookup failed", exc_info=otc)
        update["notices"].append(Notice.OTC_UNAVAILABLE)
    else:
        update["otc"] = otc.items
    return update


async def first_aid_worker(state: TriageState) -> TriageState:
    """Curated first-aid card (static knowledge base via MCP). Never fails the request."""
    try:
        card, notices = await first_aid_service.get_card(state["query"], state["triage"], state["language"])
    except Exception:
        log.warning("first_aid_worker failed", exc_info=True)
        card, notices = None, [Notice.FIRST_AID_UNAVAILABLE]
    return {"first_aid": card, "notices": notices}


async def advise(state: TriageState) -> TriageState:
    er, pharmacies = state.get("er", []), state.get("pharmacies", [])
    extra = advice_service.data_notices(er, pharmacies)
    notices = list(dict.fromkeys([*state.get("notices", []), *extra]))
    text = advice_service.build_advice(
        state["language"], state["triage"], er, pharmacies, state.get("otc", []), notices,
        state.get("requested_time"),
    )
    required = advice_service.required_in_rewrite(text, state["language"], state["triage"], [*er, *pharmacies])
    advice, job = await llm_service.rewrite_advice(text, state["language"], required)
    if job.outcome in llm_service.FAILED:
        extra = [*extra, Notice.LLM_FALLBACK]
    return {"advice": advice, "notices": extra}


def build_graph():
    graph = StateGraph(TriageState)
    graph.add_node("chat_check", chat_check)
    graph.add_node("triage", triage_node)
    graph.add_node("extract", extract_node)
    graph.add_node("er_worker", er_worker)
    graph.add_node("pharmacy_worker", pharmacy_worker)
    graph.add_node("first_aid_worker", first_aid_worker)
    graph.add_node("advise", advise)
    graph.add_edge(START, "chat_check")
    graph.add_conditional_edges("chat_check", after_chat_check, ["triage", END])
    graph.add_edge("triage", "extract")
    graph.add_conditional_edges("extract", route, ["er_worker", "pharmacy_worker", "first_aid_worker"])
    graph.add_edge("er_worker", "advise")
    graph.add_edge("pharmacy_worker", "advise")
    graph.add_edge("first_aid_worker", "advise")
    graph.add_edge("advise", END)
    return graph.compile()


_graph = build_graph()


def _input(
    query: str, language: Language | None, lat: float | None, lon: float | None, at_time: str | None
) -> TriageState:
    return {"query": query, "language": language, "lat": lat, "lon": lon, "at_time": at_time, "notices": []}


def stream_updates(
    query: str,
    language: Language | None = None,
    lat: float | None = None,
    lon: float | None = None,
    at_time: str | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Node updates as each node finishes ({node: update}); the parallel workers in either order.
    Closing the iterator cancels the nodes still running."""
    return _graph.astream(_input(query, language, lat, lon, at_time), stream_mode="updates")


async def run_triage(
    query: str,
    language: Language | None = None,
    lat: float | None = None,
    lon: float | None = None,
    at_time: str | None = None,
) -> TriageOutcome:
    with request_timing.track() as timing:
        t0 = time.perf_counter()
        state = await _graph.ainvoke(_input(query, language, lat, lon, at_time))
    if state.get("chat") is not None:
        return _chat_outcome(state, t0, timing)
    triage = state["triage"]
    outcome = TriageOutcome(
        language=state["language"],
        category=triage.category,
        severity=triage.severity,
        call_119=triage.call_119,
        location=state["location"],
        location_source=state["location_source"],
        at_time=state.get("at_time") if triage.severity is not Severity.RED else None,
        er=state.get("er", []),
        pharmacies=state.get("pharmacies", []),
        otc=state.get("otc", []),
        notices=list(dict.fromkeys(state.get("notices", []))),
        advice=state["advice"],
        total_ms=round((time.perf_counter() - t0) * 1000),
        first_aid=state.get("first_aid"),
    )
    metrics_service.record(
        "triage", timing, total_ms=outcome.total_ms, severity=outcome.severity, notices=outcome.notices,
        facilities=[*outcome.er, *outcome.pharmacies],
    )
    return outcome


def _chat_outcome(state: TriageState, t0: float, timing: request_timing.RequestTiming) -> TriageOutcome:
    outcome = TriageOutcome(
        language=state["language"], chat=state["chat"], category=None, severity=None, call_119=False,
        location=None, location_source=None, at_time=None, er=[], pharmacies=[], otc=[], notices=[],
        advice=state["advice"], total_ms=round((time.perf_counter() - t0) * 1000),
    )
    metrics_service.record("triage", timing, total_ms=outcome.total_ms, severity=None, notices=[], facilities=[])
    return outcome
