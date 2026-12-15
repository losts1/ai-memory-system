"""/mcp: verify the bearer token, then hand the request to the tunnel.

This is the resource-server half of the MCP authorization spec. It does the three things
the SDK's RequireAuthMiddleware does not: it checks the token's audience on EVERY request
(RFC 8707), it decides `insufficient_scope` from the JSON-RPC body so a read-only token
gets a 403 step-up when it calls the `write` tool, and it replaces the Authorization
header with an HMAC-signed subject header. No token is ever forwarded (spec §5).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from contextlib import AsyncExitStack

import httpx2
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from ai_memory_front.config import SCOPE_READ, SCOPE_WRITE
from ai_memory_front.metadata import resource_metadata_url

log = logging.getLogger("ai_memory_front")

SUBJECT_HEADER = "x-ai-memory-subject"
WRITE_TOOL_NAME = "write"
PROXY_TIMEOUT_S = 30.0
MAX_BODY_BYTES = 1024 * 1024

_DROP_REQUEST_HEADERS = frozenset({
    "authorization", "cookie", "host", "content-length", "connection",
    "keep-alive", "transfer-encoding", "upgrade", "proxy-authorization",
    SUBJECT_HEADER,          # a client-supplied copy is always discarded
})
_DROP_RESPONSE_HEADERS = frozenset({
    "content-length", "connection", "keep-alive", "transfer-encoding", "upgrade",
})

_FORBIDDEN_IN_SIGNED_FIELD = (";", "\r", "\n", "\x00")
"""';' would forge a field boundary the home verifier splits on; CR/LF/NUL would forge a
header. Neither can come from the store today -- this is the last line of the check."""


def sign_subject(secret: str, subject: str, scopes: str, timestamp: int) -> str:
    """Build the X-AI-Memory-Subject value the home server verifies.

    Header:  <subject>;<scopes>;<timestamp>;<hmac_hex>
    Signed:  f"{subject};{scopes};{timestamp}"  (the first three fields, ';'-joined,
             no trailing separator, no other whitespace)
    `scopes` is space-separated in the fixed order "memory:read memory:write";
    `timestamp` is integer UTC epoch seconds and home allows a ±300 s window.
    """
    for field in (subject, scopes):
        if any(c in field for c in _FORBIDDEN_IN_SIGNED_FIELD):
            raise ValueError("subject and scopes must not contain ';', CR, LF or NUL")
    canonical = f"{subject};{scopes};{timestamp}"
    mac = hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{canonical};{mac}"


def _scope_string(scopes) -> str:
    """The fixed order the home server and these tests expect."""
    granted = set(scopes or ())
    return " ".join(s for s in (SCOPE_READ, SCOPE_WRITE) if s in granted)


def body_needs_write_scope(body: bytes) -> bool:
    """True when the JSON-RPC body calls the `write` tool.

    Handles a single request object and a batch array. An unparseable body returns False
    and is forwarded: the home server validates it, and guessing here would be a way to
    slip a write past rather than a safety measure.
    """
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    messages = payload if isinstance(payload, list) else [payload]
    for message in messages:
        if not isinstance(message, dict) or message.get("method") != "tools/call":
            continue
        params = message.get("params")
        if isinstance(params, dict) and params.get("name") == WRITE_TOOL_NAME:
            return True
    return False


async def _read_body(request: Request) -> "bytes | None":
    """The request body, or None once it passes MAX_BODY_BYTES.

    Read chunk by chunk rather than through `request.body()`: the body has to be buffered
    (the write-scope decision needs all of it), so an unbounded read would let one
    chunked upload with no Content-Length buffer the process to death before any limit
    could be applied.
    """
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            return None
    return body


def _challenge(settings, *, error: str, scope: str, description: str) -> str:
    return (f'Bearer error="{error}", error_description="{description}", '
            f'resource_metadata="{resource_metadata_url(settings)}", scope="{scope}"')


def _deny(settings, *, status: int, error: str, scope: str, description: str) -> Response:
    return JSONResponse({"error": error, "error_description": description}, status_code=status,
                        headers={"WWW-Authenticate": _challenge(settings, error=error, scope=scope,
                                                                description=description),
                                 "Cache-Control": "no-store"})


def _jsonrpc_error(code: int, message: str, status: int) -> Response:
    return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": code, "message": message}},
                        status_code=status)


def proxy_routes(settings, provider) -> "list[Route]":
    path = settings.mcp_path

    async def handle(request: Request) -> Response:
        auth_header = request.headers.get("authorization", "")
        if not auth_header.lower().startswith("bearer "):
            return _deny(settings, status=401, error="invalid_token", scope=SCOPE_READ,
                         description="a bearer token is required")
        token_value = auth_header[7:].strip()
        token = await provider.load_access_token(token_value)
        if token is None:
            return _deny(settings, status=401, error="invalid_token", scope=SCOPE_READ,
                         description="the access token is unknown or expired")
        # RFC 8707 / MCP "Token Handling": every request, not just at issue.
        if (token.resource or "").rstrip("/") != settings.resource:
            log.warning("rejected a token issued for %r", token.resource)
            return _deny(settings, status=401, error="invalid_token", scope=SCOPE_READ,
                         description="the access token was not issued for this resource")
        if SCOPE_READ not in (token.scopes or []):
            return _deny(settings, status=403, error="insufficient_scope", scope=SCOPE_READ,
                         description="the memory:read scope is required")

        body = await _read_body(request)
        if body is None:
            return _jsonrpc_error(-32600, "request body is too large", 413)
        # A hint, not the gate. The authoritative write check is at home, which re-reads the
        # scopes out of the signed subject header before running the `write` tool -- which is
        # why an unparseable body may be forwarded without opening a hole. This step buys an
        # early, cheap 403 with a useful challenge; it must be revisited if a second mutating
        # tool is ever added, because it names exactly one (WRITE_TOOL_NAME).
        if body_needs_write_scope(body) and SCOPE_WRITE not in (token.scopes or []):
            return _deny(settings, status=403, error="insufficient_scope", scope=SCOPE_WRITE,
                         description="the memory:write scope is required to call the write tool")

        headers = [(k, v) for k, v in request.headers.items()
                   if k.lower() not in _DROP_REQUEST_HEADERS]
        try:
            signed = sign_subject(settings.shared_secret, token.subject or "owner",
                                  _scope_string(token.scopes), int(time.time()))
        except ValueError as e:
            # Not client-reachable today (the subject comes from our own store), but a stored
            # record that cannot be signed is a refusal, never an unhandled 500.
            log.error("refusing to sign subject %r: %s", token.subject, e)
            return _deny(settings, status=401, error="invalid_token", scope=SCOPE_READ,
                         description="the access token carries a subject that cannot be signed")
        headers.append((SUBJECT_HEADER, signed))

        # One stack owns the client and the streaming response: closed in the generator's
        # `finally` so the connection outlives this handler but never the response body.
        stack = AsyncExitStack()
        try:
            client = await stack.enter_async_context(
                httpx2.AsyncClient(timeout=PROXY_TIMEOUT_S, follow_redirects=False))
            upstream = await stack.enter_async_context(
                client.stream(request.method, settings.upstream + path,
                              headers=headers, content=body,
                              params=list(request.query_params.multi_items())))
        except Exception as e:  # noqa: BLE001 -- tunnel down (spec §7)
            await stack.aclose()
            log.error("upstream %s unreachable: %s: %s", settings.upstream, e.__class__.__name__, e)
            return _jsonrpc_error(-32001, "memory server unreachable", 502)

        async def _relay():
            # aiter_raw, not aiter_bytes: the bytes are relayed exactly as received, so the
            # content-encoding header copied below stays true and an SSE stream is not
            # buffered.
            try:
                async for chunk in upstream.aiter_raw():
                    yield chunk
            finally:
                await stack.aclose()

        out_headers = {k: v for k, v in upstream.headers.items()
                       if k.lower() not in _DROP_RESPONSE_HEADERS}
        return StreamingResponse(_relay(), status_code=upstream.status_code, headers=out_headers)

    return [Route(path, endpoint=handle, methods=["GET", "POST", "DELETE"])]
