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


@pytest.mark.parametrize("name,length", [("code", 257), ("refresh_token", 513)])
def test_a_token_parameter_overlong_is_refused(name, length):
    from ai_memory_front.params import check_params
    reason = check_params("token", [("grant_type", "authorization_code"), (name, "x" * length)])
    assert reason is not None and name in reason


@pytest.mark.parametrize("name,length", [("code", 256), ("refresh_token", 512)])
def test_a_token_parameter_exactly_at_the_cap_passes(name, length):
    from ai_memory_front.params import check_params
    assert check_params("token", [("grant_type", "authorization_code"), (name, "x" * length)]) is None


def test_a_code_verifier_too_short_is_refused():
    from ai_memory_front.params import check_params
    reason = check_params("token", [("grant_type", "authorization_code"), ("code_verifier", "x" * 42)])
    assert reason is not None and "code_verifier" in reason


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


def test_check_registration_refuses_control_characters_in_client_name():
    """`client_name` is logged verbatim; a newline in it forges a line in the audit log."""
    from ai_memory_front.params import check_registration
    for bad in ("evil\nFORGED LOG LINE", "x\x1b[2Jy", "tab\there", "nul\x00"):
        assert check_registration({"client_name": bad, "redirect_uris": ["https://claude.ai/cb"]}) \
            == "client_name must not contain control characters", repr(bad)


def test_check_registration_allows_a_unicode_client_name():
    """ASCII-only is an OAuth-parameter rule; DCR metadata text is bounded by length only."""
    from ai_memory_front.params import check_registration
    assert check_registration({"client_name": "Клод — 클로드", "redirect_uris": ["https://claude.ai/cb"]}) is None


@pytest.mark.parametrize("field,length", [("client_name", 257), ("scope", 257),
                                           ("software_id", 129), ("software_version", 65),
                                           ("client_uri", 1025), ("logo_uri", 1025),
                                           ("tos_uri", 1025), ("policy_uri", 1025),
                                           ("jwks_uri", 1025)])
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


def test_the_guard_rejects_an_oversized_body_on_token(settings):
    """The body-size gate is tested in isolation: parameters that pass check_params
    (valid grant_type, resource) but exceed MAX_BODY_BYTES must be refused.
    Use an unwatched parameter name as padding so no other rule can refuse it."""
    from ai_memory_front.params import MAX_BODY_BYTES
    app = _echo_app("token", settings)
    # Build a valid token request with padding that is NOT in WATCHED["token"]
    # so it bypasses all parameter checks but makes the body oversized
    body = b"grant_type=authorization_code&resource=" + RESOURCE.encode() + b"&pad=" + (b"x" * (MAX_BODY_BYTES))
    r = _call(app, content=body,
              headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert r.status_code == 400
    assert "body is larger than" in r.json()["error_description"]


def test_an_options_preflight_passes_straight_through(settings):
    """A preflight carries no parameters; refusing it would break browser clients."""
    app = _echo_app("token", settings, methods=("POST", "OPTIONS"))
    r = _call(app, method="OPTIONS")
    assert r.status_code in (200, 405)      # the echo handler's business, not the guard's
    assert "error" not in r.text
