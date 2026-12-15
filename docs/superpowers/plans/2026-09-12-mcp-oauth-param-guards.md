# OAuth Parameter Guards Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Bound and shape-check every OAuth parameter the front door accepts before the MCP
SDK's handlers parse it, so no parameter we persist or hash is unbounded, none carries NUL or
control characters, none can arrive twice, and `grant_type` is an allowlist we own.

**Architecture:** A pure rule core in a new `ai_memory_front/params.py` (tables plus
`check_params`/`check_registration`/`check_resource`, no ASGI), and one thin ASGI wrapper
class driven by those rules, spliced per route **inside** `RequestBodyLimitMiddleware` and,
where present, inside `CORSMiddleware` — the position `_guard_token_route` already argues
for. The `/token` wrapper absorbs today's `enforce_token_resource_route`, so the route keeps
exactly one body drain and one replay. Client-dependent policy (resource equality at
`/authorize`, scope validity, redirect-URI membership) stays in `MemoryAuthProvider`.

**Tech Stack:** Python 3.12, `mcp` 2.1.1 (`mcp.server.auth.routes` path constants and the
three `*ErrorResponse` models, `mcp.server.transport_security.RequestBodyLimitMiddleware`),
Starlette (`Route`, `request_response`), stdlib `re`/`json`/`urllib.parse`. Tests: pytest +
`anyio` + `httpx2.ASGITransport`, the harness already in `tests/test_mcp_front_auth.py`.

**Spec:** `docs/superpowers/specs/2026-09-12-mcp-oauth-param-guards-design.md`
(read `docs/MCP-SECURITY.md` §3 alongside it, and `docs/MCP-INPUT-AUDIT-2026-09-10.md` for
the gap this closes).

## Global Constraints

Copied verbatim from the spec. Every task's requirements implicitly include this section.

- "**This package must never import the graph client.**" `ai_memory_front/params.py` may
  import stdlib, starlette and `mcp` only. `tests/test_mcp_front_store.py::test_mcp_front_never_imports_the_graph_client`
  enforces this in a subprocess and must stay green.
- "Each guard goes **inside** `RequestBodyLimitMiddleware` and, where present, **inside**
  CORS" — "inside the body limit, because the guard buffers a POST body to read form
  fields. Outside it, that buffer is unbounded on an unauthenticated endpoint."
- "A shape it does not recognise raises at start-up rather than guarding the wrong layer or
  nothing at all." The `/authorize` assertion "must not expect a CORS wrapper; the other two
  must."
- "No client-dependent policy." `resource` equality at `/authorize`, scope validity and
  `redirect_uri` membership stay in the provider, because the SDK's `/authorize` handler
  redirects those errors to the client's callback once `client_id` and `redirect_uri`
  resolve (`authorize.py:130-135`).
- "ASCII-only applies to OAuth **parameters**, not to registration metadata text:
  `client_name` in a DCR document is legitimately unicode and is bounded by length only."
- "The reason string names the parameter and the rule, never the value."
- "A CORS preflight (`OPTIONS`) passes straight through: it carries no parameters."
- Refusals carry `Cache-Control: no-store` and `Pragma: no-cache`, as `_TokenResourceGuard`
  does today.
- Instrument discipline: "assert the known-good control first, and confirm each new test
  fails against the unfixed code — a test that cannot fail its own mutation is testing
  nothing." Each task below therefore has an explicit mutation step.

### Measured route nesting (2026-09-12, against an assembled `build_app`)

This is the chain **as it stood before this plan was executed** — the state the tasks below
were written against. It is not the chain that exists now.

| Route | Methods | Chain, outermost → innermost |
|---|---|---|
| `/authorize` | GET, POST | `RequestBodyLimitMiddleware` → handler (**no CORS**) |
| `/token` | POST, OPTIONS | `CORSMiddleware` → `RequestBodyLimitMiddleware` → `_TokenResourceGuard` → handler |
| `/register` | POST, OPTIONS | `CORSMiddleware` → `RequestBodyLimitMiddleware` → handler |

`_TokenResourceGuard` was deleted by Task 4 (`6ecf9a2`) and its check folded into `ParamGuard`.
It is named here because it is what the pre-execution measurement found. **After execution**
(measured at `f563520`): `ParamGuard` sits inside the body limit on all three routes, and
`/authorize` reports `GET, HEAD, POST`.

The SDK path constants are `mcp.server.auth.routes.AUTHORIZATION_PATH` (`/authorize`),
`TOKEN_PATH` (`/token`), `REGISTRATION_PATH` (`/register`).

### The bounds (spec §4)

| Parameter | Rule |
|---|---|
| any watched parameter | present at most once |
| `client_id`, `redirect_uri`, `resource` | ≤ 1024 chars |
| `state`, `refresh_token` | ≤ 512 chars |
| `scope`, `code` | ≤ 256 chars |
| `code_challenge`, `code_verifier` | 43–128 chars, `[A-Za-z0-9._~-]` only (RFC 7636 §4.1) |
| all of the above | ASCII only, no C0/C1 control characters |
| `/token` `grant_type` | one of `authorization_code`, `refresh_token` |
| `/token`, `/register` body | ≤ 16 KiB (down from the SDK's 4 MiB default) |
| `/register` `client_name`, `scope` | ≤ 256 chars; `software_id` ≤ 128; `software_version` ≤ 64; `client_uri`/`logo_uri`/`tos_uri`/`policy_uri`/`jwks_uri` ≤ 1024 |
| `/register` `redirect_uris`, `contacts` | ≤ 10 entries |

---

## File Structure

| File | Responsibility |
|---|---|
| `ai_memory_front/params.py` | the pure rule core, the `ParamGuard` ASGI wrapper, `install_param_guards` (create) |
| `ai_memory_front/__init__.py` | call `install_param_guards` in `build_app`; drop `_guard_token_route` once `/token` is covered; narrow both body limits (modify: lines 29, 39-69, 94) |
| `ai_memory_front/metadata.py` | keep `_drain_body` (imported by `params.py`); delete `enforce_token_resource_route` and `_TokenResourceGuard` in Task 4 (modify: lines 87-183) |
| `tests/test_mcp_front_params.py` | unit tests over the pure rules — no fixtures needed (create) |
| `tests/test_mcp_front_auth.py` | route-level ASGI tests; migrate the five `enforce_token_resource_route` tests (modify: lines 1161-1215, append at end) |
| `docs/MCP-OAUTH-AUDIT-2026-09-12.md` | findings plus the instrument that produced them (create, Task 6) |

Route-level tests go in `test_mcp_front_auth.py` rather than the new file because the
`settings`/`store`/`provider`/`app` fixtures, `_client`, `_get`, `_post_token` and
`_full_flow` already live there; duplicating them would be the only reason to move.

---

### Task 1: The pure rule core

**Files:**
- Create: `ai_memory_front/params.py`
- Test: `tests/test_mcp_front_params.py`

**Interfaces:**
- Consumes: nothing.
- Produces:
  - `check_params(kind: str, items: list[tuple[str, str]]) -> str | None` — `kind` is
    `"authorize"` or `"token"`; `items` is every `(name, value)` pair as received,
    duplicates included; returns a reason or `None`.
  - `check_registration(doc: dict) -> str | None`
  - `check_resource(value: str | None, canonical: str) -> str | None`
  - `MAX_BODY_BYTES = 16 * 1024`

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_mcp_front_params.py
"""Bounds and shape rules for OAuth parameters (pure; no ASGI, no network)."""
from __future__ import annotations

import pytest

RESOURCE = "https://mcp.example.net/mcp"
VALID_CHALLENGE = "a" * 43


def _authorize(**over):
    items = {"response_type": "code", "client_id": "https://claude.ai/c.json",
             "redirect_uri": "https://claude.ai/cb", "code_challenge": VALID_CHALLENGE,
             "code_challenge_method": "S256", "state": "s", "scope": "memory:read",
             "resource": RESOURCE}
    items.update(over)
    return list(items.items())


def test_a_legitimate_authorize_request_passes():
    from ai_memory_front.params import check_params
    assert check_params("authorize", _authorize()) is None


def test_a_legitimate_token_request_passes():
    from ai_memory_front.params import check_params
    assert check_params("token", [("grant_type", "authorization_code"), ("code", "c" * 43),
                                  ("client_id", "client-1"), ("code_verifier", "v" * 43),
                                  ("resource", RESOURCE)]) is None


@pytest.mark.parametrize("name,length", [("client_id", 1025), ("redirect_uri", 1025),
                                         ("resource", 1025), ("state", 513), ("scope", 257)])
def test_an_overlong_parameter_is_refused(name, length):
    from ai_memory_front.params import check_params
    reason = check_params("authorize", _authorize(**{name: "x" * length}))
    assert reason is not None and name in reason


@pytest.mark.parametrize("name,length", [("client_id", 1024), ("state", 512), ("scope", 256)])
def test_a_parameter_exactly_at_the_cap_passes(name, length):
    from ai_memory_front.params import check_params
    assert check_params("authorize", _authorize(**{name: "x" * length})) is None


def test_a_duplicated_parameter_is_refused():
    from ai_memory_front.params import check_params
    items = _authorize() + [("resource", "https://evil.example/mcp")]
    reason = check_params("authorize", items)
    assert reason is not None and "resource" in reason and "once" in reason


def test_an_unwatched_duplicate_is_ignored():
    """Only the parameters the rules name are deduplicated; an unknown repeat is the SDK's
    business, not ours."""
    from ai_memory_front.params import check_params
    assert check_params("authorize", _authorize() + [("ui_locales", "en"),
                                                     ("ui_locales", "fr")]) is None


@pytest.mark.parametrize("value", ["state\x00null", "state\x1bescape", "state‮BIDI",
                                   "stäte"])
def test_a_control_character_or_non_ascii_value_is_refused(value):
    from ai_memory_front.params import check_params
    reason = check_params("authorize", _authorize(state=value))
    assert reason is not None and "state" in reason


@pytest.mark.parametrize("value", ["a" * 42, "a" * 129, "a" * 43 + "!", "a" * 43 + "/"])
def test_a_code_challenge_off_the_rfc7636_shape_is_refused(value):
    from ai_memory_front.params import check_params
    reason = check_params("authorize", _authorize(code_challenge=value))
    assert reason is not None and "code_challenge" in reason


@pytest.mark.parametrize("value", ["a" * 43, "a" * 128, "aA0._~-" * 7])
def test_a_code_verifier_on_the_rfc7636_shape_passes(value):
    from ai_memory_front.params import check_params
    assert check_params("token", [("grant_type", "refresh_token"),
                                  ("refresh_token", "r" * 43),
                                  ("code_verifier", value)]) is None


@pytest.mark.parametrize("grant", ["urn:ietf:params:oauth:grant-type:jwt-bearer",
                                    "client_credentials", "password", ""])
def test_a_grant_type_off_the_allowlist_is_refused(grant):
    from ai_memory_front.params import check_params
    reason = check_params("token", [("grant_type", grant)])
    assert reason is not None and "grant_type" in reason


@pytest.mark.parametrize("grant", ["authorization_code", "refresh_token"])
def test_the_two_supported_grant_types_pass(grant):
    from ai_memory_front.params import check_params
    assert check_params("token", [("grant_type", grant)]) is None


def test_grant_type_is_not_policed_on_the_authorize_route():
    """`grant_type` is meaningless at /authorize; policing it there would refuse a request
    the SDK would simply ignore."""
    from ai_memory_front.params import check_params
    assert check_params("authorize", _authorize() + [("grant_type", "whatever")]) is None


def test_check_resource_requires_the_canonical_value():
    from ai_memory_front.params import check_resource
    assert check_resource(RESOURCE, RESOURCE) is None
    assert check_resource(RESOURCE + "/", RESOURCE) is None        # trailing slash is the same resource
    assert check_resource(None, RESOURCE) is not None
    assert check_resource("", RESOURCE) is not None
    assert check_resource("https://evil.example/mcp", RESOURCE) is not None


def test_check_registration_passes_a_real_document():
    from ai_memory_front.params import check_registration
    assert check_registration({"client_name": "Claude", "redirect_uris": ["https://claude.ai/cb"],
                               "grant_types": ["authorization_code", "refresh_token"],
                               "response_types": ["code"], "scope": "memory:read"}) is None


def test_check_registration_allows_a_unicode_client_name():
    """ASCII-only is an OAuth-parameter rule; DCR metadata text is bounded by length only."""
    from ai_memory_front.params import check_registration
    assert check_registration({"client_name": "Клод — 클로드", "redirect_uris": ["https://claude.ai/cb"]}) is None


@pytest.mark.parametrize("field,length", [("client_name", 257), ("scope", 257),
                                           ("software_id", 129), ("software_version", 65),
                                           ("client_uri", 1025)])
def test_check_registration_refuses_an_overlong_field(field, length):
    from ai_memory_front.params import check_registration
    reason = check_registration({"redirect_uris": ["https://claude.ai/cb"],
                                 field: "x" * length})
    assert reason is not None and field in reason


@pytest.mark.parametrize("field", ["redirect_uris", "contacts"])
def test_check_registration_caps_list_fields(field):
    from ai_memory_front.params import check_registration
    reason = check_registration({field: [f"https://claude.ai/cb/{i}" for i in range(11)]})
    assert reason is not None and field in reason


def test_check_registration_refuses_a_non_object():
    from ai_memory_front.params import check_registration
    assert check_registration([1, 2, 3]) is not None
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `./venv/bin/python -m pytest tests/test_mcp_front_params.py -q`
Expected: every test fails with `ModuleNotFoundError: No module named 'ai_memory_front.params'`.
A failure of any other shape means the test file itself is wrong — fix that before Step 3.

- [ ] **Step 3: Write the implementation**

```python
# ai_memory_front/params.py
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
    builds a client record from it. Length only on text fields: `client_name` is
    legitimately unicode."""
    if not isinstance(doc, dict):
        return "client metadata must be a JSON object"
    for field, cap in REGISTRATION_MAX_LEN.items():
        value = doc.get(field)
        if isinstance(value, str) and len(value) > cap:
            return f"{field} is longer than {cap} characters"
    for field, cap in REGISTRATION_MAX_ITEMS.items():
        value = doc.get(field)
        if isinstance(value, list) and len(value) > cap:
            return f"{field} has more than {cap} entries"
    for uri in doc.get("redirect_uris") or []:
        reason = _check_value("redirect_uri", uri)
        if reason is not None:
            return reason
    return None
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `./venv/bin/python -m pytest tests/test_mcp_front_params.py -q`
Expected: PASS, all of them. Then `./venv/bin/python -m pytest -q` — 1169 existing tests
plus the new ones, no failures.

- [ ] **Step 5: Mutation-check the rule table**

Confirm the tests can fail. In a scratch copy (never the working tree):

```bash
d=$(mktemp -d); cp -r ai_memory_front tests "$d"/
sed -i 's/"state": 512,/"state": 512000,/' "$d/ai_memory_front/params.py"
(cd "$d" && ~/ai-memory-system/venv/bin/python -m pytest -q tests/test_mcp_front_params.py 2>&1 | tail -3)
```
Expected: `test_an_overlong_parameter_is_refused[state-513]` fails, and only it.
Repeat with `GRANT_TYPES = ("authorization_code", "refresh_token", "urn:ietf:params:oauth:grant-type:jwt-bearer")`:
only the `grant_type` refusal tests fail.

- [ ] **Step 6: Commit**

```bash
git add ai_memory_front/params.py tests/test_mcp_front_params.py
git commit -m "feat(mcp-front): bounds and shape rules for OAuth parameters (pure core)"
```

---

### Task 2: The ASGI wrapper

**Files:**
- Modify: `ai_memory_front/params.py` (append)
- Test: `tests/test_mcp_front_params.py` (append)

**Interfaces:**
- Consumes: `check_params`, `check_registration`, `check_resource`, `MAX_BODY_BYTES` from
  Task 1; `ai_memory_front.metadata._drain_body` (already exists, reused not copied).
- Produces: `ParamGuard(app, *, kind, settings=None)` — an ASGI callable class. `kind` is
  `"authorize"`, `"token"` or `"register"`. `settings` is required for `"token"` (it needs
  `settings.resource`) and unused otherwise.

- [ ] **Step 1: Write the failing tests**

```python
# append to tests/test_mcp_front_params.py
import anyio
import httpx2
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route, request_response

ENV = {
    "AI_MEMORY_MCP_PUBLIC_URL": "https://mcp.example.net/mcp",
    "AI_MEMORY_MCP_PASSPHRASE": "correct horse battery staple",
    "AI_MEMORY_MCP_SHARED_SECRET": "s3cret-shared-with-home",
}


@pytest.fixture
def settings(tmp_path):
    from ai_memory_front.config import load_settings
    return load_settings(dict(ENV, AI_MEMORY_MCP_AUTH_STATE=str(tmp_path / "auth.json")))


def _echo_app(kind, settings, path="/token", methods=("POST",)):
    """The guard in front of a handler that echoes what reached it, so a test can tell a
    refusal from a pass-through that lost the body."""
    from ai_memory_front.params import ParamGuard

    async def _echo(request):
        if request.method == "GET":
            return JSONResponse(dict(request.query_params))
        return JSONResponse(dict(await request.form()))

    guarded = ParamGuard(request_response(_echo), kind=kind, settings=settings)
    return Starlette(routes=[Route(path, endpoint=guarded, methods=list(methods))])


def _call(app, *, method="POST", path="/token", data=None, params=None, content=None,
          headers=None):
    async def _go():
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app),
                                      base_url="https://mcp.example.net") as c:
            return await c.request(method, path, data=data, params=params, content=content,
                                   headers=headers)

    return anyio.run(_go)


def test_the_guard_forwards_a_clean_form_body_byte_for_byte(settings):
    app = _echo_app("token", settings)
    r = _call(app, data={"grant_type": "authorization_code", "code": "c" * 43,
                         "resource": RESOURCE})
    assert r.status_code == 200
    assert r.json() == {"grant_type": "authorization_code", "code": "c" * 43,
                        "resource": RESOURCE}


def test_the_guard_forwards_a_clean_query_string(settings):
    app = _echo_app("authorize", settings, path="/authorize", methods=("GET",))
    r = _call(app, method="GET", path="/authorize", params=dict(_authorize()))
    assert r.status_code == 200
    assert r.json()["client_id"] == "https://claude.ai/c.json"


def test_the_guard_refuses_an_overlong_query_parameter(settings):
    app = _echo_app("authorize", settings, path="/authorize", methods=("GET",))
    r = _call(app, method="GET", path="/authorize",
              params=dict(_authorize(state="x" * 513)))
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_request"
    assert "state" in r.json()["error_description"]


def test_the_guard_refuses_a_duplicated_form_parameter(settings):
    app = _echo_app("token", settings)
    r = _call(app, content=b"grant_type=authorization_code&resource=a&resource=b",
              headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert r.status_code == 400
    assert "once" in r.json()["error_description"]


def test_the_guard_refuses_a_grant_type_off_the_allowlist(settings):
    app = _echo_app("token", settings)
    r = _call(app, data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                         "resource": RESOURCE})
    assert r.status_code == 400
    assert r.json()["error"] == "unsupported_grant_type"


def test_the_guard_refuses_a_token_request_with_the_wrong_resource(settings):
    app = _echo_app("token", settings)
    r = _call(app, data={"grant_type": "authorization_code", "resource": "https://evil.example/mcp"})
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_target"


def test_the_guard_refuses_a_token_request_with_no_resource(settings):
    app = _echo_app("token", settings)
    r = _call(app, data={"grant_type": "authorization_code"})
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_target"


def test_a_refusal_forbids_caching(settings):
    app = _echo_app("token", settings)
    r = _call(app, data={"grant_type": "authorization_code"})
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["pragma"] == "no-cache"


def test_the_guard_refuses_an_oversized_register_body(settings):
    from ai_memory_front.params import MAX_BODY_BYTES
    app = _echo_app("register", settings, path="/register")
    r = _call(app, path="/register", content=b'{"client_name": "' + b"x" * MAX_BODY_BYTES + b'"}',
              headers={"Content-Type": "application/json"})
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_client_metadata"


def test_the_guard_refuses_a_register_document_with_too_many_redirect_uris(settings):
    import json as _json
    app = _echo_app("register", settings, path="/register")
    doc = {"redirect_uris": [f"https://claude.ai/cb/{i}" for i in range(11)]}
    r = _call(app, path="/register", content=_json.dumps(doc).encode(),
              headers={"Content-Type": "application/json"})
    assert r.status_code == 400
    assert "redirect_uris" in r.json()["error_description"]


def test_the_guard_refuses_unparseable_register_json(settings):
    app = _echo_app("register", settings, path="/register")
    r = _call(app, path="/register", content=b"{not json",
              headers={"Content-Type": "application/json"})
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_client_metadata"


def test_an_options_preflight_passes_straight_through(settings):
    """A preflight carries no parameters; refusing it would break browser clients."""
    app = _echo_app("token", settings, methods=("POST", "OPTIONS"))
    r = _call(app, method="OPTIONS")
    assert r.status_code in (200, 405)      # the echo handler's business, not the guard's
    assert "error" not in r.text
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `./venv/bin/python -m pytest tests/test_mcp_front_params.py -q -k "guard or refusal or preflight"`
Expected: `ImportError: cannot import name 'ParamGuard'`.

- [ ] **Step 3: Write the implementation**

```python
# append to ai_memory_front/params.py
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


class ParamGuard:
    """Refuse a malformed OAuth request before the SDK handler parses it.

    A class instance, not a function: Starlette's `Route` keys its auto-detection off
    `inspect.isfunction`, so a bare `async def` would be wrapped a second time through
    `request_response` -- the wrong calling convention for a raw ASGI callable. The SDK
    sidesteps the same trap by handing `Route` a `CORSMiddleware` instance
    (see metadata.py's `enforce_token_resource_route` for the same note).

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
        if method in ("OPTIONS", "HEAD"):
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
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `./venv/bin/python -m pytest tests/test_mcp_front_params.py -q` then
`./venv/bin/python -m pytest -q`.
Expected: all PASS. The whole-suite run matters here: `params.py` now imports
`metadata._drain_body`, and `tests/test_mcp_front_store.py::test_mcp_front_never_imports_the_graph_client`
is what proves that import chain still pulls in no graph client.

- [ ] **Step 5: Mutation-check the wrapper**

```bash
d=$(mktemp -d); cp -r ai_memory_front tests "$d"/
python3 - "$d" <<'EOF'
import pathlib, sys
p = pathlib.Path(sys.argv[1]) / "ai_memory_front/params.py"
t = p.read_text()
p.write_text(t.replace("await self._app(scope, _replay, send)", "await self._app(scope, receive, send)"))
EOF
(cd "$d" && ~/ai-memory-system/venv/bin/python -m pytest -q tests/test_mcp_front_params.py 2>&1 | tail -3)
```
Expected: the two "forwards a clean … body" tests fail — proving they actually detect a
guard that drains without replaying, which is the failure mode that would break every real
token request.

- [ ] **Step 6: Commit**

```bash
git add ai_memory_front/params.py tests/test_mcp_front_params.py
git commit -m "feat(mcp-front): ParamGuard, the ASGI wrapper for the parameter rules"
```

---

### Task 3: Install the guard on `/authorize` and `/register`

**Files:**
- Modify: `ai_memory_front/params.py` (append `install_param_guards`)
- Modify: `ai_memory_front/__init__.py` (call it in `build_app`, after `_guard_token_route`)
- Test: `tests/test_mcp_front_auth.py` (append)

**Interfaces:**
- Consumes: `ParamGuard` from Task 2.
- Produces: `install_param_guards(routes: list, settings) -> list` — splices a guard into
  the `/authorize` and `/register` routes in place and returns the same list. `/token` is
  handled in Task 4; until then this function must leave `/token` untouched.

- [ ] **Step 1: Write the failing tests**

```python
# append to tests/test_mcp_front_auth.py

# --- the OAuth parameter guards (spec 2026-09-12) ---------------------------

def test_authorize_refuses_an_overlong_state_before_the_handler(app, store):
    """A refusal at the guard, not a redirect: no client has been loaded yet, so there is
    no callback to send an error to."""
    async def _go():
        async with _client(app) as c:
            return await c.get("/authorize", params={
                "response_type": "code", "client_id": "https://claude.ai/meta.json",
                "redirect_uri": REDIRECT, "code_challenge": CHALLENGE,
                "code_challenge_method": "S256", "state": "s" * 513,
                "scope": "memory:read", "resource": RESOURCE})

    r = anyio.run(_go)
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_request"
    assert "state" in r.json()["error_description"]
    assert store.get_client("https://claude.ai/meta.json") is None   # no CIMD fetch happened


def test_authorize_refuses_a_duplicated_resource_parameter(app):
    async def _go():
        async with _client(app) as c:
            return await c.get(
                "/authorize?response_type=code&client_id=https://claude.ai/m.json"
                f"&redirect_uri={REDIRECT}&code_challenge={CHALLENGE}"
                "&code_challenge_method=S256&state=s&scope=memory:read"
                f"&resource={RESOURCE}&resource=https://evil.example/mcp")

    r = anyio.run(_go)
    assert r.status_code == 400
    assert "once" in r.json()["error_description"]


def test_authorize_refuses_a_non_ascii_parameter(app):
    async def _go():
        async with _client(app) as c:
            return await c.get("/authorize", params={
                "response_type": "code", "client_id": "https://claude.ai/meta.json",
                "redirect_uri": REDIRECT, "code_challenge": CHALLENGE,
                "code_challenge_method": "S256", "state": "stäte",
                "scope": "memory:read", "resource": RESOURCE})

    assert anyio.run(_go).status_code == 400


def test_the_guard_does_not_take_over_client_dependent_errors(app, monkeypatch):
    """A wrong `resource` is policy, not shape: it must still reach the provider, which
    redirects the error to the client's callback (RFC 6749). If the guard started refusing
    it, this returns 400 instead of 302 and claude.ai loses the error detail."""
    import ai_memory_front.provider as P

    async def _fetch(url, allowlist):
        return {"client_name": "Claude", "redirect_uris": [REDIRECT]}

    monkeypatch.setattr(P, "fetch_cimd", _fetch)

    async def _go():
        async with _client(app) as c:
            return await c.get("/authorize", params={
                "response_type": "code", "client_id": "https://claude.ai/meta.json",
                "redirect_uri": REDIRECT, "code_challenge": CHALLENGE,
                "code_challenge_method": "S256", "state": "s",
                "scope": "memory:read", "resource": "https://evil.example/mcp"})

    r = anyio.run(_go)
    assert r.status_code == 302
    assert "error=invalid_target" in r.headers["location"]


def test_install_param_guards_raises_if_the_authorize_route_is_not_body_limited(settings):
    """The guard must sit inside the body limit. If a future SDK stops wrapping /authorize,
    fail at start-up rather than drain an unbounded body."""
    from starlette.routing import Route, request_response
    from ai_memory_front.params import install_param_guards

    async def _noop(request):
        return None

    bare = [Route("/authorize", endpoint=request_response(_noop), methods=["GET", "POST"])]
    with pytest.raises(RuntimeError, match="RequestBodyLimitMiddleware"):
        install_param_guards(bare, settings)


def test_the_authorize_guard_is_inside_the_body_limit(app):
    from mcp.server.transport_security import RequestBodyLimitMiddleware
    from ai_memory_front.params import ParamGuard
    route = next(r for r in app.routes if getattr(r, "path", None) == "/authorize")
    assert isinstance(route.app, RequestBodyLimitMiddleware)
    assert isinstance(route.app.app, ParamGuard)


def test_the_full_flow_still_issues_a_token(app, provider, store, dcr_client):
    """The control. Every refusal test above means nothing if a legitimate flow broke."""
    r = _full_flow(app, provider, store, dcr_client)
    assert r.status_code == 200, r.text
    assert r.json()["token_type"] == "Bearer"
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `./venv/bin/python -m pytest tests/test_mcp_front_auth.py -q -k "guard or refuses_an_overlong_state or duplicated_resource or non_ascii"`
Expected: the refusal tests fail (the requests reach the handler and come back 302 or 400
from the provider, not from the guard); `install_param_guards` fails to import.
`test_the_full_flow_still_issues_a_token` passes already — it is the control.

- [ ] **Step 3: Write the implementation**

```python
# append to ai_memory_front/params.py
from mcp.server.auth.routes import AUTHORIZATION_PATH, REGISTRATION_PATH
from mcp.server.transport_security import RequestBodyLimitMiddleware
from starlette.middleware.cors import CORSMiddleware

_GUARD_KINDS = {AUTHORIZATION_PATH: ("authorize", False),   # (kind, expects CORS)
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
```

```python
# ai_memory_front/__init__.py -- in build_app, after the existing _guard_token_route call
    sdk_routes = _guard_token_route(sdk_routes, settings)
    sdk_routes = install_param_guards(sdk_routes, settings)
```
and add to the imports:
```python
from ai_memory_front.params import install_param_guards
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `./venv/bin/python -m pytest tests/test_mcp_front_auth.py -q` then
`./venv/bin/python -m pytest -q`.
Expected: all PASS, including `test_the_full_flow_still_issues_a_token` and the existing
end-to-end tests.

- [ ] **Step 5: Mutation-check the install assertion**

```bash
d=$(mktemp -d); cp -r ai_memory_front tests "$d"/
sed -i 's/raise RuntimeError(\n *f"create_auth_routes no longer wraps {route.path} in "/pass  # /' "$d/ai_memory_front/params.py" || true
python3 - "$d" <<'EOF'
import pathlib, sys, re
p = pathlib.Path(sys.argv[1]) / "ai_memory_front/params.py"
t = p.read_text()
t = t.replace('if not isinstance(body_limit, RequestBodyLimitMiddleware):', 'if False:')
p.write_text(t)
EOF
(cd "$d" && ~/ai-memory-system/venv/bin/python -m pytest -q tests/test_mcp_front_auth.py 2>&1 | tail -3)
```
Expected: `test_install_param_guards_raises_if_the_authorize_route_is_not_body_limited`
fails, and only it.

- [ ] **Step 6: Commit**

```bash
git add ai_memory_front/params.py ai_memory_front/__init__.py tests/test_mcp_front_auth.py
git commit -m "feat(mcp-front): install the parameter guard on /authorize and /register"
```

---

### Task 4: Fold the `/token` resource check into the guard

**Files:**
- Modify: `ai_memory_front/params.py` (`_GUARD_KINDS` gains `/token`)
- Modify: `ai_memory_front/__init__.py` (delete `_guard_token_route` and its import)
- Modify: `ai_memory_front/metadata.py:87-183` (delete `enforce_token_resource_route`,
  `_TokenResourceGuard`, `_RESOURCE_MISMATCH`, `_resource_error_response`; **keep**
  `_drain_body`, which `params.py` imports)
- Modify: `tests/test_mcp_front_auth.py:1161-1215` (migrate five tests and one fixture)

**Interfaces:**
- Consumes: `ParamGuard(kind="token", settings=...)` from Task 2, which already performs the
  RFC 8707 check via `check_resource`.
- Produces: no new names. After this task `/token`'s chain is
  `CORSMiddleware → RequestBodyLimitMiddleware → ParamGuard → handler`.

The spec requires one body drain per request, so the old wrapper goes rather than stacking.
The five tests below currently prove the resource rule through `token_echo_app`; they move
to the new guard so the coverage survives the deletion.

- [ ] **Step 1: Rewrite the five existing tests against the new guard**

Replace the `token_echo_app` fixture (`tests/test_mcp_front_auth.py:1161-1175`) and rename
the five tests, keeping every assertion:

```python
@pytest.fixture
def token_echo_app(settings):
    """A stand-in /token route behind the parameter guard: echoes the posted form back as
    JSON, so a test can tell whether a request that passed still reaches its handler with
    its body intact (proving the guard does not check-and-drop the body)."""
    from ai_memory_front.params import ParamGuard
    from starlette.responses import JSONResponse
    from starlette.routing import Route, request_response

    async def _echo(request):
        form = await request.form()
        return JSONResponse(dict(form))

    guarded = ParamGuard(request_response(_echo), kind="token", settings=settings)
    return Starlette(routes=[Route("/token", endpoint=guarded, methods=["POST"])])


def test_the_token_guard_rejects_a_missing_resource(token_echo_app):
    r = _post_token(token_echo_app, {"grant_type": "authorization_code", "code": "abc"})
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_target"


def test_the_token_guard_rejects_a_mismatched_resource(token_echo_app):
    r = _post_token(token_echo_app, {"grant_type": "authorization_code", "code": "abc",
                                     "resource": "https://evil.example/mcp"})
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_target"


def test_the_token_guard_allows_the_canonical_resource_and_forwards_the_body(token_echo_app):
    r = _post_token(token_echo_app, {"grant_type": "authorization_code", "code": "abc",
                                     "resource": RESOURCE})
    assert r.status_code == 200
    assert r.json() == {"grant_type": "authorization_code", "code": "abc", "resource": RESOURCE}


def test_the_token_guard_accepts_a_trailing_slash_on_the_resource(token_echo_app):
    r = _post_token(token_echo_app, {"grant_type": "authorization_code", "code": "abc",
                                     "resource": RESOURCE + "/"})
    assert r.status_code == 200


def test_the_token_guard_error_responses_forbid_caching(token_echo_app):
    r = _post_token(token_echo_app, {"grant_type": "authorization_code", "code": "abc"})
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["pragma"] == "no-cache"


def test_the_token_guard_is_inside_the_body_limit_and_inside_cors(app):
    from mcp.server.transport_security import RequestBodyLimitMiddleware
    from starlette.middleware.cors import CORSMiddleware
    from ai_memory_front.params import ParamGuard
    route = next(r for r in app.routes if getattr(r, "path", None) == "/token")
    assert isinstance(route.app, CORSMiddleware)
    assert isinstance(route.app.app, RequestBodyLimitMiddleware)
    assert isinstance(route.app.app.app, ParamGuard)


def test_a_jwt_bearer_token_request_is_refused_end_to_end(app):
    """Pinned by us, not by the SDK's identity_assertion_enabled default."""
    async def _go():
        async with _client(app) as c:
            return await c.post("/token", data={
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": "a.b.c", "client_id": "client-1", "resource": RESOURCE})

    r = anyio.run(_go)
    assert r.status_code == 400
    assert r.json()["error"] == "unsupported_grant_type"
```

- [ ] **Step 2: Run them to verify they fail**

Run: `./venv/bin/python -m pytest tests/test_mcp_front_auth.py -q -k "token_guard or jwt_bearer"`
Expected: `ImportError`/`ValueError` from the fixture (the guard is not yet installed on
`/token`, and `_GUARD_KINDS` has no entry for it), and the nesting test fails because
`_TokenResourceGuard` is still in the chain.

- [ ] **Step 3: Make the change**

In `ai_memory_front/params.py`, add `/token` to the table:
```python
from mcp.server.auth.routes import AUTHORIZATION_PATH, REGISTRATION_PATH, TOKEN_PATH

_GUARD_KINDS = {AUTHORIZATION_PATH: ("authorize", False),
                TOKEN_PATH: ("token", True),
                REGISTRATION_PATH: ("register", True)}
```

In `ai_memory_front/__init__.py`: delete `_guard_token_route` entirely, drop
`enforce_token_resource_route` from the `ai_memory_front.metadata` import, and delete the
`sdk_routes = _guard_token_route(sdk_routes, settings)` line — `install_param_guards` now
covers `/token`. Keep the `RequestBodyLimitMiddleware` import only if still referenced;
remove it if not (the linter will say).

In `ai_memory_front/metadata.py`: delete `_RESOURCE_MISMATCH`, `_resource_error_response`,
`enforce_token_resource_route` and `_TokenResourceGuard`, and the now-unused imports
(`parse_qsl`, `Response`, `TokenErrorResponse`, `PydanticJSONResponse`). **Keep
`_drain_body`** and add a one-line note that `params.py` imports it.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `./venv/bin/python -m pytest -q`
Expected: all PASS. Watch specifically for the Ruling 9 refresh-grant tests around
`tests/test_mcp_front_auth.py:1765` — they drive the resource rule through the refresh path
and are the reason this fold cannot be a blind delete.

- [ ] **Step 5: Mutation-check the fold**

```bash
d=$(mktemp -d); cp -r ai_memory_front tests "$d"/
python3 - "$d" <<'EOF'
import pathlib, sys
p = pathlib.Path(sys.argv[1]) / "ai_memory_front/params.py"
t = p.read_text().replace('TOKEN_PATH: ("token", True),', '')
p.write_text(t)
EOF
(cd "$d" && ~/ai-memory-system/venv/bin/python -m pytest -q tests/test_mcp_front_auth.py 2>&1 | tail -5)
```
Expected: the `/token` nesting test, the jwt-bearer test and the Ruling 9 refresh tests all
fail — i.e. removing the guard from `/token` is loudly visible, which is what makes the
deletion of the old wrapper safe.

- [ ] **Step 6: Commit**

```bash
git add ai_memory_front/params.py ai_memory_front/__init__.py ai_memory_front/metadata.py \
        tests/test_mcp_front_auth.py
git commit -m "refactor(mcp-front): fold the /token resource check into ParamGuard"
```

---

### Task 5: Narrow the body limits to 16 KiB

**Files:**
- Modify: `ai_memory_front/__init__.py` (`build_app`)
- Test: `tests/test_mcp_front_auth.py` (append)

**Interfaces:**
- Consumes: `MAX_BODY_BYTES` from Task 1.
- Produces: no new names. `/token` and `/register` are wrapped at 16 KiB instead of the
  SDK's 4 MiB; `/authorize` keeps the SDK default, because a GET carries no body and its
  POST form is the same handful of parameters.

- [ ] **Step 1: Write the failing tests**

```python
# append to tests/test_mcp_front_auth.py

def test_an_oversized_token_body_is_refused_before_the_guard_drains_it(app):
    """413 from the body limit, not 400 from the guard: the limit is the outer layer, and
    the guard must never be the thing that buffers a large body."""
    from ai_memory_front.params import MAX_BODY_BYTES
    start, _ = _raw_request(
        app, method="POST", path="/token",
        headers=[("content-type", "application/x-www-form-urlencoded"),
                 ("content-length", str(MAX_BODY_BYTES + 1))],
        body=b"grant_type=authorization_code&pad=" + b"x" * MAX_BODY_BYTES)
    assert start["status"] == 413


def test_an_oversized_register_body_is_refused(app):
    from ai_memory_front.params import MAX_BODY_BYTES
    start, _ = _raw_request(
        app, method="POST", path="/register",
        headers=[("content-type", "application/json"),
                 ("content-length", str(MAX_BODY_BYTES + 1))],
        body=b'{"client_name": "' + b"x" * MAX_BODY_BYTES + b'"}')
    assert start["status"] == 413


def test_a_normal_sized_token_request_is_not_refused(app, provider, store, dcr_client):
    """The control: the cap must not be tight enough to break a real exchange."""
    assert _full_flow(app, provider, store, dcr_client).status_code == 200
```

- [ ] **Step 2: Run them to verify they fail**

Run: `./venv/bin/python -m pytest tests/test_mcp_front_auth.py -q -k "oversized_token_body or oversized_register_body"`
Expected: both fail — the SDK's 4 MiB default accepts these bodies, so the status is 400
(from the guard or the handler), not 413.

- [ ] **Step 3: Write the implementation**

In `ai_memory_front/build_app`, after `install_param_guards`, re-cap the two routes:

```python
    # The SDK wraps every auth route at DEFAULT_MAX_REQUEST_BODY_SIZE (4 MiB). A real token
    # request is a few hundred bytes and a real RFC 7591 registration is under 2 KiB, and
    # both endpoints are unauthenticated, so 4 MiB is four megabytes of attacker-chosen
    # buffer per request. /authorize keeps the default: a GET carries no body.
    for route in sdk_routes:
        if getattr(route, "path", None) in (TOKEN_PATH, REGISTRATION_PATH):
            body_limit = route.app.app          # CORSMiddleware -> RequestBodyLimitMiddleware
            body_limit.max_body_size = MAX_BODY_BYTES
```
with the imports:
```python
from mcp.server.auth.routes import REGISTRATION_PATH, TOKEN_PATH
from ai_memory_front.params import MAX_BODY_BYTES, install_param_guards
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `./venv/bin/python -m pytest -q`
Expected: all PASS, including the `_full_flow` control.

- [ ] **Step 5: Mutation-check the cap**

```bash
d=$(mktemp -d); cp -r ai_memory_front tests "$d"/
sed -i 's/MAX_BODY_BYTES = 16 \* 1024/MAX_BODY_BYTES = 4 * 1024 * 1024/' "$d/ai_memory_front/params.py"
(cd "$d" && ~/ai-memory-system/venv/bin/python -m pytest -q tests/test_mcp_front_auth.py 2>&1 | tail -4)
```
Expected: both oversized-body tests fail (they now fit under the cap), and nothing else —
proving the tests measure the cap rather than some other refusal.

- [ ] **Step 6: Commit**

```bash
git add ai_memory_front/__init__.py tests/test_mcp_front_auth.py
git commit -m "fix(mcp-front): cap /token and /register bodies at 16 KiB"
```

---

### Task 6: The audit document

**Files:**
- Create: `docs/MCP-OAUTH-AUDIT-2026-09-12.md`
- Modify: `docs/MCP-SECURITY.md` (§4b gains a pointer to the new audit)
- Modify: `TODO.md` (tick the OAuth-parameter item; leave per-IP admission control open)

**Interfaces:** none — documentation.

- [ ] **Step 1: Write the audit document**

Structure it exactly like `docs/MCP-INPUT-AUDIT-2026-09-10.md`, because that shape is what
makes the result re-derivable rather than trusted:

1. **Scope** — the three routes, the parameters, the SDK version (`mcp` 2.1.1), the commit.
2. **The parameter inventory** — every parameter each route accepts, where it is validated
   now (SDK model, `ParamGuard`, or provider), and what bounds it carries. Copy the table
   from the spec's §4 and add the "validated by" column.
3. **What the guards refuse** — with the test name that proves each rule.
4. **Not verified** — say it plainly, as the 09-10 audit did: the SDK's own pydantic
   coercion of `AnyUrl` fields, the `/revoke` route (not mounted:
   `RevocationOptions(enabled=False)`), log injection, and the DNS-rebinding TOCTOU in
   `check_cimd_url`.
5. **The instrument** — the runnable command that regenerates the inventory:

```python
"""Enumerate the OAuth parameters each SDK handler accepts, and where each is bounded."""
import inspect, json
from mcp.server.auth.handlers.authorize import AuthorizationRequest
from mcp.server.auth.handlers.token import AuthorizationCodeRequest, RefreshTokenRequest
from mcp.shared.auth import OAuthClientMetadata
from ai_memory_front import params

for label, model in (("authorize", AuthorizationRequest),
                     ("token:authorization_code", AuthorizationCodeRequest),
                     ("token:refresh_token", RefreshTokenRequest),
                     ("register", OAuthClientMetadata)):
    print(f"\n== {label}")
    for name, field in model.model_fields.items():
        bound = params.MAX_LEN.get(name) or params.REGISTRATION_MAX_LEN.get(name)
        floor = params.MIN_LEN.get(name)
        watched = any(name in v for v in params.WATCHED.values())
        print(f"  {name:26} ann={str(field.annotation)[:34]:34} "
              f"max={bound!s:6} min={floor!s:5} watched={watched}")
```

Validate the instrument before trusting a clean result: add a parameter to a model's
`model_fields` view by hand and confirm it appears as `watched=False`. An enumerator that
cannot report an unbounded parameter proves nothing.

- [ ] **Step 2: Run the instrument and paste its real output into the document**

`docs/instruments/` does not exist yet (checked 2026-09-12; `docs/` holds only documents),
so create it. The 09-10 audit embeds its sweep inline in the document; do **both**, because
each solves a different problem — the inline copy makes the document self-contained, the
file makes it runnable without retyping:

```bash
mkdir -p docs/instruments
# write the script from Step 1 to docs/instruments/oauth-param-inventory.py, then:
./venv/bin/python docs/instruments/oauth-param-inventory.py
```

Expected: every parameter in `WATCHED` shows a `max=`; any `watched=True` with `max=None`
is a gap to fix before the audit is written, not a footnote. Paste the real output into the
document — never a hand-written approximation of it.

- [ ] **Step 3: Cross-reference the security doc and the TODO**

In `docs/MCP-SECURITY.md` §4b, add one line after the input-audit reference pointing at the
new audit and stating what it covers (the front-door OAuth parameters — the surface §4b
names as unaudited). In `TODO.md`, mark the OAuth-parameter item done with the commit
range, and leave the per-IP admission-control item open with its existing reasoning intact.

- [ ] **Step 4: Verify the documents agree with the code**

Run: `./venv/bin/python -m pytest -q` (nothing should change) and re-read the audit against
`params.py`: every rule in the table exists in `MAX_LEN`/`MIN_LEN`/`GRANT_TYPES`/
`REGISTRATION_MAX_LEN`, and every test name cited exists.

Run: `grep -c "test_" docs/MCP-OAUTH-AUDIT-2026-09-12.md` and spot-check three of the cited
names with `grep -n "<name>" tests/`. A cited test that does not exist is the same class of
error as an invented constant.

- [ ] **Step 5: Commit**

```bash
git add docs/MCP-OAUTH-AUDIT-2026-09-12.md docs/instruments/oauth-param-inventory.py \
        docs/MCP-SECURITY.md TODO.md
git commit -m "docs(mcp-front): OAuth parameter audit, with the instrument that produced it"
```

---

## Done when

- `./venv/bin/python -m pytest -q` is green, and the count has grown by the new tests only.
- `/authorize`, `/token` and `/register` each answer a malformed request with the SDK's own
  error shape and `no-store`, and a legitimate authorize → consent → token flow still
  issues a token (`_full_flow`).
- `install_param_guards` raises at start-up if any of the three routes is not nested as
  measured in this plan.
- jwt-bearer is refused by our allowlist, not by an SDK default.
- Each task's mutation step was run and only the expected tests failed.
- The audit document exists, cites tests that exist, and names what it did not cover.
