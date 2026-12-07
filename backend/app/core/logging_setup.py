"""Logging setup shared by the API and em-mcp-server. Bottom layer: imports nothing from the app.

httpx logs every request URL at INFO ("HTTP Request: GET ...?serviceKey=...") and httpcore traces
requests at DEBUG, so the data.go.kr serviceKey (a query parameter) would land in the logs. Both
loggers are raised to WARNING at startup: failures still show, URLs never do.
"""

from __future__ import annotations

import logging

QUIET_LOGGERS = ("httpx", "httpcore")


def quiet_http_loggers() -> None:
    """Set the httpx and httpcore loggers to WARNING (idempotent)."""
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
