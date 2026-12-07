"""Use case: stream a triage run as typed events. Pure: no FastAPI, no graph import.

The controller passes in the graph's node updates (graph/triage_graph.stream_updates); this
service turns them into events, in the order the nodes finish:

    chat (not about an injury or sickness: an assistant reply, then done), or
    triage (rules only, first) -> [triage refined] -> [context] -> notice* -> er / pharmacy / first_aid (any order) -> notice* -> advice -> done

A second triage event (refined=true) comes only when the LLM's triage assist raised the severity or
set the category; context only when the LLM filled a missing place or time (EM_LLM=anthropic or
gemini). done carries the LLM timings and outcome.

The whole stream is capped at RT-105: when the cap hits, the graph is closed (its running
workers are cancelled), missing workers get an UNAVAILABLE notice, the advice comes from the
template, and done reports rt105_ok=false. Closing this generator (client gone) closes the graph.
Each finished stream is recorded for GET /metrics (timings only, never the user's text).
"""

from __future__ import annotations

import asyncio
from contextlib import aclosing
from collections.abc import AsyncIterator, Callable
from time import perf_counter
from typing import Any

from backend.app.core.config import END_TO_END_S, TTFT_S
from backend.app.models.domain import TriageResult
from backend.app.models.enums import Language, Notice, Severity
from backend.app.models.stream import (
    AdviceEvent,
    ChatEvent,
    ContextEvent,
    DoneEvent,
    ErEvent,
    FirstAidEvent,
    NoticeEvent,
    PharmacyEvent,
    StreamEvent,
    StreamLocation,
    TriageEvent,
)
from backend.app.services import advice_service, metrics_service, request_timing


class _Run:
    """What the stream has seen so far."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._t0 = clock()
        self.state: dict[str, Any] = {}
        self.notices: list[Notice] = []
        self.stages: dict[str, int] = {}
        self.first_ms: int | None = None

    def ms(self) -> int:
        return max(0, round((self._clock() - self._t0) * 1000))

    def elapsed_s(self) -> float:
        return self._clock() - self._t0

    def stamp(self, stage: str | None = None) -> int:
        t = self.ms()
        if self.first_ms is None:
            self.first_ms = t
        if stage:
            self.stages[stage] = t
        return t

    def new_notices(self, notices: list[Notice]) -> list[NoticeEvent]:
        fresh = [n for n in dict.fromkeys(notices) if n not in self.notices]
        self.notices += fresh
        return [NoticeEvent(notice=n, t_ms=self.stamp()) for n in fresh]


def _triage_event(run: _Run, update: dict[str, Any], refined: bool = False) -> TriageEvent:
    triage: TriageResult = update["triage"]
    language: Language = update["language"]
    red = triage.severity is Severity.RED
    return TriageEvent(
        severity=triage.severity,
        category=triage.category,
        call_119=triage.call_119,
        patient=triage.patient,
        language=language,
        location=StreamLocation(**update["location"].model_dump(), source=update["location_source"]),
        at_time=None if red else update.get("at_time"),
        prompt_119=advice_service.prompt_119(language) if red else None,
        refined=refined,
        t_ms=run.stamp("refined" if refined else "triage"),
    )


def _events(run: _Run, node: str, update: dict[str, Any]) -> list[StreamEvent]:
    run.state.update(update)
    notices = update.get("notices", [])
    if node == "chat_check":
        if update.get("chat") is None:
            return list(run.new_notices(notices))  # LLM_FALLBACK when the chat job failed
        return [ChatEvent(kind=update["chat"], language=update["language"], reply=update["advice"],
                          t_ms=run.stamp("chat"))]
    if node == "triage":
        return [_triage_event(run, update), *run.new_notices(notices)]
    if node == "extract":
        events: list[StreamEvent] = []
        if "triage" in update:  # the LLM's triage assist raised the severity or set the category
            events.append(_triage_event(run, run.state, refined=True))
        if "location" in update or "at_time" in update:
            loc = run.state["location"]
            events.append(ContextEvent(location=StreamLocation(**loc.model_dump(), source=run.state["location_source"]),
                                       at_time=run.state.get("at_time"), t_ms=run.stamp("context")))
        return [*events, *run.new_notices(notices)]
    if node == "er_worker":
        return [ErEvent(facilities=update.get("er", []), t_ms=run.stamp("er")), *run.new_notices(notices)]
    if node == "pharmacy_worker":
        event = PharmacyEvent(
            facilities=update.get("pharmacies", []),
            otc=update.get("otc", []),
            at_time=run.state.get("at_time"),
            t_ms=run.stamp("pharmacy"),
        )
        return [event, *run.new_notices(notices)]
    if node == "first_aid_worker":
        card = update.get("first_aid")
        events = [FirstAidEvent(**card.model_dump(), t_ms=run.stamp("first_aid"))] if card is not None else []
        return [*events, *run.new_notices(notices)]
    if node == "advise":
        notice_events = run.new_notices(notices)
        advice = AdviceEvent(language=run.state["language"], advice=update["advice"], t_ms=run.stamp("advice"))
        return [*notice_events, advice]
    return []


def _cut_short(run: _Run) -> list[StreamEvent]:
    """RT-105 hit: report missing workers and give the template advice from what is known."""
    state = run.state
    if "triage" not in state:
        return []
    red = state["triage"].severity is Severity.RED
    missing = [] if "er" in state else [Notice.ER_UNAVAILABLE]
    if not red and "pharmacies" not in state:
        missing.append(Notice.PHARMACY_UNAVAILABLE)
    if "first_aid" not in state:
        missing.append(Notice.FIRST_AID_UNAVAILABLE)
    events: list[StreamEvent] = list(run.new_notices(missing))
    if "advice" not in run.stages:
        text = advice_service.build_advice(
            state["language"], state["triage"], state.get("er", []), state.get("pharmacies", []),
            state.get("otc", []), run.notices, state.get("requested_time"),
        )
        events.append(AdviceEvent(language=state["language"], advice=text, t_ms=run.stamp("advice")))
    return events


async def stream_triage(
    updates: AsyncIterator[dict[str, Any]],
    budget_s: float = END_TO_END_S,
    clock: Callable[[], float] = perf_counter,
) -> AsyncIterator[StreamEvent]:
    with request_timing.track() as timing:  # the graph's node tasks start inside, so they see it
        async with aclosing(_stream(updates, budget_s, clock, timing)) as events:  # client gone -> graph closed
            async for event in events:
                yield event


async def _stream(
    updates: AsyncIterator[dict[str, Any]],
    budget_s: float,
    clock: Callable[[], float],
    timing: request_timing.RequestTiming,
) -> AsyncIterator[StreamEvent]:
    run = _Run(clock)
    timed_out = False
    try:
        while True:
            remaining = budget_s - run.elapsed_s()
            if remaining <= 0:
                timed_out = True
                break
            try:
                chunk = await asyncio.wait_for(anext(updates), remaining)
            except StopAsyncIteration:
                break
            except TimeoutError:
                timed_out = True
                break
            for node, update in chunk.items():
                for event in _events(run, node, update or {}):
                    yield event
    finally:
        aclose = getattr(updates, "aclose", None)
        if aclose is not None:
            await aclose()  # cancels workers still running (timeout or client gone)
    if timed_out:
        for event in _cut_short(run):
            yield event
    total = run.ms()
    triage: TriageResult | None = run.state.get("triage")
    metrics_service.record(
        "stream", timing, total_ms=total, ttft_ms=run.first_ms, timed_out=timed_out,
        severity=triage.severity if triage else None, notices=run.notices,
        facilities=[*run.state.get("er", []), *run.state.get("pharmacies", [])],
    )
    yield DoneEvent(
        total_ms=total,
        stages=run.stages,
        notices=run.notices,
        timed_out=timed_out,
        rt101_ok=run.first_ms is not None and run.first_ms <= TTFT_S * 1000,
        rt105_ok=not timed_out and total <= END_TO_END_S * 1000,
        llm=timing.llm_stats(),
    )
