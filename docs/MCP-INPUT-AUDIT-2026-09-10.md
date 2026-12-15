# MCP connector — input sanitization audit (2026-09-10)

Companion to `MCP-SECURITY.md`, which states the threat model. This records what was
actually *tested*, how, and — as importantly — what was not.

Method: inputs were **enumerated with a script**, not eyeballed, and every instrument was
validated on a known-positive before its negatives were believed. See "Instrument
pitfalls" — three of the checks in this audit were initially worthless for that reason.

## Scope

Verified: the MCP-reachable input surface (the five tools, and the signed subject header
that gates `/mcp` at home). NOT a whole-repo claim — see "Not verified".

## Cypher injection — the sweep

`ast`-based sweep classifying every Cypher-bearing expression as static or dynamic:
**175 expressions across `ai_memory/`, `ai_memory_front/`, `scripts/`; 14 dynamic.**
The sweep was first validated against a canary containing f-string, `+` concatenation and
`.format()` injections — it caught all three.

Dynamic ≠ vulnerable. What matters is whether the interpolated value is caller-supplied:

| Site | Interpolated | MCP-reachable | Guard |
|---|---|---|---|
| `graph.py:114` traversal | `rel_type`, `depth` | **yes** (`traverse`) | `rel_type` not caller-supplied (`do_traverse` passes only name/depth/driver); `depth` type-gated then clamped |
| `graph.py:166,184` stats | `{label}`, `{etype}` | yes (`stats`) | values come from `db.labels()` / `db.relationshipTypes()` or a hardcoded fallback list — not from the caller |
| `retrieval.py:188,199,210` | index name, `where` | yes (`search`) | index name regex-validated; `where` is fixed literal text (see below) |
| `embed.py`, `vector_index.py`, `duplicates.py`, `eval/`, `scripts/` (8 sites) | various | **no** | operator/CLI paths; callers not traced — see "Not verified" |

The load-bearing design is `retrieval.build_filters`: caller values become **bind
parameters** and the interpolated `where` string is assembled only from fixed predicate
text (`f.assistant = $assistant`). Dynamic *structure*, parameterized *values*.

## Guard map, with the evidence that was actually run

| Input | Guard | Attack → result |
|---|---|---|
| `traverse.depth` | `_int_arg` (rejects non-int **and** `bool`), then `max(1, min(int(d), MAX_DEPTH=3))` | `"1] ) MATCH (n) DETACH DELETE n //"` → rejected at `int()`. 999→3, −5→1, `True`→1, `'3'`→3 |
| `search.assistant/space/trust` | bind parameters | `"x' OR 1=1 //"` and `"A} ) RETURN f UNION MATCH (n) DETACH DELETE n //"` → present in `params`, absent from the built Cypher |
| vector index name | `^[A-Za-z_][A-Za-z0-9_]*$` | ``idx` ) RETURN f //``, `a-b`, `''`, `123` → ValueError |
| `search.query` (fulltext) | `_escape_lucene` escapes specials, lowercases boolean ops | `a AND b* OR (c)~` → `a and b\* or \(c\)\~` |
| `write` name/summary/key_points | length + type bounds, plus normalization | 201-char name → `name_too_long`; 4001 summary → `summary_too_long`; 21 kp → `too_many_key_points`; 501-char kp → `key_point_too_long`; `''` → `name_empty`; `'notalist'` → `key_points_not_a_list` |
| `write` unicode | control/bidi stripping | `a\x00b` → `ab`; `a‮b` → `ab` |
| `X-AI-Memory-Subject` | HMAC-SHA256 + ASCII-only + 4-field shape + 64-hex MAC + ±300 s | control accepted; tampered subject/scopes, wrong secret, non-hex MAC, short MAC, non-ASCII, missing field, extra field, empty subject, empty, ±400 s replay → all rejected; −100 s accepted |

Cypher text inside a Fact *name* is accepted as a literal. That is correct — the name is a
bind parameter — not a hole.

## Not verified

Do not read this audit as total coverage.

- **Front-door OAuth parameters** (`client_id`, `redirect_uri`, `code`, `state`, `scope`,
  `resource`). Only `state_key`, `passphrase` and `authorization` are read directly from
  requests in `ai_memory_front/`; the rest are handled inside the MCP SDK's provider
  layer, which was not audited. (CIMD URL/SSRF validation *was* verified separately.)
- **Log injection** — whether caller values reach log lines unescaped.
- **`scripts/` and `eval/`** — 8 of the 14 dynamic Cypher sites. Operator CLI paths, not
  MCP-reachable; their callers were not traced.
- **The embedding path** — query text onward to Ollama.

Largest remaining surface: the front-door OAuth parameters.

## Instrument pitfalls (read before re-running)

Every one of these produced a confidently wrong intermediate answer in this audit:

1. **Truncating the sweep.** `tail -45` hid 13 of 14 dynamic sites. Print all candidates
   with status; never crop the very output you are drawing a completeness claim from.
2. **A stub too crude to fail correctly.** A fake driver returning a list where the code
   calls `.single()` made four inputs look "rejected" when they were never tested. A
   rejection caused by your own harness is not evidence about the code.
3. **A control that never passed.** The subject-header attacks all "failed" — including
   the valid header — twice, because `sign_subject` returns the *whole header*, not the
   MAC. A check that answers the same way for a known-good and a known-bad input has zero
   discriminating power. Always assert the control first.

## The sweep

```python
"""Enumerate every Cypher-bearing string literal and report how it is built."""
import ast, pathlib, sys, re

CYPHER = re.compile(r'\b(MATCH|MERGE|CREATE|DELETE|DETACH|SET|RETURN|WHERE|CALL|UNWIND|SEARCH)\b')

def classify(node):
    if isinstance(node, ast.JoinedStr):
        return "DYNAMIC:f-string"
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mod)):
        return "DYNAMIC:concat-or-%"
    if isinstance(node, ast.Call):
        f = node.func
        if isinstance(f, ast.Attribute) and f.attr in ("format", "join"):
            return f"DYNAMIC:.{f.attr}()"
    return "static"

def text_of(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value for v in node.values if isinstance(v, ast.Constant))
    try:
        return ast.unparse(node)
    except Exception:
        return ""

seen, dyn = set(), 0
for path in sorted(pathlib.Path(sys.argv[1]).rglob("*.py")):
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError:
        continue
    for node in ast.walk(tree):
        if isinstance(node, (ast.Constant, ast.JoinedStr, ast.BinOp, ast.Call)):
            t = text_of(node)
            if t and CYPHER.search(t) and len(t) > 15:
                loc = f"{path}:{node.lineno}"
                if loc in seen:
                    continue
                seen.add(loc)
                status = classify(node)
                dyn += status != "static"
                print(f"{status:22} {loc:46} {t.splitlines()[0][:70]}")
print(f"\n--- {len(seen)} Cypher-bearing expressions; {dyn} DYNAMIC ---")
```

Validate it before trusting a clean result: run it against a file containing
`f"MATCH (f) WHERE f.name = '{name}'"` and confirm it reports DYNAMIC.
