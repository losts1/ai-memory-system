"""Instance-side front door for the memory-graph MCP server.

Runs on a t3.micro in front of a reverse SSH tunnel: an OAuth 2.1 authorization server
for one user, the RFC 9728 / RFC 8414 discovery documents, and a bearer-verifying reverse
proxy for /mcp.

**This package must never import the graph client.** It is top-level — `ai_memory_front`,
not a submodule of `ai_memory` — precisely so that importing it can never execute
`ai_memory/__init__.py`, which eagerly imports `neo4j`, `ai_memory.search`, `ai_memory.learn`,
and friends. No `neo4j`, no `ai_memory.*`, no `.env.neo4j`. A compromised instance must not
get Cypher (docs/MCP-SECURITY.md §4.1). `tests/test_mcp_front_store.py` enforces this in a
subprocess, where module-cache leakage from the rest of the test suite can't hide a violation.
"""
from __future__ import annotations

from pydantic import AnyHttpUrl
from starlette.applications import Starlette

from mcp.server.auth.routes import create_auth_routes, REGISTRATION_PATH, TOKEN_PATH
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions

from ai_memory_front.admission import install_admission_guard
from ai_memory_front.config import SCOPE_READ, SCOPE_WRITE, FrontSettings
from ai_memory_front.consent import consent_routes
from ai_memory_front.logging import AccessLogMiddleware
from ai_memory_front.metadata import (
    authorization_server_routes,
    protected_resource_routes,
)
from ai_memory_front.params import install_param_guards, MAX_BODY_BYTES
from ai_memory_front.provider import MemoryAuthProvider
from ai_memory_front.proxy import proxy_routes
from ai_memory_front.store import AuthStore

AS_METADATA_PATH = "/.well-known/oauth-authorization-server"


def build_app(settings: FrontSettings, *, store=None, provider=None) -> Starlette:
    """The whole front door: discovery, the OAuth endpoints, the consent page, the proxy.

    Everything not listed here 404s; Caddy also refuses those paths, so this is defence in
    depth rather than the only gate (spec §9.2).
    """
    store = store or AuthStore(settings.state_path)
    provider = provider or MemoryAuthProvider(settings, store)

    sdk_routes = create_auth_routes(
        provider=provider,
        issuer_url=AnyHttpUrl(settings.issuer),
        client_registration_options=ClientRegistrationOptions(
            enabled=True,
            valid_scopes=[SCOPE_READ, SCOPE_WRITE],
            default_scopes=[SCOPE_READ],
        ),
        revocation_options=RevocationOptions(enabled=False),
    )
    # Drop the SDK's metadata route: ours advertises client_id_metadata_document_supported,
    # which build_metadata() never sets.
    sdk_routes = [r for r in sdk_routes if getattr(r, "path", None) != AS_METADATA_PATH]
    # Admission first, so the parameter guard ends up wrapping it (see admission.py).
    sdk_routes = install_admission_guard(sdk_routes, provider)
    sdk_routes = install_param_guards(sdk_routes, settings)

    # The SDK wraps every auth route at DEFAULT_MAX_REQUEST_BODY_SIZE (4 MiB). A real token
    # request is a few hundred bytes and a real RFC 7591 registration is under 2 KiB, and
    # both endpoints are unauthenticated, so 4 MiB is four megabytes of attacker-chosen
    # buffer per request. /authorize keeps the default: a GET carries no body.
    for route in sdk_routes:
        if getattr(route, "path", None) in (TOKEN_PATH, REGISTRATION_PATH):
            body_limit = route.app.app          # CORSMiddleware -> RequestBodyLimitMiddleware
            body_limit.max_body_size = MAX_BODY_BYTES

    routes = (
        protected_resource_routes(settings)
        + authorization_server_routes(settings)
        + sdk_routes
        + consent_routes(settings, store, provider)
        + proxy_routes(settings, provider)
    )
    app = Starlette(routes=routes)
    app.state.settings = settings
    app.state.store = store
    app.state.provider = provider
    return app


def build_logged_app(settings: FrontSettings) -> AccessLogMiddleware:
    """`build_app` wrapped in the redacting access log. This is what the CLI serves.

    The middleware logs five non-sensitive fields and no headers at all -- deliberately, and
    not via `logging.redact_headers`, which is a denylist and so cannot be trusted to keep a
    credential out of a log line it was never told about.
    """
    return AccessLogMiddleware(build_app(settings))
