"""Settings for the front door, read once from the environment at start-up.

Everything the metadata documents advertise is derived from AI_MEMORY_MCP_PUBLIC_URL and
never from a request header, so a spoofed Host can never make discovery point at loopback
(spec §9.2).
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping
from urllib.parse import urlparse

SCOPE_READ = "memory:read"
SCOPE_WRITE = "memory:write"
ALL_SCOPES = (SCOPE_READ, SCOPE_WRITE)

DEFAULT_STATE_PATH = "/var/lib/ai-memory/mcp-auth.json"
DEFAULT_UPSTREAM = "http://127.0.0.1:8765"
DEFAULT_CIMD_ALLOWLIST = ("claude.ai", "claude.com", "anthropic.com")


class ConfigError(RuntimeError):
    """The front door refuses to start rather than run with a half-set environment
    (spec §7: "Auth state file or passphrase missing ⇒ OAuth layer refuses to start")."""


@dataclass(frozen=True)
class FrontSettings:
    public_url: str
    passphrase: str
    state_path: str
    shared_secret: str
    cimd_allowlist: "tuple[str, ...]"
    upstream: str

    @property
    def issuer(self) -> str:
        parsed = urlparse(self.public_url)
        return f"{parsed.scheme}://{parsed.netloc}"

    @property
    def resource(self) -> str:
        """The RFC 8707 canonical resource.

        Compared by string equality after a trailing slash is stripped from the value the
        client sent (provider.py `_require_resource`), so `.../mcp` and `.../mcp/` are the
        same resource and everything else is a different one.
        """
        return self.public_url

    @property
    def mcp_path(self) -> str:
        return urlparse(self.public_url).path


def load_settings(env: "Mapping[str, str] | None" = None) -> FrontSettings:
    e = os.environ if env is None else env
    missing = [name for name in ("AI_MEMORY_MCP_PUBLIC_URL", "AI_MEMORY_MCP_PASSPHRASE",
                                 "AI_MEMORY_MCP_SHARED_SECRET") if not e.get(name)]
    if missing:
        raise ConfigError("missing required environment: " + ", ".join(missing))

    public_url = e["AI_MEMORY_MCP_PUBLIC_URL"].rstrip("/")
    parsed = urlparse(public_url)
    if parsed.scheme != "https":
        raise ConfigError(f"AI_MEMORY_MCP_PUBLIC_URL must be https, got {public_url!r}")
    if not parsed.netloc:
        raise ConfigError(f"AI_MEMORY_MCP_PUBLIC_URL has no host: {public_url!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ConfigError(f"AI_MEMORY_MCP_PUBLIC_URL must not carry userinfo: {public_url!r}")
    if not parsed.path or parsed.path == "/":
        raise ConfigError(f"AI_MEMORY_MCP_PUBLIC_URL must include the MCP path (e.g. /mcp): {public_url!r}")
    if parsed.query or parsed.fragment:
        raise ConfigError("AI_MEMORY_MCP_PUBLIC_URL must have no query string or fragment")

    raw_allow = e.get("AI_MEMORY_MCP_CIMD_ALLOWLIST", "")
    allowlist = tuple(d.strip().lower() for d in raw_allow.split(",") if d.strip()) or DEFAULT_CIMD_ALLOWLIST

    return FrontSettings(
        public_url=public_url,
        passphrase=e["AI_MEMORY_MCP_PASSPHRASE"],
        state_path=e.get("AI_MEMORY_MCP_AUTH_STATE") or DEFAULT_STATE_PATH,
        shared_secret=e["AI_MEMORY_MCP_SHARED_SECRET"],
        cimd_allowlist=allowlist,
        upstream=(e.get("AI_MEMORY_MCP_UPSTREAM") or DEFAULT_UPSTREAM).rstrip("/"),
    )
