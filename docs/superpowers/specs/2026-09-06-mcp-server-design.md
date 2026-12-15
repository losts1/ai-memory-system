# MCP server for the memory graph — design

**Status:** approved in brainstorming 2026-09-06; revised the same day after the security
research in `docs/MCP-SECURITY.md` (topology flipped, auth section rewritten). Not yet
planned or built.
**First consumer:** claude.ai (the website) via a remote custom connector.
**Shape:** no replica. The graph *and the MCP server* stay at home; an AWS instance is a
pure front door (TLS, OAuth, reverse proxy) reached over a reverse SSH tunnel that
carries only the server's HTTP port.

## 1. Goal

Let claude.ai search, traverse and (with guards) write to the memory graph through the
Model Context Protocol, without a second copy of the graph, a second writer, graph
credentials leaving the home box, or any change to how the nightly maintains it.

## 2. Non-goals (v1)

- A replica of the graph anywhere. Home Neo4j is the only store.
- More than one user or more than one `assistant` identity per server process.
- `supersede`, `remove`, shared-space operations, `nightly`, `embed`, `edges`: these
  stay owner-only CLI commands.
- Judging the *accuracy* of a write. The guard checks safety; accuracy is a follow-up
  (the eval judge applied to new writes).
- Exposing the duplicates report.
- Multi-tenant OAuth (user database, per-user scopes beyond read/write).

## 3. Topology

```
claude.ai ──HTTPS──▶ AWS t3.micro (front door only)        home box
                     ┌────────────────────────────┐        ┌──────────────────────────┐
                     │ Caddy :443 (Let's Encrypt)  │        │ Neo4j 2026.04 :7687      │
                     │  ├─ /.well-known/*, /authorize│       │ Ollama :11434            │
                     │  │  /token, /register ─▶ OAuth│       │ prompt-guard pipeline    │
                     │  └─ /mcp ─▶ reverse proxy ────┼──────▶│ ai-memory mcp --transport http
                     │      localhost:8765 ◀─────────┼── reverse SSH tunnel (autossh) ──┤   127.0.0.1:8765
                     │  (no .env.neo4j, no Bolt,     │   key-only, loopback-only forward  │ ai-memory nightly (unchanged)
                     │   no Ollama, no graph data)   │        └──────────────────────────┘
                     └────────────────────────────┘
```

- **Home** runs everything that touches memory: Neo4j, Ollama, the nightly timer, the
  CLI, and now `ai-memory mcp --transport http` bound to `127.0.0.1:8765`. The prompt
  guard is a local call. A new systemd user unit runs `autossh -R 8765:localhost:8765`
  to the instance, key-only, `ServerAliveInterval` set, restart on failure. The forward
  binds to the instance's loopback only (`GatewayPorts no`, `permitlisten 8765`).
- **Instance** (t3.micro): Caddy on 443, the OAuth layer (§5) on loopback, and a
  reverse proxy from `/mcp` to `localhost:8765` (the tunnel). It holds **no graph
  credentials, no Bolt, no Ollama, no memory**. Security group: 443 from anywhere, 22
  from the home IP only; outbound limited to ACME, DNS and 443 to the CIMD allowlist.

  > **Amendment (Ruling 18).** This bullet originally read "no outbound except ACME and
  > DNS", which predates §5's decision to prefer Client ID Metadata Documents and
  > contradicts it: resolving a CIMD `client_id` *is* an outbound HTTPS GET, to
  > `claude.ai` in the deployed configuration. Applied literally, the original rule
  > disabled the recommended authorization path — the first `/authorize` for a CIMD client
  > would time out and return `401 invalid_client`. The egress is therefore permitted
  > explicitly, and it is the only outbound the application itself makes. It is narrow by
  > construction rather than by firewall: allowlisted host checked before resolution,
  > HTTPS only, no redirects, 64 KiB cap, short timeout, and every resolved address
  > required to be globally routable (§9.5), so it cannot be steered at loopback, RFC 1918
  > space or the instance metadata endpoint. `examples/mcp-front/README.md` §5 carries the
  > matching security-group rule.

- **Blast radius.** A compromised instance can call the five MCP tools (§4) and nothing
  else. It cannot run Cypher. Neo4j Community has no role-based access control, so this
  boundary is the only one available and the reason the server lives at home.

  > **Amendment.** This bullet said "the four rate-limited, guarded tools". Two
  > corrections. There are **five** tools (`write` was added alongside `search`,
  > `traverse`, `stats`, `health`). And they were not uniformly protected: the rate limit
  > and the prompt-guard scan apply to `write` only — `rate_limit_check` and `guard_scan`
  > have one call site each and both are inside the `write` path — while the four read
  > tools have neither, at home or at the front door. The spec never specified a read
  > limit, so the code matches the spec and it was this sentence that overclaimed.
  > `docs/MCP-SECURITY.md` §4.1 carries the per-tool table.
- **Tunnel down** ⇒ the proxy returns `502`; the OAuth layer keeps working; nothing is
  queued, nothing diverges. Home was already the single point of availability.

## 4. The server

One module, `ai_memory/mcp_server.py`, built on the official `mcp` Python SDK
(`FastMCP`), added to `pyproject.toml` as an `[mcp]` extra. A new CLI subcommand:

```
ai-memory mcp --transport stdio                    # local harnesses (Claude Code, Codex, Cursor…)
ai-memory mcp --transport http --port 8765         # home, loopback; the tunnel carries it to the instance
```

The server obtains its driver through the existing `ai_memory._config.get_driver` and
reads the workspace `.env.neo4j` the same way the CLI does. It never opens Bolt itself.
It is **stateless** (MCP 2026-07-28): no sessions, no cross-request handles.

### 4.1 Tools

| Tool | Wraps | Arguments | Returns | Scope |
|---|---|---|---|---|
| `search` | `ai_memory.search.search_hybrid` | `query` (str, required), `k` (int, default 5, max 20), `assistant`, `space`, `trust` (optional filters) | list of the library's hit dicts, unchanged keys (`name, teaser, key_points, assistant, status, space, via, source, score…`). Every hit carries `assistant`, `provenance_trust` and `via` so the model can weigh graph content as data | `memory:read` |
| `traverse` | `ai_memory.graph.traverse` | `name` (str), `depth` (int, default 1, max 3) | the library's traverse result | `memory:read` |
| `stats` | `ai_memory.graph.graph_stats` + `ai_memory.wordindex.edge_stats` | none | counts only (Facts, per-assistant, edges, isolated). **Not** `vector_stats`: that pulls every Fact's text over Bolt and hashes it in Python — far too heavy for a tool call | `memory:read` |
| `health` | `RETURN 1` on Bolt; one embed of a fixed probe string on Ollama; one guard `/health` call | none | `{"bolt": ok/err, "ollama": ok/err, "guard": ok/err, "latency_ms": {…}}` — the probe the smoke script and the cron check use; distinguishes Ollama-down from Bolt-down | `memory:read` |
| `write` | a new status-returning entry point in `ai_memory.learn` (see rules) | `name`, `summary` (required), `key_points` (list, optional), `source_ref` (str, optional: a URL or conversation reference) | `{"status": "written" \| "owner_conflict" \| "quarantined" \| "refused", "score": float?, "reason": str?}` | `memory:write` |

`traverse` post-filters: nodes whose `provenance_trust` is `untrusted`, `suspicious`
or `high_risk` are dropped unless the caller passes `include_untrusted: true`. MCP-origin
Facts do get `RELATED_TO` edges (every successful write runs on-write edge maintenance,
and the nightly rebuild would add them anyway); the filter keeps them out of a trusted
neighbourhood by default rather than pretending they are unlinked.

Tool descriptions are static strings in the module, reviewed in code review; no graph
text is ever interpolated into a description. Read tools are annotated
`readOnlyHint: true`; `write` is annotated `destructiveHint: false, idempotentHint: false`.

Rules for `write`:

- `assistant` is fixed per process from `AI_MEMORY_MCP_ASSISTANT` (default `Claude`);
  the client cannot choose it.
- Provenance is `Provenance("mcp", trust="untrusted", …)` with `source_ref` carried in
  the provenance detail field, so MCP-origin Facts never outrank trusted memory and
  `trust_filter` can exclude them. `"mcp"` is not a `SourceType` literal today
  (`ai_memory/provenance.py` lists user/web_fetch/bash/read/api/memory/system/learner/
  legacy/manual); the plan adds it rather than overloading `"api"`, so MCP-origin Facts
  stay distinguishable in the graph.
- **Ownership is stricter than the library's.** The library lets a tagged writer claim
  an *untagged* Fact (the relaxation made for owner-run tools in review #2). A
  claude.ai conversation is not the owner, so the MCP server checks first and refuses
  with `owner_conflict` when a Fact of that name exists and its `assistant` is anything
  other than the process's own — **including untagged** — the same rule the grok client
  applies. The MCP `write` therefore only creates new Facts or updates Claude's own.
- **Name collision check.** Before the ownership check the server looks up existing
  names that match the new name under NFKC + casefold + Unicode confusable skeleton
  (not just exact `MERGE` equality); a match owned by anyone else is `owner_conflict`.
  This closes the homoglyph alias (`Kelly Criteriоn` with a Cyrillic о) that would
  otherwise create a look-alike Claude Fact next to a Nova one.
- **Status-returning write.** `MemoryClient.write()` / `learn.write_fact()` return a
  bool, which cannot distinguish `owner_conflict` from Bolt-down from an exception. The
  plan adds `learn.write_fact_status(topic, …) -> dict` (`{"status": …, "reason": …}`)
  used by the server; `write_fact` keeps its bool contract for existing callers.
- `source_ref` is stored in `Provenance.original_source` (an existing field; there is
  no `detail` field), and is included in the text the guard scores.
- The prompt guard (§6) runs before the write.
- Input limits: `name` ≤ 200 chars, `summary` ≤ 4,000, `key_points` ≤ 20 × 500,
  `source_ref` ≤ 500; NFC-normalised; control characters and Unicode tag/format
  characters stripped before guarding and writing. Over-limit input is `refused`.
- Rate limit: one write per second and 200 per day per token subject; excess returns
  `refused` with reason `rate_limited`.

### 4.2 Transport selection

`--transport stdio` serves over stdin/stdout for local harnesses and for tests; it
retrieves no OAuth credentials (the protocol says stdio servers use the environment).
`--transport http` serves streamable HTTP on `127.0.0.1:<port>` and never binds another
interface. In `http` mode the server validates the `Host`/`Origin` headers against the
connector hostname and requires a bearer token on every request (§5).

## 5. Auth

Per the MCP authorization specification (revision 2026-07-28) the MCP server is an
OAuth 2.1 **resource server**. The authorization server is co-hosted on the instance
(the spec allows it) as a small single-user implementation on the SDK's
authorization-server provider interface. Requirements it must meet:

- **Discovery.** `/.well-known/oauth-protected-resource` (RFC 9728) naming the
  canonical resource `https://<host>/mcp` and the AS; `/.well-known/oauth-authorization-server`
  (RFC 8414) for the AS. Unauthenticated `/mcp` requests get
  `401` + `WWW-Authenticate: Bearer resource_metadata="…", scope="memory:read"`.
- **Client identity.** Client ID Metadata Documents first (Anthropic's hosted client
  metadata, the option the connector dialog recommends), with the CIMD domain
  allowlisted to Anthropic's and the fetch guarded against SSRF (HTTPS only, no
  redirects, private ranges blocked). Dynamic Client Registration accepted as a
  capped fallback (deprecated in the protocol but still offered by claude.ai): HTTPS
  redirect URIs only, at most 5 live registrations, unused ones expire after 30 days,
  `401 invalid_client` from the token endpoint tells Claude to re-register.
- **Flow.** Authorization-code with PKCE (S256 required). The authorization page shows
  the client name and redirect host and takes a passphrase from
  `AI_MEMORY_MCP_PASSPHRASE`; wrong passphrase fails after a delay and is rate limited
  by source IP. CSRF `state` is random, single-use, 10-minute expiry, stored only after
  consent. Exact-match redirect URI. `frame-ancestors 'none'`. `iss` is emitted in
  authorization responses and advertised in metadata (RFC 9207).
- **Tokens.** Opaque random strings, stored hashed in `AI_MEMORY_MCP_AUTH_STATE`
  (mode 600) with subject, scopes, audience, expiry. Access tokens 8 hours, refresh
  tokens 30 days, rotated on use. The `resource` parameter is required on both
  authorization and token requests and must equal the canonical resource; the resource
  server checks the token's audience on **every** request. No token is ever forwarded
  anywhere (nothing downstream speaks OAuth; the tunnel carries plain HTTP inside SSH).
- **Scopes.** `memory:read` and `memory:write` only. `scopes_supported` lists
  `memory:read`. A `write` call with a read-only token returns
  `403` + `WWW-Authenticate: Bearer error="insufficient_scope", scope="memory:write"`,
  so Claude steps up and the user sees a second consent for writes.
- **Between the instance and home** the proxy adds a signed header
  (`X-AI-Memory-Subject`, HMAC with a shared secret from the environment) carrying the
  token subject and scopes; the home server rejects `/mcp` requests without a valid
  signature. This is not OAuth passthrough (no token crosses the tunnel); it lets the
  home server rate-limit per subject and refuse if the instance is bypassed.

## 6. Prompt guard on writes

Every write from claude.ai is untrusted content, not an instruction to the graph.

- The home server calls the existing guard service (`AI_MEMORY_GUARD_URL`, default
  `http://127.0.0.1:9373/scan`, loopback, never through the tunnel) using **its real
  contract**: `POST {"content": name + "\n" + summary + "\n" + key_points + "\n" + source_ref}`
  and reads `risk_score` (0–100) and `signals` from the reply. A reply without a numeric
  `risk_score` — including the service's `200 {"error": …}` shape — counts as
  `guard_unavailable`, never as score 0. The service scans a 64 KB window; the input
  limits in §4.1 keep every write far below it, so the whole text is scored.
- `risk_score < AI_MEMORY_GUARD_THRESHOLD` (default 40): the Fact is written; `guard_score`
  and `guard_signals` are stored on the node. `write_fact` does not take extra
  properties today, so the plan adds an optional `extra_props` mapping to it (set in
  the same statement, never overriding the standard fields).
- `score >= threshold`: nothing is written. The full request plus score and signals is
  appended to `AI_MEMORY_MCP_QUARANTINE` (JSONL at home); the tool returns
  `quarantined` with the score. The owner reviews it locally.
- Guard unreachable or malformed reply: the write is `refused` with reason
  `guard_unavailable`. Reads are unaffected. Fail closed, never open.
- The guard sees only the candidate Fact text, never the conversation.

## 7. Failure behaviour

| Condition | Behaviour |
|---|---|
| Tunnel down | instance proxy returns `502`; Claude shows the connector as unavailable; nothing queued |
| Bolt down at home | every tool returns an MCP error "graph unreachable" within the per-call budget; no retry loop. The server opens its driver with `connection_acquisition_timeout` 5 s (the library default is 30 s) and runs each tool under a 10 s deadline so a half-open connection cannot hang a call |
| Ollama down | `search` is fulltext-only (existing library behaviour); `via` says so |
| Guard down | writes refused (`guard_unavailable`); reads unaffected |
| Ownership refusal | `owner_conflict`, no error |
| Missing/invalid token or audience | `401` with `WWW-Authenticate`; wrong scope `403 insufficient_scope` |
| Signed subject header missing on `/mcp` at home | `401`; the home server is unreachable without going through the instance |
| Any unexpected exception | one-line MCP error, logged with a traceback server-side only |
| Auth state file or passphrase missing | OAuth layer refuses to start |

## 8. Configuration

Home (`ai-memory mcp --transport http`):

| Variable | Meaning | Default |
|---|---|---|
| `AI_MEMORY_DIR` | workspace holding `.env.neo4j` | `~/.ai-memory` |
| `AI_MEMORY_MCP_ASSISTANT` | `assistant` tag for writes | `Claude` |
| `AI_MEMORY_MCP_PUBLIC_URL` | canonical resource, e.g. `https://mcp.example.net/mcp`; used for Host/Origin checks | required in `http` mode |
| `AI_MEMORY_MCP_SHARED_SECRET` | HMAC key for the instance→home subject header | required in `http` mode |
| `AI_MEMORY_GUARD_URL` | prompt-guard scoring endpoint (local) | required for writes |
| `AI_MEMORY_GUARD_THRESHOLD` | quarantine at or above | `40` |
| `AI_MEMORY_MCP_QUARANTINE` | quarantine JSONL path | `~/.ai-memory/mcp-quarantine.jsonl` |

Instance (OAuth layer + proxy):

| Variable | Meaning | Default |
|---|---|---|
| `AI_MEMORY_MCP_PUBLIC_URL` | same canonical resource | required |
| `AI_MEMORY_MCP_PASSPHRASE` | login passphrase | required |
| `AI_MEMORY_MCP_AUTH_STATE` | clients/tokens file (hashed) | `/var/lib/ai-memory/mcp-auth.json` |
| `AI_MEMORY_MCP_SHARED_SECRET` | same HMAC key as home | required |
| `AI_MEMORY_MCP_CIMD_ALLOWLIST` | domains whose Client ID Metadata Documents are accepted | Anthropic's |
| `AI_MEMORY_MCP_UPSTREAM` | tunnel endpoint | `http://127.0.0.1:8765` |

## 9. Deployment

Instance:

1. Ubuntu, Python 3.12, `pip install 'ai-memory-system[mcp-front]'`. Note `neo4j` is a
   base dependency of the distribution, so the driver wheel is installed; what this
   separation guarantees is that no graph module is ever imported by the front-door
   process (`ai_memory_front` imports nothing from `ai_memory`, enforced by a test),
   that the instance holds no credentials, and that it has no route to Bolt. Moving
   `neo4j` to a `graph` extra would remove the wheel too, and is a 2.0 candidate.
2. Caddyfile: `mcp.<domain>` with HSTS; routes `/mcp`, `/.well-known/*`, `/authorize`,
   `/token`, `/register` to the OAuth layer on loopback; everything else `404`; access
   log without `Authorization` headers or bodies, 14-day retention. Caddy forwards
   `X-Forwarded-Proto`/`X-Forwarded-Host`, but the OAuth layer derives its issuer and
   the canonical resource from `AI_MEMORY_MCP_PUBLIC_URL`, never from request headers,
   so metadata can never advertise a loopback URL.
3. systemd unit `ai-memory-mcp-front` with `Restart=on-failure`, env from
   `/etc/ai-memory/mcp.env` (mode 600).
4. sshd: `GatewayPorts no`, `ClientAliveInterval 30`, key-only; the home box's key in
   `authorized_keys` with `restrict,port-forwarding,permitlisten="8765"`.
5. Security group as in §3: outbound limited to ACME, DNS and 443 to the CIMD allowlist
   (amended by Ruling 18 — the CIMD fetch is the only outbound the app makes, and
   blocking it disables the preferred authorization path).

Home:

6. `pip install -e '.[mcp]'` in the existing venv; `ai-memory-mcp.service` (user unit)
   running `ai-memory mcp --transport http --port 8765`, `Restart=on-failure`.
7. `ai-memory-tunnel.service` (user unit) runs
   `autossh -M 0 -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -R 127.0.0.1:8765:127.0.0.1:8765 <instance>`
   with `Restart=always`; `-N` keeps the session alive without a remote command, and
   `ExitOnForwardFailure` makes a stale bind a restart instead of a silent dead
   listener. Both units documented under `examples/systemd/`.
8. A cron probe from home fetches the public `/.well-known/oauth-protected-resource`
   and `stats` through the connector path once an hour and alerts on failure.

`docs/HARNESSES.md` gains the connector setup for claude.ai and the `mcpServers`
snippet for Claude Code (stdio).

## 10. Testing

- Offline unit tests (fake driver pattern from `tests/`): each tool's argument
  validation, input limits and normalisation, result shape; the confusable-name
  collision check; `traverse` drops untrusted nodes by default; `health` reports the
  three probes independently; `write` outcomes
  `written / owner_conflict / quarantined / refused(guard_unavailable) /
  refused(rate_limited) / refused(too_large)`; `assistant` cannot be overridden by the
  client; tool descriptions contain no interpolation.
- Contract test: `search` via the server returns exactly the library hit keys
  (extends `tests/test_retrieval_contract.py`).
- Auth, with the SDK's client against the layer in-process: PRM and AS metadata
  served; CIMD accepted from the allowlist and rejected off it; DCR cap; PKCE required;
  wrong passphrase; `resource` mismatch rejected; audience check on every request;
  expired and rotated tokens; `403 insufficient_scope` step-up for `write`; signed
  subject header rejected when missing or forged.
- One read-only smoke script for the deployed path: `/.well-known/...`, then `stats`
  and `search` through the connector URL; prints latency.
- No test writes to the live graph.

## 11. Open questions carried into planning

- ~~Domain name for the instance (needed for the certificate and the canonical resource).~~
  **Decided 2026-09-07: `mcp.example.net`.** So `AI_MEMORY_MCP_PUBLIC_URL` is
  `https://mcp.example.net/mcp` — the canonical resource in the RFC 9728 document, the
  audience every token is checked against, and the only source of the issuer and of the
  `Host`/`Origin` allowlist. Checked 2026-09-07: the apex domain is registered and already serves
  another host; the `mcp` label has no record, so adding it disturbs nothing already served there. **Provisioning order
  matters:** the `mcp` A record must point at the instance *before* Caddy first starts,
  or the Let's Encrypt HTTP-01 challenge fails. Code is unaffected either way — every
  module reads the URL from the environment, never from a request header.
- Whether the guard pipeline at home already speaks HTTP or needs a thin wrapper.
- ~~Instance region: reuse a stopped proxy instance or a fresh t3.micro.~~
  **Decided 2026-09-07: a fresh t3.micro.** The stopped proxy instance
  carries a Squid/proxy security group and history that has nothing to do with this
  service; a new instance starts with the §9 security group (443 open, 22 from the home
  IP, no other inbound) and nothing else. Region still to pick at provisioning time.
- Whether the `mcp` SDK's built-in OAuth provider interface covers CIMD and RFC 9728
  metadata as of the pinned version, or the layer needs its own endpoints.

Decided 2026-09-06: OAuth only. The request-header (API key) connector option is not
used, even where available.
