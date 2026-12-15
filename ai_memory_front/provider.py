"""The single-user OAuth 2.1 authorization server.

Implements mcp.server.auth.provider.OAuthAuthorizationServerProvider so the SDK's
/authorize, /token and /register handlers can drive it -- which is where PKCE (S256
required), exact redirect-URI matching and `401 invalid_client` come from for free. What
the SDK does not do and this class adds: the RFC 8707 `resource` is REQUIRED and must equal
our canonical resource, tokens are opaque and stored hashed, refresh tokens rotate, granted
scopes never leave ALL_SCOPES, and no authorization code exists until the human has entered
the passphrase (see consent.py).
"""
from __future__ import annotations

import logging
import math
import time
from typing import Callable
from urllib.parse import urlparse

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from ai_memory_front.admission import SOURCE
from ai_memory_front.clients import (
    CimdError,
    cimd_to_client,
    dcr_record,
    fetch_cimd,
    is_cimd_client_id,
)
from ai_memory_front.config import ALL_SCOPES, FrontSettings
from ai_memory_front.store import (
    ACCESS_TTL_S,
    CODE_TTL_S,
    MAX_DCR_CLIENTS,
    MAX_PENDING_PER_SOURCE,
    REFRESH_TTL_S,
    STATE_TTL_S,
    AuthStore,
    new_token,
)

log = logging.getLogger("ai_memory_front")

SUBJECT = "owner"
"""The one resource owner. Multi-tenant OAuth is an explicit non-goal (spec §2)."""

MAX_CIMD_REDIRECT_URIS = 10
"""How many callback URLs one metadata document may declare. A document is fetched from
someone else's domain; without a cap it decides how much of our store it occupies."""

_CAP_DESCRIPTION = (
    f"this server allows at most {MAX_DCR_CLIENTS} registered clients; "
    "use Client ID Metadata Documents instead"
)


def _clamp_scopes(scopes) -> "list[str]":
    """The requested scopes this server actually issues, in the order asked, deduplicated.

    The last word on "granted ⊆ ALL_SCOPES", applied where tokens are minted so no path --
    a hand-built client record, a re-read pending record, a future caller -- can widen a
    grant past what config.py defines.
    """
    return [s for s in dict.fromkeys(scopes or ()) if s in ALL_SCOPES]


class MemoryAuthProvider:
    def __init__(self, settings: FrontSettings, store: AuthStore,
                 *, now: "Callable[[], float]" = time.time):
        self.settings = settings
        self.store = store
        self._now = now

    # --- clients ----------------------------------------------------------

    def _to_client_info(self, record: dict) -> OAuthClientInformationFull:
        return OAuthClientInformationFull(
            client_id=record["client_id"],
            client_secret=record.get("client_secret"),
            client_name=record.get("client_name"),
            redirect_uris=record["redirect_uris"],
            grant_types=record.get("grant_types") or ["authorization_code", "refresh_token"],
            response_types=record.get("response_types") or ["code"],
            # Clamped on the way out as well as in: a record written by an older build (or
            # edited by hand) must not be able to advertise a scope we would then honour.
            scope=" ".join(_clamp_scopes((record.get("scope") or "").split(" "))),
            token_endpoint_auth_method=record.get("token_endpoint_auth_method") or "none",
        )

    def _check_cimd_redirects(self, client_id: str, record: dict) -> None:
        """Bind a fetched document's callbacks to the origin the document came from.

        The allowlist says which *documents* we trust; it does not say where the tokens
        they describe may be sent. Without this, one writable path on an allowlisted host
        turns into a code-delivery channel for any origin the document names.
        """
        uris = record["redirect_uris"]
        if len(uris) > MAX_CIMD_REDIRECT_URIS:
            raise CimdError(
                f"client metadata declares {len(uris)} redirect_uris, "
                f"more than the {MAX_CIMD_REDIRECT_URIS} allowed"
            )
        origin = urlparse(client_id)
        expected = (origin.scheme, origin.hostname, origin.port)
        for uri in uris:
            parsed = urlparse(uri)
            if (parsed.scheme, parsed.hostname, parsed.port) != expected:
                raise CimdError(
                    f"redirect_uri {uri!r} is not on the client_id's own origin "
                    f"({origin.scheme}://{origin.netloc})"
                )

    async def get_client(self, client_id: str) -> "OAuthClientInformationFull | None":
        """A stored client, or -- for a CIMD client_id -- one resolved from its metadata URL.

        A CIMD document is re-fetched only when we have no live record, so a normal
        token refresh does not make an outbound request.
        """
        record = self.store.get_client(client_id, now=self._now())
        if record is not None:
            return self._to_client_info(record)
        if not is_cimd_client_id(client_id):
            return None
        try:
            doc = await fetch_cimd(client_id, self.settings.cimd_allowlist)
            record = cimd_to_client(client_id, doc, now=self._now())
            self._check_cimd_redirects(client_id, record)
        except CimdError as e:
            log.warning("refusing CIMD client %s: %s", client_id, e)
            return None
        except Exception as e:
            # fetch_cimd's transport errors (connect, timeout, protocol) are httpx2's, not
            # CimdError. An unauthenticated caller must not be able to choose between a 400
            # and a 500 by naming a host that times out.
            log.warning("CIMD fetch for %s failed: %s: %s", client_id, type(e).__name__, e)
            return None
        self.store.put_cimd_client(client_id, record)
        return self._to_client_info(record)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        """Dynamic Client Registration, capped. Raises RegistrationError, which the SDK's
        RegistrationHandler turns into the RFC 7591 error response."""
        now = self._now()
        # dcr_record validates the metadata; its own cap check is deliberately passed a
        # count of 0 because a count read here, outside the store's lock, cannot enforce
        # anything -- two registrations arriving together would both see room and both
        # write. add_dcr_client below re-counts and writes inside one flock, and it is the
        # single enforcement point. (It also refuses to double-count a re-registration of
        # an id that already holds a slot, which a check out here would get wrong.)
        record = dcr_record(client_info, now=now, live_dcr_clients=0)
        granted = _clamp_scopes((record["scope"] or "").split(" "))
        if not granted:
            raise RegistrationError(
                error="invalid_client_metadata",
                error_description="scope must request at least one of: " + " ".join(ALL_SCOPES),
            )
        record["scope"] = " ".join(granted)
        if not self.store.add_dcr_client(client_info.client_id, record,
                                         max_clients=MAX_DCR_CLIENTS, now=now):
            raise RegistrationError(error="invalid_client_metadata",
                                    error_description=_CAP_DESCRIPTION)
        log.info("registered DCR client %s (%s)", client_info.client_id, record["client_name"])

    # --- authorization ----------------------------------------------------

    def _require_resource(self, resource: "str | None", error_cls):
        if not resource:
            raise error_cls(error="invalid_target",
                            error_description="the resource parameter (RFC 8707) is required")
        if resource.rstrip("/") != self.settings.resource:
            raise error_cls(error="invalid_target",
                            error_description="resource does not match this server")

    def _requested_scopes(self, client: OAuthClientInformationFull,
                          params: AuthorizationParams) -> "list[str]":
        """What to park for consent. An omitted `scope` takes the client's registered set
        (RFC 6749 §3.3 "a pre-defined default value"); anything asked for that this server
        does not issue is refused rather than quietly dropped."""
        if params.scopes is None:
            granted = _clamp_scopes((client.scope or "").split(" "))
        else:
            granted = _clamp_scopes(params.scopes)
            if len(granted) != len(set(params.scopes)):
                raise AuthorizeError(
                    error="invalid_scope",
                    error_description="this server issues only: " + " ".join(ALL_SCOPES),
                )
        if not granted:
            # A token with no scopes can do nothing; minting one would turn a scope
            # mistake into a connector that authorizes fine and then fails every call.
            raise AuthorizeError(
                error="invalid_scope",
                error_description="request at least one of: " + " ".join(ALL_SCOPES),
            )
        return granted

    def admission_retry_after(self, source: str) -> "int | None":
        """Seconds until `source` may park another request, or None if it may now.

        `AdmissionGuard`'s pre-check. The wait is not a chosen number: it is when the first
        of that source's live records expires, so it never exceeds `STATE_TTL_S`. Wall clock,
        because it is compared with the `expires_at` the store persists.
        """
        now = self._now()
        count, first_expiry = self.store.pending_for_source(source, now=now)
        if count < MAX_PENDING_PER_SOURCE:
            return None
        return max(1, math.ceil(first_expiry - now))

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        """Park the request and send the browser to the consent page.

        No authorization code is minted here: the grant does not exist until the owner has
        entered the passphrase (spec §5, "stored only after consent"). The state_key is a
        fresh random secret stored hashed with a 10-minute expiry.
        """
        self._require_resource(params.resource, AuthorizeError)
        scopes = self._requested_scopes(client, params)
        state_key = new_token()
        record = {
            "client_id": client.client_id,
            "client_name": client.client_name or client.client_id,
            "redirect_uri": str(params.redirect_uri),
            "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
            "code_challenge": params.code_challenge,
            "scopes": scopes,
            "resource": params.resource.rstrip("/"),
            "client_state": params.state,
            "expires_at": self._now() + STATE_TTL_S,
        }
        source = SOURCE.get()
        if source is None:
            # No admission key: `admission.source_key` would not bucket this peer, or the
            # caller is not the /authorize route at all. Uncapped, as it always was.
            self.store.put_pending(state_key, record)
        elif not self.store.add_pending(state_key, dict(record, source=source), now=self._now()):
            # Only reachable when requests that each passed `AdmissionGuard`'s pre-check
            # finish together. The client and redirect_uri are validated by now, so the SDK
            # redirects this one to the callback (RFC 6749 §4.1.2.1).
            raise AuthorizeError(
                error="temporarily_unavailable",
                error_description="too many authorization requests are still pending")
        return f"{self.settings.issuer}/consent?state_key={state_key}"

    def complete_consent(self, pending: dict) -> str:
        """Mint the one-time authorization code once the passphrase has been accepted.
        Called by the consent handler, never by the SDK."""
        code = new_token()
        self.store.put_code(code, {
            "client_id": pending["client_id"],
            "redirect_uri": pending["redirect_uri"],
            "redirect_uri_provided_explicitly": pending["redirect_uri_provided_explicitly"],
            "code_challenge": pending["code_challenge"],
            "scopes": _clamp_scopes(pending["scopes"]),
            "resource": pending["resource"],
            "expires_at": self._now() + CODE_TTL_S,
        })
        return code

    async def load_authorization_code(self, client, authorization_code: str) -> "AuthorizationCode | None":
        """Single use: the record is popped, so a replay finds nothing."""
        record = self.store.pop_code(authorization_code, now=self._now())
        if record is None or record["client_id"] != client.client_id:
            return None
        return AuthorizationCode(
            code=authorization_code,
            scopes=record["scopes"],
            expires_at=record["expires_at"],
            client_id=record["client_id"],
            code_challenge=record["code_challenge"],
            redirect_uri=record["redirect_uri"],
            redirect_uri_provided_explicitly=record["redirect_uri_provided_explicitly"],
            resource=record["resource"],
            subject=SUBJECT,
        )

    # --- tokens -----------------------------------------------------------

    def _issue(self, client_id: str, scopes: "list[str]", resource: str) -> OAuthToken:
        now = self._now()
        granted = _clamp_scopes(scopes)
        access, refresh = new_token(), new_token()
        common = {"client_id": client_id, "subject": SUBJECT,
                  "scopes": granted, "audience": resource}
        self.store.put_token(access, dict(common, kind="access", expires_at=now + ACCESS_TTL_S))
        self.store.put_token(refresh, dict(common, kind="refresh", expires_at=now + REFRESH_TTL_S))
        self.store.touch_client(client_id, now=now)
        return OAuthToken(access_token=access, token_type="Bearer",
                          expires_in=ACCESS_TTL_S, scope=" ".join(granted),
                          refresh_token=refresh)

    async def exchange_authorization_code(self, client, authorization_code) -> OAuthToken:
        self._require_resource(authorization_code.resource, TokenError)
        return self._issue(client.client_id, authorization_code.scopes, authorization_code.resource)

    async def load_refresh_token(self, client, refresh_token: str) -> "RefreshToken | None":
        record = self.store.get_token(refresh_token, now=self._now())
        if record is None or record.get("kind") != "refresh" or record["client_id"] != client.client_id:
            return None
        return RefreshToken(token=refresh_token, client_id=record["client_id"],
                            scopes=record["scopes"], expires_at=int(record["expires_at"]),
                            subject=record.get("subject", SUBJECT))

    def _refresh_grant(self, record: "dict | None", client, scopes: "list[str]") -> "tuple[list[str], str]":
        """The (scopes, audience) a refresh may be exchanged for, or a TokenError.

        Pure: it decides nothing about which caller wins, so it can be run on the read
        before the pop (to refuse without destroying the token) and again on the popped
        record (which is what is actually spent).
        """
        # Judge the stored record rather than the RefreshToken object handed to us, and
        # re-check both bindings load_refresh_token checked: an access token presented as a
        # refresh token, or another client's, must not rotate into a fresh pair.
        if (record is None or record.get("kind") != "refresh"
                or record["client_id"] != client.client_id):
            raise TokenError(error="invalid_grant", error_description="refresh token is not valid")
        self._require_resource(record["audience"], TokenError)
        if scopes:
            requested = list(dict.fromkeys(scopes))
            granted = _clamp_scopes(requested)
            # The SDK's TokenHandler checks the subset too; a refresh must never widen a
            # grant, and that has to hold whoever calls us. An unknown scope is refused
            # rather than dropped, so a client never believes it got something it did not.
            if len(granted) != len(requested) or not set(granted) <= set(record["scopes"]):
                raise TokenError(
                    error="invalid_scope",
                    error_description="cannot request a scope the refresh token does not carry")
        else:
            granted = _clamp_scopes(record["scopes"])
        return granted, record["audience"]

    async def exchange_refresh_token(self, client, refresh_token, scopes: "list[str]") -> OAuthToken:
        """Rotate: the presented refresh token is spent -- read and deleted in one guarded
        mutation -- before the new pair is issued (OAuth 2.1 SHOULD).

        `pop_token` is what makes rotation real. Reading the token, validating, then
        deleting it would let concurrent presentations of one refresh token each mint their
        own live pair, so a stolen token used alongside the real client would keep working.
        The pop admits exactly one caller; every other one sees None and gets invalid_grant.
        The non-destructive pass first means a refusable request (wrong scope, wrong client)
        costs the client nothing.
        """
        self._refresh_grant(self.store.get_token(refresh_token.token, now=self._now()), client, scopes)
        spent = self.store.pop_token(refresh_token.token, now=self._now())
        if spent is None:
            raise TokenError(error="invalid_grant", error_description="refresh token is not valid")
        granted, audience = self._refresh_grant(spent, client, scopes)
        return self._issue(client.client_id, granted, audience)

    async def load_access_token(self, token: str) -> "AccessToken | None":
        record = self.store.get_token(token, now=self._now())
        if record is None or record.get("kind") != "access":
            return None
        return AccessToken(
            token=token,
            client_id=record["client_id"],
            scopes=record["scopes"],
            expires_at=int(record["expires_at"]),
            resource=record["audience"],
            subject=record.get("subject", SUBJECT),
            claims={"iss": self.settings.issuer},
        )

    async def revoke_token(self, token) -> None:
        """Revoke the whole grant, not just the token presented.

        One owner, one client per grant: a revocation here means the credential leaked, so
        leaving the sibling alive would leave write access usable for the rest of its 8
        hours (RFC 7009 §2.1 asks for exactly this). The client_id comes off the stored
        record -- the SDK loads the token through us before revoking it.
        """
        removed = self.store.delete_client_tokens(token.client_id)
        log.info("revoked %d token(s) for client %s", removed, token.client_id)
