"""LLM (domain): what the LLM may return and how each job went. No user text is kept here."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from backend.app.models.enums import Category, Language, LlmOutcome

# The only places the LLM may name; location_service maps them to coordinates (never invented).
KnownPlace = Literal["chungju_station", "yeonsu_dong", "city_hall"]
KNOWN_PLACES: tuple[KnownPlace, ...] = ("chungju_station", "yeonsu_dong", "city_hall")


class LlmContext(BaseModel):
    """Strict JSON from context extraction; anything else is ignored."""

    model_config = ConfigDict(extra="forbid")

    time: str | None = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")  # local "HH:MM"
    place: KnownPlace | None


class LlmChat(BaseModel):
    """Strict JSON from the chat job: is the message (maybe) medical, and the reply if it is not."""

    model_config = ConfigDict(extra="forbid")

    medical: bool
    reply: str = Field(max_length=2000)


class LlmAssist(BaseModel):
    """Strict JSON from the triage assist job. Only a hint: services/classifier_service.merge_assist
    decides what it may change (raise severity with limits, fill an OTHER category), never lower."""

    model_config = ConfigDict(extra="forbid", strict=True)  # parsed with model_validate_json

    category: Category
    severity: Literal["RED", "AMBER", "GREEN"]
    danger_signs: bool  # a life-threatening sign is stated: the only way the model alone reaches RED
    language: Language  # checked, not used: the rules' language detection stays


class LlmJob(BaseModel):
    outcome: LlmOutcome
    ms: int | None = Field(default=None, ge=0)  # None when no call was made
    error: str | None = None  # why an error happened (LlmError text: status + provider message, redacted); never the key


class LlmStats(BaseModel):
    """Per request: shown in the stream's done event and kept in /metrics records."""

    extract_ms: int | None = Field(default=None, ge=0)
    rewrite_ms: int | None = Field(default=None, ge=0)
    select_ms: int | None = Field(default=None, ge=0)  # first-aid item selection
    chat_ms: int | None = Field(default=None, ge=0)  # medical or not, reply to non-medical messages
    assist_ms: int | None = Field(default=None, ge=0)  # triage assist (category/severity hint)
    outcome: LlmOutcome = LlmOutcome.OFF  # worst of the jobs that ran: error > timeout > invalid > ok
