# TODO

Open items carried past the 1.4.0 release. The numbers match the `review #N` markers in
the code and tests, which is where the reasoning for each verdict lives.

## Needs a decision

- [ ] **review #1 headline — skip the nightly publish when boilerplate is unchanged.** The
  spec (§7.2, §7.5, line 72) mandates a full re-embed and edge rebuild every night, so
  this is a spec amendment, not a bug. Decide whether "equal grams + same model/dim +
  same boilerplate version" should short-circuit `publish_retrieval_config`, and what
  `rebuild_edges` should do when embeddings did not change.
- [ ] **review #5 — `--force` on `neo4j_migrate_vector_filters.py --migrate`.** Declined for now
  (preflight + dry-run + explicit mode already gate it, and the already-migrated no-op
  removed the main footgun). Revisit if a second operator ever runs it.

## Code follow-ups (small, no decision needed)

- [x] **Per-IP admission control on `/authorize` (mcp-front), to bound the auth store —
  DONE 2026-09-18, committed and deployed to the instance 2026-10-12.** `ai_memory_front/admission.py`: 10 live `pending`
  records per source (IPv4 address or IPv6 /64, from uvicorn's resolved peer), `429` +
  `Retry-After` before the client is loaded; enforced inside `AuthStore.add_pending`'s own
  write. Both paths named below are covered: the CIMD client cache is now
  `put_cimd_client`, 5 records, soonest-to-expire evicted. A peer that is not globally
  routable is NOT capped (misconfigured proxy chain would make it the rejected global
  cap) and logs a warning instead. `docs/MCP-SECURITY.md` §4.1 has the table. The
  rationale as it stood before the fix follows.
  `AuthStore._mutate` now sweeps expired records in line, which turned unbounded permanent
  growth into a self-limiting transient: measured, a flood plateaus at roughly
  `rate × (REAP_INTERVAL_S + STATE_TTL_S)` and decays to nothing within 900 s of the
  attacker stopping. That is acceptable, but it is not a bound on the attacker's *input*.

  Two caps were considered during the fix wave and both were rejected for the same reason:
  oldest-first eviction inside the TTL evicts a real user's in-flight authorization — the
  denial the attacker wanted — and a hard cap with rejection is worse, because it blocks
  every new authorization for as long as the attacker keeps the store full.

  A third option avoids that objection entirely, and only became available with the XFF fix
  in the same commit: **rate-limit or cap `pending` per source IP**, keyed on
  `request.client.host` — the value uvicorn's `ProxyHeadersMiddleware` resolves and refuses
  to take from an untrusted peer. Before that fix `_source_ip` believed a client-supplied
  header, so a per-IP bucket was worthless; now it is trustworthy, and one attacker IP can
  be bounded without touching a legitimate user on another. Same in-process map shape as
  `consent._FAILURES`, and the same machinery a per-subject read limit would need — which
  `docs/MCP-SECURITY.md` §4.1 already calls the obvious next control.

  **The stated bound does not cover every write path.** `REAP_INTERVAL_S + STATE_TTL_S`
  (900 s) is right for `pending`. It is *not* right for the CIMD client cache: a resolved
  CIMD client is stored by `provider.get_client` → `store.put_client` with `CLIENT_TTL_S`
  = **30 days**, and unlike DCR that path has no cap — `put_client` is a bare
  `__setitem__`. The bound there is `REAP_INTERVAL_S + 30 days` of arrival rate. Reaching
  it requires attacker-controlled documents served from an allowlisted domain
  (`claude.ai`/`claude.com`/`anthropic.com`), so it is not a live exposure — but the
  `REAP_INTERVAL_S` docstring states the bound without that qualifier, and admission
  control should cover both paths.

Done 2026-09-13 (OAuth parameter guards):

- [x] **OAuth front-door parameter bounds on `/authorize`, `/token`, `/register` —
  DONE 2026-09-13.** New `ai_memory_front/params.py` (`221bcfa..7cb707a`) bounds every
  parameter the three routes accept: length caps and duplicate-rejection on `client_id`,
  `redirect_uri`, `resource`, `state`, `scope`, `code`; RFC 7636 shape and 43–128 char
  range on `code_challenge`/`code_verifier`; a `grant_type` allowlist so jwt-bearer is
  refused by us, not by an SDK default; RFC 8707 `resource` equality; per-field/per-list
  caps on RFC 7591 registration documents; and the `/token`/`/register` body cap narrowed
  from the SDK's 4 MiB default to 16 KiB. `docs/MCP-OAUTH-AUDIT-2026-09-12.md` is the
  re-derivable audit, with the instrument that produced it and one named residual
  (`client_secret` at `/token`, bounded only by the body cap — not fixed in this pass).

Done 2026-09-07 (final-review follow-ups):

- [x] **Env parsing at import.** `NEO4J_MAX_POOL_SIZE`, `NEO4J_MAX_CONNECTION_LIFETIME`
  and `NEO4J_QUERY_TIMEOUT_S` were parsed with a bare `int()`/`float()` at module level,
  so one typo raised before any CLI command, script or test could run. New
  `_config._env_number` warns and keeps the documented default
  (`tests/test_config_env.py`, including a subprocess import with a bad value).
- [x] **Redaction of bare `host:port`.** `_one_line_reason` only stripped
  `scheme://authority`, so a Neo4j `ServiceUnavailable` ("Couldn't connect to
  host:7687") or a connection repr (`IPv4Address(('host', 7687))`) reached the remote
  client with an internal hostname in it. Both shapes are redacted now, with rules
  narrow enough to leave `memory:write` and clock fragments alone.
- [x] **Cypher timeouts on the reads an MCP tool can hold open.** `traverse`,
  `trace_parameter`, `graph_stats` and `edge_stats` issued untimed queries, so a worker
  thread abandoned at the 10 s MCP deadline held its Bolt session until the *server*
  finished (`connection_acquisition_timeout` bounds pool checkout only). All of them now
  carry `NEO4J_QUERY_TIMEOUT_S` via `graph._q` / `neo4j.Query`, as `search` always has
  (`tests/test_query_timeouts.py`).

Considered and deliberately **not** done:

- [ ] **`check_name_ownership` scans every Fact name per write — keep it that way for now.**
  The obvious optimisation (store a `name_skeleton` property, index it, look up by
  equality) would turn a complete scan into an index probe that *silently misses any node
  lacking the property*. The graph has several independent writers — the library, the grok
  client, `neo4j_sync`, and anything an older release wrote — so the property cannot be
  guaranteed present, and a miss here is not a slow check but a **failed ownership check**:
  another mind's Fact would look unclaimed. The scan is O(N) but reads only `name` and
  `assistant`, is bounded by the 1 write/s cap and the 10 s tool deadline, and costs
  milliseconds at today's 1,511 Facts. Revisit only with all of: every writer maintaining
  `name_skeleton` (including the grok port and its contract test), a completed backfill,
  a `NOT EXISTS(f.name_skeleton)` guard that falls back to the scan, and a graph large
  enough to care (order 50k Facts).
- [ ] **review #9 — in-skill self-check ("if organize still says shared-word, the copy is stale") —
  won't do, 2026-09-18; the marker is inverted.** "shared-word" appears only in the
  *current* `grok/skills/neo4j-memory/SKILL.md` ("not a shared-word count"); the stale prose
  said "share ≥2 words" and no version of `organize` ever printed the string, so the check
  as worded flags an in-sync copy. It also cannot reach the failure #9 recorded: a check
  written into the current SKILL.md is absent from a stale one. What it could catch —
  current skill, stale script — the whole-directory `cp -r` makes unlikely, and noticing it
  means running `organize`, which the skill forbids as a test side-effect. The ticket
  verdict had already declined it; `grok/README.md` step 4's `diff -rq` stays the check.
  If wanted anyway, the correct marker is `organize` printing `linked N … fact pairs`
  (current prints `maintained N facts: …`).

Still open:

- [x] **review #6 — `HAS_WORD` folded into `learn._sync_fact_tx`'s main statement — DONE
  2026-09-18**, in `neo4j_sync.py`'s `WITH DISTINCT f` + `FOREACH` shape, and the
  `return False` after a failed run is now a re-raise (the driver already refused to commit,
  so it only hid the original error). `tests/test_learn.py` pins the one-statement shape.
- [x] **review #6 — `scripts/rlm/neo4j_learn_sync.py` writes text and vector in one statement —
  DONE 2026-09-18.** The ruling in `tests/test_learn_sync_embed.py` was only "don't embed
  twice", so the script now hands the embedder to `sync_facts` and the second `embed_fact`
  pass (`update_neo4j_vector`) is gone. The "RetrievalConfig missing" warning that pass
  printed moved into `sync_facts`.
- [x] **review #6 follow-up — run the folded statement once against a scratch Neo4j — DONE
  2026-10-12.** `neo4j:2026.04.0-community` in docker (the live server's version), driving
  the real `_sync_fact_tx` through `execute_write` in four variants: plain write; owner-tagged
  write with an embed whose CAS matched; embed whose CAS missed (statement ran, `embedded=0`,
  vector unchanged); a second owner (refused, `False`). After the last token list exactly one
  `HAS_WORD` edge remained, `Source` and `Assistant` nodes were present. Every test of
  `_sync_fact_tx` still uses a mocked `tx`; this was the one real run.
- [ ] **`build_embed_subquery` uses the deprecated `CALL { WITH f ... }` form.** Found by the
  run above: Neo4j 2026.04 reports GQL `01N00` "CALL subquery without a variable scope
  clause is deprecated. Use `CALL (f) { ... }`" on every embedded write — the live server
  is the same version, so the nightly re-embed and every learn-sync emit it. Cosmetic until
  a release removes the old form; switching to `CALL (f) { ... }` drops Cypher 5 compatibility
  for whatever else still runs the old syntax, so check `scripts/neo4j_sync.py` and the grok
  client's copies at the same time.
- [x] **review #7 review nits, the two mechanical ones — DONE 2026-09-18.** The dead
  `effective_mode` local in `MemoryClient.search` is gone (the `graph`/`mode` guard above
  it already made it equal `mode`), and `duplicate_report`'s `supersedes_loaded` count now
  reads through `as_supersedes_multimap` like the file's other two reads. Same count for
  every shape a loader can produce; all three loaders build `dict[str, set]`.
- [ ] **review #7 — keep or retire the `as_supersedes_multimap` shim (owner decision).** "Exercised
  only by older tests" is no longer true: `tests/test_retrieval_contract.py` pins the legacy
  `{new: old}` shape as part of the cross-client contract. The shape is in-memory only and
  never reaches the graph, so no stored data blocks retiring it; the exposure is external
  Python callers of `is_handled`/`plan_supersedes`/`same_topic`/`rank_adjust`/`is_duplicate`.
  Retiring means ~9 legacy-shape test call sites, the contract case, the shim in both
  clients, and a MIGRATION note.
- [ ] **review #7 — distinct `(kp)` tag for key-points-only hits.** `fuse_rrf`
  (`ai_memory/retrieval.py`) and the grok `merge_rrf` overwrite `via` from the origin
  labels, discarding the inner `ft`/`kp` tag. Carry the sub-origins through the fusion —
  do NOT flatten `lex` into separate `ft`/`kp` legs, which would change RRF scores. Touches
  both clients, the contract test, the grok `SKILL.md`, CHANGELOG and MIGRATION (`via` is
  user-visible). Decide the tag vocabulary first.
- [x] **review #3 — `harness.evaluate` pool-empty vs judge-failure — DONE 2026-09-18.** Each
  per-ranker record carries `unjudged_reasons` (`pool_empty` / `judge_failed`) beside the
  unchanged `unjudged` list. A list, not a dict keyed by query: `load_golden` allows the
  same query text twice with different filters. A judge call that *raises* still aborts the
  run rather than being recorded as unjudged — unchanged, and not part of this item.
