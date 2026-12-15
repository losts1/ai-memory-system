# MCP front door — OAuth parameter audit (2026-09-12)

Companion to `MCP-SECURITY.md`, which states the threat model, and to
`MCP-INPUT-AUDIT-2026-09-10.md`, whose "Not verified" section named this exact surface
("Largest remaining surface: the front-door OAuth parameters"). This audit closes that gap
for `/authorize`, `/token` and `/register`. Same method: enumerate with a script, validate
the instrument on a known-positive before trusting a clean run, and record what was not
covered.

## 1. Scope

Routes: `/authorize` (GET and POST — and HEAD, which Starlette auto-adds to every route that
declares GET), `/token` (POST), `/register` (POST). SDK: `mcp` 2.1.1, pinned `mcp>=2.1,<3`.
Guard module: `ai_memory_front/params.py`. Commit range for this hardening pass:
`221bcfa..735e9f7` on `harden/mcp-step1-bounds`.

The first version of this audit was written at `7cb707a` and described `/authorize` as a GET
route with no body. That was wrong, and §1.1 records what the final review found and what
`735e9f7` changed.

Not in scope: `/consent` (its own body cap, `CONSENT_MAX_BODY_BYTES = 4096`, is a different
guard — `consent.py:34,235-236`) and `/mcp` itself (bearer-token verification, not OAuth
parameters).

Current per-route body limits (`ai_memory_front/__init__.py:64-71`, `consent.py:225-236`):

| Route | Body cap | Source |
|---|---|---|
| `/authorize` (GET/POST/HEAD) | 4 MiB, SDK default | unchanged; a POST or HEAD body is additionally bounded by the guard's own `len(body)` check |
| `/token` (POST) | 16 KiB | `MAX_BODY_BYTES`, applied at `__init__.py:71` |
| `/register` (POST) | 16 KiB | same |
| `/consent` (POST) | 4 KiB | `CONSENT_MAX_BODY_BYTES` |
| `/consent` (GET) | none | no `RequestBodyLimitMiddleware` on this route at all |

### 1.1 Which encodings and methods these routes accept

`/authorize` and `/token` accept exactly one body encoding,
`application/x-www-form-urlencoded`. Any other media type — and a body with no Content-Type
at all — is refused at the guard in the SDK's own error shape with `Cache-Control: no-store`
(`FORM_CONTENT_TYPE`, `FORM_KINDS`, `ParamGuard.__call__`). Only `OPTIONS` is exempt from
the guard; a CORS preflight carries no parameters.

That rule exists because the guard and the SDK handler are two readers of the same bytes.
The handlers read parameters with `await request.form()`, which **picks its parser from
Content-Type** — and `python_multipart` 0.0.32 is installed, so `multipart/form-data`
parsing is live — while the guard parses with `parse_qsl`. Before `735e9f7` the two
disagreed, and the consequences were not theoretical:

- **`/token`.** The same parameters sent as `multipart/form-data`, plus a decoy field whose
  *value* is `&resource=<canonical>&` for `parse_qsl` to find, escaped every rule in §2 at
  once — a 5000-char `code` (cap 256), a 4000-char `code_verifier` off the PKCE charset
  (cap 128), a 4000-char `client_secret`, and `resource=https://evil.example/mcp` — while
  the folded-in RFC 8707 check passed on the decoy. `_TokenResourceGuard` had been deleted
  in `6ecf9a2`, so nothing else re-checked `resource` at this route.
- **`POST /authorize`.** Same divergence: a `state` of 9000 characters refused as
  urlencoded, accepted as multipart.
- **`HEAD /authorize`.** No multipart needed. The handlers form-parse *any* non-GET method,
  and `HEAD` was exempt from the guard alongside `OPTIONS`, so a `HEAD` carrying an ordinary
  urlencoded body walked past it. `HEAD` is no longer exempt.

`/register` is deliberately outside this rule: it is a JSON endpoint
(`handlers/register.py` reads `request.body()`) and its guard path parses JSON, so the
content-type rule is **per-route, not global**. `test_register_still_accepts_application_json`
is the control that would catch a global rule breaking it.

## 2. The parameter inventory

Copied from the spec (`docs/superpowers/specs/2026-09-12-mcp-oauth-param-guards-design.md`
§4), with a "validated by" column added.

| Parameter | Rule | Why this bound | Validated by |
|---|---|---|---|
| the request body on `/authorize` and `/token` | `application/x-www-form-urlencoded` only | the guard reads the body with `parse_qsl`; the SDK handler reads it with `request.form()`, which dispatches on Content-Type. One encoding is what keeps the two readers on the same parameters (§1.1) | `ParamGuard.__call__` (`FORM_CONTENT_TYPE`, `FORM_KINDS`) |
| any inspected parameter | present at most once | today all three readers agree on last-wins (measured), but that agreement is incidental | `ParamGuard.check_params` (`params.py:87-92`) |
| `client_id` | ≤ 1024 bytes | a CIMD `client_id` *is* the metadata URL, matching `MAX_CIMD_URL_BYTES` | ParamGuard length (`MAX_LEN`) |
| `redirect_uri`, `resource` | ≤ 1024 bytes | a URL | ParamGuard length (`MAX_LEN`) |
| `state` | ≤ 512 bytes | opaque client value, persisted in the pending record | ParamGuard length (`MAX_LEN`) |
| `scope` | ≤ 256 bytes | two scope names and a space | ParamGuard length (`MAX_LEN`) |
| `code` | ≤ 256 bytes | `new_token()` is 43 characters | ParamGuard length (`MAX_LEN`) |
| `code_challenge`, `code_verifier` | 43–128 chars, `[A-Za-z0-9._~-]` | RFC 7636 §4.1 fixes length and charset | ParamGuard length + shape (`MIN_LEN`, `PKCE_SHAPE`) |
| all of the above | ASCII only, no C0/C1 control chars | RFC 9110 | ParamGuard (`CONTROL` regex, `.isascii()`) |
| `response_type` | fixed to `"code"` | RFC 6749 §3.1.1 | **SDK model** — `AuthorizationRequest.response_type: Literal['code']` (mcp 2.1.1) |
| `code_challenge_method` | fixed to `"S256"` | PKCE without plaintext fallback | **SDK model** — `Literal['S256']` (mcp 2.1.1) |
| `/token` `grant_type` | allowlist `{authorization_code, refresh_token}` | jwt-bearer is refused today only by `TokenHandler.identity_assertion_enabled` defaulting to `False`; the pin allows any 2.x | **SDK model** (`Literal['authorization_code']` / `Literal['refresh_token']`, mcp 2.1.1) **and** ParamGuard allowlist (`GRANT_TYPES`, `params.py:97-100`) — bounded twice |
| `client_secret` | *(none — see §4 gap)* | — | **gap** — see §4 |
| `/register` body | ≤ 16 KiB | a real RFC 7591 registration is under 2 KiB; SDK default is 4 MiB, unauthenticated | body cap (`MAX_BODY_BYTES`) |
| `/token` body | ≤ 16 KiB | same reasoning | body cap (`MAX_BODY_BYTES`) |
| `/register` fields | per-field length caps; `redirect_uris` count cap | `OAuthClientMetadata` bounds neither before a client record is built | ParamGuard length + count (`REGISTRATION_MAX_LEN`, `REGISTRATION_MAX_ITEMS`) |

ASCII-only applies to OAuth **parameters**, not registration metadata text: `client_name` in
a DCR document is legitimately unicode and is bounded by length only
(`check_registration`, `params.py:114-132`).

### `client_secret` — a named residual, not fixed in this plan

This server **has** secret-bearing clients; "clients are public" would be false here:

- DCR is enabled (`ai_memory_front/__init__.py:50-51`,
  `ClientRegistrationOptions(enabled=True)`, capped by `MAX_DCR_CLIENTS`), and
  `dcr_record()` (`clients.py:222-232`) returns a real, server-generated `client_secret`
  with `token_endpoint_auth_method` defaulting to `"client_secret_post"`
  (`clients.py:230`).
- The CIMD path is the other case: `client_secret` is `None` and the auth method is
  `"none"` (`clients.py:179,185`).
- The secret is **server-generated** at registration, off `client_info`, not off the
  caller's request body. It is **caller-supplied** only at `/token`, where it is compared
  and never echoed back.
- `/register`'s response **does** echo `client_secret` back to the registering caller —
  required RFC 7591 behaviour (the client has to learn its own secret somehow), not a
  leak, but it is an echo and this audit says so rather than claiming there is none.
- Verified separately: `grep -n client_secret ai_memory_front/logging.py
  ai_memory_front/consent.py` returns nothing — `client_secret` is not written to the
  access log. That narrower claim is what was actually checked; "never logged anywhere" was
  not.
- At `/token`, `client_secret`'s length is bounded by the 16 KiB body cap and by nothing
  finer — no `MAX_LEN` entry, no allowlist. This is the one real gap the instrument finds
  (§4). It is documented here, not fixed in this plan.

## 3. What the guards refuse — with the proving test

**Which encodings these tests actually exercise.** Read this before treating any row as
end-to-end proof. The rows fall into three kinds, and only one of them touches a wire
encoding at all:

- **Unit rows** — every row citing `tests/test_mcp_front_params.py` calls `check_params` or
  `check_resource` directly, with Python values. No HTTP request, no body, **no encoding**.
  They prove the rule's logic, never that the rule is reached over the wire.
- **Wire rows** — the rows citing `tests/test_mcp_front_auth.py` drive the assembled app with
  an `application/x-www-form-urlencoded` body or a GET query string. Those two encodings, and
  no other.
- **Encoding rows** — the last four rows pin the encoding and method surface itself (§1.1).

That split is precisely the gap the final review found: each rule was proven either in
isolation or against the one encoding the *guard* parses, never against the other encoding
the *handler* also accepts — so the table read as broader coverage than it had. Both halves
of the §1.1 fix were mutated in a scratch copy and both mutations were killed.

| Rule | Proving test |
|---|---|
| duplicate parameter refused (unit) | `test_a_duplicated_parameter_is_refused` (`tests/test_mcp_front_params.py:64`) |
| an unwatched duplicate is ignored | `test_an_unwatched_duplicate_is_ignored` (`tests/test_mcp_front_params.py:71`) |
| overlong parameter refused / at-cap passes (authorize params) | `test_an_overlong_parameter_is_refused`, `test_a_parameter_exactly_at_the_cap_passes` (`tests/test_mcp_front_params.py:33,40`) |
| overlong parameter refused / at-cap passes (token params) | `test_a_token_parameter_overlong_is_refused`, `test_a_token_parameter_exactly_at_the_cap_passes` (`tests/test_mcp_front_params.py:46,53`) |
| `code_verifier`/`code_challenge` below RFC 7636 floor refused | `test_a_code_verifier_too_short_is_refused` (`tests/test_mcp_front_params.py:58`) |
| control character / non-ASCII value refused | `test_a_control_character_or_non_ascii_value_is_refused` (`tests/test_mcp_front_params.py:81`) |
| PKCE shape enforced (off-shape refused, on-shape passes) | `test_a_code_challenge_off_the_rfc7636_shape_is_refused`, `test_a_code_verifier_on_the_rfc7636_shape_passes` (`tests/test_mcp_front_params.py:88,95`) |
| `grant_type` off the allowlist refused; the two issued grants pass | `test_a_grant_type_off_the_allowlist_is_refused`, `test_the_two_supported_grant_types_pass` (`tests/test_mcp_front_params.py:104,111`) |
| `grant_type` is not policed on `/authorize` (it isn't a parameter there) | `test_grant_type_is_not_policed_on_the_authorize_route` (`tests/test_mcp_front_params.py:116`) |
| `resource` required and must equal the canonical value | `test_check_resource_requires_the_canonical_value` (`tests/test_mcp_front_params.py:123`) |
| registration document field/list caps | `test_check_registration_refuses_an_overlong_field`, `test_check_registration_caps_list_fields` (`tests/test_mcp_front_params.py:150,158`) |
| registration `client_name` unicode is allowed (length-only) | `test_check_registration_allows_a_unicode_client_name` (`tests/test_mcp_front_params.py:139`) |
| non-object registration body refused | `test_check_registration_refuses_a_non_object` (`tests/test_mcp_front_params.py:164`) |
| oversized `/register` body refused before the handler | `test_the_guard_refuses_an_oversized_register_body` (`tests/test_mcp_front_params.py:275`), end-to-end: `test_register_refuses_an_oversized_client_name_before_the_handler` (`tests/test_mcp_front_auth.py:2390`), `test_an_oversized_register_body_is_refused` (`tests/test_mcp_front_auth.py:2445`) |
| oversized `/token` body refused before the guard drains it | `test_the_guard_rejects_an_oversized_body_on_token` (`tests/test_mcp_front_params.py:302`), end-to-end: `test_an_oversized_token_body_is_refused_before_the_guard_drains_it` (`tests/test_mcp_front_auth.py:2432`) |
| duplicated `resource` on `/authorize` refused | `test_authorize_refuses_a_duplicated_resource_parameter` (`tests/test_mcp_front_auth.py:2308`) |
| overlong `state` refused before the SDK handler runs | `test_authorize_refuses_an_overlong_state_before_the_handler` (`tests/test_mcp_front_auth.py:2290`) |
| non-ASCII parameter refused at the guard | `test_authorize_refuses_a_non_ascii_parameter_at_the_guard` (`tests/test_mcp_front_auth.py:2406`) |
| jwt-bearer refused end to end (allowlist, not SDK default) | `test_a_jwt_bearer_token_request_is_refused_end_to_end` (`tests/test_mcp_front_auth.py:1227`) |
| `/token` resource required / mismatched / trailing-slash accepted | `test_the_token_guard_rejects_a_missing_resource`, `test_the_token_guard_rejects_a_mismatched_resource`, `test_the_token_guard_accepts_a_trailing_slash_on_the_resource` (`tests/test_mcp_front_auth.py:1185,1191,1205`) |
| refusal responses forbid caching | `test_a_refusal_forbids_caching` (`tests/test_mcp_front_params.py:268`), `test_the_token_guard_error_responses_forbid_caching` (`tests/test_mcp_front_auth.py:1211`) |
| guard nested inside body-limit and CORS, and raises if the SDK stops wrapping that way | `test_the_token_guard_is_inside_the_body_limit_and_inside_cors` (`tests/test_mcp_front_auth.py:1217`), `test_install_param_guards_raises_if_the_authorize_route_is_not_body_limited` (`tests/test_mcp_front_auth.py:2346`), `test_install_param_guards_raises_if_the_register_route_is_not_cors_wrapped` (`tests/test_mcp_front_auth.py:2375`) |
| guard never buffers a body past the SDK's own limit | `test_token_guard_does_not_buffer_a_body_past_the_sdk_limit` (`tests/test_mcp_front_auth.py:1417`) |
| guard leaves client-dependent errors (e.g. unknown `client_id`) to the provider, not a JSON 400 | `test_the_guard_does_not_take_over_client_dependent_errors` (`tests/test_mcp_front_auth.py:2322`) |
| control: a legitimate flow still issues a token through the guard | `test_the_full_flow_still_issues_a_token` (`tests/test_mcp_front_auth.py:2368`), `test_authorize_consent_and_token_issue_a_bearer_token_end_to_end` (`tests/test_mcp_front_auth.py:1362`) |
| a `multipart/form-data` `/token` body cannot smuggle `code`, `code_verifier`, `client_secret` or `resource` past the guard (decoy `&resource=…&` included) | `test_a_multipart_token_body_cannot_smuggle_parameters_past_the_guard` (`tests/test_mcp_front_auth.py:2480`) |
| a `multipart/form-data` `POST /authorize` cannot smuggle an oversized `state` | `test_a_multipart_authorize_post_cannot_smuggle_an_oversized_state` (`tests/test_mcp_front_auth.py:2501`) |
| a `HEAD /authorize` carrying a urlencoded body is guarded, not exempt | `test_a_head_authorize_request_carrying_a_body_is_still_guarded` (`tests/test_mcp_front_auth.py:2518`) |
| control: `/register` still accepts `application/json` — the content-type rule is per-route | `test_register_still_accepts_application_json` (`tests/test_mcp_front_auth.py:2534`) |

## 4. The instrument — and what it actually shows

The brief for this task read a bare `watched=True` + `max=None` row as "a gap to fix before
the audit is written." That criterion is wrong and is corrected here rather than obeyed: the
script measures whether a parameter has a **length** bound in `params.py`; a parameter can
also be bounded by an SDK `Literal` enum or by `params.py`'s own allowlist, neither of which
the script's `max=` column can see. A watched parameter counts as bounded if a length cap,
an allowlist, **or** an SDK Literal constrains it.

Running the unmodified instrument against the real code, the rows where `watched=True` and
`max=None` are:

| Row | Mechanism | Verdict |
|---|---|---|
| `authorize: response_type` | SDK `Literal['code']` (mcp 2.1.1) | bounded — false alarm |
| `authorize: code_challenge_method` | SDK `Literal['S256']` (mcp 2.1.1) | bounded — false alarm |
| `token:authorization_code: grant_type` | SDK `Literal['authorization_code']` (mcp 2.1.1) **and** `GRANT_TYPES` allowlist | bounded twice — false alarm |
| `token:authorization_code: client_secret` | none | **real gap** — see §2 |
| `token:refresh_token: grant_type` | SDK `Literal['refresh_token']` (mcp 2.1.1) **and** `GRANT_TYPES` allowlist | bounded twice — false alarm |
| `token:refresh_token: client_secret` | none | **real gap** — see §2 (same parameter, same conclusion) |

Six rows trip the brief's literal criterion; four are distinct parameter names
(`response_type`, `code_challenge_method`, `grant_type`, `client_secret`), and `grant_type`
and `client_secret` each appear once per token grant type. Only `client_secret` is an actual
gap, and it is a residual documented in §2, not fixed here. No new bound was added in
response to this instrument's output — per the controller's ruling, correcting the
criterion, not obeying it.

Instrument caveat: for `/register`, the script's `watched` flag is a byproduct of checking
membership across *both* `WATCHED["authorize"]` and `WATCHED["token"]` — there is no
`WATCHED["register"]` key, because `check_registration()` never consults `WATCHED` at all;
it walks `REGISTRATION_MAX_LEN`/`REGISTRATION_MAX_ITEMS` directly. `scope` shows
`watched=True` in the `register` block only because it also happens to be a `token`/
`authorize` parameter name — that is not a signal about how registration is guarded. The
script also does not read `REGISTRATION_MAX_ITEMS`, so list fields (`redirect_uris`,
`contacts`) show `max=None` even though `redirect_uris` is capped at 10 entries (each entry
additionally bounded at 1024 bytes via `MAX_LEN["redirect_uri"]`, `check_registration`,
`params.py:128-131`) and `contacts` at 10. `response_types`, `grant_types`,
`token_endpoint_auth_method` and `application_type` are constrained only by the SDK's own
`Literal`/enum typing, unwatched by `params.py`, and out of the scope this plan set for
itself (spec §4 covers the parameters listed in §2 above, not the full `OAuthClientMetadata`
surface).

### Proof the instrument can report a gap

Before trusting the clean run above, `client_id` (a parameter that really is bounded, at
1024 bytes) was artificially unbounded by deleting it from a copy of `MAX_LEN`, and the
enumerator's own print logic was run against that broken copy:

```
== authorize (client_id artificially unbounded)
  client_id                  ann=<class 'str'>                      max=None   min=None  watched=True
  redirect_uri               ann=pydantic.networks.AnyUrl | None    max=1024   min=None  watched=True
  response_type              ann=typing.Literal['code']             max=None   min=None  watched=True
  code_challenge             ann=<class 'str'>                      max=128    min=43    watched=True
  code_challenge_method      ann=typing.Literal['S256']             max=None   min=None  watched=True
  state                      ann=str | None                         max=512    min=None  watched=True
  scope                      ann=str | None                         max=256    min=None  watched=True
  resource                   ann=str | None                         max=1024   min=None  watched=True

PASS: the enumerator reported watched=True max=None for the induced gap.
```

`client_id` reports exactly the gap shape (`watched=True`, `max=None`) once its real bound
is hidden from the script, and every other row keeps its real value. An enumerator that
could not do this would prove nothing about the clean run below.

### The instrument's real output

```
== authorize
  client_id                  ann=<class 'str'>                      max=1024   min=None  watched=True
  redirect_uri               ann=pydantic.networks.AnyUrl | None    max=1024   min=None  watched=True
  response_type              ann=typing.Literal['code']             max=None   min=None  watched=True
  code_challenge             ann=<class 'str'>                      max=128    min=43    watched=True
  code_challenge_method      ann=typing.Literal['S256']             max=None   min=None  watched=True
  state                      ann=str | None                         max=512    min=None  watched=True
  scope                      ann=str | None                         max=256    min=None  watched=True
  resource                   ann=str | None                         max=1024   min=None  watched=True

== token:authorization_code
  grant_type                 ann=typing.Literal['authorization_code max=None   min=None  watched=True
  code                       ann=<class 'str'>                      max=256    min=None  watched=True
  redirect_uri               ann=pydantic.networks.AnyUrl | None    max=1024   min=None  watched=True
  client_id                  ann=<class 'str'>                      max=1024   min=None  watched=True
  client_secret              ann=str | None                         max=None   min=None  watched=True
  code_verifier              ann=<class 'str'>                      max=128    min=43    watched=True
  resource                   ann=str | None                         max=1024   min=None  watched=True

== token:refresh_token
  grant_type                 ann=typing.Literal['refresh_token']    max=None   min=None  watched=True
  refresh_token              ann=<class 'str'>                      max=512    min=None  watched=True
  scope                      ann=str | None                         max=256    min=None  watched=True
  client_id                  ann=<class 'str'>                      max=1024   min=None  watched=True
  client_secret              ann=str | None                         max=None   min=None  watched=True
  resource                   ann=str | None                         max=1024   min=None  watched=True

== register
  response_types             ann=list[str]                          max=None   min=None  watched=False
  scope                      ann=str | None                         max=256    min=None  watched=True
  client_name                ann=str | None                         max=256    min=None  watched=False
  client_uri                 ann=pydantic.networks.AnyHttpUrl | Non max=1024   min=None  watched=False
  logo_uri                   ann=pydantic.networks.AnyHttpUrl | Non max=1024   min=None  watched=False
  contacts                   ann=list[str] | None                   max=None   min=None  watched=False
  tos_uri                    ann=pydantic.networks.AnyHttpUrl | Non max=1024   min=None  watched=False
  policy_uri                 ann=pydantic.networks.AnyHttpUrl | Non max=1024   min=None  watched=False
  jwks_uri                   ann=pydantic.networks.AnyHttpUrl | Non max=1024   min=None  watched=False
  jwks                       ann=typing.Any | None                  max=None   min=None  watched=False
  software_id                ann=str | None                         max=128    min=None  watched=False
  software_version           ann=str | None                         max=64     min=None  watched=False
  redirect_uris              ann=list[pydantic.networks.AnyUrl] | N max=None   min=None  watched=False
  token_endpoint_auth_method ann=typing.Optional[typing.Literal['no max=None   min=None  watched=False
  grant_types                ann=list[typing.Union[typing.Literal[' max=None   min=None  watched=False
  application_type           ann=typing.Literal['web', 'native']    max=None   min=None  watched=False
```

Reproduce with:

```bash
./venv/bin/python docs/instruments/oauth-param-inventory.py
```

Source: `docs/instruments/oauth-param-inventory.py` (identical to the copy above; kept as a
runnable file so the inventory does not need retyping to regenerate).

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

## 5. Not verified

Do not read this audit as total coverage.

- **The content-type and method parsing divergence — found late, now closed.** The version
  of this section written at `7cb707a` named five residuals and omitted this one, which was
  the largest gap on the surface: larger than the `client_secret` residual §2 does name,
  because it voided *every* rule in §2 on `/token` and `POST /authorize` rather than leaving
  one parameter unbounded. Closed in `735e9f7` and pinned by the last four tests in §3. What
  remains unverified is the narrower question underneath it: `parse_qsl` and Starlette's own
  `FormParser` were never compared **against each other** on the urlencoded path (separator
  handling, malformed percent-escapes). They are compared only on duplicate keys, where the
  guard refuses a repeat outright rather than relying on the two agreeing.
- **The SDK's own pydantic coercion of `AnyUrl` fields** (`redirect_uri`, `client_uri`,
  `logo_uri`, `tos_uri`, `policy_uri`, `jwks_uri`) — whether pydantic's URL parser has its
  own quirks (host confusables, scheme edge cases) was not audited; `params.py` only bounds
  length on these before the SDK model parses them.
- **The `/revoke` route.** Not mounted: `RevocationOptions(enabled=False)`
  (`ai_memory_front/__init__.py:55`). No parameters to guard because there is no route.
- **Log injection** — whether caller-supplied OAuth parameter values reach a log line
  unescaped, carried over unresolved from the 2026-09-10 audit.
- **The DNS-rebinding TOCTOU in `check_cimd_url`** — the CIMD allowlist check resolves and
  validates a host at fetch time; a rebind between validation and connection was not
  audited here.
- **The full `OAuthClientMetadata` surface** beyond spec §4's field list — `response_types`,
  `grant_types`, `token_endpoint_auth_method`, `application_type`, `jwks` are SDK-typed but
  not independently bounded by `params.py` (see the instrument caveat in §4).

## Instrument pitfalls (read before re-running)

- **The brief's own acceptance rule was wrong.** "`watched=True` and `max=None` is a gap"
  conflates *has a length cap* with *is bounded*. An SDK `Literal` or an allowlist bounds a
  parameter just as well as a length check; the script cannot see either. Read the `ann=`
  column, not just the `max=` column, before calling a row a gap.
- **A version pin is the actual reason two of these rows are safe, not a law of nature.**
  `response_type`, `code_challenge_method` and `grant_type` are bounded by SDK `Literal`
  types; the `mcp>=2.1,<3` pin (named beside every enum-bounded row above as "mcp 2.1.1")
  is what keeps a future release from relaxing them into a bare `str`. Re-run this
  instrument after any `mcp` version bump.
- **The script's `watched` flag is not route-scoped.** It checks membership across every
  `WATCHED` tuple regardless of which route's fields are being printed, which is why
  `register`'s `scope` row shows `watched=True` for a reason that has nothing to do with
  registration (see the instrument caveat in §4).
