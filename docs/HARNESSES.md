# Agent harnesses that can use this memory graph

The graph has one retrieval contract (hybrid search, `assistant`/`space`/`trust` filters,
supersede-aware ranking) and one write contract (canonical text, CAS embed, ownership
guard: a Fact tagged with another `assistant` is never overwritten in place). Any harness
reaches it through one of three doors:

| Door | What it is | Who it fits |
|---|---|---|
| **Hooks + rules copy-in** | A copied skill/script plus lifecycle hooks (session start, prompt submit, stop) and a rule telling the model to search first. | Harnesses with a hook system but no tool protocol: Grok Build TUI, Claude Code (also has MCP), Pi, Antigravity. |
| **Library import** | `from ai_memory import MemoryClient` — `search`, `traverse`, `write(assistant=…)`, `learn`, `state`. | Anything written in Python: OpenAI Agents SDK, LangGraph, CrewAI, custom llm-router pipelines, OpenClaw/Hermes tools. |
| **MCP server** | `ai-memory mcp` — five tools (`search`, `traverse`, `stats`, `health`, `write`) over stdio or loopback streamable HTTP. | Harnesses that speak MCP but have no hooks: Codex CLI, Cursor, Windsurf, Cline, Roo Code, Gemini CLI, Claude Desktop / claude.ai, Hermes. |

## Status per harness

| Harness | Door | State (2026-09-06) |
|---|---|---|
| Claude Code | hooks + skills + auto-memory | **In place** — `claude/` memory-freshness pipeline (Stop hook, distill, lint). Not yet done: UserPromptSubmit `additionalContext` injection of search hits (Claude Code supports it; Grok's hook is observe-only). |
| Grok Build TUI | copy-in skill + hooks + home rule | **In place** — `grok/`, on the retrieval contract (`tests/test_retrieval_contract.py`), deployed to `~/.grok`. Redeploy = copy the whole skill directory (`grok/README.md`). |
| OpenClaw / Nova | cron + heartbeat + skill | This memory system is derived from OpenClaw's; Nova owns most of the graph. Needs the 1.4.0 CLI in its heartbeat and `assistant=Nova` on writes. |
| Hermes Agent | tool around the CLI, or MCP | Tool definition around `ai-memory search` and `MemoryClient.write(assistant="Hermes")`; or the MCP server once it exists. |
| Codex CLI | MCP + `AGENTS.md` | Needs the MCP server. |
| Cursor / Windsurf / Cline / Roo Code | MCP + rules file | Needs the MCP server plus a rule to search before answering. |
| Gemini CLI | MCP + `GEMINI.md` | Needs the MCP server. |
| Claude Desktop / claude.ai | MCP connector | Needs the MCP server; gives the graph to non-coding chats. |
| Python agent frameworks | library import | Works today; tag each agent with its own `assistant` so the ownership guard and per-mind filters apply. |
| Aider | file convention only | No hooks, no MCP. Only fit: a watcher writing a hits file that Aider loads with `--read`. |
| Pi, Antigravity | skills + hooks | Port of the Grok copy-in; both expose skill/hook concepts. |

## Sharing one graph safely

- Every writer passes its own `assistant`. The library refuses to update a Fact tagged
  with a different mind (`owner_conflict`); the grok client refuses untagged Facts too.
- Cross-mind duplicates are an owner decision (`ai-memory duplicates` prints
  `needs_owner_decision`, no commands); `ai-memory supersede` is the owner's tool.
- Readers scope with `assistant=` / `space=` / `trust_filter=`; unscoped search sees
  every mind, ranked by one rule.
- Nightly maintenance (`ai-memory nightly`) is one job for the whole graph; harnesses
  never rebuild edges or republish `RetrievalConfig` themselves.

## MCP server setup

`pip install -e '.[mcp]'` first (needs Python >= 3.10).

### Claude Code, Codex CLI, Cursor, Windsurf — stdio

```json
{
  "mcpServers": {
    "ai-memory": {
      "command": "/path/to/ai-memory-system/venv/bin/ai-memory",
      "args": ["mcp", "--transport", "stdio"],
      "env": {
        "AI_MEMORY_DIR": "/home/you/.ai-memory",
        "AI_MEMORY_MCP_ASSISTANT": "Claude",
        "AI_MEMORY_GUARD_URL": "http://127.0.0.1:9373/scan"
      }
    }
  }
}
```

stdio takes no OAuth: the protocol says stdio servers read credentials from the
environment. `write` still runs the prompt guard, the rate limiter and the strict
ownership check — a local harness is not exempt.

### claude.ai — remote custom connector (front door)

The instance runs `ai-memory-mcp-front` behind Caddy; the graph, the embedder and the
write-safety scanner all stay at home behind a reverse SSH tunnel that carries one HTTP
port. Deployment: `examples/mcp-front/README.md`.

1. Add the connector in claude.ai → Settings → Connectors → **Add custom connector** with
   the URL `https://mcp.<your-domain>/mcp`.
2. Choose **OAuth → "Use Anthropic's hosted client metadata"** (Client ID Metadata
   Documents). The front door accepts CIMD only from the domains in
   `AI_MEMORY_MCP_CIMD_ALLOWLIST` — note that leaving it unset or empty is **not** a
   deny-all: it falls back to `claude.ai, claude.com, anthropic.com`. "Register
   automatically" (DCR) also works but is capped at five live registrations.
3. Claude discovers `/.well-known/oauth-protected-resource`, follows it to the
   authorization server, and shows a passphrase page. Enter `AI_MEMORY_MCP_PASSPHRASE`.
4. The first consent grants `memory:read`. The first `write` call returns
   `403 insufficient_scope` with `WWW-Authenticate: … scope="memory:write"`, which is the
   step-up prompt — our half of that exchange is deliberate and tested. Whether claude.ai
   responds by asking for a second consent is its behaviour, not this server's, and
   nothing here can verify it.
5. Confirm with the `stats` tool, then `health`.

Access tokens last 8 hours; refresh tokens last 30 days and rotate on every use. Revoking
everything is `rm /var/lib/ai-memory/mcp-auth.json` plus a service restart.

Every hit the connector returns is data. Facts written through the connector are stored
with `provenance_trust = untrusted`, so `trust_filter` and the default `traverse` filter
keep them out of trusted neighbourhoods.

#### Two properties of the front door that live in the deployment, not the code

The operator procedure for both is `examples/mcp-front/README.md` §2–§3. They are summarised
here because neither is visible from the code alone and both stop being true if the
deployment changes.

**Every source IP the app records comes from uvicorn's resolved peer, which depends on
Caddy being the sole ingress.** All three uses — the access log line, the consent page's
wrong-passphrase lockout bucket (5 failures per IP per 300 s) and the `/authorize`
admission cap (10 pending authorizations per IPv4 address or IPv6 /64) — read
`scope["client"]`, and no code in `ai_memory_front/` parses `X-Forwarded-For`. uvicorn's `ProxyHeadersMiddleware`
does that once, outside everything this repo builds, and it trusts the header only from
`forwarded_allow_ips` (default `127.0.0.1`), taking the first hop that is *not* trusted:

```
loopback peer, XFF "198.51.100.5"                -> 198.51.100.5
loopback peer, XFF "203.0.113.99, 198.51.100.5"  -> 198.51.100.5   (forgery ignored)
loopback peer, no XFF                            -> 127.0.0.1
DIRECT peer 198.51.100.7, XFF "10.0.0.1"         -> 198.51.100.7   (header refused)
```

So the app binding `127.0.0.1` and Caddy being the only listener on 443 are what make the
lockout mean anything — but the dependency is enforced in one place, by one parser, rather
than duplicated in application code where it could drift.

**`settings.mcp_path` is not checked against the reserved OAuth paths, and that is
deliberate.** It is just the path component of `AI_MEMORY_MCP_PUBLIC_URL`, so nothing
rejects `https://mcp.example.net/token`. Left unfixed in code because it cannot open an
authorization hole and a start-up check would be one more thing to keep in step with the
SDK's route table. `build_app` registers the proxy **last**, and the rule is by method
rather than by route: *the proxy answers GET, POST and DELETE, so on a collision it keeps
whichever of those the OAuth route does not claim.* `/authorize` and `/consent` claim GET
and POST; `/token` and `/register` are POST-only, so their GET falls through; the two
`.well-known` documents are GET-only, so their POST falls through; and no OAuth route
claims DELETE, so **every** collision leaves at least one method on the proxy. Measured
across 7 colliding paths × 3 methods: all 21 probes that reached the proxy answered
`401 invalid_token` with the RFC 9728 challenge, so no collision routes an unauthenticated
request to the tunnel. The cost is a silent 404 rather than a start-up error, so after
changing that variable check the proxy is live (`POST /mcp` with no token must be `401`,
not `404`) and check the `Caddyfile`'s `@allowed` line still lists the same path — it is a
second, independent copy of the string.
