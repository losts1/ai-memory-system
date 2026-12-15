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
