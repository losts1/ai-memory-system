# OAuth parameter guards for the front door — design

**Status:** approved in brainstorming 2026-09-12. Not yet planned or built.
**Why now:** `docs/MCP-INPUT-AUDIT-2026-09-10.md` audited Cypher injection and the write
path and named what it did not cover — "the front-door OAuth parameters (`client_id`,
`redirect_uri`, `code`, `state`, `scope`, `resource`) handled inside the MCP SDK's provider
layer" — calling them the largest remaining surface. A review of that surface produced 11
confirmed findings. The three reachable without any credential are fixed (`7bfd58d`,
`e5ba8fc`); this is the layer the operator approved next.
**Shape:** one thin ASGI wrapper per SDK auth route, spliced where `_TokenResourceGuard`
already sits, validating only what can be judged without loading the client.

## 1. Goal

Bound and shape-check every OAuth parameter the front door accepts before the SDK's
handlers parse it, so that:

- no parameter we persist or hash is unbounded in length,
- no parameter carries NUL, control characters or non-ASCII where the protocol says ASCII,
- a parameter cannot arrive twice and mean different things to two readers,
- `grant_type` is an allowlist we own rather than an SDK default we inherit,

and so that the dependency pin `mcp>=2.1,<3` cannot silently change any of that under us.

## 2. Non-goals

- **Client-dependent policy.** `resource` equality, scope validity and `redirect_uri`
  membership stay in `MemoryAuthProvider`. The SDK's `/authorize` handler redirects those
  errors to the client's callback once `client_id` and `redirect_uri` resolve
  (`AuthorizationHandler.error_response`); refusing them earlier as a JSON 400 would turn a
  readable OAuth error into an opaque network failure for claude.ai.
- **Re-implementing the SDK's own validation.** PKCE S256, `response_type`, the
  `grant_type` discriminated union, the redirect-URI match between `/authorize` and
  `/token`, and the refresh scope-subset check all stay where they are.
- **An app-wide middleware.** `/mcp` streams and `proxy.py` reads its own body; a global
  body-draining middleware would collide with both.
- **Fetching CIMD documents.** `get_client` already does that, once. A wrapper that fetched
  to inspect a client would double every outbound request.
- **The DNS-rebinding TOCTOU** in `check_cimd_url` (resolve, then connect). Exploiting it
  requires control of DNS for an allowlisted Anthropic domain; recorded, not addressed.

## 3. Where the layer sits

Measured 2026-09-12 against an assembled `build_app`, because the nesting differs per route
and the splice point depends on it. This is the chain **as it stood before this work**, which
is what the splice decision was made against — not the chain that exists now:

| Route | Methods | Chain, outermost → innermost |
|---|---|---|
| `/authorize` | GET, POST | `RequestBodyLimitMiddleware` → handler (**no CORS**) |
| `/token` | POST, OPTIONS | `CORSMiddleware` → `RequestBodyLimitMiddleware` → `_TokenResourceGuard` → handler |
| `/register` | POST, OPTIONS | `CORSMiddleware` → `RequestBodyLimitMiddleware` → handler |

`_TokenResourceGuard` was deleted in `6ecf9a2` and its check folded into `ParamGuard`; it is
named here because it is what the measurement found, not because it still exists. **After
this work** (measured at `f563520`): `ParamGuard` sits inside the body limit on all three
routes, and `/authorize` reports `GET, HEAD, POST` — Starlette auto-adds `HEAD` to any route
declaring `GET`, which is why the guard must not exempt it.

Each guard goes **inside** `RequestBodyLimitMiddleware` and, where present, **inside**
CORS — the same position `_guard_token_route` argues for in `ai_memory_front/__init__.py`:

- inside the body limit, because the guard buffers a POST body to read form fields. Outside
  it, that buffer is unbounded on an unauthenticated endpoint.
- inside CORS, so an error an inner layer raises still carries the headers a browser client
  needs to read it.

`install_param_guards(routes, settings)` generalises `_guard_token_route`: for each of the
three paths it walks the chain, asserts the expected shape, and splices. A shape it does not
recognise raises at start-up rather than guarding the wrong layer or nothing at all. The
`/authorize` assertion must not expect a CORS wrapper; the other two must.

`/token`'s existing RFC 8707 `resource` check folds into that route's guard rather than
stacking a second wrapper — one body drain, one replay.

## 4. The rules

Applied to the parameters the route actually carries. Values come from the query string on
GET and from the form body on POST, because `/authorize` accepts both
(`AuthorizationHandler.handle` reads `request.query_params` or `await request.form()`).

| Parameter | Rule | Why this bound |
|---|---|---|
| any inspected parameter | present at most once | Today all three readers agree on last-wins (measured), but that agreement is incidental; refusing duplicates removes the divergence class instead of relying on it |
| `client_id` | ≤ 1024 bytes | A CIMD `client_id` *is* the metadata URL, so this matches `MAX_CIMD_URL_BYTES` |
| `redirect_uri`, `resource` | ≤ 1024 bytes | Same class of value: a URL |
| `state` | ≤ 512 bytes | Opaque client value, persisted in the pending record |
| `scope` | ≤ 256 bytes | Two scope names and a space |
| `code` | ≤ 256 bytes | `new_token()` is 43 characters |
| `code_challenge`, `code_verifier` | 43–128 chars, `[A-Za-z0-9._~-]` | RFC 7636 §4.1 fixes both the length and the charset |
| all of the above | no NUL, no C0/C1 control characters, ASCII only | HTTP header and OAuth parameter values are ASCII (RFC 9110); a unicode host belongs in punycode |
| `/token` `grant_type` | allowlist `{authorization_code, refresh_token}` | jwt-bearer is refused today only by `TokenHandler.identity_assertion_enabled` defaulting to False and our provider lacking the hook. Neither is ours to hold, and the pin allows any 2.x |
| `/register` body | ≤ 16 KiB | A real RFC 7591 registration is under 2 KiB; the SDK's default is 4 MiB, buffered on an unauthenticated endpoint |
| `/token` body | ≤ 16 KiB | Same reasoning; a real token request is a few hundred bytes |
| `/register` fields | per-field length caps; `redirect_uris` count cap | The SDK's `OAuthClientMetadata` bounds neither before a client record is built |

ASCII-only applies to OAuth **parameters**, not to registration metadata text:
`client_name` in a DCR document is legitimately unicode and is bounded by length only.

## 5. Failure behaviour

A refusal is a malformed request, not a policy decision, and is answered directly:

| Route | Response |
|---|---|
| `/authorize` | `400` with the SDK's `AuthorizationErrorResponse` shape, `error=invalid_request` |
| `/token` | `400` with `TokenErrorResponse`, `error=invalid_request` (`invalid_target` stays for the existing `resource` check, `unsupported_grant_type` for a `grant_type` off the allowlist) |
| `/register` | `400` with `RegistrationErrorResponse`, `error=invalid_client_metadata` |

All carry `Cache-Control: no-store` and `Pragma: no-cache`, as `_TokenResourceGuard` does. A
CORS preflight (`OPTIONS`) passes straight through: it carries no parameters. The reason
string names the parameter and the rule, never the value — the access log already records
method, path and status and no field values.

## 6. Structure

New module `ai_memory_front/params.py`, packaged automatically by the existing
`include = [... "ai_memory_front*"]`:

- **A pure rule core.** `check_params(kind, values) -> str | None` — a reason, or None. No
  ASGI, no request object, so every rule is unit-testable directly and the table above is
  the test table.
- **`_ParamGuard`**, the ASGI wrapper: extracts values (query on GET, form on POST, JSON on
  `/register`), calls the core, and either answers or replays the buffered body verbatim to
  the wrapped app. Drain-and-replay follows `_TokenResourceGuard`; a class instance, so
  Starlette's `Route` treats it as the ASGI app it is rather than re-wrapping it.
- **`install_param_guards(routes, settings)`**, called from `build_app` next to
  `_guard_token_route`.

Stdlib + starlette + mcp only: `tests/test_mcp_front_store.py` asserts in a subprocess that
`ai_memory_front` never imports the graph client, and that must keep passing.

## 7. Testing

New `tests/test_mcp_front_params.py`:

- **Rule tests** over `check_params`, table-driven from section 4 — each bound at the limit
  and one byte over, each charset class, each duplicate case.
- **Route tests** through `build_app` over ASGI, per route: an oversized body, a duplicated
  parameter, a non-ASCII value, a `grant_type` off the allowlist, and — the control that
  makes the negatives mean anything — a legitimate authorize → consent → token flow still
  completing end to end.
- **A nesting test** proving `install_param_guards` raises when the chain is not the shape
  it expects, mirroring the existing `_guard_token_route` test.
- **Mutation checks** rather than coverage claims: revert each rule in turn and confirm only
  its own tests fail, as done for `7bfd58d`.
- **The audit doc**, `docs/MCP-OAUTH-AUDIT-<date>.md`, in the shape of
  `MCP-INPUT-AUDIT-2026-09-10.md`: findings plus the instrument that produced them, so the
  result is re-derivable rather than trusted. It must also record what it did *not* cover.

Instrument discipline, learned on `7bfd58d` where two test instruments were wrong before
they were right: assert the known-good control first, and confirm each new test fails
against the unfixed code — a test that cannot fail its own mutation is testing nothing.

## 8. Open questions carried into planning

1. **Does any `/authorize` refusal deserve a redirect after all?** Section 2 keeps all
   client-dependent errors in the provider. If claude.ai's connector surfaces a JSON 400
   worse than a redirected `error=invalid_request`, the split moves — decide from observed
   client behaviour once the door is open, not now.
2. **Per-IP admission control on `/authorize`** is still the recorded `TODO.md` follow-up and
   is not part of this layer. The two rejected shapes (eviction inside the TTL, a hard cap)
   both hand an attacker a denial of service; a per-source-IP `pending` cap does not, and
   became available with the XFF fix.
3. **`/register` field caps** need the RFC 7591 field list enumerated during planning; this
   spec fixes the body cap and the principle, not the per-field numbers.
