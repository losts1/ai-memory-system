# MCP security — requirements and threats that bind the memory-graph connector

Researched 2026-09-06 against the MCP specification revision 2026-07-28, its security
best-practices page, and Anthropic's custom-connector documentation. This is the
checklist the MCP server spec (`docs/superpowers/specs/2026-09-06-mcp-server-design.md`)
must satisfy, and the reason for two changes to that spec (§4 below).

## 1. What the protocol requires of a remote server (normative)

| Requirement | Level | Source |
|---|---|---|
| The MCP server is an OAuth 2.1 **resource server**; it validates tokens, it never has to be the authorization server (the AS "may be hosted with the resource server or a separate entity") | MUST | spec §Roles |
| Serve **Protected Resource Metadata** (RFC 9728) at `/.well-known/oauth-protected-resource`; respond to unauthenticated requests with `401` + `WWW-Authenticate: Bearer resource_metadata="…"` | MUST | spec §Overview 4, §Scope Selection |
| The AS publishes **Authorization Server Metadata** (RFC 8414) or OIDC discovery | MUST (one of) | spec §Overview 5 |
| Validate that each access token was issued **for this server** (RFC 8707 resource indicator / audience). Reject and `401` otherwise. Never accept or forward any other token ("token passthrough" is forbidden) | MUST | spec §Token Handling |
| Tokens only in the `Authorization: Bearer` header, never in the query string | MUST | spec §Access Token Usage |
| Client registration: **Client ID Metadata Documents** (CIMD) are the SHOULD; **Dynamic Client Registration is deprecated** (kept ≥12 months for compatibility); pre-registered clients allowed | SHOULD / MAY | spec §Overview 2–3 |
| PKCE on the authorization-code flow; `iss` in authorization responses (RFC 9207) SHOULD and expected to become MUST | MUST / SHOULD | OAuth 2.1; spec §Authorization Response Validation |
| `WWW-Authenticate` carries a `scope` so clients request least privilege; `403 insufficient_scope` step-up for privileged operations; scopes minimal, no omnibus scope | SHOULD | spec §Scope Selection, §Scope Challenge |
| HTTPS everywhere except loopback; exact-match redirect URIs; CSRF `state` single-use with short expiry; consent page not frameable | MUST | best practices §Confused Deputy (applies to any AS we run) |
| Servers are **stateless** in 2026-07-28: no protocol sessions; any state handle must be random, expiring, and bound server-side to the token's principal | MUST NOT treat handle as auth | best practices §State Handle Hijacking |
| A local server must bind loopback / use stdio; an HTTP server must not be reachable by other local processes without a token (DNS rebinding) | SHOULD | best practices §Local MCP Server Compromise |

## 2. What claude.ai needs (Anthropic docs)

- Server reachable over the public internet from Anthropic's infrastructure, HTTPS, Streamable HTTP (SSE deprecated).
- Authentication choices offered in the connector dialog: OAuth **"Use Anthropic's hosted client metadata" (CIMD, recommended)**, DCR ("register automatically"), or a pre-registered client ID; or **None** plus a fixed **request header** (API key) — the header option is a beta limited to some organisations.
- Claude re-registers a DCR client if the token endpoint returns `401 invalid_client`.
- Users can block individual tools per connector; tool approvals are shown per action; "always allow" is discouraged for untrusted servers.
- Claude applies its own prompt-injection protections to tool results, but the server should not rely on them.

## 3. Attack classes that apply to this design

| Class | How it reaches us | Mitigation in the spec |
|---|---|---|
| **Token passthrough / audience confusion** | A token minted for another service presented to us, or our token reused elsewhere | Resource indicator = our canonical URL; audience checked on every request; we never forward tokens anywhere (nothing downstream speaks OAuth) |
| **Confused deputy** | Only arises for OAuth *proxies* to third-party APIs | Not applicable: no third-party AS. Our own consent page still needs exact redirect-URI match, CSRF state, no iframe |
| **DCR abuse** | Unbounded client registrations, attacker-registered redirect URIs | Prefer CIMD (Anthropic-hosted metadata, allowlisted to Anthropic's domain); if DCR is enabled, cap registrations, require HTTPS redirect URIs, expire unused clients |
| **SSRF via CIMD** | The AS fetches the `client_id` URL a client supplies | Allowlist the CIMD domain to Anthropic's; block private/link-local ranges; no redirects |
| **State handle hijacking** | N/A: the server keeps no cross-request state | Stateless; rate-limit keyed on the token subject, not a session |
| **Tool poisoning / description injection** | Our own tool descriptions are trusted; but graph content returned by `search` can carry instructions from other minds or from web-fetched Facts | Tool descriptions static and reviewed; results are data — the server labels each hit with `assistant`, `trust`, and `via` so the model can weigh it; never echo graph text into tool *descriptions* |
| **Indirect prompt injection into writes** | A conversation manipulated into calling `write` with hostile content | Prompt guard scores every write; `trust="untrusted"` provenance; quarantine; rate limit; no destructive tools exposed |
| **Instance compromise** | A foothold on the AWS box | See §4: the instance must not hold graph credentials |
| **DNS rebinding / Host spoofing** | Browser-side attacks on an HTTP server | Server binds loopback behind Caddy; Caddy pins the Host; Origin checked on the MCP endpoint |
| **Secrets in logs** | Tokens, passphrases, Fact text in access logs | Redact `Authorization`; log tool names and outcome codes, not arguments |

## 4. Two consequences for the spec

**4.1 Move the MCP server home; the instance becomes a pure front door.** The approved
topology tunnelled Bolt and Ollama to the instance and ran the server there, which
means the instance holds the Neo4j credentials and a compromised instance gets raw
Cypher with full write rights over the tunnel. Neo4j Community has no role-based
access control, so that cannot be scoped at the database. The fix is to run
`ai-memory mcp --transport http` **at home on loopback** and tunnel only its HTTP port
to the instance. The instance then runs Caddy, the OAuth layer, and a reverse proxy to
the tunnel: no `.env.neo4j`, no Bolt, no Ollama on AWS. A compromised instance can
call the five MCP tools and nothing else — it cannot run Cypher. The prompt guard becomes a
local call. Availability is unchanged (the home box was already the single point).

Be precise about which protections that leaves in place, because they are not uniform.
`rate_limit_check` and `guard_scan` have exactly one call site each and both are inside
`write` (`ai_memory/mcp_server.py`):

| Tool | Rate limited | Prompt-guard scanned | Ownership guard |
|---|---|---|---|
| `write` | yes — 1/s and 200/UTC-day per token subject | yes, fails closed | yes |
| `search`, `traverse`, `stats`, `health` | yes — 60 per fixed 60 s window and 2,000/UTC-day per token subject | **no** (nothing to scan: no input is stored) | n/a |

The front door adds no limit on **tool calls**; the read limit lives at home, keyed on
the same token subject as the write limit. **Implemented 2026-09-10** (`read_limit_check`,
`spend_read_slot`), closing what this section previously called "the obvious next control".
What the front door does limit is its own unauthenticated surface, and both limits are keyed
on the source address uvicorn resolved, not on a subject — there is no subject yet:

| Control | Bound | Keyed on | Where |
|---|---|---|---|
| Wrong-passphrase lockout | 5 failures per 300 s, then `429` | `request.client.host`, verbatim | `consent._too_many_failures` |
| `/authorize` admission cap (2026-09-18) | 10 live `pending` records, then `429` + `Retry-After` | `admission.source_key`: the IPv4 address, or the IPv6 **/64** | pre-check `admission.AdmissionGuard`; enforced in `AuthStore.add_pending` |
| CIMD client cache | 5 records, soonest-to-expire **evicted** | global (no source: it is a cache, and an evicted client is re-fetched) | `AuthStore.put_cimd_client` |
| DCR registrations | 5 live, then **rejected** | global | `AuthStore.add_dcr_client` |

The admission cap exists to bound what one caller can put into the auth store; the store's
in-line sweep only bounds how long it stays. Three properties are deliberate and easy to
break:

- **It is per source, never global.** A global cap — by eviction or by rejection — lets one
  caller deny the owner, which is the attack. The consequence is that it is not a bound on
  the store: `pending` holds at most `min(sources × 10, rate × (REAP_INTERVAL_S +
  STATE_TTL_S))`, and a caller with many addresses has many allowances.
- **A peer that is not a globally routable address is not capped at all**, and the app logs
  a warning (at most one per 60 s) saying so. If `X-Forwarded-For` stops reaching uvicorn
  from a trusted peer — Caddy pointed at `localhost` and connecting over `::1`, a changed
  `FORWARDED_ALLOW_IPS`, another proxy in front of Caddy — every request carries the
  proxy's address, and a per-source cap keyed on it *is* the global cap above. Failing open
  returns exactly the sweep-only behaviour that predates the control. What this cannot
  detect is a shared **public** address (a CDN Caddy does not trust, carrier-grade NAT):
  there, a hostile neighbour can spend the allowance the owner shares with it, for as long
  as it keeps 10 records live. The wrong-passphrase lockout has the same residual.
- **The limiter keeps no state of its own.** The source key is a field on the pending
  record, counted at admission, so the sweep that bounds `pending` bounds the limiter and a
  slot returns the moment its record completes or expires.

The lockout still keys on the address verbatim, so over IPv6 it is per address and a caller
with one /64 has 2^64 buckets of 5 guesses; only the 1 s delay slows that. Not changed here.

Of the numbers, only the floor is derived (one authorization is one `/authorize` and one
record). `10` = `MAX_DCR_CLIENTS + MAX_CIMD_CLIENTS`, one in-flight authorization per client
the store can hold, is an assumption; so are the CIMD cache size (it mirrors the DCR cap,
and being wrong costs a re-fetch, not a refusal) and the 60 s log interval.

Its shape deliberately differs from the write limiter. Writes use a 1/s minimum interval;
reads must not, because one conversation turn can legitimately issue several searches in
parallel and a minimum interval would refuse the second one. Reads instead get a fixed-window
per-minute cap (so at most 2x the cap can land across a window boundary), which tolerates that burst while still bounding sustained QPS — the actual
exposure here, which is availability rather than confidentiality: reads never escape the
scoping and trust filters, and writes never bypass the guard.

Both caps are per token subject, per process, and a refusal consumes nothing, so hammering
a refused endpoint cannot burn the daily budget. Read and write budgets are independent: a
conversation that searches heavily does not lose its ability to write.

**The two numbers are a starting point, not a measurement.** `AI_MEMORY_MCP_READ_PER_MINUTE`
(default 60) and `AI_MEMORY_MCP_READ_PER_DAY` (default 2,000) override them; a bad value
logs a warning and falls back rather than raising at import. There was no usage data when
they were chosen — the connector had never been driven by claude.ai. For scale: the graph
holds ~1,511 Facts and `search` returns at most `MAX_K`=20, so a full enumeration costs ≳76
calls; the daily cap does not prevent one determined enumeration and is not meant to. The
per-minute cap is the control that matters for availability. Revisit both once the journal
shows what real traffic looks like.

**4.2 Auth layer shape.** Implement the AS co-hosted with the resource server (spec
allows it), but: CIMD first with an allowlist of Anthropic's metadata domain, DCR as a
capped fallback; PRM and AS-metadata endpoints; resource indicator required and
audience-checked; PKCE; `iss` emitted; two scopes, `memory:read` (search, traverse,
stats) and `memory:write`, with `write` answering `403 insufficient_scope` until the
client steps up. Passphrase login page with CSRF state, exact redirect-URI match,
`frame-ancestors 'none'`. Tokens opaque and random (no JWT to get wrong), stored
hashed. This replaces the spec's "DCR + single scope" wording.

## 4b. Input sanitization — audited 2026-09-10

`MCP-INPUT-AUDIT-2026-09-10.md` records what was actually tested and what was not. Summary:
the MCP-reachable input surface is guarded — caller values reach Cypher as bind parameters,
`traverse.depth` is type-gated then clamped before it is interpolated, the vector index name
is regex-validated, fulltext queries are Lucene-escaped, `write` fields are bounded and
unicode-normalized (control and bidi characters stripped), and the signed subject header
rejects tamper, wrong secret, malformed MAC and ±400 s replay.

An AST sweep found **14 dynamic Cypher sites out of 175**; the MCP-reachable ones interpolate
only values the caller cannot choose. That doc carries the sweep, so the result is
reproducible rather than a claim.

**Deliberately still unverified there:** the front-door OAuth parameters (handled inside the
SDK provider layer), log injection, the `scripts/`/`eval/` dynamic sites, and the embedding
path. Largest remaining surface is the OAuth parameters.

`MCP-OAUTH-AUDIT-2026-09-12.md` closes that largest remaining surface: every parameter
`/authorize`, `/token` and `/register` accept, bounded by length, RFC 7636 shape, an SDK
`Literal`, or the `grant_type` allowlist, with the one residual (`client_secret` at
`/token`, bounded only by the 16 KiB body cap) named rather than fixed.

## 5. Operational checklist for the instance

- Caddy: TLS only, HSTS, `Host` pinned to the connector hostname, proxy only `/mcp`,
  `/.well-known/*`, `/authorize`, `/token`, `/register`, `/consent`; everything else 404.
  (That list is the `@allowed` matcher in `examples/mcp-front/Caddyfile`; omitting
  `/consent` 404s the passphrase page and no grant can ever be approved.)
- Security group: 443 from anywhere; 22 from the home IP; outbound limited to ACME
  (80/443 to Let's Encrypt), DNS, the SSH tunnel endpoint, and **443 to the CIMD
  allowlist** (`AI_MEMORY_MCP_CIMD_ALLOWLIST`, default `claude.ai, claude.com,
  anthropic.com`). That last rule is required, not optional: resolving a Client ID
  Metadata Document is an outbound HTTPS GET, and CIMD is the authorization path §4.2
  prefers — block it and `/authorize` fails (spec §3, Ruling 18;
  `examples/mcp-front/README.md` §5 for the symptom).
- sshd: key-only; the home box's key restricted with `restrict,port-forwarding` and
  `permitlisten` for the one tunnel port; `GatewayPorts no`.
- Logs: no request bodies, no `Authorization` header, 14-day retention.
- Token and passphrase rotation documented; auth state file mode 600; certificate
  renewal is Caddy's job, monitored via the `stats` health probe from home.
- Tunnel monitoring: home-side systemd `Restart=always` on autossh plus a cron probe
  of the public `/.well-known/oauth-protected-resource` URL.

## Sources

- MCP Authorization, revision 2026-07-28: https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization
- MCP Security Best Practices, 2026-07-28: https://modelcontextprotocol.io/docs/2026-07-28/tutorials/security/security_best_practices
- Claude custom connectors (remote MCP): https://claude.com/docs/connectors/custom/remote-mcp
- Claude Help Center, custom connectors: https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp
- OWASP MCP Security Cheat Sheet: https://cheatsheetseries.owasp.org/cheatsheets/MCP_Security_Cheat_Sheet.html
- CVE-2025-6514 (mcp-remote command injection): https://www.ox.security/blog/mcp-supply-chain-advisory-rce-vulnerabilities-across-the-ai-ecosystem/
- Timeline of MCP breaches: https://authzed.com/blog/timeline-mcp-breaches
