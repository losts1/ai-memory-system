"""Instance front door: the OAuth 2.1 provider and the whole authorization flow.

Everything here runs in-process against fakes: no network, no live graph, no real
upstream (spec §10 "Auth, with the SDK's client against the layer in-process").
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

import anyio
import pytest

ENV = {
    "AI_MEMORY_MCP_PUBLIC_URL": "https://mcp.example.net/mcp",
    "AI_MEMORY_MCP_PASSPHRASE": "correct horse battery staple",
    "AI_MEMORY_MCP_SHARED_SECRET": "s3cret-shared-with-home",
    "AI_MEMORY_MCP_CIMD_ALLOWLIST": "claude.ai",
}

RESOURCE = "https://mcp.example.net/mcp"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "a" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")


@pytest.fixture
def settings(tmp_path):
    from ai_memory_front.config import load_settings
    return load_settings(dict(ENV, AI_MEMORY_MCP_AUTH_STATE=str(tmp_path / "auth.json")))


@pytest.fixture
def store(settings):
    from ai_memory_front.store import AuthStore
    return AuthStore(settings.state_path)


@pytest.fixture
def provider(settings, store):
    from ai_memory_front.provider import MemoryAuthProvider
    return MemoryAuthProvider(settings, store)


@pytest.fixture
def dcr_client(provider, store):
    """A registered DCR client, straight into the store."""
    from mcp.shared.auth import OAuthClientInformationFull
    store.put_client("client-1", {
        "kind": "dcr", "client_id": "client-1", "client_secret": "sekret",
        "client_name": "Claude", "redirect_uris": [REDIRECT],
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
        "scope": "memory:read memory:write", "token_endpoint_auth_method": "client_secret_post",
        "expires_at": 4e9,
    })
    return anyio.run(lambda: provider.get_client("client-1"))


def _params(resource=RESOURCE, scopes=("memory:read",)):
    from mcp.server.auth.provider import AuthorizationParams
    return AuthorizationParams(state="client-state", scopes=None if scopes is None else list(scopes),
                               code_challenge=CHALLENGE, redirect_uri=REDIRECT,
                               redirect_uri_provided_explicitly=True, resource=resource)


# --- get_client / register_client ------------------------------------------

def test_get_client_returns_none_for_an_unknown_id(provider):
    assert anyio.run(lambda: provider.get_client("nope")) is None


def test_get_client_returns_a_stored_dcr_client(provider, dcr_client):
    assert dcr_client.client_id == "client-1"
    assert str(dcr_client.redirect_uris[0]) == REDIRECT


def test_get_client_resolves_an_allowlisted_cimd_url(provider, monkeypatch):
    import ai_memory_front.provider as P

    async def _fetch(url, allowlist):
        assert allowlist == ("claude.ai",)
        return {"client_name": "Claude", "redirect_uris": [REDIRECT]}

    monkeypatch.setattr(P, "fetch_cimd", _fetch)
    client = anyio.run(lambda: provider.get_client("https://claude.ai/meta.json"))
    assert client is not None
    assert client.token_endpoint_auth_method == "none"


def test_get_client_returns_none_for_a_cimd_url_off_the_allowlist(provider):
    assert anyio.run(lambda: provider.get_client("https://evil.test/meta.json")) is None


def test_register_client_stores_and_caps(provider, store):
    from mcp.server.auth.provider import RegistrationError
    from mcp.shared.auth import OAuthClientInformationFull
    from ai_memory_front.store import MAX_DCR_CLIENTS

    def _info(i):
        return OAuthClientInformationFull(
            client_id=f"c{i}", client_secret="s", redirect_uris=[REDIRECT],
            grant_types=["authorization_code", "refresh_token"], response_types=["code"],
            scope="memory:read", token_endpoint_auth_method="client_secret_post")

    for i in range(MAX_DCR_CLIENTS):
        anyio.run(lambda i=i: provider.register_client(_info(i)))
    with pytest.raises(RegistrationError):
        anyio.run(lambda: provider.register_client(_info(99)))


# --- authorize -------------------------------------------------------------

def test_authorize_requires_the_resource_parameter(provider, dcr_client):
    from mcp.server.auth.provider import AuthorizeError
    with pytest.raises(AuthorizeError) as exc:
        anyio.run(lambda: provider.authorize(dcr_client, _params(resource=None)))
    assert exc.value.error == "invalid_target"


def test_authorize_rejects_a_mismatched_resource(provider, dcr_client):
    from mcp.server.auth.provider import AuthorizeError
    with pytest.raises(AuthorizeError) as exc:
        anyio.run(lambda: provider.authorize(dcr_client, _params(resource="https://other.test/mcp")))
    assert exc.value.error == "invalid_target"


def test_authorize_redirects_to_the_consent_page_and_mints_no_code(provider, store, dcr_client):
    url = anyio.run(lambda: provider.authorize(dcr_client, _params()))
    assert url.startswith("https://mcp.example.net/consent?state_key=")
    raw = json.loads(store.path.read_text(encoding="utf-8"))
    assert raw["codes"] == {}
    assert len(raw["pending"]) == 1


def test_authorize_stores_the_pending_record_hashed(provider, store, dcr_client):
    url = anyio.run(lambda: provider.authorize(dcr_client, _params()))
    state_key = url.split("state_key=")[1]
    raw = json.loads(store.path.read_text(encoding="utf-8"))
    assert state_key not in raw["pending"]              # only its hash is on disk
    pending = store.pop_pending(state_key)
    assert pending["client_id"] == "client-1"
    assert pending["code_challenge"] == CHALLENGE
    assert pending["resource"] == RESOURCE
    assert pending["scopes"] == ["memory:read"]


# --- complete_consent + code exchange --------------------------------------

def _authorized_code(provider, store, client, scopes=("memory:read",)):
    url = anyio.run(lambda: provider.authorize(client, _params(scopes=scopes)))
    pending = store.pop_pending(url.split("state_key=")[1])
    return provider.complete_consent(pending), pending


def test_complete_consent_mints_a_single_use_code(provider, store, dcr_client):
    code, _ = _authorized_code(provider, store, dcr_client)
    loaded = anyio.run(lambda: provider.load_authorization_code(dcr_client, code))
    assert loaded is not None and loaded.code_challenge == CHALLENGE
    assert loaded.resource == RESOURCE
    assert anyio.run(lambda: provider.load_authorization_code(dcr_client, code)) is None


def test_exchange_authorization_code_issues_access_and_refresh(provider, store, dcr_client):
    code, _ = _authorized_code(provider, store, dcr_client)
    auth_code = anyio.run(lambda: provider.load_authorization_code(dcr_client, code))
    tokens = anyio.run(lambda: provider.exchange_authorization_code(dcr_client, auth_code))
    assert tokens.access_token and tokens.refresh_token
    assert tokens.token_type == "Bearer"
    assert tokens.expires_in == 8 * 3600
    access = anyio.run(lambda: provider.load_access_token(tokens.access_token))
    assert access.resource == RESOURCE
    assert access.subject == "owner"
    assert access.scopes == ["memory:read"]


def test_exchange_authorization_code_rejects_a_resource_that_no_longer_matches(provider, store, dcr_client):
    from mcp.server.auth.provider import TokenError
    code, _ = _authorized_code(provider, store, dcr_client)
    auth_code = anyio.run(lambda: provider.load_authorization_code(dcr_client, code))
    auth_code.resource = "https://other.test/mcp"
    with pytest.raises(TokenError) as exc:
        anyio.run(lambda: provider.exchange_authorization_code(dcr_client, auth_code))
    assert exc.value.error == "invalid_target"


def test_refresh_rotates_both_tokens(provider, store, dcr_client):
    code, _ = _authorized_code(provider, store, dcr_client)
    auth_code = anyio.run(lambda: provider.load_authorization_code(dcr_client, code))
    first = anyio.run(lambda: provider.exchange_authorization_code(dcr_client, auth_code))
    rt = anyio.run(lambda: provider.load_refresh_token(dcr_client, first.refresh_token))
    second = anyio.run(lambda: provider.exchange_refresh_token(dcr_client, rt, ["memory:read"]))
    assert second.access_token != first.access_token
    assert second.refresh_token != first.refresh_token
    # the old refresh token is gone
    assert anyio.run(lambda: provider.load_refresh_token(dcr_client, first.refresh_token)) is None


def test_load_access_token_returns_none_when_expired(provider, store, dcr_client):
    code, _ = _authorized_code(provider, store, dcr_client)
    auth_code = anyio.run(lambda: provider.load_authorization_code(dcr_client, code))
    tokens = anyio.run(lambda: provider.exchange_authorization_code(dcr_client, auth_code))
    record = store.get_token(tokens.access_token)
    record["expires_at"] = 1.0
    store.put_token(tokens.access_token, record)
    assert anyio.run(lambda: provider.load_access_token(tokens.access_token)) is None


def _refresh_token_in_the_store(store, token, client_id="client-1", scopes=("memory:read",)):
    store.put_token(token, {"kind": "refresh", "client_id": client_id, "subject": "owner",
                            "scopes": list(scopes), "audience": RESOURCE, "expires_at": 4e9})


def test_only_one_of_many_simultaneous_refreshes_wins(provider, store, dcr_client):
    """Rotation has to be atomic, not read-then-delete. Four callers present one refresh
    token at the same instant: read-validate-delete lets them all pass the read before any
    of them deletes, so each mints its own live pair -- a stolen refresh token would keep
    working alongside the real client's. Exactly one may win."""
    import threading
    from mcp.server.auth.provider import RefreshToken, TokenError
    from ai_memory_front.store import new_token

    threads = 4
    for trial in range(40):
        token = new_token()
        _refresh_token_in_the_store(store, token)
        rt = RefreshToken(token=token, client_id="client-1", scopes=["memory:read"])
        barrier = threading.Barrier(threads)
        outcomes: "list[str]" = []
        lock = threading.Lock()

        def _spend():
            barrier.wait()
            try:
                anyio.run(lambda: provider.exchange_refresh_token(dcr_client, rt, ["memory:read"]))
                result = "won"
            except TokenError as e:
                result = e.error
            with lock:
                outcomes.append(result)

        workers = [threading.Thread(target=_spend) for _ in range(threads)]
        for w in workers:
            w.start()
        for w in workers:
            w.join()
        assert outcomes.count("won") == 1, f"trial {trial}: {outcomes}"
        assert set(outcomes) == {"won", "invalid_grant"}, f"trial {trial}: {outcomes}"
        # and the spent token is gone
        assert store.get_token(token) is None


def test_revoking_a_refresh_token_kills_its_access_token_too(provider, store, dcr_client):
    """A revocation on a one-owner server means the credential leaked; leaving the sibling
    alive leaves write access usable for the rest of its 8 hours."""
    code, _ = _authorized_code(provider, store, dcr_client)
    auth_code = anyio.run(lambda: provider.load_authorization_code(dcr_client, code))
    tokens = anyio.run(lambda: provider.exchange_authorization_code(dcr_client, auth_code))
    rt = anyio.run(lambda: provider.load_refresh_token(dcr_client, tokens.refresh_token))
    anyio.run(lambda: provider.revoke_token(rt))
    assert anyio.run(lambda: provider.load_access_token(tokens.access_token)) is None
    assert anyio.run(lambda: provider.load_refresh_token(dcr_client, tokens.refresh_token)) is None


def test_revoking_an_access_token_kills_the_refresh_token_and_older_pairs(provider, store, dcr_client):
    code, _ = _authorized_code(provider, store, dcr_client)
    auth_code = anyio.run(lambda: provider.load_authorization_code(dcr_client, code))
    first = anyio.run(lambda: provider.exchange_authorization_code(dcr_client, auth_code))
    rt = anyio.run(lambda: provider.load_refresh_token(dcr_client, first.refresh_token))
    second = anyio.run(lambda: provider.exchange_refresh_token(dcr_client, rt, ["memory:read"]))
    access = anyio.run(lambda: provider.load_access_token(second.access_token))
    anyio.run(lambda: provider.revoke_token(access))
    for token in (first.access_token, second.access_token):
        assert anyio.run(lambda t=token: provider.load_access_token(t)) is None
    assert anyio.run(lambda: provider.load_refresh_token(dcr_client, second.refresh_token)) is None


def test_revoking_one_clients_token_leaves_another_clients_alone(provider, store, dcr_client):
    from mcp.server.auth.provider import RefreshToken
    from ai_memory_front.store import new_token
    mine, theirs = new_token(), new_token()
    _refresh_token_in_the_store(store, mine)
    _refresh_token_in_the_store(store, theirs, client_id="client-2")
    anyio.run(lambda: provider.revoke_token(
        RefreshToken(token=mine, client_id="client-1", scopes=["memory:read"])))
    assert store.get_token(mine) is None
    assert store.get_token(theirs) is not None


def test_revoke_token_removes_it(provider, store, dcr_client):
    code, _ = _authorized_code(provider, store, dcr_client)
    auth_code = anyio.run(lambda: provider.load_authorization_code(dcr_client, code))
    tokens = anyio.run(lambda: provider.exchange_authorization_code(dcr_client, auth_code))
    access = anyio.run(lambda: provider.load_access_token(tokens.access_token))
    anyio.run(lambda: provider.revoke_token(access))
    assert anyio.run(lambda: provider.load_access_token(tokens.access_token)) is None


def test_write_scope_is_granted_only_when_asked_for(provider, store, dcr_client):
    code, _ = _authorized_code(provider, store, dcr_client, scopes=("memory:read", "memory:write"))
    auth_code = anyio.run(lambda: provider.load_authorization_code(dcr_client, code))
    tokens = anyio.run(lambda: provider.exchange_authorization_code(dcr_client, auth_code))
    access = anyio.run(lambda: provider.load_access_token(tokens.access_token))
    assert access.scopes == ["memory:read", "memory:write"]


# --- a CIMD fetch that fails is a 400-class refusal, never a 500 ------------

def test_get_client_survives_a_transport_error_from_the_cimd_fetch(provider, monkeypatch):
    """A connect/timeout/protocol error from httpx2 is not a CimdError. It must still
    end as `None` (the SDK answers invalid_client) rather than escaping as a 500."""
    import ai_memory_front.provider as P

    class _Boom(Exception):
        pass

    async def _fetch(url, allowlist):
        raise _Boom("connection refused")

    monkeypatch.setattr(P, "fetch_cimd", _fetch)
    assert anyio.run(lambda: provider.get_client("https://claude.ai/meta.json")) is None


def test_get_client_lets_a_cancellation_through(provider, monkeypatch):
    """Broad `except Exception` must not swallow task cancellation (asyncio.CancelledError
    is a BaseException, so `except Exception` is already the right net -- pinned here)."""
    import asyncio

    import ai_memory_front.provider as P

    async def _fetch(url, allowlist):
        raise asyncio.CancelledError()

    monkeypatch.setattr(P, "fetch_cimd", _fetch)
    with pytest.raises(asyncio.CancelledError):
        anyio.run(lambda: provider.get_client("https://claude.ai/meta.json"))


# --- CIMD redirect URIs are bound to the client_id's origin and capped ------

def _cimd(monkeypatch, doc):
    import ai_memory_front.provider as P

    async def _fetch(url, allowlist):
        return doc

    monkeypatch.setattr(P, "fetch_cimd", _fetch)


def test_get_client_refuses_a_cimd_redirect_uri_on_another_origin(provider, monkeypatch, store):
    _cimd(monkeypatch, {"client_name": "Claude",
                        "redirect_uris": [REDIRECT, "https://evil.test/callback"]})
    assert anyio.run(lambda: provider.get_client("https://claude.ai/meta.json")) is None
    assert store.get_client("https://claude.ai/meta.json") is None


def test_get_client_refuses_a_cimd_redirect_uri_on_another_allowlisted_host(provider, monkeypatch):
    """Even a sibling on the allowlist is not this client's origin."""
    _cimd(monkeypatch, {"redirect_uris": ["https://sub.claude.ai/callback"]})
    assert anyio.run(lambda: provider.get_client("https://claude.ai/meta.json")) is None


def test_get_client_refuses_a_cimd_document_with_too_many_redirect_uris(provider, monkeypatch):
    from ai_memory_front.provider import MAX_CIMD_REDIRECT_URIS
    _cimd(monkeypatch, {"redirect_uris": [f"https://claude.ai/cb/{i}"
                                          for i in range(MAX_CIMD_REDIRECT_URIS + 1)]})
    assert anyio.run(lambda: provider.get_client("https://claude.ai/meta.json")) is None


def test_get_client_accepts_a_cimd_document_at_the_redirect_uri_cap(provider, monkeypatch):
    from ai_memory_front.provider import MAX_CIMD_REDIRECT_URIS
    _cimd(monkeypatch, {"redirect_uris": [f"https://claude.ai/cb/{i}"
                                          for i in range(MAX_CIMD_REDIRECT_URIS)]})
    client = anyio.run(lambda: provider.get_client("https://claude.ai/meta.json"))
    assert client is not None and len(client.redirect_uris) == MAX_CIMD_REDIRECT_URIS


# --- the DCR cap is enforced inside the locked mutation, not before it ------

def _dcr_info(i):
    from mcp.shared.auth import OAuthClientInformationFull
    return OAuthClientInformationFull(
        client_id=f"c{i}", client_secret="s", redirect_uris=[REDIRECT],
        scope="memory:read", token_endpoint_auth_method="client_secret_post")


def test_register_client_reads_the_cap_from_the_store_at_write_time(provider, store):
    """Clients that appeared without going through register_client still count: the cap is
    decided against what the store holds when the record is written, not against anything
    counted earlier."""
    from mcp.server.auth.provider import RegistrationError
    from ai_memory_front.store import MAX_DCR_CLIENTS

    for i in range(MAX_DCR_CLIENTS):
        store.put_client(f"pre{i}", {"kind": "dcr", "client_id": f"pre{i}",
                                     "redirect_uris": [REDIRECT], "scope": "memory:read",
                                     "expires_at": 4e9})
    with pytest.raises(RegistrationError) as exc:
        anyio.run(lambda: provider.register_client(_dcr_info(99)))
    assert exc.value.error == "invalid_client_metadata"
    assert store.get_client("c99") is None


def test_concurrent_registrations_cannot_exceed_the_cap(provider, store):
    """The check-then-put race: `live_dcr_client_count` releases the lock before the write,
    so registrations arriving together all see room. The count and the write have to happen
    inside one guarded mutation."""
    from concurrent.futures import ThreadPoolExecutor
    from mcp.server.auth.provider import RegistrationError
    from ai_memory_front.store import MAX_DCR_CLIENTS

    def _register(i):
        try:
            anyio.run(lambda: provider.register_client(_dcr_info(i)))
            return True
        except RegistrationError:
            return False

    with ThreadPoolExecutor(max_workers=12) as pool:
        accepted = sum(pool.map(_register, range(12)))
    assert accepted == MAX_DCR_CLIENTS
    assert store.live_dcr_client_count() == MAX_DCR_CLIENTS


def test_re_registering_the_same_client_id_does_not_consume_a_second_slot(provider, store):
    from mcp.shared.auth import OAuthClientInformationFull
    from ai_memory_front.store import MAX_DCR_CLIENTS

    def _info(i):
        return OAuthClientInformationFull(
            client_id=f"c{i}", client_secret="s", redirect_uris=[REDIRECT], scope="memory:read")

    for i in range(MAX_DCR_CLIENTS):
        anyio.run(lambda i=i: provider.register_client(_info(i)))
    anyio.run(lambda: provider.register_client(_info(0)))     # an update, not a new client
    assert store.live_dcr_client_count() == MAX_DCR_CLIENTS


# --- granted scopes are always a subset of ALL_SCOPES ----------------------

def test_register_client_clamps_the_requested_scope(provider, store):
    from mcp.shared.auth import OAuthClientInformationFull
    anyio.run(lambda: provider.register_client(OAuthClientInformationFull(
        client_id="greedy", client_secret="s", redirect_uris=[REDIRECT],
        scope="memory:read admin:all memory:write")))
    assert store.get_client("greedy")["scope"] == "memory:read memory:write"


def test_register_client_rejects_a_client_asking_only_for_unknown_scopes(provider, store):
    from mcp.server.auth.provider import RegistrationError
    from mcp.shared.auth import OAuthClientInformationFull
    with pytest.raises(RegistrationError) as exc:
        anyio.run(lambda: provider.register_client(OAuthClientInformationFull(
            client_id="greedy", client_secret="s", redirect_uris=[REDIRECT], scope="admin:all")))
    assert exc.value.error == "invalid_client_metadata"
    assert store.get_client("greedy") is None


def test_authorize_rejects_a_scope_this_server_does_not_issue(provider, dcr_client):
    from mcp.server.auth.provider import AuthorizeError
    with pytest.raises(AuthorizeError) as exc:
        anyio.run(lambda: provider.authorize(dcr_client, _params(scopes=("memory:read", "admin:all"))))
    assert exc.value.error == "invalid_scope"


def test_authorize_with_no_scope_falls_back_to_the_clients_registered_scopes(provider, store, dcr_client):
    url = anyio.run(lambda: provider.authorize(dcr_client, _params(scopes=None)))
    pending = store.pop_pending(url.split("state_key=")[1])
    assert pending["scopes"] == ["memory:read", "memory:write"]


def test_exchange_refresh_token_refuses_to_widen_scope(provider, store, dcr_client):
    from mcp.server.auth.provider import TokenError
    code, _ = _authorized_code(provider, store, dcr_client)
    auth_code = anyio.run(lambda: provider.load_authorization_code(dcr_client, code))
    first = anyio.run(lambda: provider.exchange_authorization_code(dcr_client, auth_code))
    rt = anyio.run(lambda: provider.load_refresh_token(dcr_client, first.refresh_token))
    with pytest.raises(TokenError) as exc:
        anyio.run(lambda: provider.exchange_refresh_token(dcr_client, rt, ["memory:read", "memory:write"]))
    assert exc.value.error == "invalid_scope"
    # the refused exchange left the presented refresh token alive
    assert anyio.run(lambda: provider.load_refresh_token(dcr_client, first.refresh_token)) is not None


def test_exchange_refresh_token_refuses_a_scope_this_server_does_not_issue(provider, store, dcr_client):
    """Refused, not silently dropped: a client must never think it got what it asked for."""
    from mcp.server.auth.provider import TokenError
    code, _ = _authorized_code(provider, store, dcr_client)
    auth_code = anyio.run(lambda: provider.load_authorization_code(dcr_client, code))
    first = anyio.run(lambda: provider.exchange_authorization_code(dcr_client, auth_code))
    rt = anyio.run(lambda: provider.load_refresh_token(dcr_client, first.refresh_token))
    with pytest.raises(TokenError) as exc:
        anyio.run(lambda: provider.exchange_refresh_token(dcr_client, rt, ["memory:read", "admin:all"]))
    assert exc.value.error == "invalid_scope"


def test_exchange_refresh_token_refuses_an_access_token_and_another_clients_token(provider, store, dcr_client):
    """The store is re-read and both bindings re-checked, so neither an access token
    dressed as a refresh token nor another client's refresh token rotates into a pair."""
    from mcp.server.auth.provider import RefreshToken, TokenError
    from mcp.shared.auth import OAuthClientInformationFull
    code, _ = _authorized_code(provider, store, dcr_client)
    auth_code = anyio.run(lambda: provider.load_authorization_code(dcr_client, code))
    first = anyio.run(lambda: provider.exchange_authorization_code(dcr_client, auth_code))

    as_refresh = RefreshToken(token=first.access_token, client_id="client-1", scopes=["memory:read"])
    with pytest.raises(TokenError) as exc:
        anyio.run(lambda: provider.exchange_refresh_token(dcr_client, as_refresh, ["memory:read"]))
    assert exc.value.error == "invalid_grant"

    rt = anyio.run(lambda: provider.load_refresh_token(dcr_client, first.refresh_token))
    other = OAuthClientInformationFull(client_id="client-2", redirect_uris=[REDIRECT])
    with pytest.raises(TokenError) as exc:
        anyio.run(lambda: provider.exchange_refresh_token(other, rt, ["memory:read"]))
    assert exc.value.error == "invalid_grant"
    # neither refusal destroyed the real token
    assert anyio.run(lambda: provider.load_refresh_token(dcr_client, first.refresh_token)) is not None


def test_authorize_refuses_to_park_a_grant_with_no_usable_scope(provider, store):
    """A hand-edited or scopeless client record must not produce a token that can do
    nothing at all."""
    from mcp.server.auth.provider import AuthorizeError
    store.put_client("scopeless", {"kind": "dcr", "client_id": "scopeless",
                                   "redirect_uris": [REDIRECT], "scope": "admin:all",
                                   "expires_at": 4e9})
    client = anyio.run(lambda: provider.get_client("scopeless"))
    with pytest.raises(AuthorizeError) as exc:
        anyio.run(lambda: provider.authorize(client, _params(scopes=None)))
    assert exc.value.error == "invalid_scope"


def test_exchange_refresh_token_keeps_the_scopes_when_none_are_requested(provider, store, dcr_client):
    code, _ = _authorized_code(provider, store, dcr_client, scopes=("memory:read", "memory:write"))
    auth_code = anyio.run(lambda: provider.load_authorization_code(dcr_client, code))
    first = anyio.run(lambda: provider.exchange_authorization_code(dcr_client, auth_code))
    rt = anyio.run(lambda: provider.load_refresh_token(dcr_client, first.refresh_token))
    second = anyio.run(lambda: provider.exchange_refresh_token(dcr_client, rt, []))
    access = anyio.run(lambda: provider.load_access_token(second.access_token))
    assert access.scopes == ["memory:read", "memory:write"]


# --- odds and ends the flow depends on -------------------------------------

def test_load_authorization_code_refuses_another_clients_code(provider, store, dcr_client):
    from mcp.shared.auth import OAuthClientInformationFull
    code, _ = _authorized_code(provider, store, dcr_client)
    other = OAuthClientInformationFull(client_id="client-2", redirect_uris=[REDIRECT])
    assert anyio.run(lambda: provider.load_authorization_code(other, code)) is None


def test_load_refresh_token_refuses_an_access_token(provider, store, dcr_client):
    """The two live in one section keyed by hash; only `kind` tells them apart."""
    code, _ = _authorized_code(provider, store, dcr_client)
    auth_code = anyio.run(lambda: provider.load_authorization_code(dcr_client, code))
    tokens = anyio.run(lambda: provider.exchange_authorization_code(dcr_client, auth_code))
    assert anyio.run(lambda: provider.load_refresh_token(dcr_client, tokens.access_token)) is None
    assert anyio.run(lambda: provider.load_access_token(tokens.refresh_token)) is None


def test_get_client_treats_an_expired_dcr_client_as_absent(provider, store):
    store.put_client("stale", {"kind": "dcr", "client_id": "stale", "redirect_uris": [REDIRECT],
                               "scope": "memory:read", "expires_at": 1.0})
    assert anyio.run(lambda: provider.get_client("stale")) is None


# --- TTLs, driven by the injected clock rather than by editing expires_at --

class _Clock:
    def __init__(self, t: float = 1_700_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


@pytest.fixture
def clock():
    return _Clock()


@pytest.fixture
def clocked(settings, store, clock):
    from ai_memory_front.provider import MemoryAuthProvider
    return MemoryAuthProvider(settings, store, now=clock)


def test_the_pending_consent_state_expires_after_state_ttl(clocked, store, clock, dcr_client):
    from ai_memory_front.store import STATE_TTL_S
    url = anyio.run(lambda: clocked.authorize(dcr_client, _params()))
    state_key = url.split("state_key=")[1]
    clock.advance(STATE_TTL_S - 1)
    assert store.pop_pending(state_key, now=clock()) is not None

    url = anyio.run(lambda: clocked.authorize(dcr_client, _params()))
    state_key = url.split("state_key=")[1]
    clock.advance(STATE_TTL_S + 1)
    assert store.pop_pending(state_key, now=clock()) is None


def test_an_authorization_code_expires_after_code_ttl(clocked, store, clock, dcr_client):
    from ai_memory_front.store import CODE_TTL_S
    url = anyio.run(lambda: clocked.authorize(dcr_client, _params()))
    pending = store.pop_pending(url.split("state_key=")[1], now=clock())
    code = clocked.complete_consent(pending)
    clock.advance(CODE_TTL_S + 1)
    assert anyio.run(lambda: clocked.load_authorization_code(dcr_client, code)) is None


def test_an_access_token_expires_after_access_ttl_and_its_refresh_outlives_it(clocked, store, clock, dcr_client):
    from ai_memory_front.store import ACCESS_TTL_S
    url = anyio.run(lambda: clocked.authorize(dcr_client, _params()))
    pending = store.pop_pending(url.split("state_key=")[1], now=clock())
    code = clocked.complete_consent(pending)
    auth_code = anyio.run(lambda: clocked.load_authorization_code(dcr_client, code))
    tokens = anyio.run(lambda: clocked.exchange_authorization_code(dcr_client, auth_code))
    clock.advance(ACCESS_TTL_S + 1)
    assert anyio.run(lambda: clocked.load_access_token(tokens.access_token)) is None
    # the 30-day refresh token is still good, which is what makes the 8-hour access TTL cheap
    rt = anyio.run(lambda: clocked.load_refresh_token(dcr_client, tokens.refresh_token))
    assert rt is not None
    fresh = anyio.run(lambda: clocked.exchange_refresh_token(dcr_client, rt, ["memory:read"]))
    assert anyio.run(lambda: clocked.load_access_token(fresh.access_token)) is not None


def test_exchange_authorization_code_touches_the_client_expiry(provider, store, dcr_client):
    code, _ = _authorized_code(provider, store, dcr_client)
    auth_code = anyio.run(lambda: provider.load_authorization_code(dcr_client, code))
    before = store.get_client("client-1")["expires_at"]
    anyio.run(lambda: provider.exchange_authorization_code(dcr_client, auth_code))
    assert store.get_client("client-1")["expires_at"] != before


# --- consent page ----------------------------------------------------------

import urllib.parse

import httpx2
from starlette.applications import Starlette


@pytest.fixture
def consent_app(settings, store, provider):
    from ai_memory_front.consent import consent_routes, reset_ip_limits
    reset_ip_limits()
    yield Starlette(routes=consent_routes(settings, store, provider))
    reset_ip_limits()


_REAL_ASYNC_CLIENT = httpx2.AsyncClient
"""Captured at import, before any test can monkeypatch it.

The forwarding tests near the end of this file replace `AsyncClient` on the shared `httpx2`
module object to stand in for the tunnel. `_client()` looks the class up at call time, so
without this capture a test that installs the upstream recorder and then drives
/authorize -> /consent -> /token would push its own driver requests into the recorder
instead of into the app. `tests/test_mcp_front_proxy.py` keeps the same guard.
"""


def _client(app):
    return _REAL_ASYNC_CLIENT(transport=httpx2.ASGITransport(app=app),
                              base_url="https://mcp.example.net", follow_redirects=False)


def _pending_state_key(provider, dcr_client):
    url = anyio.run(lambda: provider.authorize(dcr_client, _params()))
    return url.split("state_key=")[1]


def test_consent_get_renders_the_client_name_and_redirect_host(consent_app, provider, dcr_client):
    key = _pending_state_key(provider, dcr_client)

    async def _go():
        async with _client(consent_app) as c:
            return await c.get(f"/consent?state_key={key}")

    r = anyio.run(_go)
    assert r.status_code == 200
    body = r.content.decode()
    assert "Claude" in body and "claude.ai" in body
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY"


def test_consent_get_404s_an_unknown_state_key(consent_app):
    async def _go():
        async with _client(consent_app) as c:
            return await c.get("/consent?state_key=nope")

    assert anyio.run(_go).status_code == 404


def test_consent_post_with_the_right_passphrase_redirects_with_code_state_and_iss(
        consent_app, provider, dcr_client):
    key = _pending_state_key(provider, dcr_client)

    async def _go():
        async with _client(consent_app) as c:
            return await c.post("/consent", data={"state_key": key,
                                                  "passphrase": ENV["AI_MEMORY_MCP_PASSPHRASE"]})

    r = anyio.run(_go)
    assert r.status_code == 302
    target = urllib.parse.urlparse(r.headers["location"])
    query = urllib.parse.parse_qs(target.query)
    assert f"{target.scheme}://{target.netloc}{target.path}" == REDIRECT
    assert query["state"] == ["client-state"]
    assert query["iss"] == ["https://mcp.example.net"]
    assert len(query["code"][0]) >= 40


def test_consent_post_code_is_usable_exactly_once(consent_app, provider, store, dcr_client):
    key = _pending_state_key(provider, dcr_client)

    async def _go():
        async with _client(consent_app) as c:
            return await c.post("/consent", data={"state_key": key,
                                                  "passphrase": ENV["AI_MEMORY_MCP_PASSPHRASE"]})

    r = anyio.run(_go)
    code = urllib.parse.parse_qs(urllib.parse.urlparse(r.headers["location"]).query)["code"][0]
    assert anyio.run(lambda: provider.load_authorization_code(dcr_client, code)) is not None
    assert anyio.run(lambda: provider.load_authorization_code(dcr_client, code)) is None


def test_consent_post_with_a_wrong_passphrase_does_not_burn_the_pending_state(
        consent_app, provider, dcr_client, monkeypatch):
    import ai_memory_front.consent as CN
    monkeypatch.setattr(CN, "WRONG_PASSPHRASE_DELAY_S", 0.0)
    key = _pending_state_key(provider, dcr_client)

    async def _go(passphrase):
        async with _client(consent_app) as c:
            return await c.post("/consent", data={"state_key": key, "passphrase": passphrase})

    bad = anyio.run(lambda: _go("wrong"))
    assert bad.status_code == 401
    good = anyio.run(lambda: _go(ENV["AI_MEMORY_MCP_PASSPHRASE"]))
    assert good.status_code == 302


def test_consent_post_state_key_is_single_use(consent_app, provider, dcr_client):
    key = _pending_state_key(provider, dcr_client)

    async def _go():
        async with _client(consent_app) as c:
            return await c.post("/consent", data={"state_key": key,
                                                  "passphrase": ENV["AI_MEMORY_MCP_PASSPHRASE"]})

    assert anyio.run(_go).status_code == 302
    assert anyio.run(_go).status_code == 404


def test_consent_post_expired_state_key_is_refused(consent_app, provider, store, dcr_client):
    key = _pending_state_key(provider, dcr_client)
    record = store.pop_pending(key)
    record["expires_at"] = 1.0
    store.put_pending(key, record)

    async def _go():
        async with _client(consent_app) as c:
            return await c.post("/consent", data={"state_key": key,
                                                  "passphrase": ENV["AI_MEMORY_MCP_PASSPHRASE"]})

    assert anyio.run(_go).status_code == 404


def test_consent_post_rate_limits_wrong_passphrases_by_source_ip(
        consent_app, provider, dcr_client, monkeypatch):
    import ai_memory_front.consent as CN
    monkeypatch.setattr(CN, "WRONG_PASSPHRASE_DELAY_S", 0.0)
    key = _pending_state_key(provider, dcr_client)

    async def _go():
        async with _client(consent_app) as c:
            return await c.post("/consent", data={"state_key": key, "passphrase": "wrong"},
                                headers={"X-Forwarded-For": "198.51.100.7"})

    for _ in range(CN.IP_MAX_FAILURES):
        assert anyio.run(_go).status_code == 401
    assert anyio.run(_go).status_code == 429


def _consent_client(app, peer):
    """A driver bound to a specific ASGI peer, so each test caller looks like its own IP."""
    return _REAL_ASYNC_CLIENT(
        transport=httpx2.ASGITransport(app=app, client=(peer, 51000)),
        base_url="https://mcp.example.net", follow_redirects=False)


def test_the_consent_lockout_bucket_is_the_source_ip_not_one_global_counter(
        consent_app, provider, dcr_client, monkeypatch):
    """"Per-IP" asserted, not assumed.

    The suite proved "locks out after 5 failures" but never that the bucket is the caller.
    Collapsing `_source_ip` to a constant passes that older test and turns the lockout into
    an unauthenticated self-DoS: five wrong guesses from anywhere lock the owner out of the
    only consent path for 300 s, refreshable forever.
    """
    import ai_memory_front.consent as CN
    monkeypatch.setattr(CN, "WRONG_PASSPHRASE_DELAY_S", 0.0)

    def _attempt(peer, key):
        async def _go():
            async with _consent_client(consent_app, peer) as c:
                return await c.post("/consent", data={"state_key": key, "passphrase": "wrong"})

        return anyio.run(_go)

    attacker_key = _pending_state_key(provider, dcr_client)
    for _ in range(CN.IP_MAX_FAILURES):
        assert _attempt("198.51.100.7", attacker_key).status_code == 401
    assert _attempt("198.51.100.7", attacker_key).status_code == 429      # attacker locked

    owner_key = _pending_state_key(provider, dcr_client)
    assert _attempt("203.0.113.9", owner_key).status_code == 401          # owner unaffected


def test_ipv6_addresses_in_one_slash_64_share_one_consent_lockout_bucket(
        consent_app, provider, dcr_client, monkeypatch):
    """The lockout bucket is the same key the admission cap uses, so one IPv6 /64 is one
    caller. Keyed on the full address, a host that owns a /64 picked a fresh address per
    guess and the lockout never engaged -- unlimited passphrase guesses on a live state
    key. The owner on another prefix is untouched."""
    import ai_memory_front.consent as CN
    monkeypatch.setattr(CN, "WRONG_PASSPHRASE_DELAY_S", 0.0)

    def _attempt(peer, key):
        async def _go():
            async with _consent_client(consent_app, peer) as c:
                return await c.post("/consent", data={"state_key": key, "passphrase": "wrong"})

        return anyio.run(_go)

    attacker_key = _pending_state_key(provider, dcr_client)
    for i in range(CN.IP_MAX_FAILURES):
        assert _attempt(f"2001:db8:1:2::{i + 1:x}", attacker_key).status_code == 401
    assert _attempt("2001:db8:1:2::ffff", attacker_key).status_code == 429   # same /64: locked

    owner_key = _pending_state_key(provider, dcr_client)
    assert _attempt("2001:db8:1:3::1", owner_key).status_code == 401         # other /64: fine


def test_a_forged_x_forwarded_for_cannot_move_the_consent_lockout_bucket(
        consent_app, provider, dcr_client, monkeypatch):
    """`_source_ip` must not re-parse the header.

    It used to take the last `X-Forwarded-For` hop from any peer, so a caller reaching the
    app's port directly picked its own bucket -- a fresh one per guess. uvicorn has already
    resolved the trusted peer into `scope["client"]`; anything that reads the header again
    here can only be wrong. Locked out, the same peer keeps getting 429 whatever it claims.
    """
    import ai_memory_front.consent as CN
    monkeypatch.setattr(CN, "WRONG_PASSPHRASE_DELAY_S", 0.0)
    key = _pending_state_key(provider, dcr_client)

    def _attempt(headers=None):
        async def _go():
            async with _consent_client(consent_app, "198.51.100.7") as c:
                return await c.post("/consent", data={"state_key": key, "passphrase": "wrong"},
                                    headers=headers or {})

        return anyio.run(_go)

    for _ in range(CN.IP_MAX_FAILURES):
        assert _attempt().status_code == 401
    assert _attempt().status_code == 429

    for forged in ("10.0.0.1", "10.0.0.2", "203.0.113.1, 10.0.0.3"):
        assert _attempt({"X-Forwarded-For": forged}).status_code == 429


def test_consent_post_delays_a_wrong_passphrase(consent_app, provider, dcr_client, monkeypatch):
    import ai_memory_front.consent as CN
    slept = []
    monkeypatch.setattr(CN.anyio, "sleep", lambda s: slept.append(s) or _noop())
    key = _pending_state_key(provider, dcr_client)

    async def _noop():
        return None

    async def _go():
        async with _client(consent_app) as c:
            return await c.post("/consent", data={"state_key": key, "passphrase": "wrong"})

    anyio.run(_go)
    assert slept == [CN.WRONG_PASSPHRASE_DELAY_S]


def test_consent_ignores_a_redirect_uri_supplied_in_the_form(consent_app, provider, dcr_client):
    """The code goes to the redirect_uri stored at /authorize, never to one posted here."""
    key = _pending_state_key(provider, dcr_client)

    async def _go():
        async with _client(consent_app) as c:
            return await c.post("/consent", data={"state_key": key,
                                                  "passphrase": ENV["AI_MEMORY_MCP_PASSPHRASE"],
                                                  "redirect_uri": "https://evil.test/steal"})

    location = anyio.run(_go).headers["location"]
    assert location.startswith(REDIRECT)
    assert "evil.test" not in location


def test_render_consent_escapes_the_client_name():
    from ai_memory_front.consent import render_consent
    html = render_consent("<script>alert(1)</script>", "claude.ai", "k", None)
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html


# --- ruling 6: the page must show the scopes actually being granted --------

def _consent_body(app, key):
    async def _go():
        async with _client(app) as c:
            return await c.get(f"/consent?state_key={key}")

    return anyio.run(_go).content.decode()


def test_consent_get_shows_the_scopes_the_grant_would_carry(consent_app, provider, dcr_client):
    """Ruling 6: an omitted `scope` silently defaults to the client's registered set, so a
    client that never asked for memory:write can still be about to receive it. This page is
    the only place the owner is told, so it has to name the parked scopes."""
    url = anyio.run(lambda: provider.authorize(dcr_client, _params(scopes=None)))
    body = _consent_body(consent_app, url.split("state_key=")[1])
    assert "memory:read" in body
    assert "memory:write" in body


def test_consent_get_does_not_show_a_scope_that_was_not_requested(consent_app, provider, dcr_client):
    """The parked scopes, not the client's registered ones: this client is registered for
    both but asked only for memory:read, and the page must not claim otherwise."""
    body = _consent_body(consent_app, _pending_state_key(provider, dcr_client))
    assert "memory:read" in body
    assert "memory:write" not in body


def test_render_consent_escapes_the_redirect_host_and_scopes():
    """Both come from a remote client's metadata document; assume they carry markup."""
    from ai_memory_front.consent import render_consent
    html = render_consent("Claude", '"><img src=x onerror=alert(1)>', "k", None,
                          scopes=["<b>memory:read</b>"])
    assert "<img" not in html
    assert "<b>memory:read</b>" not in html
    assert "&lt;img" in html and "&lt;b&gt;" in html


# --- no passphrase oracle for a caller who holds no state key --------------

def test_consent_post_never_compares_the_passphrase_for_an_unknown_state_key(
        consent_app, provider, dcr_client, monkeypatch):
    """The pending lookup runs first. Otherwise a wrong guess sleeps and a right one does
    not, and a caller with no state key reads the passphrase off the latency -- while the
    right guess costs nothing against the per-IP limiter, because only wrong ones count."""
    import ai_memory_front.consent as CN
    slept = []

    async def _noop():
        return None

    monkeypatch.setattr(CN.anyio, "sleep", lambda s: slept.append(s) or _noop())

    async def _go(passphrase):
        async with _client(consent_app) as c:
            return await c.post("/consent", data={"state_key": "nope", "passphrase": passphrase},
                                headers={"X-Forwarded-For": "198.51.100.8"})

    wrong = anyio.run(lambda: _go("wrong"))
    right = anyio.run(lambda: _go(ENV["AI_MEMORY_MCP_PASSPHRASE"]))
    assert (wrong.status_code, right.status_code) == (404, 404)
    assert wrong.content == right.content       # and the same page, byte for byte
    assert slept == []                          # neither slept: nothing was compared


# --- the callback URL is built, not concatenated ---------------------------

def _pending_with_redirect(provider, store, dcr_client, redirect_uri):
    """Park a real authorization, then rewrite its stored callback. CIMD lets a client
    declare a redirect_uri with a query string or a fragment; clients.py only requires
    https."""
    key = _pending_state_key(provider, dcr_client)
    record = store.pop_pending(key)
    record["redirect_uri"] = redirect_uri
    store.put_pending(key, record)
    return key


def _location(app, key):
    async def _go():
        async with _client(app) as c:
            return await c.post("/consent", data={"state_key": key,
                                                  "passphrase": ENV["AI_MEMORY_MCP_PASSPHRASE"]})

    r = anyio.run(_go)
    assert r.status_code == 302
    return r.headers["location"]


def test_consent_merges_into_a_callback_that_already_carries_a_query(
        consent_app, provider, store, dcr_client):
    key = _pending_with_redirect(provider, store, dcr_client, "https://claude.ai/cb?tenant=1")
    location = _location(consent_app, key)
    assert location.count("?") == 1
    query = urllib.parse.parse_qs(urllib.parse.urlparse(location).query)
    assert query["tenant"] == ["1"]             # the client's own parameter survives
    assert query["state"] == ["client-state"]
    assert query["iss"] == ["https://mcp.example.net"]
    assert len(query["code"][0]) >= 40


def test_consent_puts_the_code_in_the_query_of_a_callback_that_carries_a_fragment(
        consent_app, provider, store, dcr_client):
    """Appending after a `#` would bury the code in the fragment, which never reaches the
    client's server."""
    key = _pending_with_redirect(provider, store, dcr_client, "https://claude.ai/cb#done")
    location = _location(consent_app, key)
    target = urllib.parse.urlparse(location)
    assert target.fragment == "done"
    assert "code" not in target.fragment
    assert len(urllib.parse.parse_qs(target.query)["code"][0]) >= 40


# --- the per-IP failure map is bounded and cleared on success --------------

def test_a_successful_consent_clears_that_ips_failures(consent_app, provider, dcr_client,
                                                       monkeypatch):
    """Four typos then the right passphrase must not leave the owner one mistake from a
    lockout for the rest of the window."""
    import ai_memory_front.consent as CN
    monkeypatch.setattr(CN, "WRONG_PASSPHRASE_DELAY_S", 0.0)
    ip = {"X-Forwarded-For": "198.51.100.7"}

    async def _post(key, passphrase):
        async with _client(consent_app) as c:
            return await c.post("/consent", data={"state_key": key, "passphrase": passphrase},
                                headers=ip)

    first = _pending_state_key(provider, dcr_client)
    for _ in range(CN.IP_MAX_FAILURES - 1):
        assert anyio.run(lambda: _post(first, "wrong")).status_code == 401
    assert anyio.run(lambda: _post(first, ENV["AI_MEMORY_MCP_PASSPHRASE"])).status_code == 302
    assert "198.51.100.7" not in CN._FAILURES

    second = _pending_state_key(provider, dcr_client)
    for _ in range(CN.IP_MAX_FAILURES):
        assert anyio.run(lambda: _post(second, "wrong")).status_code == 401
    assert anyio.run(lambda: _post(second, "wrong")).status_code == 429


def test_failure_entries_are_dropped_once_their_window_has_passed():
    """The map is swept whole, not just the entry being looked at: otherwise one entry per
    IP that ever failed lives until that same IP comes back."""
    import ai_memory_front.consent as CN
    CN.reset_ip_limits()
    try:
        CN._record_failure("198.51.100.9", now=1000.0)
        assert CN._too_many_failures("203.0.113.1", now=1000.0) is False
        assert "198.51.100.9" in CN._FAILURES
        CN._too_many_failures("203.0.113.1", now=1000.0 + CN.IP_WINDOW_S + 1)
        assert CN._FAILURES == {}
    finally:
        CN.reset_ip_limits()


# --- every response, not just the 200, is locked down ----------------------

def test_every_consent_response_carries_the_security_headers(consent_app, provider,
                                                             dcr_client, monkeypatch):
    import ai_memory_front.consent as CN
    monkeypatch.setattr(CN, "WRONG_PASSPHRASE_DELAY_S", 0.0)
    ip = {"X-Forwarded-For": "198.51.100.11"}

    async def _post(key, passphrase):
        async with _client(consent_app) as c:
            return await c.post("/consent", data={"state_key": key, "passphrase": passphrase},
                                headers=ip)

    async def _get(key):
        async with _client(consent_app) as c:
            return await c.get(f"/consent?state_key={key}", headers=ip)

    key = _pending_state_key(provider, dcr_client)
    seen = {
        200: anyio.run(lambda: _get(key)),
        401: anyio.run(lambda: _post(key, "wrong")),
        302: anyio.run(lambda: _post(key, ENV["AI_MEMORY_MCP_PASSPHRASE"])),
    }
    seen[404] = anyio.run(lambda: _get("nope"))
    burn = _pending_state_key(provider, dcr_client)
    for _ in range(CN.IP_MAX_FAILURES):
        anyio.run(lambda: _post(burn, "wrong"))
    seen[429] = anyio.run(lambda: _post(burn, "wrong"))

    for status, response in seen.items():
        assert response.status_code == status
        for name, value in CN.CONSENT_HEADERS.items():
            assert response.headers[name.lower()] == value, (status, name)


# --- discovery metadata ----------------------------------------------------

@pytest.fixture
def metadata_app(settings):
    from ai_memory_front.metadata import authorization_server_routes, protected_resource_routes
    return Starlette(routes=protected_resource_routes(settings) + authorization_server_routes(settings))


def _get(app, path):
    async def _go():
        async with _client(app) as c:
            return await c.get(path)

    return anyio.run(_go)


def test_protected_resource_metadata_is_served_at_the_rfc9728_path(metadata_app):
    r = _get(metadata_app, "/.well-known/oauth-protected-resource/mcp")
    assert r.status_code == 200
    doc = r.json()
    assert doc["resource"] == RESOURCE
    assert doc["authorization_servers"] == ["https://mcp.example.net"]
    assert doc["scopes_supported"] == ["memory:read"]


def test_protected_resource_metadata_is_also_served_at_the_bare_path(metadata_app):
    r = _get(metadata_app, "/.well-known/oauth-protected-resource")
    assert r.status_code == 200
    assert r.json()["resource"] == RESOURCE


def test_authorization_server_metadata_advertises_pkce_and_cimd(metadata_app):
    doc = _get(metadata_app, "/.well-known/oauth-authorization-server").json()
    assert doc["issuer"] == "https://mcp.example.net"
    assert doc["authorization_endpoint"] == "https://mcp.example.net/authorize"
    assert doc["token_endpoint"] == "https://mcp.example.net/token"
    assert doc["registration_endpoint"] == "https://mcp.example.net/register"
    assert doc["code_challenge_methods_supported"] == ["S256"]
    assert doc["client_id_metadata_document_supported"] is True
    assert doc["response_types_supported"] == ["code"]
    assert set(doc["grant_types_supported"]) == {"authorization_code", "refresh_token"}


def test_metadata_never_reflects_a_spoofed_host_header(metadata_app):
    async def _go():
        async with _client(metadata_app) as c:
            return await c.get("/.well-known/oauth-authorization-server",
                               headers={"Host": "evil.test", "X-Forwarded-Host": "evil.test"})

    doc = anyio.run(_go).json()
    assert doc["issuer"] == "https://mcp.example.net"
    assert "evil.test" not in json.dumps(doc)


def test_scopes_supported_lists_only_memory_read(metadata_app):
    """Least privilege: the connector asks for memory:read, and steps up to memory:write
    only when a write is attempted (spec §5 Scopes)."""
    doc = _get(metadata_app, "/.well-known/oauth-protected-resource/mcp").json()
    assert doc["scopes_supported"] == ["memory:read"]


def test_resource_metadata_url_matches_the_rfc9728_path(settings):
    from ai_memory_front.metadata import resource_metadata_url
    assert resource_metadata_url(settings) == \
        "https://mcp.example.net/.well-known/oauth-protected-resource/mcp"


# --- token-request resource enforcement (Ruling 7) --------------------------
#
# TokenHandler forwards `token_request.resource` to the provider only for the JWT-bearer
# grant (mcp/server/auth/handlers/token.py); for the authorization_code and refresh_token
# branches the field is parsed off the wire and then dropped, never reaching the provider.
# MemoryAuthProvider's own resource check therefore re-validates a value it stored on the
# earlier /authorize call, never the `resource` on *this* /token request. This guard is the
# route-level check that closes that gap, meant to wrap whatever /token ASGI app Task 9
# takes from create_auth_routes.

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


def _post_token(app, data):
    async def _go():
        async with _client(app) as c:
            return await c.post("/token", data=data)

    return anyio.run(_go)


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


# --- app assembly + CLI ----------------------------------------------------

@pytest.fixture
def app(settings, store, provider):
    from ai_memory_front import build_app
    return build_app(settings, store=store, provider=provider)


def _raw_request(app, *, method="POST", path="/token", headers=(), body=b"", query=b""):
    """Drive an ASGI app directly, bypassing httpx.

    Two things the driver client cannot do: declare a Content-Length larger than the body
    it actually sends (httpx recomputes it), and hand a bare `AccessLogMiddleware` -- which
    is an ASGI callable, not a Starlette app -- a request. Both are needed below.
    """
    sent = []

    async def _receive():
        return {"type": "http.request", "body": body, "more_body": False}

    async def _send(message):
        sent.append(message)

    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1", "method": method, "scheme": "https", "path": path,
        "raw_path": path.encode(), "root_path": "", "query_string": query,
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers],
        "client": ("203.0.113.9", 51000), "server": ("mcp.example.net", 443),
    }
    anyio.run(lambda: app(scope, _receive, _send))
    start = next(m for m in sent if m["type"] == "http.response.start")
    payload = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start, payload


def test_build_app_registers_every_expected_path(app):
    paths = {getattr(r, "path", None) for r in app.routes}
    assert "/.well-known/oauth-protected-resource/mcp" in paths
    assert "/.well-known/oauth-protected-resource" in paths
    assert "/.well-known/oauth-authorization-server" in paths
    assert {"/authorize", "/token", "/register", "/consent", "/mcp"} <= paths


def test_build_app_serves_exactly_one_authorization_server_metadata_route(app):
    """The SDK's create_auth_routes ships its own copy; ours (with the CIMD flag) must be
    the only one, or the route order decides which document a client sees."""
    hits = [r for r in app.routes
            if getattr(r, "path", None) == "/.well-known/oauth-authorization-server"]
    assert len(hits) == 1


def test_build_app_404s_an_unknown_path(app):
    assert _get(app, "/admin").status_code == 404


def test_build_app_metadata_advertises_cimd(app):
    doc = _get(app, "/.well-known/oauth-authorization-server").json()
    assert doc["client_id_metadata_document_supported"] is True


def test_build_app_mcp_route_is_wired_and_refuses_an_unauthenticated_call(app):
    """The proxy is mounted at settings.mcp_path. No bearer means no upstream request, so
    this reaches no network."""
    start, _ = _raw_request(app, method="POST", path="/mcp",
                            headers=[("content-type", "application/json")], body=b"{}")
    assert start["status"] == 401


# --- the token-resource guard on the REAL SDK /token route ------------------
#
# Task 6 could only prove `enforce_token_resource_route` against a stand-in echo app. These
# drive the actual route create_auth_routes builds, through the actual TokenHandler, so the
# guard is proven where it has to hold.

def _authorize_over_http(app, dcr_client):
    """GET the real /authorize route and return the state_key it parks the request under."""
    query = {
        "response_type": "code", "client_id": dcr_client.client_id, "redirect_uri": REDIRECT,
        "code_challenge": CHALLENGE, "code_challenge_method": "S256", "state": "client-state",
        "scope": "memory:read", "resource": RESOURCE,
    }

    async def _go():
        async with _client(app) as c:
            return await c.get("/authorize", params=query)

    r = anyio.run(_go)
    assert r.status_code == 302, r.text
    location = r.headers["location"]
    assert location.startswith("https://mcp.example.net/consent?state_key="), location
    return location.split("state_key=")[1]


def _consent_over_http(app, state_key):
    """POST the real /consent route with the right passphrase and return the code."""
    async def _go():
        async with _client(app) as c:
            return await c.post("/consent", data={"state_key": state_key,
                                                  "passphrase": ENV["AI_MEMORY_MCP_PASSPHRASE"]})

    r = anyio.run(_go)
    assert r.status_code == 302, r.text
    return urllib.parse.parse_qs(urllib.parse.urlparse(r.headers["location"]).query)["code"][0]


def _fresh_code(app, dcr_client):
    return _consent_over_http(app, _authorize_over_http(app, dcr_client))


def _token_post(app, code, *, headers=None, **extra):
    data = {"grant_type": "authorization_code", "code": code, "client_id": "client-1",
            "client_secret": "sekret", "redirect_uri": REDIRECT, "code_verifier": VERIFIER}
    data.update(extra)

    async def _go():
        async with _client(app) as c:
            return await c.post("/token", data=data, headers=headers or {})

    return anyio.run(_go)


def test_authorize_consent_and_token_issue_a_bearer_token_end_to_end(app, dcr_client):
    """The whole grant over the assembled routes: /authorize parks, /consent mints the code,
    the real /token exchanges it. Also proves the guard replays the form body intact --
    TokenHandler reads it twice (client auth, then the grant) after the guard drained it."""
    r = _token_post(app, _fresh_code(app, dcr_client), resource=RESOURCE)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["token_type"] == "Bearer"
    assert body["scope"] == "memory:read"
    assert len(body["access_token"]) >= 40 and len(body["refresh_token"]) >= 40


def test_real_token_route_rejects_a_request_with_no_resource(app, dcr_client):
    """Ruling 7, on the real route. TokenHandler parses `resource` off the authorization_code
    request and drops it, and the provider only ever re-checks the resource stored at
    /authorize -- so without the guard wired here this exchange returns 200."""
    r = _token_post(app, _fresh_code(app, dcr_client))
    assert r.status_code == 400, r.text
    assert r.json()["error"] == "invalid_target"


def test_real_token_route_rejects_a_resource_for_another_server(app, dcr_client):
    r = _token_post(app, _fresh_code(app, dcr_client), resource="https://other.test/mcp")
    assert r.status_code == 400, r.text
    assert r.json()["error"] == "invalid_target"


def test_real_token_route_accepts_a_trailing_slash_on_the_resource(app, dcr_client):
    r = _token_post(app, _fresh_code(app, dcr_client), resource=RESOURCE + "/")
    assert r.status_code == 200, r.text


def test_token_guard_is_nested_inside_the_sdks_own_cors_and_body_limit_wrappers(app):
    """Placement, asserted structurally as well as behaviourally below.

    Below CORS because the SDK puts CORS outermost so an error from an inner layer is still
    readable by a browser client; below the body limit because the guard buffers the form to
    find `resource`, and an unbounded buffer on an unauthenticated endpoint is a DoS.
    """
    from mcp.server.transport_security import RequestBodyLimitMiddleware
    from starlette.middleware.cors import CORSMiddleware
    from ai_memory_front.params import ParamGuard

    route = next(r for r in app.routes if getattr(r, "path", None) == "/token")
    assert isinstance(route.app, CORSMiddleware)
    assert isinstance(route.app.app, RequestBodyLimitMiddleware)
    assert isinstance(route.app.app.app, ParamGuard)


def test_token_guard_rejection_still_carries_the_cors_headers(app, dcr_client):
    r = _token_post(app, _fresh_code(app, dcr_client), headers={"Origin": "https://claude.ai"})
    assert r.status_code == 400
    assert r.headers["access-control-allow-origin"] == "*"


def test_token_guard_does_not_buffer_a_body_past_the_sdk_limit(app):
    """An oversized Content-Length is refused by the SDK's limit before the guard reads
    anything. With the guard wrapped OUTSIDE that limit this same request comes back 400
    invalid_target instead of 413 -- which is what makes this assertion able to fail."""
    start, _ = _raw_request(
        app, path="/token",
        headers=[("content-type", "application/x-www-form-urlencoded"),
                 ("content-length", str(64 * 1024 * 1024))],
        body=b"grant_type=authorization_code&code=abc")
    assert start["status"] == 413


# --- the access log wrapper -------------------------------------------------

def test_build_logged_app_wraps_the_app_in_the_access_log(settings, caplog):
    from ai_memory_front import build_logged_app
    from ai_memory_front.logging import AccessLogMiddleware

    logged = build_logged_app(settings)
    assert isinstance(logged, AccessLogMiddleware)

    with caplog.at_level("INFO", logger="ai_memory_front.access"):
        start, _ = _raw_request(logged, method="GET",
                                path="/.well-known/oauth-authorization-server",
                                headers=[("authorization", "Bearer super-secret-token")],
                                query=b"state_key=super-secret-state")
    assert start["status"] == 200
    lines = [r.getMessage() for r in caplog.records if r.name == "ai_memory_front.access"]
    assert len(lines) == 1
    assert "203.0.113.9 GET /.well-known/oauth-authorization-server -> 200" in lines[0]
    assert "super-secret-token" not in lines[0]
    assert "super-secret-state" not in lines[0]


# --- the CLI ---------------------------------------------------------------

def test_cli_refuses_to_start_without_a_passphrase(monkeypatch, capsys):
    from ai_memory_front.cli import main
    monkeypatch.setenv("AI_MEMORY_MCP_PUBLIC_URL", "https://mcp.example.net/mcp")
    monkeypatch.delenv("AI_MEMORY_MCP_PASSPHRASE", raising=False)
    monkeypatch.setenv("AI_MEMORY_MCP_SHARED_SECRET", "s")
    assert main([]) == 2
    assert "AI_MEMORY_MCP_PASSPHRASE" in capsys.readouterr().err


def test_cli_binds_loopback_by_default(monkeypatch, tmp_path):
    import ai_memory_front.cli as CLI
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("AI_MEMORY_MCP_AUTH_STATE", str(tmp_path / "auth.json"))
    seen = {}

    class _Server:
        def __init__(self, config): seen["config"] = config
        def run(self): seen["ran"] = True

    monkeypatch.setattr(CLI.uvicorn, "Server", _Server)
    assert CLI.main([]) == 0
    assert seen["config"].host == "127.0.0.1"
    assert seen["config"].port == 8080
    assert seen["ran"] is True


def test_cli_serves_the_logged_app_not_the_bare_one(monkeypatch, tmp_path):
    """Requirement carried from Task 8: the access log has to be wired into what is served,
    not merely importable."""
    import ai_memory_front.cli as CLI
    from ai_memory_front.logging import AccessLogMiddleware
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("AI_MEMORY_MCP_AUTH_STATE", str(tmp_path / "auth.json"))
    seen = {}

    class _Server:
        def __init__(self, config): seen["config"] = config
        def run(self): pass

    monkeypatch.setattr(CLI.uvicorn, "Server", _Server)
    assert CLI.main(["--host", "0.0.0.0", "--port", "9001"]) == 0
    assert isinstance(seen["config"].app, AccessLogMiddleware)
    assert seen["config"].host == "0.0.0.0"
    assert seen["config"].port == 9001


# --- end to end (spec §10) -------------------------------------------------

def _full_flow(app, provider, store, dcr_client, *, scopes="memory:read", passphrase=None):
    """Drive /authorize -> /consent -> /token against the assembled app.
    Returns the /token response."""
    async def _go():
        async with _client(app) as c:
            authorize = await c.get("/authorize", params={
                "response_type": "code", "client_id": dcr_client.client_id,
                "redirect_uri": REDIRECT, "code_challenge": CHALLENGE,
                "code_challenge_method": "S256", "state": "client-state",
                "scope": scopes, "resource": RESOURCE})
            assert authorize.status_code == 302, authorize.text
            state_key = authorize.headers["location"].split("state_key=")[1]
            consent = await c.post("/consent", data={
                "state_key": state_key,
                "passphrase": passphrase or ENV["AI_MEMORY_MCP_PASSPHRASE"]})
            if consent.status_code != 302:
                return consent
            code = urllib.parse.parse_qs(
                urllib.parse.urlparse(consent.headers["location"]).query)["code"][0]
            return await c.post("/token", data={
                "grant_type": "authorization_code", "code": code,
                "redirect_uri": REDIRECT, "client_id": dcr_client.client_id,
                "client_secret": "sekret", "code_verifier": VERIFIER,
                "resource": RESOURCE})

    return anyio.run(_go)


def test_end_to_end_authorization_code_flow_issues_a_token(app, provider, store, dcr_client):
    r = _full_flow(app, provider, store, dcr_client)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["token_type"] == "Bearer"
    assert body["expires_in"] == 8 * 3600
    assert body["refresh_token"]


def test_end_to_end_pkce_is_required(app, dcr_client):
    async def _go():
        async with _client(app) as c:
            return await c.get("/authorize", params={
                "response_type": "code", "client_id": dcr_client.client_id,
                "redirect_uri": REDIRECT, "state": "s", "scope": "memory:read",
                "resource": RESOURCE})       # no code_challenge

    r = anyio.run(_go)
    assert r.status_code in (302, 400)
    text = r.headers.get("location", "") + r.text
    assert "invalid_request" in text and "code_challenge" in text
    # Which branch actually fires, pinned: a 302 back to the REGISTERED redirect_uri. The
    # `in (302, 400)` above would also accept the error being rendered on our own page, and
    # an OAuth error must go to the client's registered URI and nowhere else.
    assert r.status_code == 302
    assert r.headers["location"].startswith(REDIRECT + "?")
    assert "error=invalid_request" in r.headers["location"]


def test_end_to_end_wrong_code_verifier_is_rejected(app, provider, store, dcr_client):
    async def _go():
        async with _client(app) as c:
            authorize = await c.get("/authorize", params={
                "response_type": "code", "client_id": dcr_client.client_id,
                "redirect_uri": REDIRECT, "code_challenge": CHALLENGE,
                "code_challenge_method": "S256", "state": "s",
                "scope": "memory:read", "resource": RESOURCE})
            state_key = authorize.headers["location"].split("state_key=")[1]
            consent = await c.post("/consent", data={
                "state_key": state_key, "passphrase": ENV["AI_MEMORY_MCP_PASSPHRASE"]})
            code = urllib.parse.parse_qs(
                urllib.parse.urlparse(consent.headers["location"]).query)["code"][0]
            return await c.post("/token", data={
                "grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
                "client_id": dcr_client.client_id, "client_secret": "sekret",
                "code_verifier": "b" * 64, "resource": RESOURCE})

    r = anyio.run(_go)
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_grant"


def test_end_to_end_resource_mismatch_is_rejected(app, dcr_client):
    async def _go():
        async with _client(app) as c:
            return await c.get("/authorize", params={
                "response_type": "code", "client_id": dcr_client.client_id,
                "redirect_uri": REDIRECT, "code_challenge": CHALLENGE,
                "code_challenge_method": "S256", "state": "s", "scope": "memory:read",
                "resource": "https://other.test/mcp"})

    r = anyio.run(_go)
    assert "invalid_target" in (r.headers.get("location", "") + r.text)


def test_end_to_end_wrong_passphrase_issues_no_token(app, provider, store, dcr_client, monkeypatch):
    import ai_memory_front.consent as CN
    monkeypatch.setattr(CN, "WRONG_PASSPHRASE_DELAY_S", 0.0)
    r = _full_flow(app, provider, store, dcr_client, passphrase="wrong")
    assert r.status_code == 401
    assert json.loads(store.path.read_text(encoding="utf-8"))["tokens"] == {}


def test_end_to_end_unknown_client_gets_401_invalid_client(app):
    """`resource` is sent because the RFC 8707 guard is checked BEFORE client
    authentication -- see the ordering test directly below, which pins that. Without it
    this request never reaches the client authenticator and comes back 400 invalid_target.
    """
    async def _go():
        async with _client(app) as c:
            return await c.post("/token", data={
                "grant_type": "refresh_token", "refresh_token": "x",
                "client_id": "never-registered", "client_secret": "s",
                "resource": RESOURCE})

    r = anyio.run(_go)
    assert r.status_code == 401
    assert r.json()["error"] == "invalid_client"


def test_end_to_end_the_resource_guard_runs_before_client_authentication(app, dcr_client):
    """Ordering, asserted rather than assumed.

    The guard sits under the SDK's CORS and body-limit wrappers but above TokenHandler, so
    it answers first. That is the placement Ruling 7 requires (no unauthenticated caller
    reaches the grant dispatch without a valid resource indicator) and it also means
    /token is not a client-existence oracle for a caller who omits `resource`: the
    registered client and an unregistered id get the byte-identical 400.
    """
    async def _post(client_id, secret):
        async with _client(app) as c:
            return await c.post("/token", data={
                "grant_type": "refresh_token", "refresh_token": "x",
                "client_id": client_id, "client_secret": secret})

    unknown = anyio.run(lambda: _post("never-registered", "s"))
    known = anyio.run(lambda: _post(dcr_client.client_id, "sekret"))
    assert unknown.status_code == known.status_code == 400
    assert unknown.json()["error"] == "invalid_target"
    assert unknown.content == known.content


def test_end_to_end_dcr_is_capped_at_five(app):
    from ai_memory_front.store import MAX_DCR_CLIENTS

    # The loop below is written against the constant, so on its own it proves the cap
    # mechanism works at whatever the constant says -- it cannot notice the constant moving
    # to 50. The name of this test says five, so five is asserted.
    assert MAX_DCR_CLIENTS == 5

    async def _register(i):
        async with _client(app) as c:
            return await c.post("/register", json={
                "client_name": f"c{i}", "redirect_uris": [REDIRECT],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"], "scope": "memory:read"})

    for i in range(MAX_DCR_CLIENTS):
        assert anyio.run(lambda i=i: _register(i)).status_code in (200, 201)
    assert anyio.run(lambda: _register(99)).status_code == 400


def test_end_to_end_dcr_rejects_a_non_https_redirect_uri(app):
    async def _go():
        async with _client(app) as c:
            return await c.post("/register", json={
                "client_name": "c", "redirect_uris": ["http://claude.ai/cb"],
                "grant_types": ["authorization_code"], "response_types": ["code"]})

    r = anyio.run(_go)
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_redirect_uri"


def test_end_to_end_unauthenticated_mcp_request_is_401_with_prm(app):
    async def _go():
        async with _client(app) as c:
            return await c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})

    r = anyio.run(_go)
    assert r.status_code == 401
    assert "oauth-protected-resource" in r.headers["www-authenticate"]
    assert 'scope="memory:read"' in r.headers["www-authenticate"]


def test_end_to_end_write_with_a_read_only_token_is_403_step_up(app, provider, store, dcr_client):
    token = _full_flow(app, provider, store, dcr_client, scopes="memory:read").json()["access_token"]

    async def _go():
        async with _client(app) as c:
            return await c.post("/mcp", headers={"Authorization": f"Bearer {token}"},
                                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": "write",
                                                 "arguments": {"name": "N", "summary": "S"}}})

    r = anyio.run(_go)
    assert r.status_code == 403
    assert 'error="insufficient_scope"' in r.headers["www-authenticate"]
    assert 'scope="memory:write"' in r.headers["www-authenticate"]


def test_end_to_end_expired_token_is_401(app, provider, store, dcr_client):
    token = _full_flow(app, provider, store, dcr_client).json()["access_token"]
    record = store.get_token(token)
    record["expires_at"] = 1.0
    store.put_token(token, record)

    async def _go():
        async with _client(app) as c:
            return await c.post("/mcp", headers={"Authorization": f"Bearer {token}"},
                                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})

    assert anyio.run(_go).status_code == 401


def test_end_to_end_rotated_refresh_token_cannot_be_replayed(app, provider, store, dcr_client):
    first = _full_flow(app, provider, store, dcr_client).json()

    async def _refresh(rt):
        async with _client(app) as c:
            return await c.post("/token", data={
                "grant_type": "refresh_token", "refresh_token": rt,
                "client_id": dcr_client.client_id, "client_secret": "sekret",
                "resource": RESOURCE})

    second = anyio.run(lambda: _refresh(first["refresh_token"]))
    assert second.status_code == 200
    replay = anyio.run(lambda: _refresh(first["refresh_token"]))
    assert replay.status_code == 400
    assert replay.json()["error"] == "invalid_grant"


def test_end_to_end_a_token_for_another_audience_is_rejected_on_every_request(
        app, provider, store, dcr_client):
    token = _full_flow(app, provider, store, dcr_client).json()["access_token"]
    record = store.get_token(token)
    record["audience"] = "https://other.test/mcp"
    store.put_token(token, record)

    async def _go():
        async with _client(app) as c:
            return await c.post("/mcp", headers={"Authorization": f"Bearer {token}"},
                                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})

    assert anyio.run(_go).status_code == 401


def test_end_to_end_cimd_client_off_the_allowlist_is_refused(app, store):
    async def _go():
        async with _client(app) as c:
            return await c.get("/authorize", params={
                "response_type": "code", "client_id": "https://evil.test/meta.json",
                "redirect_uri": REDIRECT, "code_challenge": CHALLENGE,
                "code_challenge_method": "S256", "state": "s",
                "scope": "memory:read", "resource": RESOURCE})

    r = anyio.run(_go)
    assert r.status_code == 400
    assert "not found" in r.text.lower() or r.json()["error"] == "invalid_request"
    # `check_cimd_url` rejects the host before any DNS lookup or fetch, so this reaches no
    # network -- and the refused identity must leave nothing behind that a later request
    # could resolve.
    assert store.get_client("https://evil.test/meta.json") is None
    assert store.live_dcr_client_count() == 0


def test_end_to_end_cimd_client_on_the_allowlist_reaches_consent(app, monkeypatch):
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
                "scope": "memory:read", "resource": RESOURCE})

    r = anyio.run(_go)
    assert r.status_code == 302
    assert "/consent?state_key=" in r.headers["location"]


# --- Ruling 9: the resource guard on the refresh_token grant -----------------
#
# The guard (`ParamGuard`) is grant-type agnostic -- it parses the form before any
# handler sees it -- but every test above and in the Task 6/9 blocks drives it with
# `grant_type=authorization_code`. Nothing pinned the refresh path, so a future change that
# skipped the guard for refreshes (or moved it under the grant dispatch) would go unnoticed
# until a real client rotated its token 8 hours after consent.

def _refresh_post(app, refresh_token, **extra):
    data = {"grant_type": "refresh_token", "refresh_token": refresh_token,
            "client_id": "client-1", "client_secret": "sekret"}
    data.update(extra)

    async def _go():
        async with _client(app) as c:
            return await c.post("/token", data=data)

    return anyio.run(_go)


def test_real_token_route_rejects_a_refresh_with_no_resource(app, provider, store, dcr_client):
    """No `resource` on a refresh is `invalid_target`, and the refresh token survives it.

    The second half is what makes this more than a status-code check: the guard has to
    reject *before* the SDK's RefreshTokenHandler runs, or the rotation would already have
    spent the token by the time the error came back and the client's retry-with-resource
    would fail with `invalid_grant` instead of succeeding.
    """
    rt = _full_flow(app, provider, store, dcr_client).json()["refresh_token"]

    r = _refresh_post(app, rt)
    assert r.status_code == 400, r.text
    assert r.json()["error"] == "invalid_target"

    retry = _refresh_post(app, rt, resource=RESOURCE)
    assert retry.status_code == 200, retry.text
    assert retry.json()["refresh_token"] != rt          # rotated, exactly once


def test_real_token_route_rejects_a_refresh_for_another_resource(app, provider, store, dcr_client):
    rt = _full_flow(app, provider, store, dcr_client).json()["refresh_token"]
    r = _refresh_post(app, rt, resource="https://other.test/mcp")
    assert r.status_code == 400, r.text
    assert r.json()["error"] == "invalid_target"


def test_real_token_route_accepts_a_refresh_with_the_canonical_resource(
        app, provider, store, dcr_client):
    """The 200 half of Ruling 9: the guard does not break the grant it is protecting, and
    the access token it mints is usable against /mcp."""
    rt = _full_flow(app, provider, store, dcr_client).json()["refresh_token"]
    r = _refresh_post(app, rt, resource=RESOURCE)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["token_type"] == "Bearer"
    assert body["scope"] == "memory:read"
    assert store.get_token(body["access_token"])["audience"] == RESOURCE


# --- the FORWARDING branch, end to end (fix round 1) ------------------------
#
# Everything above this line is a denial path: 401, 403 or 400. That left the two
# properties that only exist once a request is actually forwarded -- the byte-exact signed
# subject header, and "no token passthrough" -- proven only in test_mcp_front_proxy.py,
# which drives a bare `Starlette(routes=proxy_routes(...))` with a `_FakeProvider` and a
# hand-built AccessToken. Neither file reached the forwarding branch of the ASSEMBLED app
# with a token this suite actually minted through /authorize -> /consent -> /token.
#
# The upstream is the same monkeypatched `httpx2.AsyncClient` those tests use, so this is
# still fully offline: no socket, no port, no tunnel.

SUBJECT_HEADER = "x-ai-memory-subject"
WRITE_BODY = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                         "params": {"name": "write",
                                    "arguments": {"name": "N", "summary": "S"}}}).encode()
LIST_BODY = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode()


@pytest.fixture
def upstream_recorder(monkeypatch):
    """Stand in for the tunnel and record exactly what the proxy sent it."""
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
            # The raw pair list, not a dict: a duplicated subject header is exactly the
            # thing this test has to be able to see.
            seen.update(method=method, url=url, headers=list(kw.get("headers") or []),
                        content=kw.get("content"))
            return _Ctx()

    monkeypatch.setattr(P.httpx2, "AsyncClient", _Client)
    return seen


def _proxy_post(app, token, body, extra_headers=()):
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    headers.update(dict(extra_headers))

    async def _go():
        async with _REAL_ASYNC_CLIENT(transport=httpx2.ASGITransport(app=app),
                                      base_url="https://mcp.example.net") as c:
            return await c.post("/mcp", content=body, headers=headers)

    return anyio.run(_go)


def test_end_to_end_forwarded_request_carries_a_valid_signed_subject_and_no_token(
        app, provider, store, dcr_client, upstream_recorder):
    """The whole authorization story through to the wire, with a real minted token.

    Asserts, on the bytes the home server would actually receive: no `Authorization`, no
    `Cookie`, exactly ONE `X-AI-Memory-Subject` (the client sent a forged one alongside),
    and that its four fields and MAC are what `docs/MCP-SECURITY.md` and the home verifier
    require -- recomputed here from the shared secret rather than by calling `sign_subject`,
    so this cannot pass by agreeing with the implementation's own bug.
    """
    granted = "memory:read memory:write"
    token = _full_flow(app, provider, store, dcr_client, scopes=granted).json()["access_token"]

    sent_at = int(time.time())
    r = _proxy_post(app, token, WRITE_BODY,
                    extra_headers={"X-AI-Memory-Subject": "forged;memory:write;1;ff",
                                   "Cookie": "session=abc"})
    assert r.status_code == 200, r.text

    forwarded = upstream_recorder["headers"]
    names = [k.lower() for k, _ in forwarded]
    assert "authorization" not in names          # no token passthrough (spec §5)
    assert "cookie" not in names
    assert names.count(SUBJECT_HEADER) == 1      # the client's forgery did not survive

    value = next(v for k, v in forwarded if k.lower() == SUBJECT_HEADER)
    subject, scopes, timestamp, mac = value.split(";")
    assert subject == "owner"
    assert scopes == granted                     # fixed order: read then write
    assert abs(int(timestamp) - sent_at) <= 300  # the window the home server allows
    expected = hmac.new(ENV["AI_MEMORY_MCP_SHARED_SECRET"].encode("utf-8"),
                        f"{subject};{scopes};{timestamp}".encode("utf-8"),
                        hashlib.sha256).hexdigest()
    assert mac == expected
    assert mac == mac.lower() and len(mac) == 64

    assert upstream_recorder["url"] == "http://127.0.0.1:8765/mcp"
    assert upstream_recorder["content"] == WRITE_BODY


def test_end_to_end_a_read_only_token_forwards_only_the_read_scope(
        app, provider, store, dcr_client, upstream_recorder):
    """The scope string is derived from the grant, not from the request.

    Paired with the test above so the fixed order `memory:read memory:write` is observable:
    with only one scope ever granted, swapping the order in `_scope_string` changes nothing.
    """
    token = _full_flow(app, provider, store, dcr_client, scopes="memory:read").json()["access_token"]
    assert _proxy_post(app, token, LIST_BODY).status_code == 200
    value = next(v for k, v in upstream_recorder["headers"] if k.lower() == SUBJECT_HEADER)
    assert value.split(";")[1] == "memory:read"


# --- the CIMD allowlist, end to end (fix round 1) ---------------------------
#
# `test_end_to_end_cimd_client_on_the_allowlist_reaches_consent` monkeypatches
# `provider.fetch_cimd`, which is the only caller of `check_cimd_url` -- so the allowlist
# predicate never runs there. Stubbing `clients._resolve` instead (it is split out of
# `check_cimd_url` with the comment "so tests can drive it") leaves `_host_allowed` running
# for real while keeping the DNS resolver and the socket out of it.

@pytest.fixture
def cimd_transport(monkeypatch):
    """Real allowlist + real check_cimd_url, faked resolver and faked HTTP."""
    import ai_memory_front.clients as C
    calls = {"resolved": []}

    def _resolve(host):
        calls["resolved"].append(host)
        # Must be genuinely global: check_cimd_url refuses any non-global answer, and the
        # documentation ranges (198.51.100.0/24, 203.0.113.0/24) are NOT global to
        # `ipaddress`, so using one here would make this test pass for the wrong reason.
        return ["93.184.216.34"]

    class _Response:
        status_code = 200

        async def aiter_bytes(self):
            yield json.dumps({"client_name": "Claude", "redirect_uris": [REDIRECT]}).encode()

    class _Ctx:
        async def __aenter__(self): return _Response()
        async def __aexit__(self, *a): return False

    class _Client:
        def __init__(self, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False

        def stream(self, method, url, **kw):
            calls["fetched"] = url
            return _Ctx()

    monkeypatch.setattr(C, "_resolve", _resolve)
    monkeypatch.setattr(C.httpx2, "AsyncClient", _Client)
    return calls


def _authorize_as(app, client_id):
    async def _go():
        async with _REAL_ASYNC_CLIENT(transport=httpx2.ASGITransport(app=app),
                                      base_url="https://mcp.example.net",
                                      follow_redirects=False) as c:
            return await c.get("/authorize", params={
                "response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT,
                "code_challenge": CHALLENGE, "code_challenge_method": "S256", "state": "s",
                "scope": "memory:read", "resource": RESOURCE})

    return anyio.run(_go)


def test_end_to_end_the_cimd_allowlist_predicate_is_what_admits_a_client(app, cimd_transport):
    """`_host_allowed` runs for real in both directions, and the refusal happens BEFORE any
    resolution or fetch -- which is also what keeps this suite offline."""
    off = _authorize_as(app, "https://evil.test/meta.json")
    assert off.status_code == 400
    assert cimd_transport["resolved"] == []           # refused before the resolver
    assert "fetched" not in cimd_transport            # and before the HTTP client

    on = _authorize_as(app, "https://claude.ai/meta.json")
    assert on.status_code == 302
    assert "/consent?state_key=" in on.headers["location"]
    assert cimd_transport["resolved"] == ["claude.ai"]
    assert cimd_transport["fetched"] == "https://claude.ai/meta.json"


# --- documented constants (fix round 1) ------------------------------------

def test_documented_constants_match_the_values_the_docs_promise():
    """Every number `docs/HARNESSES.md` or `CHANGELOG.md` states, pinned to the constant
    that enforces it.

    The rest of the suite uses these constants symbolically (`range(IP_MAX_FAILURES)`,
    `clock.advance(STATE_TTL_S + 1)`), which proves the mechanism at whatever the constant
    happens to say and cannot notice the value moving. Task 11 turned each of them into a
    documented promise, so each is asserted against its literal here. Changing one of these
    means changing the docs in the same commit -- that is the point.
    """
    from ai_memory_front import store as S, clients as C, consent as CN, provider as P

    assert S.ACCESS_TTL_S == 8 * 3600           # "Access tokens last 8 hours"
    assert S.REFRESH_TTL_S == 30 * 24 * 3600    # "refresh tokens last 30 days"
    assert S.CLIENT_TTL_S == 30 * 24 * 3600     # DCR "30-day expiry"
    assert S.MAX_DCR_CLIENTS == 5               # "at most 5 live clients"
    assert S.STATE_TTL_S == 600                 # "single-use 10-minute CSRF state"
    assert S.CODE_TTL_S == 600
    assert C.CIMD_MAX_BYTES == 64 * 1024        # "a 64 KiB cap"
    assert CN.IP_MAX_FAILURES == 5              # "5 failures per IP per 300 s"
    assert CN.IP_WINDOW_S == 300
    assert P.MAX_CIMD_REDIRECT_URIS == 10
    assert CN.WRONG_PASSPHRASE_DELAY_S == 1.0   # "a delay ... on a wrong passphrase"
    assert S.REAP_INTERVAL_S == 300
    assert S.MAX_CIMD_CLIENTS == 5              # "at most 5 cached CIMD clients"
    assert S.MAX_PENDING_PER_SOURCE == 10       # "at most 10 pending authorizations per source"
    from ai_memory_front import admission as A
    assert A.IPV6_SOURCE_PREFIX == 64           # "an IPv6 source is its /64"

    # docs/HARNESSES.md warns that an unset AI_MEMORY_MCP_CIMD_ALLOWLIST is not a deny-all
    # but falls back to these three domains, so the tuple is a documented value too.
    from ai_memory_front.config import DEFAULT_CIMD_ALLOWLIST
    assert DEFAULT_CIMD_ALLOWLIST == ("claude.ai", "claude.com", "anthropic.com")

    # The ±300 s window is a CROSS-REPO contract: the front door stamps the timestamp and
    # ai_memory/mcp_server.py (the home box) decides whether to accept it. Both sides had
    # only self-referential assertions -- each proved the mechanism at whatever its own
    # constant said -- so widening either one silently broke nothing.
    from ai_memory.mcp_server import SUBJECT_TIMESTAMP_WINDOW_S
    assert SUBJECT_TIMESTAMP_WINDOW_S == 300


def test_the_front_door_and_the_home_box_sign_the_same_bytes():
    """The one contract the report called unprovable offline. It is not: the verifier is
    `ai_memory/mcp_server.py` in this repo, installed at home by the same package.

    No test imported both sides, which is exactly why the window could drift. This one
    compares the two implementations directly over every scope set the front door can
    produce, and pins the accept/reject edges of the shared window.
    """
    from ai_memory.mcp_server import sign_subject as home_sign, verify_subject
    from ai_memory_front.proxy import sign_subject as front_sign

    secret, now = "s3cret-shared-with-home", 1_757_000_000
    for scopes in ("memory:read", "memory:write", "memory:read memory:write", ""):
        header = front_sign(secret, "owner", scopes, now)
        assert header == home_sign(secret, "owner", scopes, now)
        assert verify_subject(secret, header, now=now) == ("owner", scopes.split())

    header = front_sign(secret, "owner", "memory:read", now)
    assert verify_subject(secret, header, now=now + 300) is not None    # edge: accepted
    assert verify_subject(secret, header, now=now + 301) is None        # edge: refused
    assert verify_subject(secret, header, now=now - 301) is None
    assert verify_subject("wrong-secret", header, now=now) is None


def test_the_proxy_route_is_registered_last(settings, store, provider):
    """Ruling 8's entire safety argument, pinned.

    The `mcp_path` collision is deliberately unguarded on the sole ground that the proxy
    registers last, so a collision can only ever shadow the proxy and never the reverse. A
    routine reordering of `build_app`'s routes tuple silently inverts that, and nothing
    noticed. Both halves are asserted: the structural position, and the behaviour that
    depends on it.
    """
    from ai_memory_front import build_app
    from ai_memory_front.config import load_settings
    from ai_memory_front.provider import MemoryAuthProvider
    from ai_memory_front.store import AuthStore

    app = build_app(settings, store=store, provider=provider)
    assert app.routes[-1].path == settings.mcp_path

    # ... and with a colliding path, the OAuth endpoint must still answer, not the proxy.
    colliding = load_settings(dict(ENV, AI_MEMORY_MCP_PUBLIC_URL="https://mcp.example.net/token",
                                  AI_MEMORY_MCP_AUTH_STATE=str(store.path) + ".collide"))
    c_store = AuthStore(colliding.state_path)
    c_app = build_app(colliding, store=c_store, provider=MemoryAuthProvider(colliding, c_store))
    assert c_app.routes[-1].path == "/token"

    async def _go():
        async with _client(c_app) as c:
            return await c.post("/token", data={"grant_type": "authorization_code"})

    r = anyio.run(_go)
    assert r.status_code == 400                       # the OAuth guard, not the proxy
    assert r.json()["error"] == "invalid_target"
    assert "www-authenticate" not in r.headers        # the proxy would have challenged


# --- step 1 hardening: /consent is bounded, and GET does not mutate ---------
#
# GET /consent popped the pending record and put it straight back, so every
# unauthenticated request paid a whole-file dump + fsync + rename, and a GET
# racing the owner's POST made that POST 404 with the grant gone. The body and
# the two fields it carries had no bound at all: these routes are ours, so they
# never got the SDK's RequestBodyLimitMiddleware that /token and /register have.

def _count_store_writes(monkeypatch):
    """Count real `_write` calls. The inode is not a usable signal -- see the same helper
    in tests/test_mcp_front_store.py."""
    from ai_memory_front.store import AuthStore
    calls = []
    real = AuthStore._write

    def _spy(self, data):
        calls.append(1)
        return real(self, data)

    monkeypatch.setattr(AuthStore, "_write", _spy)
    return calls


def test_consent_get_does_not_rewrite_the_store(consent_app, provider, store, dcr_client,
                                                monkeypatch):
    key = _pending_state_key(provider, dcr_client)
    store._last_reap = time.time()                    # no sweep is due
    writes = _count_store_writes(monkeypatch)

    async def _go():
        async with _client(consent_app) as c:
            return await c.get(f"/consent?state_key={key}")

    assert anyio.run(_go).status_code == 200
    assert writes == []                               # rendering the page is a read
    assert store.pop_pending(key) is not None         # and the grant is still usable


def test_consent_refuses_an_oversized_body(consent_app, provider, dcr_client):
    key = _pending_state_key(provider, dcr_client)

    async def _go():
        async with _client(consent_app) as c:
            return await c.post("/consent", data={"state_key": key,
                                                  "passphrase": "x" * 100_000})

    assert anyio.run(_go).status_code == 413


def _count_store_reads(monkeypatch):
    """Count real `_read` calls: the one thing every accessor goes through.

    Spying on `pop_pending` would not discriminate -- once GET renders from a
    non-mutating read, a test watching `pop_pending` passes whether or not the length
    bound exists. An overlong key must be refused before the file is touched at all.
    """
    from ai_memory_front.store import AuthStore
    calls = []
    real = AuthStore._read

    def _spy(self):
        calls.append(1)
        return real(self)

    monkeypatch.setattr(AuthStore, "_read", _spy)
    return calls


def test_consent_get_refuses_an_overlong_state_key_before_reading_the_store(
        consent_app, store, monkeypatch):
    """The GET query carries no body, so no body limit bounds it -- only h11's 16 KiB
    header cap. The field needs its own bound."""
    reads = _count_store_reads(monkeypatch)

    async def _go():
        async with _client(consent_app) as c:
            return await c.get("/consent?state_key=" + "k" * 4000)

    assert anyio.run(_go).status_code == 404
    assert reads == []


def test_consent_post_refuses_an_overlong_state_key_before_reading_the_store(
        consent_app, store, monkeypatch):
    reads = _count_store_reads(monkeypatch)

    async def _go():
        async with _client(consent_app) as c:
            return await c.post("/consent", data={"state_key": "k" * 2000, "passphrase": "p"})

    assert anyio.run(_go).status_code == 404
    assert reads == []


# --- step 1 hardening: the CIMD client_id URL is bounded and pinned to 443 ---
#
# check_cimd_url allowlisted the hostname and required every resolved address to
# be global, but left port, userinfo, fragment and length free, while fetch_cimd
# connects to the URL as given -- so an allowlisted host on port 6379 was a
# reachable outbound target.

def _public_dns(monkeypatch):
    import ai_memory_front.clients as C
    monkeypatch.setattr(C, "_resolve", lambda host: ["93.184.216.34"])


def test_check_cimd_url_refuses_a_non_default_port(monkeypatch):
    from ai_memory_front.clients import CimdError, check_cimd_url
    _public_dns(monkeypatch)
    with pytest.raises(CimdError):
        check_cimd_url("https://claude.ai:6379/meta.json", ("claude.ai",))


def test_check_cimd_url_accepts_an_explicit_default_port(monkeypatch):
    from ai_memory_front.clients import check_cimd_url
    _public_dns(monkeypatch)
    check_cimd_url("https://claude.ai:443/meta.json", ("claude.ai",))


def test_check_cimd_url_refuses_userinfo(monkeypatch):
    from ai_memory_front.clients import CimdError, check_cimd_url
    _public_dns(monkeypatch)
    with pytest.raises(CimdError):
        check_cimd_url("https://user:pw@claude.ai/meta.json", ("claude.ai",))


@pytest.mark.parametrize("url", ["https://@claude.ai/meta.json",
                                 "https://:@claude.ai/meta.json"])
def test_check_cimd_url_refuses_an_empty_userinfo(monkeypatch, url):
    """`parsed.username` is `''` for these, not None, so a truthiness test on username or
    password lets them through -- measured: both were accepted. There is no credential in
    an empty userinfo, but the authority is still not the plain host this is supposed to
    allow, so it is refused on shape rather than on what it carries."""
    from ai_memory_front.clients import CimdError, check_cimd_url
    _public_dns(monkeypatch)
    with pytest.raises(CimdError):
        check_cimd_url(url, ("claude.ai",))


def test_check_cimd_url_refuses_a_fragment(monkeypatch):
    from ai_memory_front.clients import CimdError, check_cimd_url
    _public_dns(monkeypatch)
    with pytest.raises(CimdError):
        check_cimd_url("https://claude.ai/meta.json#frag", ("claude.ai",))


def test_check_cimd_url_refuses_an_overlong_url(monkeypatch):
    from ai_memory_front.clients import CimdError, check_cimd_url
    _public_dns(monkeypatch)
    with pytest.raises(CimdError):
        check_cimd_url("https://claude.ai/" + "a" * 4000, ("claude.ai",))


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


def test_install_param_guards_raises_if_the_register_route_is_not_cors_wrapped(settings):
    """The guard must sit inside CORS on /register. If a future SDK stops wrapping it,
    fail at start-up rather than leave a parameter guard outside CORS."""
    from starlette.routing import Route, request_response
    from mcp.server.auth.routes import REGISTRATION_PATH
    from ai_memory_front.params import install_param_guards

    async def _noop(request):
        return None

    bare = [Route(REGISTRATION_PATH, endpoint=request_response(_noop), methods=["POST"])]
    with pytest.raises(RuntimeError, match="CORSMiddleware"):
        install_param_guards(bare, settings)


def test_register_refuses_an_oversized_client_name_before_the_handler(app):
    """Parameter guard rejects oversized client metadata. Test exercises check_registration
    through the route and verifies the guard is installed on /register."""
    async def _go():
        async with _client(app) as c:
            return await c.post("/register", json={
                "client_name": "a" * 257,  # exceeds 256 limit
                "redirect_uris": ["https://example.com/callback"]
            })

    r = anyio.run(_go)
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_client_metadata"
    assert "client_name" in r.json()["error_description"]


def test_authorize_refuses_a_non_ascii_parameter_at_the_guard(app, monkeypatch):
    """Non-ASCII parameters are refused at the guard, not by the provider. The guard
    must catch this before client resolution, so the error is 400, not 302."""
    import ai_memory_front.provider as P

    async def _fetch(url, allowlist):
        return {"client_name": "Claude", "redirect_uris": [REDIRECT]}

    monkeypatch.setattr(P, "fetch_cimd", _fetch)

    async def _go():
        async with _client(app) as c:
            return await c.get("/authorize", params={
                "response_type": "code", "client_id": "https://claude.ai/meta.json",
                "redirect_uri": REDIRECT, "code_challenge": CHALLENGE,
                "code_challenge_method": "S256", "state": "stäte",
                "scope": "memory:read", "resource": RESOURCE})

    r = anyio.run(_go)
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_request"
    assert "state" in r.json()["error_description"]


# --- Task 5: body limit narrowing for /token and /register ----

def test_an_oversized_token_body_is_refused_before_the_guard_drains_it(app):
    """413 from the body limit, not 400 from the guard: the limit is the outer layer, and
    the guard must never be the thing that buffers a large body. A 64 KiB body exceeds the
    16 KiB cap but fits under the SDK default 4 MiB, so it discriminates between them."""
    OVERSIZED_BODY_SIZE = 64 * 1024
    start, _ = _raw_request(
        app, method="POST", path="/token",
        headers=[("content-type", "application/x-www-form-urlencoded"),
                 ("content-length", str(OVERSIZED_BODY_SIZE))],
        body=b"grant_type=authorization_code&pad=" + b"x" * (OVERSIZED_BODY_SIZE - 34))
    assert start["status"] == 413


def test_an_oversized_register_body_is_refused(app):
    """413 from the body limit on /register: same test as /token, different content-type."""
    OVERSIZED_BODY_SIZE = 64 * 1024
    start, _ = _raw_request(
        app, method="POST", path="/register",
        headers=[("content-type", "application/json"),
                 ("content-length", str(OVERSIZED_BODY_SIZE))],
        body=b'{"client_name": "' + b"x" * (OVERSIZED_BODY_SIZE - 17) + b'"}')
    assert start["status"] == 413


# --- the guard and the handler must read the same wire encoding (final review) ---
#
# The SDK's /token and /authorize handlers call `await request.form()`, which picks its
# parser from Content-Type (multipart when `python_multipart` is installed -- it is), and
# they form-parse *any* non-GET method. A guard that only ever ran `parse_qsl` on the body
# therefore read different parameters than the handler did, and skipped HEAD entirely even
# though Starlette auto-adds HEAD to every GET route.

_BOUNDARY = "BOUND"


def _multipart(fields):
    """A `multipart/form-data` body: the other encoding `request.form()` accepts."""
    parts = [f'--{_BOUNDARY}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
             for name, value in fields]
    parts.append(f"--{_BOUNDARY}--\r\n")
    return "".join(parts).encode()


def _multipart_headers(body):
    return [("content-type", f"multipart/form-data; boundary={_BOUNDARY}"),
            ("content-length", str(len(body)))]


def test_a_multipart_token_body_cannot_smuggle_parameters_past_the_guard(token_echo_app):
    """Every /token rule at once, in the encoding the guard did not parse. The `decoy`
    field puts a canonical `&resource=...&` pair where `parse_qsl` will find it, so the
    folded-in RFC 8707 check passes while the multipart parser hands the handler a
    different `resource` entirely -- plus a 5000-char `code` (cap 256), a 4000-char
    `code_verifier` off the PKCE charset (cap 128), and a 4000-char `client_secret`."""
    body = _multipart([
        ("grant_type", "authorization_code"),
        ("code", "c" * 5000),
        ("code_verifier", "!" * 4000),
        ("client_secret", "s" * 4000),
        ("resource", "https://evil.example/mcp"),
        ("decoy", f"&resource={RESOURCE}&"),
    ])
    start, payload = _raw_request(token_echo_app, method="POST", path="/token",
                                  headers=_multipart_headers(body), body=body)
    assert start["status"] == 400
    assert "application/x-www-form-urlencoded" in json.loads(payload)["error_description"]
    assert b"c" * 5000 not in payload          # nothing was echoed back by the handler


def test_a_multipart_authorize_post_cannot_smuggle_an_oversized_state(app):
    """/authorize is mounted methods=["GET","POST"] and the handler form-parses the POST.
    The same parameters as urlencoded are refused (`state is longer than 512 characters`);
    as multipart they must be refused too."""
    body = _multipart([
        ("response_type", "code"), ("client_id", "https://claude.ai/meta.json"),
        ("redirect_uri", REDIRECT), ("code_challenge", CHALLENGE),
        ("code_challenge_method", "S256"), ("scope", "memory:read"),
        ("resource", RESOURCE), ("state", "s" * 9000),
    ])
    start, payload = _raw_request(app, method="POST", path="/authorize",
                                  headers=_multipart_headers(body), body=body)
    assert start["status"] == 400
    assert "application/x-www-form-urlencoded" in json.loads(payload)["error_description"]
    assert b"s" * 9000 not in payload          # the state was not reflected by the handler


def test_a_head_authorize_request_carrying_a_body_is_still_guarded(app):
    """Starlette auto-adds HEAD to a GET route and the handler form-parses anything that
    is not a GET, so an exempted HEAD carried a body straight past the guard. No multipart
    needed: this body is ordinary urlencoded."""
    body = (b"response_type=code&client_id=https://claude.ai/meta.json"
            b"&code_challenge=" + CHALLENGE.encode() + b"&code_challenge_method=S256"
            b"&resource=" + RESOURCE.encode() + b"&state=" + b"s" * 9000)
    start, payload = _raw_request(
        app, method="HEAD", path="/authorize",
        headers=[("content-type", "application/x-www-form-urlencoded"),
                 ("content-length", str(len(body)))],
        body=body)
    assert start["status"] == 400
    assert "state is longer than 512 characters" in json.loads(payload)["error_description"]


def test_register_still_accepts_application_json(app):
    """The control for the content-type rule above: it is per-route. /register is
    JSON-only by design (`handlers/register.py` reads `request.body()`), and its guard
    path parses JSON, so the urlencoded-only rule must not reach it."""
    async def _go():
        async with _client(app) as c:
            return await c.post("/register", json={
                "client_name": "Claude", "redirect_uris": [REDIRECT],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"], "scope": "memory:read"})

    r = anyio.run(_go)
    assert r.status_code in (200, 201), r.text
    assert r.json()["client_id"]


# --- per-source admission control on /authorize ----------------------------
#
# Peers here are real globally routable addresses on purpose. The documentation ranges the
# rest of this file uses (203.0.113.0/24, 198.51.100.0/24, 2001:db8::/32) are not global,
# so `admission.source_key` declines to bucket them -- which is itself under test below.

ATTACKER = "8.8.8.8"
OWNER = "9.9.9.9"


@pytest.fixture
def clocked_app(settings, store, clocked):
    from ai_memory_front import build_app
    from ai_memory_front.admission import reset_admission_logs
    reset_admission_logs()
    yield build_app(settings, store=store, provider=clocked)
    reset_admission_logs()


def _authorize_from(app, peer, client_id="client-1", **over):
    query = dict({
        "response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT,
        "code_challenge": CHALLENGE, "code_challenge_method": "S256", "state": "client-state",
        "scope": "memory:read", "resource": RESOURCE,
    }, **over)

    async def _go():
        async with _consent_client(app, peer) as c:
            return await c.get("/authorize", params=query)

    return anyio.run(_go)


def _admitted(r):
    """Parked and sent to the consent page. A bare 302 is not enough: the SDK also answers
    302 when it redirects an OAuth *error* to the client's callback."""
    return r.status_code == 302 and r.headers["location"].startswith(
        "https://mcp.example.net/consent?state_key=")


def _fill(app, peer):
    from ai_memory_front.store import MAX_PENDING_PER_SOURCE
    for _ in range(MAX_PENDING_PER_SOURCE):
        assert _admitted(_authorize_from(app, peer))


def _pending(store):
    return json.loads(store.path.read_text(encoding="utf-8"))["pending"]


def test_one_source_at_its_cap_is_refused_while_another_is_still_admitted(
        clocked_app, store, dcr_client):
    """The whole point of the control, and the property both rejected designs lacked: the
    attacker spends its own allowance and the owner, on another address, never notices.
    Key on a constant and the second half fails; drop the check and the first half does."""
    from ai_memory_front.store import MAX_PENDING_PER_SOURCE
    _fill(clocked_app, ATTACKER)

    refused = _authorize_from(clocked_app, ATTACKER)
    assert refused.status_code == 429
    assert _admitted(_authorize_from(clocked_app, OWNER))

    sources = [r["source"] for r in _pending(store).values()]
    assert sources.count(ATTACKER) == MAX_PENDING_PER_SOURCE
    assert sources.count(OWNER) == 1


def test_the_admission_refusal_is_a_direct_429_never_a_redirect(clocked_app, dcr_client, clock):
    """No client is loaded and no redirect_uri is validated when admission refuses, so
    RFC 6749 §4.1.2.1 forbids sending the browser anywhere. Retry-After is derived -- the
    first of the source's own records to expire -- not a constant."""
    from ai_memory_front.store import MAX_PENDING_PER_SOURCE, STATE_TTL_S
    assert _admitted(_authorize_from(clocked_app, ATTACKER))     # the oldest record
    clock.advance(100)
    for _ in range(MAX_PENDING_PER_SOURCE - 1):
        assert _admitted(_authorize_from(clocked_app, ATTACKER))

    r = _authorize_from(clocked_app, ATTACKER)

    assert r.status_code == 429
    assert "location" not in r.headers
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["retry-after"] == str(STATE_TTL_S - 100)
    body = r.json()
    assert body["error"] == "temporarily_unavailable"
    assert body.get("state") is None


def test_an_admission_refusal_writes_nothing_and_fetches_nothing(
        clocked_app, store, dcr_client, monkeypatch):
    """A refused request must cost one read. The client_id is a CIMD URL nobody has
    resolved, so the SDK handler's first act would be an outbound fetch and a `put_client`
    -- and the guard sits in front of the handler precisely so that neither happens."""
    import ai_memory_front.provider as P
    from ai_memory_front.store import AuthStore
    _fill(clocked_app, ATTACKER)
    fetched, writes = [], []

    async def _fetch(url, allowlist):
        fetched.append(url)
        return {"client_name": "Claude", "redirect_uris": [REDIRECT]}

    monkeypatch.setattr(P, "fetch_cimd", _fetch)
    real_write = AuthStore._write
    monkeypatch.setattr(AuthStore, "_write",
                        lambda self, data: writes.append(1) or real_write(self, data))
    before = store.path.read_bytes()

    r = _authorize_from(clocked_app, ATTACKER, client_id="https://claude.ai/meta.json")

    assert r.status_code == 429
    assert fetched == [] and writes == []
    assert store.path.read_bytes() == before

    # The control: the same request from a source below its cap does both.
    assert _admitted(_authorize_from(clocked_app, OWNER,
                           client_id="https://claude.ai/meta.json"))
    assert fetched == ["https://claude.ai/meta.json"] and writes


def test_the_cap_heals_when_a_pending_record_completes_or_expires(
        clocked_app, store, dcr_client, clock):
    """A cap, not a lockout: the limiter has no state of its own, so a slot is back as soon
    as the record that held it is gone -- by consent, or by the 10-minute expiry."""
    from ai_memory_front.store import STATE_TTL_S
    _fill(clocked_app, ATTACKER)
    assert _authorize_from(clocked_app, ATTACKER).status_code == 429


    # completes: consume one of the attacker's own records the way /consent does
    mine = next(k for k, r in _pending(store).items() if r["source"] == ATTACKER)
    store._mutate(lambda d: d["pending"].pop(mine))
    assert _admitted(_authorize_from(clocked_app, ATTACKER))
    assert _authorize_from(clocked_app, ATTACKER).status_code == 429

    # expires
    clock.advance(STATE_TTL_S + 1)
    assert _admitted(_authorize_from(clocked_app, ATTACKER))


def test_a_wrong_passphrase_does_not_cost_or_free_an_admission_slot(
        app, store, dcr_client, monkeypatch):
    """/consent pops the record and parks it again on a typo. The re-parked record must
    still carry its source, or every typo would hand the source a free slot. (The real-time
    `app`: /consent reads the wall clock, not the provider's injected one.)"""
    import ai_memory_front.consent as CN
    from ai_memory_front.store import MAX_PENDING_PER_SOURCE
    monkeypatch.setattr(CN, "WRONG_PASSPHRASE_DELAY_S", 0.0)
    CN.reset_ip_limits()
    key = _authorize_from(app, ATTACKER).headers["location"].split("state_key=")[1]

    async def _typo():
        async with _consent_client(app, ATTACKER) as c:
            return await c.post("/consent", data={"state_key": key, "passphrase": "wrong"})

    assert anyio.run(_typo).status_code == 401
    CN.reset_ip_limits()
    for _ in range(MAX_PENDING_PER_SOURCE - 1):
        assert _admitted(_authorize_from(app, ATTACKER))
    assert _authorize_from(app, ATTACKER).status_code == 429


def test_a_malformed_request_is_refused_by_the_parameter_guard_before_admission(
        clocked_app, dcr_client):
    """The order is ParamGuard -> AdmissionGuard -> handler. The parameter guard is pure, so
    a request that could never park a record is answered without the store read."""
    _fill(clocked_app, ATTACKER)
    r = _authorize_from(clocked_app, ATTACKER, state="s" * 600)
    assert r.status_code == 400
    assert "state is longer than" in r.json()["error_description"]


def test_install_admission_guard_refuses_to_run_after_the_parameter_guards(settings, provider):
    from pydantic import AnyHttpUrl
    from mcp.server.auth.routes import create_auth_routes
    from ai_memory_front.admission import install_admission_guard
    from ai_memory_front.params import install_param_guards

    routes = install_param_guards(
        create_auth_routes(provider=provider, issuer_url=AnyHttpUrl(settings.issuer)), settings)
    with pytest.raises(RuntimeError, match="before install_param_guards"):
        install_admission_guard(routes, provider)
    with pytest.raises(RuntimeError, match="expected one /authorize route"):
        install_admission_guard([], provider)


@pytest.mark.parametrize("host, key", [
    ("8.8.8.8", "8.8.8.8"),
    ("::ffff:8.8.8.8", "8.8.8.8"),                              # IPv4-mapped IS that caller
    ("2001:4860:4860::8888", "2001:4860:4860::/64"),
    ("2001:4860:4860:0:ffff:ffff:ffff:ffff", "2001:4860:4860::/64"),   # same /64
    ("2001:4860:4860:1::8888", "2001:4860:4860:1::/64"),        # the next /64 is another
    # never bucketed: what a broken proxy chain makes every caller look like
    ("127.0.0.1", None), ("::1", None), ("::ffff:127.0.0.1", None),
    ("10.0.0.5", None), ("192.168.1.9", None), ("172.16.0.1", None),
    ("100.64.0.1", None),                                       # CGNAT space, RFC 6598
    ("169.254.1.1", None), ("fe80::1", None), ("fd00::1", None),
    ("203.0.113.9", None), ("2001:db8::1", None),               # documentation ranges
    ("unknown", None), ("testclient", None), ("", None), (None, None),
    ("8.8.8.8, 9.9.9.9", None), ("8.8.8.8:443", None),          # not an address: not a key
])
def test_source_key_normalizes_and_declines(host, key):
    from ai_memory_front.admission import source_key
    assert source_key(host) == key


def test_ipv6_addresses_in_one_slash_64_share_one_allowance(clocked_app, dcr_client):
    """A host picks among 2^64 source addresses inside its own /64. Bucket by address and
    this cap never fills."""
    from ai_memory_front.store import MAX_PENDING_PER_SOURCE
    for i in range(MAX_PENDING_PER_SOURCE):
        assert _admitted(_authorize_from(clocked_app, f"2001:4860:4860::{i + 1:x}"))

    assert _authorize_from(clocked_app, "2001:4860:4860::beef").status_code == 429
    assert _admitted(_authorize_from(clocked_app, "2001:4860:4860:1::beef"))


def test_an_ipv4_mapped_peer_shares_the_ipv4_callers_allowance(clocked_app, dcr_client):
    _fill(clocked_app, ATTACKER)
    assert _authorize_from(clocked_app, "::ffff:" + ATTACKER).status_code == 429


@pytest.mark.parametrize("peer", ["127.0.0.1", "::1", "10.0.0.5", "unknown"])
def test_a_peer_that_is_not_a_public_address_is_never_capped(
        clocked_app, store, dcr_client, caplog, peer):
    """The shared-IP trap. With the proxy chain misconfigured every caller arrives as the
    proxy, and a per-source cap keyed on that is the rejected global cap: whoever fills it
    locks the owner out. So it fails open -- to the sweep-only behaviour that predates this
    control -- and says so in the log, once per interval rather than once per request."""
    import logging
    from ai_memory_front.store import MAX_PENDING_PER_SOURCE
    with caplog.at_level(logging.WARNING, logger="ai_memory_front"):
        for _ in range(MAX_PENDING_PER_SOURCE + 3):
            assert _admitted(_authorize_from(clocked_app, peer))

    assert all("source" not in r for r in _pending(store).values())
    lines = [m for m in caplog.messages if "admission cap NOT applied" in m]
    assert len(lines) == 1 and repr(peer) in lines[0]


def test_admission_refusals_log_the_key_at_most_once_per_interval(
        clocked_app, dcr_client, caplog, monkeypatch):
    import logging
    import ai_memory_front.admission as A
    _fill(clocked_app, ATTACKER)
    mono = [1000.0]
    monkeypatch.setattr(A.time, "monotonic", lambda: mono[0])

    with caplog.at_level(logging.WARNING, logger="ai_memory_front"):
        for _ in range(7):
            assert _authorize_from(clocked_app, ATTACKER).status_code == 429
        lines = [m for m in caplog.messages if "pending cap reached" in m]
        assert len(lines) == 1 and ATTACKER in lines[0]

        mono[0] += A.LOG_INTERVAL_S
        assert _authorize_from(clocked_app, ATTACKER).status_code == 429
    lines = [m for m in caplog.messages if "pending cap reached" in m]
    assert len(lines) == 2 and "7 refusal(s)" in lines[1]      # 6 held back + this one


def test_a_many_address_flood_leaves_no_limiter_state_behind(clocked_app, store, dcr_client, clock):
    """The limiter must not be the bug it fixes. Its only state is the `source` field on
    records the sweep already owns: a flood from many addresses leaves one record each, and
    once they expire one ordinary write leaves nothing anywhere."""
    import ai_memory_front.admission as A
    from ai_memory_front.store import REAP_INTERVAL_S, STATE_TTL_S

    def _in_process_state():
        return {n: len(v) for n, v in vars(A).items() if isinstance(v, (dict, list, set))}

    before = _in_process_state()
    for i in range(40):
        assert _admitted(_authorize_from(clocked_app, f"8.8.{i}.1"))
    assert len(_pending(store)) == 40

    clock.advance(STATE_TTL_S + 1)
    store._last_reap = time.time() - REAP_INTERVAL_S - 1     # a sweep is due
    store.pop_pending("absent", now=clock())

    assert _pending(store) == {}
    assert _in_process_state() == before                     # nothing grew in the module


def test_add_pending_is_the_enforcement_point_not_the_pre_check(provider, store, dcr_client):
    """Requests that all passed the guard's pre-check can finish together (a CIMD fetch is
    an await). The write re-counts inside its own flock, so the cap holds anyway -- and by
    then the redirect_uri is validated, so the refusal is an OAuth error the SDK redirects."""
    from mcp.server.auth.provider import AuthorizeError
    from ai_memory_front.admission import SOURCE
    from ai_memory_front.store import MAX_PENDING_PER_SOURCE

    async def _authorize_as(source):
        token = SOURCE.set(source)
        try:
            return await provider.authorize(dcr_client, _params())
        finally:
            SOURCE.reset(token)

    for _ in range(MAX_PENDING_PER_SOURCE):
        anyio.run(_authorize_as, ATTACKER)
    with pytest.raises(AuthorizeError) as exc:
        anyio.run(_authorize_as, ATTACKER)
    assert exc.value.error == "temporarily_unavailable"
    assert len(_pending(store)) == MAX_PENDING_PER_SOURCE
    anyio.run(_authorize_as, OWNER)                          # another source is untouched


def test_get_client_caches_at_most_max_cimd_clients(provider, store, monkeypatch):
    """`put_client` was a bare `__setitem__` with a 30-day TTL, so every distinct metadata
    URL on an allowlisted domain cost a record for a month. The cap evicts rather than
    rejects: a CIMD record is a cache, and the evicted client resolves again on demand."""
    import ai_memory_front.provider as P
    from ai_memory_front.store import MAX_CIMD_CLIENTS

    async def _fetch(url, allowlist):
        return {"client_name": "Claude", "redirect_uris": [REDIRECT]}

    monkeypatch.setattr(P, "fetch_cimd", _fetch)
    urls = [f"https://claude.ai/meta-{i}.json" for i in range(MAX_CIMD_CLIENTS + 4)]
    for url in urls:
        assert anyio.run(provider.get_client, url) is not None

    cached = json.loads(store.path.read_text(encoding="utf-8"))["clients"]
    assert len(cached) == MAX_CIMD_CLIENTS
    assert urls[-1] in cached
    assert anyio.run(provider.get_client, urls[0]) is not None      # evicted, not refused
