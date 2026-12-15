"""Instance front door: the bearer-verifying reverse proxy for /mcp (offline)."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import time

import anyio
import httpx2
import pytest
from starlette.applications import Starlette

ENV = {
    "AI_MEMORY_MCP_PUBLIC_URL": "https://mcp.example.net/mcp",
    "AI_MEMORY_MCP_PASSPHRASE": "correct horse battery staple",
    "AI_MEMORY_MCP_SHARED_SECRET": "s3cret-shared-with-home",
}
RESOURCE = "https://mcp.example.net/mcp"

# The fixtures below replace httpx2.AsyncClient to stand in for the tunnel, and the proxy
# module holds the same module object this file imported -- so the driver client that pushes
# requests into the ASGI app has to be bound to the real class before any of that happens,
# or the test would try to send its own request through the recorder.
_REAL_ASYNC_CLIENT = httpx2.AsyncClient

READ_BODY = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": "search", "arguments": {"query": "x"}}}).encode()
WRITE_BODY = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                         "params": {"name": "write", "arguments": {"name": "N", "summary": "S"}}}).encode()
LIST_BODY = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode()


@pytest.fixture
def settings(tmp_path):
    from ai_memory_front.config import load_settings
    return load_settings(dict(ENV, AI_MEMORY_MCP_AUTH_STATE=str(tmp_path / "auth.json"),
                              AI_MEMORY_MCP_UPSTREAM="http://127.0.0.1:8765"))


class _FakeProvider:
    """Only load_access_token is used by the proxy."""

    def __init__(self, token_map): self.token_map = token_map

    async def load_access_token(self, token):
        return self.token_map.get(token)


def _access(scopes, resource=RESOURCE):
    from mcp.server.auth.provider import AccessToken
    return AccessToken(token="t", client_id="client-1", scopes=list(scopes),
                       expires_at=4_000_000_000, resource=resource, subject="owner")


@pytest.fixture
def upstream_recorder(monkeypatch):
    """Replace httpx2.AsyncClient inside proxy.py with a recorder that answers 200."""
    import ai_memory_front.proxy as P
    seen = {}

    class _Stream:
        status_code = 200
        headers = {"content-type": "application/json"}

        async def aiter_raw(self):
            yield b'{"jsonrpc":"2.0","id":1,"result":{}}'

    class _Ctx:
        async def __aenter__(self): return _Stream()
        async def __aexit__(self, *a): return False

    class _Client:
        def __init__(self, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False

        def stream(self, method, url, **kw):
            seen.update(method=method, url=url, headers=dict(kw.get("headers") or {}),
                        content=kw.get("content"))
            return _Ctx()

    monkeypatch.setattr(P.httpx2, "AsyncClient", _Client)
    return seen


def _app(settings, provider):
    from ai_memory_front.proxy import proxy_routes
    return Starlette(routes=proxy_routes(settings, provider))


def _post(app, body, headers):
    async def _go():
        async with _REAL_ASYNC_CLIENT(transport=httpx2.ASGITransport(app=app),
                                      base_url="https://mcp.example.net") as c:
            return await c.post("/mcp", content=body, headers=headers)

    return anyio.run(_go)


# --- 401 paths -------------------------------------------------------------

def test_missing_bearer_is_401_with_the_prm_challenge(settings):
    r = _post(_app(settings, _FakeProvider({})), READ_BODY, {})
    assert r.status_code == 401
    challenge = r.headers["www-authenticate"]
    assert challenge.startswith("Bearer ")
    assert 'error="invalid_token"' in challenge
    assert 'scope="memory:read"' in challenge
    assert 'resource_metadata="https://mcp.example.net/.well-known/oauth-protected-resource/mcp"' in challenge


def test_unknown_token_is_401(settings):
    r = _post(_app(settings, _FakeProvider({})), READ_BODY, {"Authorization": "Bearer nope"})
    assert r.status_code == 401


def test_token_for_another_audience_is_401(settings):
    provider = _FakeProvider({"tok": _access(["memory:read"], resource="https://other.test/mcp")})
    r = _post(_app(settings, provider), READ_BODY, {"Authorization": "Bearer tok"})
    assert r.status_code == 401
    assert 'error="invalid_token"' in r.headers["www-authenticate"]


def test_token_without_read_scope_is_403(settings):
    provider = _FakeProvider({"tok": _access([])})
    r = _post(_app(settings, provider), READ_BODY, {"Authorization": "Bearer tok"})
    assert r.status_code == 403
    assert 'scope="memory:read"' in r.headers["www-authenticate"]


# --- scope step-up ---------------------------------------------------------

def test_write_call_with_a_read_only_token_is_403_insufficient_scope(settings, upstream_recorder):
    provider = _FakeProvider({"tok": _access(["memory:read"])})
    r = _post(_app(settings, provider), WRITE_BODY, {"Authorization": "Bearer tok"})
    assert r.status_code == 403
    challenge = r.headers["www-authenticate"]
    assert 'error="insufficient_scope"' in challenge
    assert 'scope="memory:write"' in challenge
    assert upstream_recorder == {}          # never forwarded


def test_write_call_with_a_write_token_is_forwarded(settings, upstream_recorder):
    provider = _FakeProvider({"tok": _access(["memory:read", "memory:write"])})
    r = _post(_app(settings, provider), WRITE_BODY, {"Authorization": "Bearer tok"})
    assert r.status_code == 200
    assert upstream_recorder["url"] == "http://127.0.0.1:8765/mcp"


def test_read_call_with_a_read_only_token_is_forwarded(settings, upstream_recorder):
    provider = _FakeProvider({"tok": _access(["memory:read"])})
    assert _post(_app(settings, provider), READ_BODY, {"Authorization": "Bearer tok"}).status_code == 200


@pytest.mark.parametrize("body", [
    json.dumps([{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "search"}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "write"}}]).encode(),
])
def test_batch_containing_a_write_needs_the_write_scope(settings, upstream_recorder, body):
    provider = _FakeProvider({"tok": _access(["memory:read"])})
    r = _post(_app(settings, provider), body, {"Authorization": "Bearer tok"})
    assert r.status_code == 403


def test_body_needs_write_scope_is_false_for_non_call_methods():
    from ai_memory_front.proxy import body_needs_write_scope
    assert body_needs_write_scope(LIST_BODY) is False
    assert body_needs_write_scope(READ_BODY) is False
    assert body_needs_write_scope(WRITE_BODY) is True


def test_body_needs_write_scope_is_false_for_unparseable_bodies():
    """A body the proxy cannot parse is forwarded; the home server rejects it. Guessing
    would be the vulnerability, not the safety measure."""
    from ai_memory_front.proxy import body_needs_write_scope
    assert body_needs_write_scope(b"not json") is False
    assert body_needs_write_scope(b"") is False


# --- headers ---------------------------------------------------------------

def test_proxy_adds_a_valid_signed_subject_header(settings, upstream_recorder):
    provider = _FakeProvider({"tok": _access(["memory:read", "memory:write"])})
    _post(_app(settings, provider), READ_BODY, {"Authorization": "Bearer tok"})
    header = upstream_recorder["headers"]["x-ai-memory-subject"]
    subject, scopes, ts, mac = header.split(";")
    assert subject == "owner"
    assert scopes == "memory:read memory:write"
    expected = hmac.new(ENV["AI_MEMORY_MCP_SHARED_SECRET"].encode(),
                        f"{subject};{scopes};{ts}".encode(), hashlib.sha256).hexdigest()
    assert mac == expected


def test_proxy_strips_a_client_supplied_subject_header(settings, upstream_recorder):
    provider = _FakeProvider({"tok": _access(["memory:read"])})
    _post(_app(settings, provider), READ_BODY,
          {"Authorization": "Bearer tok", "X-AI-Memory-Subject": "attacker;memory:write;1;ff"})
    assert upstream_recorder["headers"]["x-ai-memory-subject"].startswith("owner;memory:read;")
    assert "attacker" not in upstream_recorder["headers"]["x-ai-memory-subject"]


def test_proxy_never_forwards_the_authorization_header(settings, upstream_recorder):
    provider = _FakeProvider({"tok": _access(["memory:read"])})
    _post(_app(settings, provider), READ_BODY, {"Authorization": "Bearer tok"})
    forwarded = {k.lower() for k in upstream_recorder["headers"]}
    assert "authorization" not in forwarded
    assert "cookie" not in forwarded


def test_proxy_scopes_string_uses_the_fixed_order(settings, upstream_recorder):
    provider = _FakeProvider({"tok": _access(["memory:write", "memory:read"])})
    _post(_app(settings, provider), READ_BODY, {"Authorization": "Bearer tok"})
    assert upstream_recorder["headers"]["x-ai-memory-subject"].split(";")[1] == \
        "memory:read memory:write"


def test_sign_subject_refuses_a_semicolon_in_the_subject():
    from ai_memory_front.proxy import sign_subject
    with pytest.raises(ValueError):
        sign_subject("s", "a;b", "memory:read", 1)


# --- upstream failure ------------------------------------------------------

def test_tunnel_down_is_502(settings, monkeypatch):
    import ai_memory_front.proxy as P

    class _Client:
        def __init__(self, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False

        def stream(self, *a, **kw):
            raise P.httpx2.ConnectError("no route")

    monkeypatch.setattr(P.httpx2, "AsyncClient", _Client)
    provider = _FakeProvider({"tok": _access(["memory:read"])})
    r = _post(_app(settings, provider), READ_BODY, {"Authorization": "Bearer tok"})
    assert r.status_code == 502
    assert r.json()["error"]["message"]


# ===========================================================================
# Everything above is the plan's test set. Everything below covers the three
# places the implementation departed from the plan's sketch -- the bounded body
# read, the AsyncExitStack that owns the upstream client, and the forwarded
# header list -- plus the wire contract with the home verifier. Those departures
# shipped untested; these pin them.
# ===========================================================================

SUBJECT_HEADER_NAME = "x-ai-memory-subject"


@pytest.fixture
def recorder(monkeypatch):
    """Like `upstream_recorder`, but keeps the forwarded headers as the raw list of pairs
    (so a duplicate header is visible instead of collapsed) and records every context exit
    in order, which is how the client's lifetime is observed."""
    import ai_memory_front.proxy as P
    seen = {"closed": [], "headers": []}

    class _Stream:
        status_code = 200
        headers = {"content-type": "application/json"}

        async def aiter_raw(self):
            yield b'{"jsonrpc":"2.0","id":1,"result":{}}'

    class _Ctx:
        async def __aenter__(self): return _Stream()

        async def __aexit__(self, *a):
            seen["closed"].append("stream")
            return False

    class _Client:
        def __init__(self, **kw): pass

        async def __aenter__(self): return self

        async def __aexit__(self, *a):
            seen["closed"].append("client")
            return False

        def stream(self, method, url, **kw):
            seen.update(method=method, url=url, content=kw.get("content"),
                        headers=list(kw.get("headers") or []))
            if seen.get("fail"):
                raise P.httpx2.ConnectError("no route")
            return _Ctx()

    monkeypatch.setattr(P.httpx2, "AsyncClient", _Client)
    return seen


def _forwarded(seen) -> bool:
    """True once the proxy actually opened an upstream stream."""
    return "url" in seen


def _subject_headers(seen) -> "list[str]":
    return [v for k, v in seen["headers"] if k.lower() == SUBJECT_HEADER_NAME]


def _chunked(total: int, pulled: "list[int]", chunk: int = 64 * 1024):
    """A request body httpx sends with `Transfer-Encoding: chunked` and no Content-Length.

    `pulled` records each chunk the ASGI app actually asked for, which is the only way to
    tell a bounded read from one that buffers the whole upload and then measures it.
    """
    async def _gen():
        sent = 0
        while sent < total:
            n = min(chunk, total - sent)
            pulled.append(n)
            yield b"x" * n
            sent += n

    return _gen()


# --- the bounded body read -------------------------------------------------

def test_an_oversized_chunked_body_is_413_and_is_never_forwarded(settings, recorder):
    """No Content-Length to check, so the bound has to hold while reading. It stops within
    one chunk of the limit rather than buffering the whole 2.5 MiB upload."""
    from ai_memory_front.proxy import MAX_BODY_BYTES
    provider = _FakeProvider({"tok": _access(["memory:read", "memory:write"])})
    pulled = []
    r = _post(_app(settings, provider), _chunked(2_500_000, pulled),
              {"Authorization": "Bearer tok"})
    assert r.status_code == 413
    assert r.json()["error"]["message"]
    assert not _forwarded(recorder)
    assert sum(pulled) <= MAX_BODY_BYTES + 64 * 1024
    assert sum(pulled) < 2_500_000


def test_an_unauthenticated_oversized_request_reads_no_body_bytes(settings, recorder):
    """The 401 is decided before the body is touched, so an unauthenticated caller cannot
    make the proxy buffer anything at all."""
    pulled = []
    r = _post(_app(settings, _FakeProvider({})), _chunked(2_500_000, pulled), {})
    assert r.status_code == 401
    assert pulled == []
    assert not _forwarded(recorder)


def test_the_body_bound_is_exact_at_the_limit_and_one_byte_over(settings, recorder):
    from ai_memory_front.proxy import MAX_BODY_BYTES
    provider = _FakeProvider({"tok": _access(["memory:read"])})

    at_limit = b"z" * MAX_BODY_BYTES
    assert _post(_app(settings, provider), at_limit,
                 {"Authorization": "Bearer tok"}).status_code == 200
    assert recorder["content"] == at_limit

    over = b"z" * (MAX_BODY_BYTES + 1)
    assert _post(_app(settings, provider), over,
                 {"Authorization": "Bearer tok"}).status_code == 413


def test_a_sub_limit_binary_body_is_replayed_byte_identical(settings, recorder):
    """Not UTF-8 and not JSON: `body_needs_write_scope` returns False and the exact bytes
    go upstream, unmodified and undecoded."""
    provider = _FakeProvider({"tok": _access(["memory:read"])})
    blob = bytes(range(256)) * 512
    assert _post(_app(settings, provider), blob,
                 {"Authorization": "Bearer tok"}).status_code == 200
    assert recorder["content"] == blob


# --- the client's lifetime -------------------------------------------------

def test_the_upstream_client_is_closed_after_a_normal_response(settings, recorder):
    provider = _FakeProvider({"tok": _access(["memory:read"])})
    assert _post(_app(settings, provider), READ_BODY,
                 {"Authorization": "Bearer tok"}).status_code == 200
    assert recorder["closed"] == ["stream", "client"]


def test_the_upstream_client_is_closed_when_opening_the_stream_fails(settings, recorder):
    recorder["fail"] = True
    provider = _FakeProvider({"tok": _access(["memory:read"])})
    assert _post(_app(settings, provider), READ_BODY,
                 {"Authorization": "Bearer tok"}).status_code == 502
    assert recorder["closed"] == ["client"]


# --- header hygiene --------------------------------------------------------

def test_every_casing_of_a_client_subject_header_is_stripped(settings, recorder):
    """ASGI lowercases header names, but the proxy must not depend on that: three casings
    of the spoofed header go in, exactly one comes out and it is the one the proxy signed."""
    provider = _FakeProvider({"tok": _access(["memory:read"])})
    _post(_app(settings, provider), READ_BODY, [
        ("Authorization", "Bearer tok"),
        ("Cookie", "session=stolen"),
        ("x-ai-memory-subject", "attacker1;memory:read memory:write;1;" + "f" * 64),
        ("X-Ai-Memory-Subject", "attacker2;memory:write;2;" + "e" * 64),
        ("X-AI-MEMORY-SUBJECT", "attacker3;memory:write;3;" + "d" * 64),
    ])
    values = _subject_headers(recorder)
    assert len(values) == 1
    assert values[0].startswith("owner;memory:read;")
    assert not any("attacker" in v for v in values)

    forwarded = {k.lower() for k, _ in recorder["headers"]}
    assert "authorization" not in forwarded
    assert "cookie" not in forwarded
    assert "host" not in forwarded


# --- the wire contract with the home verifier ------------------------------

def _home_verify(secret: str, header_value: str, now: int):
    """The home server's verification rule, re-derived here from the wire format.

    Deliberately NOT `from ai_memory.mcp_server import verify_subject`: that module pulls in
    the graph client, and importing it here would quietly undo the package-isolation
    guarantee `test_mcp_front_never_imports_the_graph_client` exists to protect. Rewriting
    the rule is also the stronger check -- it fails if the proxy drifts, instead of agreeing
    with it because both sides call the same function.
    """
    if not header_value.isascii():
        return None
    parts = header_value.split(";")
    if len(parts) != 4:
        return None
    subject, scopes, ts_raw, mac = parts
    if not subject or not re.fullmatch(r"[0-9a-f]{64}", mac):
        return None
    try:
        timestamp = int(ts_raw)
    except ValueError:
        return None
    expected = hmac.new(secret.encode("utf-8"), f"{subject};{scopes};{timestamp}".encode("utf-8"),
                        hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, mac):
        return None
    if abs(now - timestamp) > 300:
        return None
    return subject, [s for s in scopes.split(" ") if s]


def test_the_forwarded_subject_header_verifies_under_the_home_rule(settings, recorder):
    provider = _FakeProvider({"tok": _access(["memory:read", "memory:write"])})
    _post(_app(settings, provider), READ_BODY, {"Authorization": "Bearer tok"})
    value = _subject_headers(recorder)[0]
    secret = ENV["AI_MEMORY_MCP_SHARED_SECRET"]

    assert _home_verify(secret, value, int(time.time())) == ("owner", ["memory:read", "memory:write"])
    assert _home_verify("the wrong secret", value, int(time.time())) is None


def test_the_signed_header_respects_the_home_timestamp_window(settings):
    from ai_memory_front.proxy import sign_subject
    secret = ENV["AI_MEMORY_MCP_SHARED_SECRET"]
    now = int(time.time())

    for offset in (-300, 0, 300):
        fresh = sign_subject(secret, "owner", "memory:read", now + offset)
        assert _home_verify(secret, fresh, now) == ("owner", ["memory:read"]), offset

    for offset in (-301, 301):
        stale = sign_subject(secret, "owner", "memory:read", now + offset)
        assert _home_verify(secret, stale, now) is None, offset


def test_a_subject_that_cannot_be_signed_is_a_clean_401_not_a_500(settings, recorder):
    """A stored subject carrying ';' would forge a field boundary in the header the home
    server splits on. `sign_subject` refuses it; the handler must turn that refusal into a
    deny rather than letting it escape as an unhandled 500."""
    from mcp.server.auth.provider import AccessToken
    bad = AccessToken(token="t", client_id="client-1", scopes=["memory:read"],
                      expires_at=4_000_000_000, resource=RESOURCE, subject="ow;ner")
    r = _post(_app(settings, _FakeProvider({"tok": bad})), READ_BODY,
              {"Authorization": "Bearer tok"})
    assert r.status_code == 401
    assert 'error="invalid_token"' in r.headers["www-authenticate"]
    assert not _forwarded(recorder)


# --- redacting log ---------------------------------------------------------

def test_redact_headers_masks_every_credential_header():
    from ai_memory_front.logging import redact_headers
    out = redact_headers({"Authorization": "Bearer abc", "Cookie": "s=1",
                          "X-AI-Memory-Subject": "owner;memory:read;1;ff",
                          "Content-Type": "application/json"})
    assert out["authorization"] == "<redacted>"
    assert out["cookie"] == "<redacted>"
    assert out["x-ai-memory-subject"] == "<redacted>"
    assert out["content-type"] == "application/json"
    assert "abc" not in json.dumps(out)


def test_access_log_records_method_path_and_status_but_no_body_or_query(caplog):
    import logging as _logging
    from ai_memory_front.logging import AccessLogMiddleware
    from starlette.responses import PlainTextResponse
    from starlette.routing import Route

    async def endpoint(request):
        return PlainTextResponse("ok", status_code=201)

    app = AccessLogMiddleware(Starlette(routes=[Route("/authorize", endpoint, methods=["GET"])]))

    async def _go():
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app),
                                      base_url="https://mcp.example.net") as c:
            return await c.get("/authorize?state_key=SUPERSECRET&x=1")

    with caplog.at_level(_logging.INFO, logger="ai_memory_front.access"):
        assert anyio.run(_go).status_code == 201
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "GET /authorize" in text and "201" in text
    assert "SUPERSECRET" not in text


def test_access_log_leaks_none_of_the_sensitive_values_from_a_single_request(caplog):
    """One request carrying every value that must never reach a log line at once: the
    bearer token, the signed subject header (an HMAC over the shared secret), the
    passphrase and the shared secret in the POST body, a state_key and an authorization
    code in the query string. Grep the emitted line for each -- none may appear."""
    import logging as _logging
    from ai_memory_front.logging import AccessLogMiddleware
    from starlette.responses import PlainTextResponse
    from starlette.routing import Route

    BEARER_TOKEN = "sekret-bearer-tok-9f8e"
    SUBJECT_HEADER = "owner;memory:read memory:write;1700000000;" + "ab" * 32
    PASSPHRASE = "correct horse battery staple"
    SHARED_SECRET = "s3cret-shared-with-home"
    STATE_KEY = "STATE-KEY-DO-NOT-LOG"
    AUTH_CODE = "AUTHCODE-DO-NOT-LOG"

    async def endpoint(request):
        await request.body()  # drain, but the middleware must never read or log it
        return PlainTextResponse("ok", status_code=200)

    app = AccessLogMiddleware(Starlette(routes=[Route("/consent", endpoint, methods=["POST"])]))

    async def _go():
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app),
                                      base_url="https://mcp.example.net") as c:
            return await c.post(
                f"/consent?state_key={STATE_KEY}&code={AUTH_CODE}",
                headers={"Authorization": f"Bearer {BEARER_TOKEN}",
                         "Cookie": "session=alsosecret",
                         "X-AI-Memory-Subject": SUBJECT_HEADER},
                content=json.dumps({"passphrase": PASSPHRASE,
                                    "shared_secret": SHARED_SECRET}).encode(),
            )

    with caplog.at_level(_logging.INFO, logger="ai_memory_front.access"):
        assert anyio.run(_go).status_code == 200
    text = "\n".join(r.getMessage() for r in caplog.records)

    assert "POST /consent" in text and " 200 " in text
    for secret in (BEARER_TOKEN, SUBJECT_HEADER, PASSPHRASE, SHARED_SECRET,
                   STATE_KEY, AUTH_CODE, "alsosecret"):
        assert secret not in text


# --- deployment artifacts --------------------------------------------------
#
# Fix round 1 (task-10-review.md Ruling 11): the brief's own substring assertions over the
# config files left 18 of 22 mutations undetected, including a unit that runs as root, an
# app bound to 0.0.0.0, and a Caddyfile with its entire path allowlist deleted. These
# replacements assert on parsed structure (configparser for the unit; targeted regexes for
# the Caddyfile's actual blocks, not "is this word anywhere in the file") and on the probe's
# real request shape (method, headers, JSON-RPC body) and real behaviour (main()'s exit code
# and stdout), driven only through the stub transport -- never a socket.

import configparser
from pathlib import Path

EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "mcp-front"


def _load_probe_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("front_probe", EXAMPLES / "probe.py")
    probe_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe_mod)
    return probe_mod


def _load_refresh_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "front_refresh", EXAMPLES / "refresh_probe_token.py")
    refresh_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(refresh_mod)
    return refresh_mod


def test_caddyfile_allowlist_actually_gates_the_proxy_and_falls_through_to_404():
    text = (EXAMPLES / "Caddyfile").read_text(encoding="utf-8")

    allowed = re.search(r"@allowed\s+path\s+(.+)", text)
    assert allowed, "no @allowed path matcher"
    assert set(allowed.group(1).split()) == {
        "/mcp", "/.well-known/*", "/authorize", "/token", "/register", "/consent",
    }

    # the matcher must actually gate the block that proxies -- not just exist unused
    # elsewhere in the file (this is what M4 -- "handle @allowed {" -> "handle {" -- broke)
    gated = re.search(r"handle @allowed \{[^}]*reverse_proxy 127\.0\.0\.1:8080", text, re.S)
    assert gated, "reverse_proxy is not inside a handle @allowed { ... } block"

    # the catch-all must be a *separate* block whose only handler is respond 404 (M8: fail
    # open by turning this into a reverse_proxy)
    fallback = re.search(r"\n\thandle \{\s*\n\s*respond 404\s*\n\s*\}", text)
    assert fallback, "no distinct catch-all handle { respond 404 }"

    # HSTS must actually be enabled, not merely mentioned -- a bare substring check passes
    # "max-age=0" (M6), which disables HSTS while leaving the header name in place
    hsts = re.search(r'Strict-Transport-Security\s+"max-age=(\d+)', text)
    assert hsts, "no Strict-Transport-Security max-age directive"
    assert int(hsts.group(1)) > 0, "HSTS max-age is not positive"


def test_caddyfile_upstream_port_matches_the_units_bind_port():
    caddy_text = (EXAMPLES / "Caddyfile").read_text(encoding="utf-8")
    unit_text = (EXAMPLES / "ai-memory-mcp-front.service").read_text(encoding="utf-8")

    caddy_port = re.search(r"reverse_proxy 127\.0\.0\.1:(\d+)", caddy_text)
    unit_port = re.search(r"--port (\d+)", unit_text)
    assert caddy_port and unit_port
    assert caddy_port.group(1) == unit_port.group(1), (
        "Caddy proxies to a different port than the app actually binds"
    )


def test_caddyfile_hides_the_upstream_server_header_after_the_proxy_runs():
    text = (EXAMPLES / "Caddyfile").read_text(encoding="utf-8")
    header_block = re.search(r"header \{(.*?)\n\t\}", text, re.S)
    assert header_block, "no header {} block"
    # -Server alone is undone by reverse_proxy copying the upstream response headers back
    # in afterwards; `defer` re-runs the block after the proxy so it actually sticks. Check
    # actual directive lines, not the block's prose -- a comment can mention "defer" too.
    directives = [ln.strip() for ln in header_block.group(1).splitlines()
                  if ln.strip() and not ln.strip().startswith("#")]
    assert "-Server" in directives
    assert "defer" in directives


def test_caddyfile_logs_to_journald_only_and_drops_the_credential_bearing_fields():
    text = (EXAMPLES / "Caddyfile").read_text(encoding="utf-8")
    # journald is the sole retention mechanism (Ruling 10); a file output with
    # roll_size/roll_keep_for never actually rolls for a single-operator front door, so
    # that config must be gone, not just present alongside the real mechanism.
    assert "output stderr" in text
    assert "roll_keep_for" not in text
    assert "roll_size" not in text
    assert "output file" not in text
    # request_header { delete ... } is not Caddy v2 syntax -- see Ruling 10/B1 -- and must
    # not be reintroduced; the fields below are what actually keeps the OAuth state_key and
    # authorization code (carried in the request URI and a redirect's Location header) off
    # this stream.
    assert "request_header" not in text
    for field in ("request>uri delete", "request>headers delete", "resp_headers delete"):
        assert field in text, field


def test_systemd_unit_runs_as_a_dedicated_non_root_user_bound_to_loopback():
    text = (EXAMPLES / "ai-memory-mcp-front.service").read_text(encoding="utf-8")
    cp = configparser.ConfigParser(strict=False, interpolation=None)
    cp.read_string(text)
    service = cp["Service"]

    assert service["User"] and service["User"] != "root"
    assert service["Group"] and service["Group"] != "root"
    assert service["Restart"] == "on-failure"
    assert service["EnvironmentFile"] == "/etc/ai-memory/mcp.env"

    exec_start = service["ExecStart"]
    assert "ai-memory-mcp-front" in exec_start
    assert "--host 127.0.0.1" in exec_start
    assert "0.0.0.0" not in exec_start


def test_systemd_unit_is_hardened_and_logs_to_the_named_journal_namespace():
    text = (EXAMPLES / "ai-memory-mcp-front.service").read_text(encoding="utf-8")
    cp = configparser.ConfigParser(strict=False, interpolation=None)
    cp.read_string(text)
    service = cp["Service"]

    for key in ("NoNewPrivileges", "PrivateTmp", "ProtectHome"):
        assert service[key] == "yes"
    assert service["ProtectSystem"] == "strict"
    assert service["LogNamespace"] == "ai-memory-mcp-front"


def test_readme_documents_the_restricted_authorized_keys_line():
    text = (EXAMPLES / "README.md").read_text(encoding="utf-8")
    assert 'restrict,port-forwarding,permitlisten="127.0.0.1:8765"' in text
    assert "GatewayPorts no" in text
    # every occurrence, not just the sshd_config one -- a prose-only regression
    # ("GatewayPorts no" -> "yes" in running text) must fail this too
    occurrences = re.findall(r"GatewayPorts \w+", text)
    assert occurrences and all(o == "GatewayPorts no" for o in occurrences)


def test_readme_documents_the_journald_retention_settings_and_why_each_is_needed():
    text = (EXAMPLES / "README.md").read_text(encoding="utf-8")
    # all three settings must be in the actual copy-pasteable drop-in, not merely
    # mentioned in the prose that explains them -- a prose sentence surviving alone
    # would leave an operator with an incomplete drop-in and no test complaining
    conf_block = re.search(r"\[Journal\](.*?)EOF", text, re.S)
    assert conf_block, "no [Journal] retention drop-in heredoc found"
    for setting in ("Storage=persistent", "MaxFileSec=1day", "MaxRetentionSec=14day"):
        assert setting in conf_block.group(1), setting
    assert "journald@ai-memory-mcp-front.conf.d" in text
    # the Caddyfile itself must carry none of the rejected file-rotation config -- the
    # README may still explain, in prose, why it was rejected
    caddy_text = (EXAMPLES / "Caddyfile").read_text(encoding="utf-8")
    assert "roll_keep_for" not in caddy_text and "roll_size" not in caddy_text


def test_readme_carries_the_load_bearing_operator_warnings():
    """Five README requirements the round-1 review found had no test at all (M15, EX4,
    EX5, EX8, EX10): each of these could be deleted with nothing noticing. Ruling 11
    objects to a substring assertion as the ONLY cover for configuration semantics, not
    to a substring test over prose -- these are prose, and load-bearing.

    Round-2 re-review (Rulings for round 3): the first version of two of these checks
    (M15, EX8) asserted a phrase *adjacent to* the requirement rather than its operative
    content -- the reserved-path LIST was unasserted (only the framing sentence was), and
    the systemctl-edit-caddy step's actual `LogNamespace=` payload was unasserted (only the
    command line was, and "systemctl edit caddy" alone is also satisfied by §7's unrelated
    cross-reference to it). Both are fixed below by asserting the operative value, scoped
    to the specific block it must appear in -- not just "somewhere in the file"."""
    text = (EXAMPLES / "README.md").read_text(encoding="utf-8")

    # Ruling 8 (M15): every reserved path in the operator note's own enumeration, not just
    # the sentence that frames it -- this is the list that was verified line-by-line
    # against the registered route table, and it is the note's entire operative content.
    ruling8_note = re.search(
        r"\*\*`AI_MEMORY_MCP_PUBLIC_URL`'s path must not collide.*?not `404`\.\n",
        text, re.S)
    assert ruling8_note, "no Ruling-8 reserved-path collision note found"
    note_body = ruling8_note.group(0)
    assert "shadow the proxy" in note_body
    for path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-authorization-server",
                 "/authorize", "/register", "/token", "/consent"):
        assert path in note_body, path

    # Ruling 12: validating the Caddyfile before the first start is a required deploy step,
    # not an optional one (EX4, EX5). The file HAS since been machine-validated (Caddy
    # v2.11.4 -> "Valid configuration"), so the old "has NOT been run through caddy
    # validate" caveat was removed as false. The requirement it protected is unchanged and
    # still asserted here, along with the version the new claim rests on -- a validation
    # claim with no version is unfalsifiable a year from now.
    assert "sudo caddy validate --config /etc/caddy/Caddyfile" in text
    assert "machine-validated" in text
    assert "v2.11.4" in text

    # Ruling 10 (EX8): the Caddy journald step's actual LogNamespace payload, scoped to
    # that one step's own block so the check cannot be satisfied by §7's separate prose
    # mention of "LogNamespace=". The step is no longer `systemctl edit caddy`: the Debian
    # package starts Caddy in its own postinst, so editing after install races an event
    # that has already happened. It is now a drop-in written BEFORE the package install,
    # which a unit picks up when first loaded. Assert the new step's operative content.
    drop_in_step = re.search(
        r"sudo mkdir -p /etc/systemd/system/caddy\.service\.d.*?\n\n", text, re.S)
    assert drop_in_step, "no Caddy LogNamespace drop-in step found"
    step = drop_in_step.group(0)
    assert "[Service]" in step
    assert "LogNamespace=ai-memory-mcp-front" in step
    assert "/etc/systemd/system/caddy.service.d/override.conf" in step
    # and the ordering itself is the load-bearing part -- it must be stated, not implied
    assert "before installing Caddy" in text.lower() or "BEFORE Caddy is installed" in text

    # the XFF/source-IP warning: the property that makes "Caddy is the sole ingress" true
    # is that nothing else can reach the app's loopback port (EX10)
    assert "Caddy is the sole ingress to the app's loopback port" in text


def test_readme_ssh_match_block_scopes_the_tunnel_accounts_forwarding():
    """S8a/S8b/S8c: nothing protected the Match User block, and mutating PermitListen to
    0.0.0.0:8765 -- turning a loopback-only reverse bind into a world-exposed one -- passed
    the suite. Assert the block's actual directive values, not just its presence."""
    text = (EXAMPLES / "README.md").read_text(encoding="utf-8")
    match_block = re.search(r"Match User ai-memory-tunnel\n(.*?)\n```", text, re.S)
    assert match_block, "no Match User ai-memory-tunnel sshd block"
    body = match_block.group(1)
    assert "AllowTcpForwarding remote" in body
    # S8b: this is the one that matters -- loopback-only vs. world-exposed
    assert "PermitListen 127.0.0.1:8765" in body
    assert "0.0.0.0" not in body
    assert "AllowAgentForwarding no" in body
    assert "AllowStreamLocalForwarding no" in body
    assert "PermitTTY no" in body


def test_readme_admits_the_edge_404_logging_tradeoff():
    """R13a: nothing protected Ruling 13's required admission that request>uri deletion
    means an edge-404'd request's path is recorded nowhere. Assert the paragraph's actual
    claims, not just that some prose exists near it."""
    text = (EXAMPLES / "README.md").read_text(encoding="utf-8")
    tradeoff = re.search(
        r"\*\*This has a real cost, taken deliberately\.\*\*.*?\nwin\.\n", text, re.S)
    assert tradeoff, "no §7 edge-404 tradeoff admission found"
    body = tradeoff.group(0)
    assert "not the path that was probed" in body
    assert "fails open the moment" in body
    assert "denylist shape Task 8" in body


def test_readme_calls_the_stats_leg_the_full_chain_check_not_write_through():
    """m1r: the wording fix (write-through -> full-chain) had no test protecting it."""
    text = (EXAMPLES / "README.md").read_text(encoding="utf-8")
    assert "the full-chain check" in text
    assert "write-through" not in text


def test_readme_cron_wires_up_both_the_refresh_and_the_probe():
    """S3f: the refresh cron line was unprotected -- deleting it (leaving only the probe
    line) passed the suite, silently breaking the mechanism §6 claims makes the quiet-cron
    property true."""
    text = (EXAMPLES / "README.md").read_text(encoding="utf-8")
    cron_block = re.search(r"```cron\n(.*?)```", text, re.S)
    assert cron_block, "no cron block"
    body = cron_block.group(1)
    assert "refresh_probe_token.py" in body and "--credentials-file" in body
    assert "probe.py" in body and "--token-file" in body


def test_readme_refresh_cron_interval_is_shorter_than_the_access_token_ttl():
    """S3fv3: the refresh line's script name and flags were asserted, but not its
    *interval* -- a weekly schedule with an 8-hour access token would still pass, and it
    is the schedule, not the presence of the line, that makes §6's quiet-cron claim true."""
    from ai_memory_front.store import ACCESS_TTL_S

    text = (EXAMPLES / "README.md").read_text(encoding="utf-8")
    cron_block = re.search(r"```cron\n(.*?)```", text, re.S)
    assert cron_block
    refresh_line = next(ln for ln in cron_block.group(1).splitlines()
                        if "refresh_probe_token.py" in ln)
    minute, hour, day, month, weekday = refresh_line.split()[:5]
    # every-N-hours only -- a restricted day/month/weekday would multiply the real
    # interval past what the hour field alone says
    assert (day, month, weekday) == ("*", "*", "*"), refresh_line
    hour_match = re.fullmatch(r"\*/(\d+)", hour)
    assert hour_match, f"refresh cron hour field {hour!r} is not a plain */N schedule"
    assert int(hour_match.group(1)) * 3600 < ACCESS_TTL_S


def test_readme_token_rotation_warns_it_destroys_the_probe_credential():
    """NEW4v: round 3's fix for NEW-4 (rotating tokens via §8 silently breaks the §6
    refresh job) had no test -- disclosed honestly in the report, closed here."""
    text = (EXAMPLES / "README.md").read_text(encoding="utf-8")
    tokens_bullet = re.search(r"- \*\*Tokens:\*\*.*?(?=\n- \*\*|\Z)", text, re.S)
    assert tokens_bullet, "no Tokens rotation bullet in §8"
    body = tokens_bullet.group(0)
    assert "This also destroys the §6 probe credential" in body
    assert "Re-run §6's one-time bootstrap" in body


def test_readme_bootstrap_creates_the_ai_memory_directory_first():
    """NEW6v: round 3's fix for NEW-6 (~/.ai-memory assumed to exist) had no test."""
    text = (EXAMPLES / "README.md").read_text(encoding="utf-8")
    block = re.search(r"### One-time: mint a probe credential\n\n.*?\n```bash\n(.*?)\n```",
                      text, re.S)
    assert block, "no bootstrap block"
    lines = [ln for ln in block.group(1).splitlines() if ln.strip()]
    assert lines[0] == "mkdir -p ~/.ai-memory", (
        "the bootstrap block's first command is not mkdir -p ~/.ai-memory")


def test_readme_bootstrap_issues_real_oauth_requests_not_prose():
    """NEW7v: round 3's fix for NEW-7 (the bootstrap was a paragraph with no commands) had
    no test. Assert the operative protocol values that distinguish a runnable procedure
    from a description of one -- the two POSTs and the PKCE/grant parameters, not just
    that *some* commands exist in the block."""
    text = (EXAMPLES / "README.md").read_text(encoding="utf-8")
    block = re.search(r"### One-time: mint a probe credential\n\n.*?\n```bash\n(.*?)\n```",
                      text, re.S)
    assert block, "no bootstrap block"
    body = block.group(1)
    assert "curl -s -X POST https://mcp.example.net/register" in body
    assert "curl -s -X POST https://mcp.example.net/token" in body
    assert "code_challenge_method=S256" in body
    assert "grant_type=authorization_code" in body
    assert "code_verifier=" in body

    # round 4 (NEW-8): both fixes that make the block actually runnable, unprotected
    # until now. Reverting the https fix gives a clean 400 invalid_redirect_uri; unexporting
    # TOKENS gives a KeyError (exit 1); unexporting CLIENT_ID exits 0 and silently leaves a
    # 0-byte probe-credentials.json -- the loudest reason this needs an assertion, not a
    # reader's attention.
    assert "http://localhost:8912" not in body
    assert "export CLIENT_ID=" in body
    assert "export TOKENS=" in body


def test_probe_reports_both_checks_and_drives_the_real_request_shape(monkeypatch):
    probe_mod = _load_probe_module()

    class _Resp:
        def __init__(self, status_code, payload, content_type="application/json", text=""):
            self.status_code, self._payload = status_code, payload
            # a real httpx response always carries these; omitting them let the probe's
            # SSE-parsing bug pass the suite for its whole life
            self.headers = {"content-type": content_type}
            self.text = text
        def json(self): return self._payload

    calls = []

    class _Client:
        def __init__(self, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def get(self, url, **kw):
            calls.append(("GET", url, kw))
            return _Resp(200, {"resource": "https://mcp.example.net/mcp"})
        def post(self, url, **kw):
            calls.append(("POST", url, kw))
            return _Resp(200, {"jsonrpc": "2.0", "id": 1, "result": {"content": []}})

    monkeypatch.setattr(probe_mod.httpx2, "Client", _Client)
    out = probe_mod.probe("https://mcp.example.net", "tok")
    assert out["prm"] == "ok" and out["stats"] == "ok"

    gets = [c for c in calls if c[0] == "GET"]
    posts = [c for c in calls if c[0] == "POST"]
    assert len(gets) == 1 and gets[0][1].endswith("/.well-known/oauth-protected-resource/mcp")
    # the stats leg must be a real POST tool call, not a GET (M18), naming the `stats` tool
    # (M19), carrying the bearer token (M21) -- a substring check on the URL alone missed
    # all three
    assert len(posts) == 1 and posts[0][1].endswith("/mcp")
    post_kwargs = posts[0][2]
    assert post_kwargs["headers"]["Authorization"] == "Bearer tok"
    assert post_kwargs["json"]["params"]["name"] == "stats"


def test_probe_stats_leg_parses_an_event_stream_response(monkeypatch):
    """The MCP streamable-HTTP transport answers tools/call with `content-type:
    text/event-stream`, not a JSON body -- which is why probe.py sends
    `Accept: application/json, text/event-stream`. It nevertheless called response.json()
    on the result, so the stats leg raised JSONDecodeError against a completely healthy
    deployment and the hourly probe would have gone red every hour. No double in this file
    carried a content-type, so nothing here could see it.
    """
    probe_mod = _load_probe_module()

    sse = ('event: message\n'
           'data: {"jsonrpc": "2.0", "id": 1, "result": {"content": []}}\n\n')

    class _Resp:
        def __init__(self, status_code, payload, content_type="application/json", text=""):
            self.status_code, self._payload = status_code, payload
            self.headers = {"content-type": content_type}
            self.text = text
        def json(self):
            if "text/event-stream" in self.headers["content-type"]:
                raise ValueError("not JSON")   # what httpx really does here
            return self._payload

    class _Client:
        def __init__(self, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def get(self, url, **kw):
            return _Resp(200, {"resource": "https://mcp.example.net/mcp"})
        def post(self, url, **kw):
            return _Resp(200, None, content_type="text/event-stream", text=sse)

    monkeypatch.setattr(probe_mod.httpx2, "Client", _Client)
    out = probe_mod.probe("https://mcp.example.net", "tok")
    assert out["stats"] == "ok", out["stats"]


def test_probe_stats_leg_rejects_an_event_stream_carrying_a_jsonrpc_error(monkeypatch):
    """The SSE path must not become a way to report a failed tool call as healthy: an
    error frame still has to fail the probe."""
    probe_mod = _load_probe_module()

    sse = ('event: message\n'
           'data: {"jsonrpc": "2.0", "id": 1, "error": {"code": -32603, "message": "boom"}}\n\n')

    class _Resp:
        def __init__(self, status_code, payload, content_type="application/json", text=""):
            self.status_code, self._payload = status_code, payload
            self.headers = {"content-type": content_type}
            self.text = text
        def json(self): return self._payload

    class _Client:
        def __init__(self, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def get(self, url, **kw):
            return _Resp(200, {"resource": "https://mcp.example.net/mcp"})
        def post(self, url, **kw):
            return _Resp(200, None, content_type="text/event-stream", text=sse)

    monkeypatch.setattr(probe_mod.httpx2, "Client", _Client)
    out = probe_mod.probe("https://mcp.example.net", "tok")
    assert out["stats"].startswith("err:"), out["stats"]
    assert "boom" in out["stats"]


def test_probe_stats_leg_fails_on_a_non_200_status(monkeypatch):
    probe_mod = _load_probe_module()

    class _Resp:
        def __init__(self, status_code, payload, content_type="application/json", text=""):
            self.status_code, self._payload = status_code, payload
            # a real httpx response always carries these; omitting them let the probe's
            # SSE-parsing bug pass the suite for its whole life
            self.headers = {"content-type": content_type}
            self.text = text
        def json(self): return self._payload

    class _Client:
        def __init__(self, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def get(self, url, **kw):
            return _Resp(200, {"resource": "https://mcp.example.net/mcp"})
        def post(self, url, **kw):
            return _Resp(502, {"jsonrpc": "2.0", "id": 1,
                               "error": {"code": -32001, "message": "memory server unreachable"}})

    monkeypatch.setattr(probe_mod.httpx2, "Client", _Client)
    out = probe_mod.probe("https://mcp.example.net", "tok")
    assert out["prm"] == "ok"
    assert out["stats"].startswith("err:") and "502" in out["stats"]


def test_probe_stats_leg_fails_on_a_jsonrpc_error_even_with_http_200(monkeypatch):
    """A stateless MCP server answers a failed tool call (e.g. Neo4j down at home) with
    HTTP 200 and a JSON-RPC error, not a non-200 status. Status alone is not success."""
    probe_mod = _load_probe_module()

    class _Resp:
        def __init__(self, status_code, payload, content_type="application/json", text=""):
            self.status_code, self._payload = status_code, payload
            # a real httpx response always carries these; omitting them let the probe's
            # SSE-parsing bug pass the suite for its whole life
            self.headers = {"content-type": content_type}
            self.text = text
        def json(self): return self._payload

    class _Client:
        def __init__(self, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def get(self, url, **kw):
            return _Resp(200, {"resource": "https://mcp.example.net/mcp"})
        def post(self, url, **kw):
            return _Resp(200, {"jsonrpc": "2.0", "id": 1,
                               "error": {"code": -32000, "message": "neo4j unreachable"}})

    monkeypatch.setattr(probe_mod.httpx2, "Client", _Client)
    out = probe_mod.probe("https://mcp.example.net", "tok")
    assert out["prm"] == "ok"
    assert out["stats"].startswith("err:")


def test_probe_reports_a_failure_without_raising(monkeypatch):
    probe_mod = _load_probe_module()

    class _Client:
        def __init__(self, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def get(self, url, **kw): raise OSError("dns")
        def post(self, url, **kw): raise OSError("dns")

    monkeypatch.setattr(probe_mod.httpx2, "Client", _Client)
    out = probe_mod.probe("https://mcp.example.net", "tok")
    assert out["prm"].startswith("err:") and out["stats"].startswith("err:")


def test_main_is_quiet_on_success_and_prints_and_returns_1_on_failure(monkeypatch, tmp_path, capsys):
    probe_mod = _load_probe_module()
    token_file = tmp_path / "token"
    token_file.write_text("tok", encoding="utf-8")
    argv = ["--base-url", "https://mcp.example.net", "--token-file", str(token_file)]

    monkeypatch.setattr(probe_mod, "probe", lambda base_url, token, **kw: (
        {"prm": "ok", "stats": "ok", "latency_ms": {"prm": 1.0, "stats": 1.0}}))
    assert probe_mod.main(argv) == 0
    assert capsys.readouterr().out == ""

    monkeypatch.setattr(probe_mod, "probe", lambda base_url, token, **kw: (
        {"prm": "ok", "stats": "err: RuntimeError: HTTP 502",
         "latency_ms": {"prm": 1.0, "stats": 1.0}}))
    assert probe_mod.main(argv) == 1
    assert "err: RuntimeError: HTTP 502" in capsys.readouterr().out


def test_probe_prm_leg_fails_on_a_non_200_status(monkeypatch):
    """M20b: only _stats's status check was tested; _prm's was not."""
    probe_mod = _load_probe_module()

    class _Resp:
        def __init__(self, status_code, payload, content_type="application/json", text=""):
            self.status_code, self._payload = status_code, payload
            # a real httpx response always carries these; omitting them let the probe's
            # SSE-parsing bug pass the suite for its whole life
            self.headers = {"content-type": content_type}
            self.text = text
        def json(self): return self._payload

    class _Client:
        def __init__(self, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def get(self, url, **kw):
            return _Resp(503, {"resource": "https://mcp.example.net/mcp"})
        def post(self, url, **kw):
            return _Resp(200, {"jsonrpc": "2.0", "id": 1, "result": {"content": []}})

    monkeypatch.setattr(probe_mod.httpx2, "Client", _Client)
    out = probe_mod.probe("https://mcp.example.net", "tok")
    assert out["prm"].startswith("err:") and "503" in out["prm"]


def test_probe_prm_leg_fails_when_the_resource_field_is_missing(monkeypatch):
    """EX1: a 200 with no "resource" key must not be treated as successful discovery."""
    probe_mod = _load_probe_module()

    class _Resp:
        def __init__(self, status_code, payload, content_type="application/json", text=""):
            self.status_code, self._payload = status_code, payload
            # a real httpx response always carries these; omitting them let the probe's
            # SSE-parsing bug pass the suite for its whole life
            self.headers = {"content-type": content_type}
            self.text = text
        def json(self): return self._payload

    class _Client:
        def __init__(self, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def get(self, url, **kw):
            return _Resp(200, {})
        def post(self, url, **kw):
            return _Resp(200, {"jsonrpc": "2.0", "id": 1, "result": {"content": []}})

    monkeypatch.setattr(probe_mod.httpx2, "Client", _Client)
    out = probe_mod.probe("https://mcp.example.net", "tok")
    assert out["prm"].startswith("err:")


def test_probe_stats_leg_requires_a_token_and_never_calls_out_without_one(monkeypatch):
    """EX2: _stats's `if not token` guard must actually stop the request, not just exist
    dead in the source -- assert no POST is issued at all when the guard is removed."""
    probe_mod = _load_probe_module()

    class _Resp:
        def __init__(self, status_code, payload, content_type="application/json", text=""):
            self.status_code, self._payload = status_code, payload
            # a real httpx response always carries these; omitting them let the probe's
            # SSE-parsing bug pass the suite for its whole life
            self.headers = {"content-type": content_type}
            self.text = text
        def json(self): return self._payload

    calls = []

    class _Client:
        def __init__(self, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def get(self, url, **kw):
            return _Resp(200, {"resource": "https://mcp.example.net/mcp"})
        def post(self, url, **kw):
            calls.append(url)
            return _Resp(200, {"jsonrpc": "2.0", "id": 1, "result": {"content": []}})

    monkeypatch.setattr(probe_mod.httpx2, "Client", _Client)
    out = probe_mod.probe("https://mcp.example.net", None)
    assert out["stats"].startswith("err:")
    assert calls == [], "the stats leg made a request with no token"


def test_refresh_probe_token_rotates_and_persists_credentials(monkeypatch, tmp_path):
    refresh_mod = _load_refresh_module()

    creds_path = tmp_path / "creds.json"
    creds_path.write_text(json.dumps({
        "client_id": "client-1", "client_secret": None,
        "refresh_token": "old-rt", "resource": "https://mcp.example.net/mcp",
    }), encoding="utf-8")
    token_path = tmp_path / "probe-token"
    token_path.write_text("stale-access", encoding="utf-8")

    class _Resp:
        def __init__(self, status_code, payload, content_type="application/json", text=""):
            self.status_code, self._payload = status_code, payload
            # a real httpx response always carries these; omitting them let the probe's
            # SSE-parsing bug pass the suite for its whole life
            self.headers = {"content-type": content_type}
            self.text = text
        def json(self): return self._payload

    calls = []

    class _Client:
        def __init__(self, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def post(self, url, **kw):
            calls.append((url, kw))
            return _Resp(200, {"access_token": "new-access", "refresh_token": "new-rt",
                               "token_type": "bearer", "expires_in": 28800})

    monkeypatch.setattr(refresh_mod.httpx2, "Client", _Client)
    rc = refresh_mod.main(["--base-url", "https://mcp.example.net",
                           "--credentials-file", str(creds_path),
                           "--token-file", str(token_path)])
    assert rc == 0
    assert token_path.read_text(encoding="utf-8") == "new-access"

    # NEW-5: a bearer access token must not be left at the process umask (0644 on most
    # systems) -- both files the script writes must end up mode 600, regardless of the
    # mode either file had (or didn't have) before this run.
    import stat
    assert stat.S_IMODE(token_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(creds_path.stat().st_mode) == 0o600

    new_creds = json.loads(creds_path.read_text(encoding="utf-8"))
    assert new_creds["refresh_token"] == "new-rt"
    assert new_creds["client_id"] == "client-1"

    assert len(calls) == 1 and calls[0][0].endswith("/token")
    data = calls[0][1]["data"]
    assert data["grant_type"] == "refresh_token"
    assert data["refresh_token"] == "old-rt"
    assert data["resource"] == "https://mcp.example.net/mcp"
    assert data["client_id"] == "client-1"
    assert "client_secret" not in data


def test_refresh_probe_token_includes_the_client_secret_when_present(monkeypatch, tmp_path):
    refresh_mod = _load_refresh_module()

    creds_path = tmp_path / "creds.json"
    creds_path.write_text(json.dumps({
        "client_id": "client-1", "client_secret": "shh",
        "refresh_token": "old-rt", "resource": "https://mcp.example.net/mcp",
    }), encoding="utf-8")
    token_path = tmp_path / "probe-token"
    token_path.write_text("stale-access", encoding="utf-8")

    class _Resp:
        def __init__(self, status_code, payload, content_type="application/json", text=""):
            self.status_code, self._payload = status_code, payload
            # a real httpx response always carries these; omitting them let the probe's
            # SSE-parsing bug pass the suite for its whole life
            self.headers = {"content-type": content_type}
            self.text = text
        def json(self): return self._payload

    calls = []

    class _Client:
        def __init__(self, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def post(self, url, **kw):
            calls.append(kw)
            return _Resp(200, {"access_token": "new-access", "refresh_token": "new-rt"})

    monkeypatch.setattr(refresh_mod.httpx2, "Client", _Client)
    refresh_mod.main(["--base-url", "https://mcp.example.net",
                      "--credentials-file", str(creds_path),
                      "--token-file", str(token_path)])
    assert calls[0]["data"]["client_secret"] == "shh"


def test_refresh_probe_token_leaves_both_files_untouched_on_failure(monkeypatch, tmp_path, capsys):
    refresh_mod = _load_refresh_module()

    creds_path = tmp_path / "creds.json"
    creds_path.write_text(json.dumps({
        "client_id": "client-1", "client_secret": None,
        "refresh_token": "old-rt", "resource": "https://mcp.example.net/mcp",
    }), encoding="utf-8")
    token_path = tmp_path / "probe-token"
    token_path.write_text("stale-access", encoding="utf-8")

    class _Resp:
        def __init__(self, status_code, payload, content_type="application/json", text=""):
            self.status_code, self._payload = status_code, payload
            # a real httpx response always carries these; omitting them let the probe's
            # SSE-parsing bug pass the suite for its whole life
            self.headers = {"content-type": content_type}
            self.text = text
        def json(self): return self._payload

    class _Client:
        def __init__(self, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def post(self, url, **kw):
            return _Resp(400, {"error": "invalid_grant"})

    monkeypatch.setattr(refresh_mod.httpx2, "Client", _Client)
    rc = refresh_mod.main(["--base-url", "https://mcp.example.net",
                           "--credentials-file", str(creds_path),
                           "--token-file", str(token_path)])
    assert rc == 1
    # a failed refresh must not clobber a still-valid access token, and must not lose the
    # refresh token the server never actually consumed
    assert token_path.read_text(encoding="utf-8") == "stale-access"
    assert json.loads(creds_path.read_text(encoding="utf-8"))["refresh_token"] == "old-rt"


def test_refresh_probe_token_fails_on_a_200_with_a_malformed_payload(monkeypatch, tmp_path):
    """The same class of gap S2 closed in probe.py: an HTTP 200 alone is not success if the
    body is missing the fields the caller actually needs."""
    refresh_mod = _load_refresh_module()

    creds_path = tmp_path / "creds.json"
    creds_path.write_text(json.dumps({
        "client_id": "client-1", "client_secret": None,
        "refresh_token": "old-rt", "resource": "https://mcp.example.net/mcp",
    }), encoding="utf-8")
    token_path = tmp_path / "probe-token"
    token_path.write_text("stale-access", encoding="utf-8")

    class _Resp:
        def __init__(self, status_code, payload, content_type="application/json", text=""):
            self.status_code, self._payload = status_code, payload
            # a real httpx response always carries these; omitting them let the probe's
            # SSE-parsing bug pass the suite for its whole life
            self.headers = {"content-type": content_type}
            self.text = text
        def json(self): return self._payload

    class _Client:
        def __init__(self, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def post(self, url, **kw):
            return _Resp(200, {"token_type": "bearer"})  # no access_token, no refresh_token

    monkeypatch.setattr(refresh_mod.httpx2, "Client", _Client)
    rc = refresh_mod.main(["--base-url", "https://mcp.example.net",
                           "--credentials-file", str(creds_path),
                           "--token-file", str(token_path)])
    assert rc == 1
    assert token_path.read_text(encoding="utf-8") == "stale-access"
    assert json.loads(creds_path.read_text(encoding="utf-8"))["refresh_token"] == "old-rt"
