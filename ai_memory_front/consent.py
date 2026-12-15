"""The passphrase page: the only place a human authorizes this connector.

The SDK's /authorize handler hands control to the provider, which parks the request and
redirects here (provider.authorize). No authorization code exists until this page accepts
the passphrase, so a CSRF'd or replayed /authorize produces nothing (spec §5).
"""
from __future__ import annotations

import hashlib
import hmac
import html
import ipaddress
import logging
import time
from typing import Sequence
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import anyio
from mcp.server.transport_security import RequestBodyLimitMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route, request_response

from ai_memory_front.admission import IPV6_SOURCE_PREFIX

log = logging.getLogger("ai_memory_front")

WRONG_PASSPHRASE_DELAY_S = 1.0
IP_WINDOW_S = 300
IP_MAX_FAILURES = 5

MAX_STATE_KEY_LEN = 128
"""How long a `state_key` may be. `new_token()` is `secrets.token_urlsafe(32)` -- 43
characters -- so a real key cannot trip this, and an unauthenticated caller cannot make us
hash an arbitrary string or use one as a store key. The GET query has no body limit behind
it: only h11's 16 KiB cap on the request line and headers."""

CONSENT_MAX_BODY_BYTES = 4096
"""The cap on a POST body here. A real consent POST is a 43-character state key plus a
passphrase -- a few hundred bytes. These two routes are ours, so they never got the
`RequestBodyLimitMiddleware` the SDK puts on /token and /register, and Starlette reads a
urlencoded body whole before parsing it."""

CONSENT_HEADERS = {
    "Content-Security-Policy": "frame-ancestors 'none'; default-src 'none'; style-src 'unsafe-inline'",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}

_FAILURES: "dict[str, list[float]]" = {}
"""source IP -> monotonic timestamps of recent wrong passphrases. Per process; the front
door is one worker, and a restart clearing this is not a weakening (the passphrase itself
is unchanged)."""


def reset_ip_limits() -> None:
    """Tests only."""
    _FAILURES.clear()


def _source_ip(request: Request) -> str:
    """The peer uvicorn resolved, never a header this code parses itself.

    This used to re-parse `X-Forwarded-For` and take the last hop. That was correct behind
    Caddy and wrong anywhere else: it trusted the header from *any* peer, so a caller that
    could reach the app's port directly chose its own rate-limit bucket -- a fresh one per
    guess to evade the lockout, or a victim's to poison it.

    uvicorn has already done this, better, before any of this runs: with `proxy_headers`
    on (its default) `ProxyHeadersMiddleware` rewrites `scope["client"]` to the first hop
    that is *not* in `forwarded_allow_ips` (default `127.0.0.1`), so it walks the list in
    reverse and refuses the header outright from an untrusted peer. Behind Caddy this
    returns byte-identically what the old parser returned; exposed, it returns the truth
    instead of the caller's claim. One field, one trust model, resolved in one place.
    """
    return request.client.host if request.client else "unknown"


def _too_many_failures(ip: str, *, now: "float | None" = None) -> bool:
    """Whether this IP is locked out -- and the only sweep of the map.

    The whole map is swept, not just this IP's entry: pruning only the entry being looked
    at leaves one list per IP that ever failed, alive until that same IP comes back, which
    on a public box is a slow leak an attacker chooses the size of.
    """
    t = time.monotonic() if now is None else now
    for other in list(_FAILURES):
        recent = [ts for ts in _FAILURES[other] if t - ts < IP_WINDOW_S]
        if recent:
            _FAILURES[other] = recent
        else:
            del _FAILURES[other]
    return len(_FAILURES.get(ip, ())) >= IP_MAX_FAILURES


def _lockout_bucket(ip: str) -> str:
    """The lockout key for a resolved peer: an IPv4 address is itself, an IPv6 address is
    its /64 (the admission cap's prefix), anything unparseable is the raw string.

    Keyed on the full IPv6 address, a host owning a /64 rotated the low bits per guess and
    never reached IP_MAX_FAILURES -- unlimited passphrase guesses on a live state key.
    Unlike `admission.source_key`, non-global addresses are bucketed too: the lockout
    always applied to them before, and a looser key here would only weaken it."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if addr.version == 6 and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if addr.version == 4:
        return str(addr)
    return str(ipaddress.ip_network((addr, IPV6_SOURCE_PREFIX), strict=False))


def _record_failure(ip: str, *, now: "float | None" = None) -> None:
    _FAILURES.setdefault(ip, []).append(time.monotonic() if now is None else now)


def _clear_failures(ip: str) -> None:
    """A correct passphrase settles the account: the owner's own typos must not leave them
    one mistake from a lockout for the rest of the window."""
    _FAILURES.pop(ip, None)


def render_consent(client_name: str, redirect_host: str, state_key: str, error: "str | None",
                   scopes: "Sequence[str]" = ()) -> str:
    """The whole page. Everything interpolated is HTML-escaped; there is no JavaScript and
    no external resource, so the CSP can be `default-src 'none'`.

    `scopes` is the grant this page is about to authorize, and it is shown before the
    passphrase field on purpose: an /authorize with no `scope` parameter falls back to the
    client's registered scopes (RFC 6749 §3.3), so a client can be handed `memory:write`
    without ever having asked for it. This page is the only place the owner finds out.
    """
    banner = f'<p class="err">{html.escape(error)}</p>' if error else ""
    granted = ("".join(f"<li><code>{html.escape(s)}</code></li>" for s in scopes)
               or "<li>none</li>")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Authorize memory access</title>
<style>
 body {{ font: 16px/1.5 system-ui, sans-serif; max-width: 30rem; margin: 4rem auto; padding: 0 1rem; }}
 .err {{ color: #a00; }} label {{ display: block; margin: 1rem 0 .25rem; }}
 input {{ width: 100%; padding: .5rem; font-size: 1rem; }}
 button {{ margin-top: 1rem; padding: .6rem 1.2rem; font-size: 1rem; }}
 dl {{ background: #f4f4f4; padding: 1rem; }} dt {{ font-weight: 600; }}
 ul {{ margin: .25rem 0; }}
</style></head><body>
<h1>Authorize memory access</h1>
<dl>
  <dt>Application</dt><dd>{html.escape(client_name)}</dd>
  <dt>Will return to</dt><dd>{html.escape(redirect_host)}</dd>
  <dt>Permissions granted</dt><dd><ul>{granted}</ul></dd>
</dl>
{banner}
<form method="post" action="/consent">
  <input type="hidden" name="state_key" value="{html.escape(state_key)}">
  <label for="p">Passphrase</label>
  <input id="p" name="passphrase" type="password" autocomplete="current-password" autofocus>
  <button type="submit">Authorize</button>
</form>
</body></html>"""


def _callback_url(redirect_uri: str, params: dict) -> str:
    """The registered callback with our parameters merged into its query.

    Built, never concatenated. `redirect_uri + "?" + urlencode(...)` produces
    `...?tenant=1?code=...` for a callback that already carries a query, and buries the
    code in the fragment of one that carries a `#` -- where the client's server never sees
    it. A CIMD document may declare either.
    """
    parsed = urlparse(redirect_uri)
    merged = parse_qsl(parsed.query, keep_blank_values=True) + list(params.items())
    return urlunparse(parsed._replace(query=urlencode(merged)))


def consent_routes(settings, store, provider) -> "list[Route]":
    def _page(pending: dict, state_key: str, error: "str | None", status: int) -> Response:
        # Host only, always: the full redirect URI carries a path and query the owner has
        # no reason to read, so an unparseable one gets a placeholder rather than a
        # fallback that quietly shows the whole thing.
        host = urlparse(pending["redirect_uri"]).hostname or "(unknown host)"
        return HTMLResponse(
            render_consent(pending["client_name"], host, state_key, error,
                           scopes=pending.get("scopes") or ()),
            status_code=status, headers=CONSENT_HEADERS)

    def _expired() -> Response:
        return HTMLResponse("<h1>This authorization link has expired.</h1>",
                            status_code=404, headers=CONSENT_HEADERS)

    async def get_consent(request: Request) -> Response:
        state_key = request.query_params.get("state_key", "")
        if len(state_key) > MAX_STATE_KEY_LEN:
            return _expired()
        # A read, not a pop-and-put-back: rendering this page must not write the store,
        # and must not be able to consume a grant the owner's POST is about to spend.
        pending = store.get_pending(state_key)
        if pending is None:
            return _expired()
        return _page(pending, state_key, None, 200)

    async def post_consent(request: Request) -> Response:
        form = await request.form()
        state_key = str(form.get("state_key") or "")
        supplied = str(form.get("passphrase") or "")
        ip = _source_ip(request)
        bucket = _lockout_bucket(ip)               # an IPv6 caller is its /64, see above

        if _too_many_failures(bucket):
            log.warning("consent rate limit hit for %s", ip)
            return HTMLResponse("<h1>Too many attempts. Try again later.</h1>",
                                status_code=429, headers=CONSENT_HEADERS)

        if len(state_key) > MAX_STATE_KEY_LEN:
            return _expired()

        # The state lookup comes FIRST, before the passphrase is touched. Comparing first
        # made the endpoint a passphrase oracle for a caller holding no state key at all: a
        # wrong guess slept a second and a right one returned 404 immediately, and only the
        # wrong guesses were counted, so probing was free. Now an absent record is 404 with
        # nothing compared, nothing slept and nothing to time.
        pending = store.pop_pending(state_key)
        if pending is None:
            return _expired()

        # Digests, not the raw strings: compare_digest returns early on unequal lengths,
        # which would hand a guesser the passphrase's byte length.
        if not hmac.compare_digest(hashlib.sha256(supplied.encode("utf-8")).digest(),
                                   hashlib.sha256(settings.passphrase.encode("utf-8")).digest()):
            # The pending record is deliberately NOT consumed: a typo must not cost the
            # user the 10-minute window.
            store.put_pending(state_key, pending)
            _record_failure(bucket)
            await anyio.sleep(WRONG_PASSPHRASE_DELAY_S)
            log.warning("wrong consent passphrase from %s", ip)
            return _page(pending, state_key, "Incorrect passphrase.", 401)

        _clear_failures(bucket)                      # the record above was popped: single use
        code = provider.complete_consent(pending)
        params = {"code": code, "iss": settings.issuer}    # iss: RFC 9207
        if pending.get("client_state"):
            params["state"] = pending["client_state"]
        # The redirect target comes from the record stored at /authorize, never from this
        # form, so a forged POST cannot steer the code anywhere.
        location = _callback_url(pending["redirect_uri"], params)
        log.info("consent granted to client %s for scopes %s",
                 pending["client_id"], " ".join(pending["scopes"]))
        return RedirectResponse(location, status_code=302, headers=CONSENT_HEADERS)

    return [
        Route("/consent", endpoint=get_consent, methods=["GET"]),
        # The POST body is bounded by the SDK's own middleware, which checks a declared
        # Content-Length, counts streamed bytes against the cap, and replays what it
        # buffered. It is a class instance, so `Route` treats it as the ASGI app it is
        # rather than re-wrapping it through `request_response` (see params.py's
        # `ParamGuard` for the same trap).
        Route("/consent",
              endpoint=RequestBodyLimitMiddleware(request_response(post_consent),
                                                  CONSENT_MAX_BODY_BYTES),
              methods=["POST"]),
    ]
