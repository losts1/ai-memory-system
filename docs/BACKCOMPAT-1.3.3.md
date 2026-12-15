# Backwards compatibility: public v1.3.3 client vs private v1.4.0 graph

Measured **2026-09-06** on the live Bolt graph (`bolt://localhost:7687`,
`AI_MEMORY_DIR=~/.grok`).

| Side | What ran |
|---|---|
| **v1.3.3 client** | Checkout `~/ai-memory-system` @ `4f288d2`, `pyproject.toml` 1.3.3, venv `…/ai-memory-system/venv`. `MemoryClient.search` has no `mode=` / `space=`; default search is vector-only. |
| **v1.4.0 graph + client** | Tag `v1.4.0`. Schema already migrated (filter-property vector index, `RetrievalConfig` v5, `rule_version` 3, 1511 Facts / 4525 `RELATED_TO`). |

No writes were issued against the live graph. A 1.3.3 `MemoryClient.write` was aimed at `bolt://127.0.0.1:1` and returned `False`. `MATCH (f:Fact {name:'Backcompat Probe Fact'})` on live returned 0.

---

## Verdict

A **v1.3.3 reader is Bolt-compatible** with a v1.4.0 graph: search, `--assistant`, `--graph`, traverse, and `validate_schema()` all complete without Cypher errors.

It is **not behaviour-compatible** and **not write-safe**.

- Rankings, scores, and hit keys differ. Callers that parse `content` / `summary` / cosine scores will mis-handle 1.4.0 results, and 1.3.3 results are not the 1.4.0 hybrid ranking.
- New CLI (`nightly`, `embed`, `edges`, `duplicates`, `eval`, `stats`) does not exist on 1.3.3.
- A 1.3.3 **writer** (`sync` / `learn` / `MemoryClient.write`) has no owner guard and still MERGEs unversioned `RELATED_TO` via `link_related_facts`. The next `ai-memory nightly` deletes those edges (`rule_version IS NULL`). Do not point the 1.3.3 venv at this graph for writes.

---

## Search (same query: `memory is sacred`, k=3)

| | v1.3.3 default | v1.4.0 default |
|---|---|---|
| Path | Neo4j vector (`queryNodes` / cosine) | Hybrid (vector + `fact_content` + `fact_key_points`, RRF) |
| Banner | `Semantic result (Neo4j Vector)` | `Semantic result (hybrid)` |
| #1 | `Grok — memory is sacred 2026-08-29` **0.819** | same name **0.031545** `via=lex+vec` |
| #2 | `Weft — startup ritual` 0.781 | `Weft — memory isolation worktree` 0.031025 |
| #3 | `Weft — Neo4j assistant tag` 0.762 | `KV Cache Memory Management (PagedAttention, MQA, GQA)` 0.016393 |

`--assistant Grok` on 1.3.3 still filters: only the Grok hit (0.819). Works.

`--graph` on 1.3.3 still runs a second fulltext/RELATED_TO section and prints `Related:` neighbours (e.g. sacred → audit + hybrid-embedding Facts). Those neighbours are the **1.4.0 weighted** `RELATED_TO` edges, not the old shared-word set. The walk is live; the *meaning* of an edge is the new rule.

### `MemoryClient.search` hit dict (Python)

v1.3.3 keys: `assistant, content, key_points, name, score, source, summary`  
(`teaser` absent, `related_facts` absent on the default path; `graph=True` appended extra *hits* but those dicts also lacked `related_facts` — the CLI formatter reads them from `search_graph` directly.)

v1.4.0 keys: `assistant, key_points, name, score, source, space, status, teaser, vec_score, via`  
(`content` / `summary` gone. `graph=True` is hybrid; `related_facts` still absent — use `traverse`.)

v1.3.3 rejects `space=` and `mode=` (`TypeError: unexpected keyword argument`).  
v1.4.0 rejects `graph=True` + `mode="vector"` (`ValueError`).

---

## Traverse / stats

`ai-memory traverse --start "Grok — memory is sacred 2026-08-29" --depth 1 --fields name`

Both clients returned the **same two** neighbours:

- `Grok — memory system audit 2026-08-31`
- `Grok — Neo4j hybrid embedding search 2026-08-28`

Python: `success=True`, `total_nodes=2`, `relationship=RELATED_TO` on both.

`ai-memory traverse --stats` (1.3.3) sees the 1.4.0 types: `Fact: 1511`, `RELATED_TO: 4525`, `HAS_WORD: 35347`, `RetrievalConfig: 1`. No error.

---

## Schema as seen by 1.3.3 `validate_schema()`

`missing: []`, `drift: []`. It does **not** know about `fact_key_points`, `RetrievalConfig`, or vector filter properties. It lists `factEmbeddingIndex` under `vector_indexes`. A 1.3.3 operator can believe the schema is “the old schema” when it is not.

v1.4.0 `scripts/verify_schema.py --strict` is the check that knows the new objects (measured exit 0 on this graph).

---

## CLI surface

v1.3.3 `ai-memory {nightly,embed,edges,duplicates,eval,stats}` → `invalid choice`.  
Those commands exist only on the 1.4.0 venv
(`~/ai-memory-system/.claude/worktrees/retrieval-phase0-1/venv/bin/ai-memory`).

The systemd timer **must** keep using that 1.4.0 binary. The main clone venv is still the 1.3.3 CLI.

---

## Writes (not run live)

| 1.3.3 path | On a v1.4.0 graph |
|---|---|
| `MemoryClient.write` / `learn.sync_facts` | MERGE-by-name, **no owner guard**. Can SET Nova/Weft text. |
| `learn.link_related_facts` | Unversioned `RELATED_TO`. Next `ai-memory nightly` **deletes** them (`cutover` drops `rule_version IS NULL`). |
| Embed text | Not canonical `fact_embed_text`; no CAS provenance. Shows as `foreign` / `stale` in `ai-memory stats`. |
| `neo4j_sync.py` without `--assistant` | 1.3.3 will overwrite tagged Facts; 1.4.0 refuses. |

Do not mix 1.3.3 writers with this graph.

---

## What to run

```bash
# 1.4.0 (this graph)
export AI_MEMORY_DIR=~/.grok
~/ai-memory-system/.claude/worktrees/retrieval-phase0-1/venv/bin/ai-memory stats
~/ai-memory-system/.claude/worktrees/retrieval-phase0-1/venv/bin/ai-memory search "…"

# 1.3.3 — reads only, if you must
~/ai-memory-system/venv/bin/ai-memory search "…"          # vector ranking, old keys
~/ai-memory-system/venv/bin/ai-memory traverse --stats    # OK
# do not: sync, learn-sync, write
```

Grok TUI uses `~/.grok/skills/neo4j-memory/` (the 1.4.0 copy), not the 1.3.3 package.
