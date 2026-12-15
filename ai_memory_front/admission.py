"""Per-source admission control on /authorize: one source cannot fill the auth store.

An unauthenticated `GET /authorize` parks a `pending` record for `STATE_TTL_S`. The store's
in-line sweep (`store.REAP_INTERVAL_S`) makes a flood plateau and decay, but that is a bound
on how long garbage lives, not on how much a caller may put in. Two global bounds were
considered and rejected for one reason: evicting the oldest record evicts the owner's
in-flight authorization, and refusing at a global cap refuses the owner for as long as the
attacker keeps the store full -- either way the attacker gets the denial it came for. A cap
*per source* has neither problem: the attacker exhausts its own allowance and nobody else's.

There is deliberately no second map. The source is stored on each pending record and counted
there (`AuthStore.pending_for_source` / `add_pending`), so the sweep that already bounds
`pending` bounds the limiter's state too, and a slot comes back the moment its record
completes or expires. `consent._FAILURES` needs its own map because a wrong passphrase
leaves nothing in the store to count; an admitted /authorize does.

This module must not import the graph client (docs/MCP-SECURITY.md §4.1).
"""
from __future__ import annotations

import ipaddress
import logging
import time
from contextvars import ContextVar

from mcp.server.auth.handlers.authorize import AuthorizationErrorResponse
from mcp.server.auth.json_response import PydanticJSONResponse
from mcp.server.auth.routes import AUTHORIZATION_PATH
from mcp.server.transport_security import RequestBodyLimitMiddleware

from ai_memory_front.params import _NO_CACHE, ParamGuard

log = logging.getLogger("ai_memory_front")

IPV6_SOURCE_PREFIX = 64
"""IPv6 sources are bucketed by /64, not by address. A /64 is the standard subnet (RFC 4291
§2.5.1: 64-bit interface identifiers) and an end site is assigned at least one (RFC 6177),
so a single host chooses among 2^64 source addresses and a per-address bucket would never
fill. It is also the
largest prefix that is never split between customers, so it cannot merge two sites the way
a /56 or /48 key could. A caller holding a shorter prefix still owns many /64s -- exactly as
a caller holding many IPv4 addresses owns many buckets; the bound is per source, not global."""

LOG_INTERVAL_S = 60
"""At most one admission warning of each kind per this many seconds, carrying the count it
stands for. ASSUMPTION, not a derivation: the access log already records every refusal
(source, path, 429), so these lines add only the normalized key and the misconfiguration
hint, and any interval that keeps a flood from writing a line per request would do."""

SOURCE: "ContextVar[str | None]" = ContextVar("ai_memory_front_admission_source", default=None)
"""The admission key of the request being handled, or None when no cap applies.

The SDK calls `provider.authorize(client, params)` with no request, so this is how the key
reaches the one place that writes the record. `AdmissionGuard` awaits the handler inside the
request's own task, so the value is visible to that request's handler and to no other."""


def source_key(host: "str | None") -> "str | None":
    """The admission bucket for a resolved peer, or None if that peer must not be bucketed.

    None is the important half. `request.client.host` is the real caller only while uvicorn
    is handed `X-Forwarded-For` by a proxy it trusts (`consent._source_ip`). When that
    breaks -- Caddy reaching the app over `::1`, which the default `forwarded_allow_ips` of
    `127.0.0.1` does not trust; `FORWARDED_ALLOW_IPS` set to something else; a unix socket;
    a load balancer in front of Caddy that Caddy was not told to trust -- every request
    arrives with the *proxy's* address. A per-source cap keyed on that is one global cap
    with rejection: the design that was rejected, reached by misconfiguration, with the
    owner locked out by whoever fills it first. So anything that is not a globally routable
    address is never capped. That fails open to exactly the sweep-only behaviour this
    control was added on top of, and costs nothing where the key is sound: a caller on the
    internet cannot present a loopback, private or link-local source through Caddy.

    What this cannot see is a *public* address that is shared: a CDN in front of Caddy that
    Caddy does not trust, or carrier-grade NAT. `MAX_PENDING_PER_SOURCE` is sized so the
    owner's own use cannot reach it, but a hostile neighbour behind the same address can
    spend the allowance the owner shares with it. That residual is inherent in keying on
    an address at all (the wrong-passphrase lockout has it too).
    """
    try:
        ip = ipaddress.ip_address(host or "")
    except ValueError:
        return None                       # "unknown", a unix socket, a test transport
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped               # ::ffff:198.51.100.7 is that IPv4 caller
    if not ip.is_global:
        return None
    if ip.version == 4:
        return str(ip)
    return str(ipaddress.ip_network((ip, IPV6_SOURCE_PREFIX), strict=False))


class _Throttle:
    """Lets one log line through per `LOG_INTERVAL_S` and counts the ones it held back.

    Two numbers, whatever the traffic -- a log a flood can fill is the same bug as a store a
    flood can fill. Monotonic, because this is an in-process interval and nothing persists it.
    """

    def __init__(self):
        self._last: "float | None" = None
        self._held = 0

    def due(self, *, now: "float | None" = None) -> "int | None":
        """How many events this line speaks for, or None if it is not time for one."""
        t = time.monotonic() if now is None else now
        self._held += 1
        if self._last is not None and t - self._last < LOG_INTERVAL_S:
            return None
        self._last, count, self._held = t, self._held, 0
        return count


_REFUSED = _Throttle()
_UNCAPPED = _Throttle()


def reset_admission_logs() -> None:
    """Tests only."""
    for throttle in (_REFUSED, _UNCAPPED):
        throttle.__init__()


class AdmissionGuard:
    """Refuse /authorize from a source already at its cap, before the SDK handler runs.

    *Before the handler* is the point: the handler's first act is `provider.get_client`,
    which for a CIMD client_id is an outbound fetch and a store write. A refusal here costs
    one store read -- no fetch, no write. The count taken here is only a pre-check, though;
    a CIMD fetch is an await, and requests that were all below the cap when they started
    can finish together. `AuthStore.add_pending` re-counts inside the write's own flock and
    is the enforcement point, the same division `add_dcr_client` has.

    The refusal is a direct 429, never a redirect. At this point no client has been loaded
    and `redirect_uri` has not been matched against anything, and RFC 6749 §4.1.2.1 forbids
    redirecting to an unvalidated URI. It reuses the SDK's error body so a client parses it
    as it parses `ParamGuard`'s 400, with RFC 6749's own code for "try again later".

    A class instance for the reason `ParamGuard` is one.
    """

    def __init__(self, app, provider):
        self._app = app
        self._provider = provider

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") == "OPTIONS":
            await self._app(scope, receive, send)
            return
        client = scope.get("client")
        host = client[0] if client else None
        key = source_key(host)
        if key is None:
            held = _UNCAPPED.due()
            if held is not None:
                log.warning(
                    "/authorize admission cap NOT applied: peer %r is not a globally routable "
                    "address (%d such request(s) since the last line). Behind Caddy this means "
                    "X-Forwarded-For is not reaching uvicorn from a trusted peer -- see "
                    "examples/mcp-front/README.md §3", host, held)
            await self._app(scope, receive, send)
            return

        retry_after = self._provider.admission_retry_after(key)
        if retry_after is not None:
            held = _REFUSED.due()
            if held is not None:
                log.warning("/authorize refused for %s: pending cap reached "
                            "(%d refusal(s) since the last line)", key, held)
            content = AuthorizationErrorResponse(
                error="temporarily_unavailable",
                error_description=("too many authorization requests from this network are "
                                   "still pending; finish one or wait for it to expire"),
                state=None)
            response = PydanticJSONResponse(
                content=content, status_code=429,
                headers=dict(_NO_CACHE, **{"Retry-After": str(retry_after)}))
            await response(scope, receive, send)
            return

        token = SOURCE.set(key)
        try:
            await self._app(scope, receive, send)
        finally:
            SOURCE.reset(token)


def install_admission_guard(routes: list, provider) -> list:
    """Put an `AdmissionGuard` directly around the SDK's /authorize handler.

    Call this BEFORE `install_param_guards`, which then wraps it, giving
    `RequestBodyLimitMiddleware(ParamGuard(AdmissionGuard(handler)))`. The parameter guard
    stays outermost on purpose: it is pure, so a malformed request is refused without the
    store read admission costs, and it could never have parked a record anyway. The nesting
    is asserted for the reason `install_param_guards` asserts its own, and a route table
    with no /authorize raises rather than silently shipping without the control.
    """
    installed = 0
    for route in routes:
        if getattr(route, "path", None) != AUTHORIZATION_PATH:
            continue
        body_limit = route.app
        if not isinstance(body_limit, RequestBodyLimitMiddleware):
            raise RuntimeError(
                f"create_auth_routes no longer wraps {route.path} in "
                "RequestBodyLimitMiddleware; re-check where the admission guard belongs"
            )
        if isinstance(body_limit.app, ParamGuard):
            raise RuntimeError("install_admission_guard must run before install_param_guards")
        body_limit.app = AdmissionGuard(body_limit.app, provider)
        installed += 1
    if installed != 1:
        raise RuntimeError(f"expected one {AUTHORIZATION_PATH} route, found {installed}")
    return routes
