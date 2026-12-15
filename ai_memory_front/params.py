"""Bounds and shape checks for the OAuth parameters the front door accepts.

The rules here are deliberately *client-independent*: length, charset, at-most-once, the
RFC 7636 shape of the PKCE fields, and the grant types this server issues. Anything that
needs the loaded client -- `resource` equality at /authorize, scope validity, redirect-URI
membership -- stays in `MemoryAuthProvider`, because the SDK's /authorize handler redirects
those errors to the client's callback once client_id and redirect_uri resolve
(venv mcp/server/auth/handlers/authorize.py:130-135) and a JSON 400 here would replace a
readable OAuth error with an opaque failure.

Pure functions, no ASGI: the rules are the test table. `ParamGuard` below is the only part
that touches a request.

This module must not import the graph client (docs/MCP-SECURITY.md §4.1).
"""
from __future__ import annotations

import re

MAX_BODY_BYTES = 16 * 1024
"""Cap for a /token or /register body. A real token request is a few hundred bytes and a
real RFC 7591 registration is under 2 KiB; the SDK's default is 4 MiB, buffered on an
unauthenticated endpoint."""

MAX_LEN = {
    "client_id": 1024,          # a CIMD client_id IS its metadata URL (clients.MAX_CIMD_URL_BYTES)
    "redirect_uri": 1024,
    "resource": 1024,
    "state": 512,
    "refresh_token": 512,
    "scope": 256,
    "code": 256,
    "code_challenge": 128,      # RFC 7636 §4.1
    "code_verifier": 128,
}
MIN_LEN = {"code_challenge": 43, "code_verifier": 43}

PKCE_SHAPE = re.compile(r"\A[A-Za-z0-9._~-]+\Z")
"""RFC 7636 §4.1: the verifier (and so the S256 challenge) uses unreserved characters only."""

CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")

FORM_CONTENT_TYPE = "application/x-www-form-urlencoded"
"""The only body encoding /authorize and /token accept (RFC 6749 §3.1, §4.1.3).

Not a style preference: the SDK handlers read their parameters with `await request.form()`,
which picks its parser from Content-Type, and `python_multipart` is installed, so a
`multipart/form-data` body is parsed by a reader the guard's `parse_qsl` does not model.
Two readers, two answers, and the guard is the one that can be lied to. Refusing every
other media type on these routes keeps both readers on the same bytes. /register is
deliberately exempt -- it is a JSON endpoint (`handlers/register.py` reads `request.body()`)
and its guard path parses JSON."""

FORM_KINDS = ("authorize", "token")
"""The routes whose handlers form-parse a body."""

GRANT_TYPES = ("authorization_code", "refresh_token")
"""The grants this server issues. An allowlist we own, so the SDK's
`TokenHandler.identity_assertion_enabled` default (False today) is not the only thing
keeping the RFC 7523 jwt-bearer grant shut under a `mcp>=2.1,<3` pin."""

WATCHED = {
    "authorize": ("client_id", "redirect_uri", "resource", "state", "scope",
                  "code_challenge", "code_challenge_method", "response_type"),
    "token": ("grant_type", "code", "redirect_uri", "client_id", "client_secret",
              "code_verifier", "scope", "refresh_token", "resource"),
}

REGISTRATION_MAX_LEN = {
    "client_name": 256, "scope": 256, "software_id": 128, "software_version": 64,
    "client_uri": 1024, "logo_uri": 1024, "tos_uri": 1024, "policy_uri": 1024,
    "jwks_uri": 1024,
}
REGISTRATION_MAX_ITEMS = {"redirect_uris": 10, "contacts": 10}


def _check_value(name: str, value) -> "str | None":
    if not isinstance(value, str):
        return f"{name} must be a string"
    if not value.isascii():
        return f"{name} must be ASCII"
    if CONTROL.search(value):
        return f"{name} must not contain control characters"
    cap = MAX_LEN.get(name)
    if cap is not None and len(value) > cap:
        return f"{name} is longer than {cap} characters"
    floor = MIN_LEN.get(name)
    if floor is not None and len(value) < floor:
        return f"{name} is shorter than {floor} characters"
    if name in MIN_LEN and not PKCE_SHAPE.match(value):
        return f"{name} must use only the RFC 7636 unreserved characters"
    return None


def check_params(kind: str, items: "list[tuple[str, str]]") -> "str | None":
    """A reason to refuse, or None. `items` carries every pair as received, duplicates
    included -- that is the point: a parameter sent twice is refused rather than resolved,
    so two readers can never disagree about which value counts."""
    watched = WATCHED[kind]
    seen: "dict[str, str]" = {}
    for name, value in items:
        if name not in watched:
            continue
        if name in seen:
            return f"{name} appears more than once"
        seen[name] = value
    for name, value in seen.items():
        reason = _check_value(name, value)
        if reason is not None:
            return reason
    if kind == "token":
        grant = seen.get("grant_type")
        if grant is not None and grant not in GRANT_TYPES:
            return "grant_type is not one of: " + ", ".join(GRANT_TYPES)
    return None


def check_resource(value: "str | None", canonical: str) -> "str | None":
    """RFC 8707: required, and equal to this server's canonical resource. A trailing slash
    is the same resource; everything else is a different one."""
    if not value:
        return "the resource parameter (RFC 8707) is required"
    if value.rstrip("/") != canonical:
        return "resource does not match this server"
    return None


def check_registration(doc) -> "str | None":
    """Bounds for an RFC 7591 client-metadata document, before the SDK's pydantic model
    builds a client record from it. Text fields get a length cap; `client_name` is
    legitimately unicode so it is not forced to ASCII, but it is logged verbatim, so
    control characters (a newline forges a log line) are refused."""
    if not isinstance(doc, dict):
        return "client metadata must be a JSON object"
    for field, cap in REGISTRATION_MAX_LEN.items():
        value = doc.get(field)
        if isinstance(value, str) and len(value) > cap:
            return f"{field} is longer than {cap} characters"
    name = doc.get("client_name")
    if isinstance(name, str) and CONTROL.search(name):
        return "client_name must not contain control characters"
    for field, cap in REGISTRATION_MAX_ITEMS.items():
        value = doc.get(field)
        if isinstance(value, list) and len(value) > cap:
            return f"{field} has more than {cap} entries"
    for uri in doc.get("redirect_uris") or []:
        reason = _check_value("redirect_uri", uri)
        if reason is not None:
            return reason
    return None


import json
from urllib.parse import parse_qsl

from mcp.server.auth.handlers.authorize import AuthorizationErrorResponse
from mcp.server.auth.handlers.register import RegistrationErrorResponse
from mcp.server.auth.handlers.token import TokenErrorResponse
from mcp.server.auth.json_response import PydanticJSONResponse

from ai_memory_front.metadata import _drain_body

_NO_CACHE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


def _refusal(kind: str, reason: str, *, error: "str | None" = None):
    """The SDK's own error shape per route, so a client parses our refusal the same way it
    parses the handler's. The reason names the parameter and the rule, never the value."""
    if kind == "authorize":
        content = AuthorizationErrorResponse(error=error or "invalid_request",
                                             error_description=reason, state=None)
    elif kind == "token":
        content = TokenErrorResponse(error=error or "invalid_request", error_description=reason)
    else:
        content = RegistrationErrorResponse(error=error or "invalid_client_metadata",
                                            error_description=reason)
    return PydanticJSONResponse(content=content, status_code=400, headers=_NO_CACHE)


def _media_type(scope) -> str:
    """The Content-Type media type alone, lowercased. `charset=` and `boundary=` are
    parameters, not part of the type; a request with no Content-Type header at all returns
    `""` and so is not a form body either."""
    for name, value in scope.get("headers", ()):
        if name == b"content-type":
            return value.decode("latin-1").split(";")[0].strip().lower()
    return ""


class ParamGuard:
    """Refuse a malformed OAuth request before the SDK handler parses it.

    A class instance, not a function: Starlette's `Route` keys its auto-detection off
    `inspect.isfunction`, so a bare `async def` would be wrapped a second time through
    `request_response` -- the wrong calling convention for a raw ASGI callable. The SDK
    sidesteps the same trap by handing `Route` a `CORSMiddleware` instance.

    Bodies are drained and replayed verbatim. This is safe only because the guard is
    installed *inside* `RequestBodyLimitMiddleware`, which bounds what can be drained;
    `install_param_guards` asserts that position.
    """

    def __init__(self, app, *, kind: str, settings=None):
        if kind == "token" and settings is None:
            raise ValueError("the /token guard needs settings for the canonical resource")
        self._app = app
        self._kind = kind
        self._settings = settings

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        method = scope.get("method")
        if method == "OPTIONS":
            # A CORS preflight carries no parameters. HEAD is *not* exempt with it:
            # Starlette auto-adds HEAD to every route that declares GET, and the SDK
            # handlers form-parse anything that is not a GET, so an exempted HEAD carries
            # a body the handler reads and the guard never saw.
            await self._app(scope, receive, send)
            return

        if method == "GET":
            items = parse_qsl(scope.get("query_string", b"").decode("latin-1"),
                              keep_blank_values=True)
            reason = check_params(self._kind, items)
            if reason is not None:
                await _refusal(self._kind, reason)(scope, receive, send)
                return
            await self._app(scope, receive, send)
            return

        if self._kind in FORM_KINDS and _media_type(scope) != FORM_CONTENT_TYPE:
            # Refuse before draining: the guard must read the body with the same parser the
            # handler will use, and `parse_qsl` below models exactly one media type.
            reason = f"the request body must be {FORM_CONTENT_TYPE}"
            await _refusal(self._kind, reason)(scope, receive, send)
            return

        body = await _drain_body(receive)
        reason, error = self._check_body(body)
        if reason is not None:
            await _refusal(self._kind, reason, error=error)(scope, receive, send)
            return

        replayed = False

        async def _replay():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self._app(scope, _replay, send)

    def _check_body(self, body: bytes) -> "tuple[str | None, str | None]":
        if len(body) > MAX_BODY_BYTES:
            return f"the request body is larger than {MAX_BODY_BYTES} bytes", None
        if self._kind == "register":
            try:
                doc = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return "client metadata is not valid JSON", None
            return check_registration(doc), None
        items = parse_qsl(body.decode("utf-8", errors="replace"), keep_blank_values=True)
        reason = check_params(self._kind, items)
        if reason is not None:
            error = "unsupported_grant_type" if reason.startswith("grant_type is not") else None
            return reason, error
        if self._kind == "token":
            fields = dict(items)
            reason = check_resource(fields.get("resource"), self._settings.resource)
            if reason is not None:
                return reason, "invalid_target"
        return None, None


from mcp.server.auth.routes import AUTHORIZATION_PATH, REGISTRATION_PATH, TOKEN_PATH
from mcp.server.transport_security import RequestBodyLimitMiddleware
from starlette.middleware.cors import CORSMiddleware

_GUARD_KINDS = {AUTHORIZATION_PATH: ("authorize", False),   # (kind, expects CORS)
                TOKEN_PATH: ("token", True),
                REGISTRATION_PATH: ("register", True)}


def install_param_guards(routes: list, settings) -> list:
    """Splice a `ParamGuard` into each SDK auth route, inside the body limit and inside CORS.

    Measured 2026-09-12: `create_auth_routes` builds /authorize as
    `RequestBodyLimitMiddleware(handler)` with NO CORS, and /register as
    `CORSMiddleware(RequestBodyLimitMiddleware(handler))`. The nesting is asserted rather
    than assumed: a future SDK that re-wraps these would otherwise leave the guard outside
    the body limit -- an unbounded drain on an unauthenticated endpoint.
    """
    for route in routes:
        spec = _GUARD_KINDS.get(getattr(route, "path", None))
        if spec is None:
            continue
        kind, expects_cors = spec
        outer = route.app
        if expects_cors:
            if not isinstance(outer, CORSMiddleware):
                raise RuntimeError(
                    f"create_auth_routes no longer wraps {route.path} in CORSMiddleware; "
                    "re-check where the parameter guard belongs before shipping"
                )
            body_limit = outer.app
        else:
            body_limit = outer
        if not isinstance(body_limit, RequestBodyLimitMiddleware):
            raise RuntimeError(
                f"create_auth_routes no longer wraps {route.path} in "
                "RequestBodyLimitMiddleware; the parameter guard must stay inside it"
            )
        body_limit.app = ParamGuard(body_limit.app, kind=kind, settings=settings)
    return routes
