"""Who is allowed to ask for a token.

Client ID Metadata Documents first (the option claude.ai's connector dialog recommends and
the MCP spec's SHOULD), with the metadata domain allowlisted and the fetch guarded against
SSRF. Dynamic Client Registration is kept as a deprecated, capped fallback because
claude.ai still offers it (docs/MCP-SECURITY.md §1, §3 "DCR abuse", "SSRF via CIMD").
"""
from __future__ import annotations

import ipaddress
import json
import socket
from urllib.parse import urlparse

import httpx2
from mcp.server.auth.provider import RegistrationError

from ai_memory_front.config import ALL_SCOPES
from ai_memory_front.store import CLIENT_TTL_S, MAX_DCR_CLIENTS

CIMD_TIMEOUT_S = 5.0
CIMD_MAX_BYTES = 64 * 1024

MAX_CIMD_URL_BYTES = 1024
"""How long a `client_id` URL may be. It is a hostname plus a document path -- claude.ai's
is well under 100 characters -- and it arrives from an unauthenticated caller, is used as a
store key, and is logged on refusal. 1 KiB is an order of magnitude of headroom over any
real one; the point is only that the bound exists."""

_DEFAULT_SCOPE = " ".join(ALL_SCOPES)


class CimdError(RuntimeError):
    """The client_id URL, or the document behind it, is not acceptable."""


def is_cimd_client_id(client_id: str) -> bool:
    """A CIMD client_id IS its metadata URL, so anything that parses as an https URL is
    treated as CIMD and anything else as a registered (DCR) client id."""
    parsed = urlparse(client_id or "")
    return parsed.scheme == "https" and bool(parsed.netloc)


def _resolve(host: str) -> "list[str]":
    """Every address `host` resolves to. Split out so tests can drive it."""
    return sorted({info[4][0] for info in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)})


def _host_allowed(host: str, allowlist: "tuple[str, ...]") -> bool:
    """Exact match or a true dot-subdomain of an allowlisted domain.

    A single trailing root dot is legal and stripped; anything with an empty label
    (a leading dot, a doubled dot) is refused outright rather than normalised into a
    match -- `.claude.ai` must not become `claude.ai` on the way to the resolver.
    """
    host = (host or "").lower()
    if host.endswith("."):
        host = host[:-1]
    if not host or host.startswith(".") or ".." in host:
        return False
    return any(host == d or host.endswith("." + d) for d in allowlist)


def check_cimd_url(url: str, allowlist: "tuple[str, ...]") -> None:
    """Refuse anything that is not an allowlisted, publicly-routable https URL on port 443.

    Order matters: length, scheme, the parts of the URL that are not the host (userinfo,
    fragment, port), then the allowlist (which also rejects a bare IP literal, since no
    allowlisted entry is an IP), then *every* resolved address -- one private answer in an
    otherwise public DNS response is enough to refuse.

    The host is allowlisted and its addresses are checked, but `fetch_cimd` connects to the
    URL **as given**: without the port check, `https://<allowlisted host>:6379/x` was a
    reachable outbound target, and the address check said nothing about it because
    `_resolve` only ever looks up port 443.

    Every failure leaves as CimdError, resolution and address parsing included. The URL
    comes from an unauthenticated caller, so letting a gaierror or a ValueError escape
    would let that caller choose whether the front door answers 400 or 500.
    """
    if len(url or "") > MAX_CIMD_URL_BYTES:
        raise CimdError(
            f"client metadata URL is longer than {MAX_CIMD_URL_BYTES} characters"
        )
    parsed = urlparse(url or "")
    if parsed.scheme != "https":
        raise CimdError(f"client metadata URL must be https: {url!r}")
    if "@" in parsed.netloc:
        # Shape, not contents: `parsed.username` is `''` rather than None for
        # `https://@host/x` and `https://:@host/x`, so a truthiness test on username or
        # password let both through (measured -- both were accepted). There is no
        # credential in an empty userinfo, but the authority is still not the plain host
        # this function exists to allow.
        raise CimdError("client metadata URL must not carry userinfo")
    if parsed.fragment:
        raise CimdError("client metadata URL must not carry a fragment")
    try:
        port = parsed.port
    except ValueError as e:
        # urlparse defers parsing the port until it is read, and raises on a non-numeric
        # one. An unauthenticated caller must not be able to turn that into a 500.
        raise CimdError(f"client metadata URL has an unusable port: {url!r}") from e
    if port not in (None, 443):
        raise CimdError(f"client metadata URL must use port 443, not {port}")
    host = parsed.hostname or ""
    if not _host_allowed(host, allowlist):
        raise CimdError(f"client metadata host {host!r} is not on the CIMD allowlist")
    try:
        addresses = _resolve(host)
    except OSError as e:  # socket.gaierror and friends
        raise CimdError(f"cannot resolve client metadata host {host!r}: {e}") from e
    if not addresses:
        raise CimdError(f"client metadata host {host!r} resolves to no address")
    for addr in addresses:
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError as e:
            raise CimdError(
                f"client metadata host {host!r} resolves to {addr!r}, "
                "which is not a usable IP address"
            ) from e
        if not ip.is_global or ip.is_multicast:
            raise CimdError(f"client metadata host {host!r} resolves to {addr}, not a global address")


async def fetch_cimd(url: str, allowlist: "tuple[str, ...]") -> dict:
    """GET the client metadata document. HTTPS only, no redirects, bounded body.

    The body is streamed and abandoned the moment it passes CIMD_MAX_BYTES, so the cap
    bounds what this process reads rather than only what it accepts; buffering the whole
    response first would leave the timeout as the only real limit.
    """
    check_cimd_url(url, allowlist)
    chunks: "list[bytes]" = []
    total = 0
    async with httpx2.AsyncClient(follow_redirects=False, timeout=CIMD_TIMEOUT_S) as client:
        async with client.stream("GET", url, headers={"Accept": "application/json"}) as response:
            if response.status_code != 200:
                raise CimdError(f"client metadata fetch returned {response.status_code}")
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > CIMD_MAX_BYTES:
                    raise CimdError(
                        f"client metadata document too large (over {CIMD_MAX_BYTES} bytes)"
                    )
                chunks.append(chunk)
    body = b"".join(chunks)
    try:
        doc = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise CimdError(f"client metadata document is not JSON: {e}") from e
    if not isinstance(doc, dict):
        raise CimdError("client metadata document is not a JSON object")
    return doc


def cimd_to_client(client_id: str, doc: dict, *, now: float) -> dict:
    """A stored client record from a fetched metadata document.

    CIMD clients are public: the client_id is a URL anyone can read, so there is no secret
    to authenticate with. `token_endpoint_auth_method` is "none" and PKCE (which the SDK
    requires) is what binds the code to the client.
    """
    raw = doc.get("redirect_uris")
    if raw is None:
        raise CimdError("client metadata document declares no redirect_uris")
    if not isinstance(raw, list):
        # A bare string would otherwise iterate character by character.
        raise CimdError("client metadata redirect_uris must be a JSON array")
    redirect_uris = [str(u) for u in raw]
    if not redirect_uris:
        raise CimdError("client metadata document declares no redirect_uris")
    for uri in redirect_uris:
        if urlparse(uri).scheme != "https":
            raise CimdError(f"redirect_uri must be https: {uri!r}")
    return {
        "kind": "cimd",
        "client_id": client_id,
        "client_secret": None,
        "client_name": str(doc.get("client_name") or client_id),
        "redirect_uris": redirect_uris,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "scope": _DEFAULT_SCOPE,
        "token_endpoint_auth_method": "none",
        "expires_at": now + CLIENT_TTL_S,
    }


def dcr_record(client_info, *, now: float, live_dcr_clients: int) -> dict:
    """A stored client record from a Dynamic Client Registration request.

    Capped at MAX_DCR_CLIENTS live registrations, HTTPS redirect URIs only, 30-day expiry.
    A client that lets its registration lapse gets `401 invalid_client` from the token
    endpoint, which is claude.ai's cue to re-register (docs/MCP-SECURITY.md §2).
    """
    if is_cimd_client_id(str(client_info.client_id or "")):
        # A URL identity is a claim about a document on someone else's domain. It is
        # settled by fetching that document, never by registering for it.
        raise RegistrationError(
            error="invalid_client_metadata",
            error_description=(
                "client_id must not be a URL; URL identities belong to Client ID "
                "Metadata Documents"
            ),
        )
    for uri in client_info.redirect_uris or []:
        if urlparse(str(uri)).scheme != "https":
            raise RegistrationError(
                error="invalid_redirect_uri",
                error_description="redirect_uris must use https",
            )
    if live_dcr_clients >= MAX_DCR_CLIENTS:
        raise RegistrationError(
            error="invalid_client_metadata",
            error_description=(
                f"this server allows at most {MAX_DCR_CLIENTS} registered clients; "
                "use Client ID Metadata Documents instead"
            ),
        )
    return {
        "kind": "dcr",
        "client_id": client_info.client_id,
        "client_secret": client_info.client_secret,
        "client_name": client_info.client_name or client_info.client_id,
        "redirect_uris": [str(u) for u in (client_info.redirect_uris or [])],
        "grant_types": list(client_info.grant_types or ["authorization_code", "refresh_token"]),
        "response_types": list(client_info.response_types or ["code"]),
        "scope": client_info.scope or _DEFAULT_SCOPE,
        "token_endpoint_auth_method": client_info.token_endpoint_auth_method or "client_secret_post",
        "expires_at": now + CLIENT_TTL_S,
    }
