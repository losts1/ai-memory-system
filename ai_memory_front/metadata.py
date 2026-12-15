"""The two discovery documents, derived only from AI_MEMORY_MCP_PUBLIC_URL.

Caddy forwards X-Forwarded-Proto / X-Forwarded-Host, and this module ignores both: metadata
built from request headers is metadata an attacker can steer, and would let a spoofed Host
advertise a loopback authorization server (spec §9.2).
"""
from __future__ import annotations

from starlette.routing import Route

from mcp.server.auth.routes import (
    build_metadata,
    build_resource_metadata_url,
    cors_middleware,
    create_protected_resource_routes,
)
from mcp.server.auth.handlers.metadata import MetadataHandler
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions

from ai_memory_front.config import SCOPE_READ, SCOPE_WRITE

RESOURCE_NAME = "AI Memory graph"


def resource_metadata_url(settings) -> str:
    """The RFC 9728 §3.1 URL: the well-known prefix with the resource path appended."""
    return str(build_resource_metadata_url(settings.resource))


def protected_resource_routes(settings) -> "list[Route]":
    """RFC 9728 at the path-suffixed URL the spec mandates, plus the bare well-known path.

    Both are served because clients in the wild probe either; the documents are identical.
    `scopes_supported` lists only `memory:read` so a client asks for least privilege and
    steps up for writes (spec §5).
    """
    routes = create_protected_resource_routes(
        resource_url=settings.resource,
        authorization_servers=[settings.issuer],
        scopes_supported=[SCOPE_READ],
        resource_name=RESOURCE_NAME,
    )
    suffixed = routes[0]
    bare = Route(
        "/.well-known/oauth-protected-resource",
        endpoint=suffixed.endpoint,
        methods=["GET", "OPTIONS"],
        name="oauth_protected_resource_bare",
    )
    return [suffixed, bare]


def authorization_server_routes(settings) -> "list[Route]":
    """RFC 8414, with `client_id_metadata_document_supported` set.

    `build_metadata()` fills everything else correctly (S256-only PKCE, the endpoint URLs
    from the issuer) but never sets the CIMD flag, so the SDK's own metadata route cannot
    advertise the client-identity mode this server prefers. Task 9 drops the SDK's route
    and installs this one.
    """
    metadata = build_metadata(
        issuer_url=settings.issuer,
        service_documentation_url=None,
        client_registration_options=ClientRegistrationOptions(
            enabled=True,
            valid_scopes=[SCOPE_READ, SCOPE_WRITE],
            default_scopes=[SCOPE_READ],
        ),
        revocation_options=RevocationOptions(enabled=False),
    )
    metadata.client_id_metadata_document_supported = True
    metadata.scopes_supported = [SCOPE_READ, SCOPE_WRITE]
    return [
        Route(
            "/.well-known/oauth-authorization-server",
            endpoint=cors_middleware(MetadataHandler(metadata).handle, ["GET", "OPTIONS"]),
            methods=["GET", "OPTIONS"],
        )
    ]


async def _drain_body(receive) -> bytes:
    """Read every `http.request` chunk off an ASGI `receive` channel and return the body.

    A channel is single-use: once its messages are read here, nothing downstream can read
    them again from the original `receive`. Used by `ai_memory_front.params.ParamGuard`,
    which replays these exact bytes rather than `receive` itself.
    """
    body = b""
    more = True
    while more:
        message = await receive()
        if message["type"] == "http.request":
            body += message.get("body", b"")
            more = message.get("more_body", False)
        else:  # http.disconnect, or anything else -- stop waiting for a body
            break
    return body
