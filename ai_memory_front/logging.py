"""Logging for the front door: enough to debug a connector, never enough to leak one.

No request bodies, no query strings (an /authorize URL carries a state_key and a /consent
POST carries the passphrase), no Authorization header, no signed subject header
(docs/MCP-SECURITY.md §5). Retention is Caddy's and journald's job, not this module's.
"""
from __future__ import annotations

import logging
import time
from typing import Mapping

REDACTED_HEADERS = frozenset({"authorization", "cookie", "set-cookie",
                              "x-ai-memory-subject", "proxy-authorization"})

access_log = logging.getLogger("ai_memory_front.access")


def redact_headers(headers: "Mapping[str, str]") -> dict:
    """Lower-cased header map with every credential header replaced by a marker."""
    return {k.lower(): ("<redacted>" if k.lower() in REDACTED_HEADERS else v)
            for k, v in headers.items()}


def configure_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )


class AccessLogMiddleware:
    """One line per request: source, method, path, status, duration. Nothing else."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        started = time.monotonic()
        status = {"code": 0}

        async def _send(message):
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, _send)
        finally:
            client = scope.get("client")
            source = client[0] if client else "-"
            access_log.info("%s %s %s -> %s (%.1fms)", source, scope.get("method", "-"),
                            scope.get("path", "-"), status["code"],
                            (time.monotonic() - started) * 1000)
