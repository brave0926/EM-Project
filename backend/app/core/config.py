"""Application settings. Bottom layer: imports nothing from the app."""

from __future__ import annotations

import os
from datetime import timedelta, timezone

from pydantic import BaseModel, Field

from backend.app.core.env import ROOT

STALE_AFTER_MIN = 180  # RT-104: data older than this is UNCERTAIN
TTFT_S = 1.5  # RT-101: first streamed event
TOOL_TIMEOUT_S = 2.0  # RT-102: one MCP tool call
FALLBACK_BUDGET_S = 0.2  # RT-103: serving the last good data after a failure
BREAKER_FAILURES = 3  # consecutive failures that open a tool's circuit
BREAKER_OPEN_S = 30.0  # how long an open circuit skips upstream calls
END_TO_END_S = 6.0  # RT-105: whole triage (the stream is cut off here)
LLM_TIMEOUT_S = 1.5  # default budget per LLM job (extract, rewrite, select); rules/template if slower
LLM_JOB_TIMEOUT_S = {"triage_assist": 2.5, "chat": 2.5}  # per-job budgets; any other job: LLM_TIMEOUT_S
LLM_MAX_TIMEOUT_S = max([LLM_TIMEOUT_S, *LLM_JOB_TIMEOUT_S.values()])  # HTTP/SDK timeout of the clients
LLM_COOLDOWN_S = 30.0  # after an HTTP 429 (rate limit) no LLM call is made for this long: rules only
LLM_RESERVE_S = 0.3  # an LLM job never starts with less than this left before RT-105
LLM_REWRITE_MAX_CHARS = 900  # the prompt asks for ~600; longer rewrites are discarded
DEFAULT_LLM_MODEL = "claude-haiku-5-5"
DEFAULT_GEMINI_MODEL = "gemini-3.6-flash"  # EM_GEMINI_MODEL overrides
DEFAULT_GEMINI_THINKING = "minimal"  # EM_GEMINI_THINKING: thinkingLevel; "off" sends none (models differ)
METRICS_CAPACITY = 1000  # /metrics keeps the last N request records (ring buffer)
CHAOS_DEFAULT_S = 60  # /demo/chaos: a switch expires after this unless duration_s is given
CHAOS_MAX_S = 300  # longest allowed chaos activation
CHAOS_DEFAULT_DELAY_MS = 3000  # delay mode without delay_ms (longer than RT-102: ends as TIMEOUT)
CHAOS_MAX_DELAY_MS = 10_000
DEFAULT_REGION = "Chungju"
FRONTEND_DIR = ROOT / "frontend"  # served at / by main.py
KST = timezone(timedelta(hours=9))  # local time for opening hours (no DST in Korea)


def llm_mode() -> str:
    """EM_LLM: "anthropic" or "gemini" turns the LLM on; anything else (default) is "off". Read per call."""
    mode = os.environ.get("EM_LLM", "").strip().lower()
    return mode if mode in ("anthropic", "gemini") else "off"


def llm_model() -> str:
    """Anthropic model (EM_LLM=anthropic)."""
    return os.environ.get("EM_LLM_MODEL", "").strip() or DEFAULT_LLM_MODEL


def gemini_model() -> str:
    """Gemini model (EM_LLM=gemini)."""
    return os.environ.get("EM_GEMINI_MODEL", "").strip() or DEFAULT_GEMINI_MODEL


def gemini_thinking() -> str | None:
    """Gemini thinkingLevel (minimal, low, ...); None (EM_GEMINI_THINKING=off) sends no thinkingConfig."""
    level = os.environ.get("EM_GEMINI_THINKING", "").strip().lower() or DEFAULT_GEMINI_THINKING
    return None if level == "off" else level


def llm_job_timeout_s(job: str) -> float:
    """Budget of one LLM job (before the RT-105 cut): LLM_JOB_TIMEOUT_S, else LLM_TIMEOUT_S."""
    return LLM_JOB_TIMEOUT_S.get(job, LLM_TIMEOUT_S)


def llm_rewrite_enabled() -> bool:
    """EM_LLM_REWRITE=1 lets the LLM rewrite the advice; default off (the validated template is used)."""
    return os.environ.get("EM_LLM_REWRITE", "").strip() == "1"


def demo_chaos_enabled() -> bool:
    """EM_DEMO_CHAOS=1 turns on /demo/chaos (default off). Read on every call so tests can switch it."""
    return os.environ.get("EM_DEMO_CHAOS", "").strip() == "1"


class Settings(BaseModel):
    title: str = "EM-Agent API"
    description: str = (
        "Real-time emergency triage and facility dispatch. Finds the nearest ER with free "
        "beds and the nearest open pharmacy. Not medical advice; call 119 in an emergency."
    )
    version: str = "0.1.0"
    mcp_url: str = Field(default_factory=lambda: os.environ.get("EM_MCP_URL", "http://127.0.0.1:8001/mcp"))
    fallback_db: str = Field(  # SQLite file with the last good facility data (*.db is gitignored)
        default_factory=lambda: os.environ.get("EM_FALLBACK_DB", str(ROOT / "em_fallback.db"))
    )


settings = Settings()
