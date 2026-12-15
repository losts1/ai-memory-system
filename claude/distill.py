#!/usr/bin/env python3
"""
Session distillation: extract long-term memories from a Claude Code session.

Reads a session JSONL file, extracts the conversation, calls the local Claude Max
proxy (localhost:3456, claude-haiku-4) with a structured distillation prompt, and
writes the resulting memories to this directory. Also rebuilds MEMORY.md after each
run. Falls back to local Ollama (qwen3.5:9b-128k) if the Claude Max proxy is down.

Usage:
    python3 distill.py <session.jsonl>   # process one session directly
    python3 distill.py --queue           # process all sessions in .distill_queue
    python3 distill.py --rebuild-index   # just rebuild MEMORY.md, no distillation

Called automatically by user crontab (every 30 min) or manually after a session.
"""

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

# ── Paths ──────────────────────────────────────────────────────────────────────

MEMORY_DIR      = Path(__file__).parent
QUEUE_FILE      = MEMORY_DIR / ".distill_queue"
PROCESSED_FILE  = MEMORY_DIR / ".distill_processed"
FAILURES_FILE   = MEMORY_DIR / ".distill_failures"   # path → failure count (JSON)
LOCK_FILE       = MEMORY_DIR / ".distilling"

# Sessions that fail this many times are skipped to unblock the queue.
MAX_RETRIES = 3

# Files that live here but are not memories.
#
# Enumeration below uses Path.glob("*.md"), which DOES match dotfiles — so generated
# dot-reports must be listed here explicitly or they get indexed as memories.
# memory_check.py uses glob.glob("*.md"), which does NOT match dotfiles, so anything
# missed here shows up there as a phantom "index entry points to a missing file"
# (the file exists; that checker just cannot see it). .memory_lint_report.md was
# missed when the lint script was added and produced exactly that false positive.
NON_MEMORY = {
    "MEMORY.md", "README.md", "IMPLEMENT-MEMORY-SYSTEM.md",
    "search.py", "distill.py", "queue_session.sh",
    "memory_audit.py", ".memory_audit_report.md",
    "memory_check.py", ".memory_lint_report.md",
    "PLAN-2026-08-13-memory-freshness.md",
}

# Max conversation chars sent to distillation prompt (~12k tokens).
MAX_CONV_CHARS = 50_000

# Max messages extracted from JSONL (last N user+assistant pairs).
MAX_MESSAGES = 80

# Timeout for Claude Max proxy HTTP request (seconds).
DISTILL_TIMEOUT = 180


# ── JSONL parsing ─────────────────────────────────────────────────────────────

def _content_to_text(content) -> str:
    """
    Claude Code stores message content as either a plain string or a list of
    content blocks ({"type": "text", "text": "..."}, {"type": "tool_use", ...}).
    Extract only the text parts.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            block.get("text", "")
            for block in content
            if block.get("type") == "text"
        )
    return str(content)


def extract_conversation(jsonl_path: Path) -> str:
    """
    Parse a Claude Code session JSONL and return a readable conversation string.

    Includes only user and assistant messages. Skips:
    - Slash command invocations (<command-message> / <command-name>)
    - Tool call blocks (noisy, not useful for distillation)
    - Empty messages

    Truncates to MAX_MESSAGES × 2 entries and MAX_CONV_CHARS total.
    """
    messages = []

    with open(jsonl_path, encoding="utf-8") as f:
        for raw_line in f:
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                entry = json.loads(raw_line)
            except json.JSONDecodeError:
                continue

            entry_type = entry.get("type")
            msg = entry.get("message", {})

            if entry_type == "user":
                text = _content_to_text(msg.get("content", "")).strip()
                # Skip internal command messages
                if not text or text.startswith("<command"):
                    continue
                messages.append(f"USER: {text[:1_000]}")

            elif entry_type == "assistant":
                text = _content_to_text(msg.get("content", "")).strip()
                if not text:
                    continue
                messages.append(f"ASSISTANT: {text[:600]}")

    # Take last MAX_MESSAGES entries, then truncate by char count
    tail = messages[-MAX_MESSAGES:]
    joined = "\n\n".join(tail)
    return joined[:MAX_CONV_CHARS]


# ── Distillation prompt ───────────────────────────────────────────────────────

_PROMPT_PREFIX = """\
You are extracting long-term memories from a completed Claude Code session.

A "memory" is information that will genuinely help Claude assist this user in a
FUTURE session — not in the session being analyzed. Ask yourself: "Would a Claude
instance with no other context benefit from knowing this?"

=== SAVE: what qualifies ===
• User preferences, expertise, working style that generalise across all sessions
• Explicit corrections ("don't do X", "stop Y") — highest priority
• Confirmed approaches the user validated ("yes exactly", "perfect")
• Ongoing project context: key decisions, constraints, external deadlines
• Reference pointers: where specific information lives (service URLs, file paths
  to configs, external tools) that Claude would otherwise have to rediscover

=== DO NOT SAVE ===
• Which file was edited or which bug was fixed (ephemeral task state)
• Things already documented in CLAUDE.md (codebase structure, commands)
• Things obvious from the code itself
• Generic coding advice or obvious best practices
• Session-specific details irrelevant in 2 weeks

=== MEMORY TYPES ===
user       — who the user is: role, expertise, preferences, working style
feedback   — how Claude should behave: corrections + validated approaches
project    — ongoing work: decisions, architecture, external constraints
reference  — where to find things in external systems

=== OUTPUT FORMAT — CRITICAL ===
Output ONLY a raw JSON array. No prose, no explanations, no markdown, no text before or after.
If nothing is worth saving, output exactly two characters: []
Do not explain your reasoning. Do not describe what you found. Only output the JSON array.

Each element when saving:
{
  "action": "create",
  "type": "user|feedback|project|reference",
  "filename": "descriptive_slug.md",
  "name": "Memory name (≤60 chars)",
  "description": "One-line index entry (≤120 chars)",
  "body": "Full memory body.\\nFor feedback/project types include **Why:** and **How to apply:** lines."
}

=== SESSION ===
"""

def build_prompt(conversation: str, session_date: str = "") -> str:
    # Concatenate directly — do NOT use .format() or f-strings here.
    # Sessions routinely contain JSON/code with {curly braces} which would
    # cause KeyError if passed through str.format().
    header = f"Session date: {session_date}\n\n" if session_date else ""
    return _PROMPT_PREFIX + header + conversation


# ── Calling distillation backends ─────────────────────────────────────────────

# Primary: local Claude Max proxy (OpenAI-compatible, backed by Claude.ai Max subscription).
CLAUDE_MAX_URL = "http://localhost:3456/v1/chat/completions"
DISTILL_MODEL  = "claude-haiku-4"

# Fallback: local Ollama model — used when Claude Max proxy is unreachable.
OLLAMA_FALLBACK_URL   = "http://localhost:11434/api/chat"
OLLAMA_FALLBACK_MODEL = "qwen3.5:9b-128k"
OLLAMA_TIMEOUT        = 300  # seconds — local inference is slower than the proxy


def _parse_distillation_output(output: str, backend: str) -> list[dict] | None:
    """
    Parse raw LLM text into a list of memory action dicts.

    Returns:
      list[dict]  — actions extracted (may be [])
      None        — unrecoverable parse failure
    """
    # Strip outermost markdown code fence if present (not re.MULTILINE — avoids
    # stripping backticks inside JSON body fields containing code examples).
    output = re.sub(r"\A\s*```(?:json)?\s*\n", "", output)
    output = re.sub(r"\n```\s*\Z",             "", output)
    output = output.strip()

    try:
        actions = json.loads(output)
        if not isinstance(actions, list):
            print(f"[distill] [{backend}] Unexpected response shape (not a list)", file=sys.stderr)
            return None
        return actions  # may be [] — "nothing to save" is a valid LLM response
    except json.JSONDecodeError as e:
        # If the output contains no JSON array bracket at all, the model returned
        # prose instead of JSON — treat as "nothing to save" rather than a hard failure.
        if "[" not in output:
            print(f"[distill] [{backend}] Model returned prose (no JSON array) — treating as nothing to save.")
            return []
        print(f"[distill] [{backend}] JSON parse error: {e}", file=sys.stderr)
        print(f"[distill] [{backend}] Raw output: {output[:500]}", file=sys.stderr)
        return None


def _call_claude_max(prompt: str) -> str:
    """
    Call the Claude Max proxy. Returns the raw text response.
    Raises on any error (connection failure, HTTP error, bad response shape).
    """
    import urllib.request
    payload = json.dumps({
        "model": DISTILL_MODEL,
        "max_tokens": 4096,
        "messages": [{"role": "user", "content": prompt}],
    }).encode()
    req = urllib.request.Request(
        CLAUDE_MAX_URL,
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=DISTILL_TIMEOUT) as resp:
        data = json.loads(resp.read())

    if "error" in data:
        raise RuntimeError(f"proxy error: {data['error']}")
    if not data.get("choices"):
        raise RuntimeError(f"no choices in response: {str(data)[:200]}")
    return data["choices"][0]["message"]["content"].strip()


def _call_ollama(prompt: str) -> str:
    """
    Call the local Ollama fallback model. Returns the raw text response.
    Raises on any error.
    """
    import urllib.request
    payload = json.dumps({
        "model": OLLAMA_FALLBACK_MODEL,
        "stream": False,
        "messages": [{"role": "user", "content": prompt}],
    }).encode()
    req = urllib.request.Request(
        OLLAMA_FALLBACK_URL,
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=OLLAMA_TIMEOUT) as resp:
        data = json.loads(resp.read())

    return data["message"]["content"].strip()


def run_distillation(conversation: str, session_date: str = "") -> list[dict] | None:
    """
    Distill a conversation into memory actions.

    Tries the Claude Max proxy first; if that raises any exception (proxy down,
    connection refused, timeout), falls back to the local Ollama model.

    Returns:
      list[dict]  — memory actions (may be empty if LLM found nothing to save)
      None        — both backends failed (caller should NOT mark as processed)
    """
    prompt = build_prompt(conversation, session_date)

    # --- Primary: Claude Max proxy ---
    try:
        output = _call_claude_max(prompt)
        return _parse_distillation_output(output, "claude-max")
    except Exception as e:
        print(f"[distill] Claude Max proxy unavailable ({e}), trying Ollama fallback…", file=sys.stderr)

    # --- Fallback: local Ollama ---
    try:
        output = _call_ollama(prompt)
        return _parse_distillation_output(output, "ollama")
    except Exception as e:
        print(f"[distill] Ollama fallback also failed: {e}", file=sys.stderr)
        return None


# ── Applying memory actions ───────────────────────────────────────────────────

_MEMORY_TEMPLATE = """\
---
name: {name}
description: {description}
metadata:
  type: {type}
{provenance}---

{body}
"""

# ── Provenance ────────────────────────────────────────────────────────────────
#
# Field names and values mirror ai_memory/provenance.py (the Provenance dataclass)
# exactly, so a file written here round-trips through
# ai_memory.learn._parse_provenance_frontmatter without a second schema.
#
# `provenance:` is a TOP-LEVEL frontmatter key. That parser stops at the first
# unindented line, so nesting this under `metadata:` would make it invisible.
#
# WHY THIS EXISTS: a memory is written by an LLM reading a transcript that may
# have ingested web pages, and one poisoned write persists across every future
# session — unlike a prompt injection, which dies with its session. Recording what
# a memory was distilled from is what makes a bad entry auditable after the fact.
#
# Trust is evidence-based and deliberately never "trusted": a session's use of an
# external-content tool is provable, its *absence* of contamination is not. So a
# session that fetched external content is "untrusted"; everything else is
# "unknown" — an honest "not established", not a clean bill of health.
#
# Bash and Read are deliberately NOT ingestion signals, despite both carrying
# untrusted bytes. Measured over 7 days of transcripts: Bash 4417, Read 621
# against WebFetch 73, WebSearch 38, claude-in-chrome 32. Counting them would mark
# effectively every memory untrusted, and a flag that is always on carries no
# information.
_INGESTION_TOOLS = ("WebFetch", "WebSearch", "mcp__fetch", "mcp__claude-in-chrome__")


def ingestion_signals(jsonl_path: Path) -> list[str]:
    """External-content tools used in this session — evidence for `trust`."""
    try:
        raw = jsonl_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return [t for t in _INGESTION_TOOLS if f'"name":"{t}' in raw]


def build_provenance(jsonl_path: Path) -> str:
    """Render the nested `provenance:` frontmatter block for one session."""
    import datetime as _dt

    signals = ingestion_signals(jsonl_path)
    lines = [
        "provenance:",
        "  source: learner",
        f"  trust: {'untrusted' if signals else 'unknown'}",
        f"  session_id: {jsonl_path.stem}",
        f"  original_source: {jsonl_path}",
        f"  written_at: {_dt.datetime.now(_dt.timezone.utc).isoformat()}",
    ]
    if signals:
        lines.append(f"  signals: [{', '.join(signals)}]")
    return "\n".join(lines) + "\n"


def apply_action(
    action: dict,
    session_mtime: float | None = None,
    provenance: str = "",
) -> bool:
    """
    Write or update a memory file. Returns True if a file was written.

    Validates required fields. If the target file already exists AND was modified
    after the session being distilled (i.e. a human/agent hand-edited it since),
    the distillation is treated as a *suggestion*, not an overwrite: it is written
    to a `<filename>.suggested` sidecar and the live file is left untouched.

    Rationale: distillation regenerates bodies from a lossy, tool-stripped
    transcript, so exact paths/commands that lived in tool I/O are frequently lost
    and hallucinated back to conventional defaults. A later hand-edit is
    authoritative and must not be clobbered.
    """
    required = {"action", "type", "filename", "name", "description", "body"}
    if not required.issubset(action):
        missing = required - action.keys()
        print(f"[distill] Skipping action with missing fields: {missing}", file=sys.stderr)
        return False

    mem_type = action["type"]
    if mem_type not in {"user", "feedback", "project", "reference"}:
        print(f"[distill] Unknown memory type: {mem_type!r}", file=sys.stderr)
        return False

    filename = action["filename"]
    # Safety: keep only safe filename characters
    filename = re.sub(r"[^\w\-.]", "_", filename)
    if not filename.endswith(".md"):
        filename += ".md"

    target = MEMORY_DIR / filename
    content = _MEMORY_TEMPLATE.format(
        name        = action["name"],
        description = action["description"],
        type        = mem_type,
        provenance  = provenance,
        body        = action["body"].strip(),
    )

    # Protect files hand-edited after the session — write a suggestion sidecar
    # instead of overwriting. (Ongoing sessions whose JSONL is still being appended
    # are the one case this can't distinguish; distilling a live session is itself
    # the anomaly.)
    if (
        target.exists()
        and session_mtime is not None
        and target.stat().st_mtime > session_mtime
    ):
        sidecar = target.with_name(target.name + ".suggested")
        sidecar.write_text(content, encoding="utf-8")
        print(
            f"[distill] Skipped (hand-edited after session): {filename} "
            f"→ wrote {sidecar.name} for review"
        )
        return False

    verb = "Updated" if target.exists() else "Created"
    target.write_text(content, encoding="utf-8")
    print(f"[distill] {verb}: {filename}")
    return True


# ── Retrieve-then-decide ──────────────────────────────────────────────────────
#
# WHY: measured 2026-09-13, this distiller had written 141 memories and updated 4.
# It proposes every action blind to what is already stored, so a finding about an
# existing subject becomes a second file instead of a correction. The same fact —
# the trailing-stop suite's size — had five divergent cached copies across
# CLAUDE.md, ~/trading/CLAUDE.md and three memories, and none was updated as the
# suite grew. This is the write-path half of that failure.
#
# THE GATE IS DERIVED, NOT CHOSEN. Querying all 144 memories by their own
# `description` on 2026-09-13 (self ranked #1 for 144/144):
#
#   same memory (true positive):  min 0.812  med 0.891  max 0.934
#   best other  (adjacent)     :  med 0.653  p75 0.699  p90 0.740  max 0.841
#
# The true-positive row is OPTIMISTIC — a query built from a memory's own
# description is near-identical text, so a freshly written action scores lower.
# The trustworthy half is the adjacent row. Hence 0.75 rather than the 0.80 the
# table superficially favours: adjacent p75 is 0.699, the measured cost is one
# extra call on 13/144 (9%) of actions, and it leaves headroom under the
# optimistic floor for paraphrase. Near-misses are logged so the number can be
# re-derived from real traffic instead of staying a frozen guess.
MERGE_GATE      = 0.75
MERGE_NEAR_MISS = 0.65


def find_related(action: dict, search_fn=None) -> "tuple[Path, float] | None":
    """The existing memory this action may be a correction to, or None.

    Only the best non-self candidate is considered: if the closest thing in the
    corpus is not the same subject, a lower-ranked one will not be either.
    """
    if search_fn is None:
        try:
            sys.path.insert(0, str(Path(__file__).parent))
            import search as _search
            search_fn = _search.search
        except Exception as e:
            print(f"[distill] retrieval unavailable ({e}) — creating without a merge check",
                  file=sys.stderr)
            return None

    query = f"{action.get('name', '')}. {action.get('description', '')}".strip()
    try:
        results = search_fn(query, top_n=3)
    except Exception as e:
        print(f"[distill] retrieval failed ({e}) — creating without a merge check", file=sys.stderr)
        return None

    target = re.sub(r"[^\w\-.]", "_", action.get("filename", ""))
    if not target.endswith(".md"):
        target += ".md"

    for score, path, _content in results:
        path = Path(path)
        if path.name == target:
            continue                      # updating its own target is the existing path
        if score >= MERGE_GATE:
            return path, score
        if score >= MERGE_NEAR_MISS:
            print(f"[distill] merge near-miss {score:.3f} {path.name} "
                  f"(gate {MERGE_GATE}) — creating as new")
        return None
    return None


# Concatenated, never .format()ed — memory bodies routinely contain {curly braces}.
_MERGE_PROMPT_PREFIX = """\
Decide whether a newly distilled finding CORRECTS an existing memory or is a separate subject.

Answer "update" when the finding concerns the same subject as the existing memory: a newer
measurement, a corrected value, a resolved state, a material new detail.
Answer "new" when it is a different subject that merely shares vocabulary.

When "update":
  - "description" REPLACES the existing memory's one-line description. It loads into every
    session, so it must be true as of this finding. Under 120 characters, no line breaks.
  - "observation" is a short markdown fragment appended to the memory as a dated observation.
    State what was measured or decided. Do NOT restate the memory, and do NOT rewrite its body.

Output ONLY a raw JSON object — no prose, no markdown fence:
{"verdict": "update" or "new", "description": "...", "observation": "..."}

=== EXISTING MEMORY ===
"""


def decide_merge(existing_content: str, action: dict, call_fn=None) -> "dict | None":
    """Ask the model whether `action` updates this memory. None on any failure."""
    prompt = (
        _MERGE_PROMPT_PREFIX
        + existing_content.strip()
        + "\n\n=== NEWLY DISTILLED FINDING ===\n"
        + f"name: {action.get('name', '')}\n"
        + f"description: {action.get('description', '')}\n\n"
        + action.get("body", "").strip() + "\n"
    )

    for fn in ([call_fn] if call_fn else [_call_claude_max, _call_ollama]):
        try:
            raw = fn(prompt)
        except Exception as e:
            print(f"[distill] merge decision call failed ({e})", file=sys.stderr)
            continue
        try:
            m = re.search(r"\{.*\}", raw, re.S)
            data = json.loads(m.group(0) if m else raw)
        except Exception as e:
            print(f"[distill] merge decision unparseable ({e}): {raw[:120]!r}", file=sys.stderr)
            continue
        if isinstance(data, dict) and data.get("verdict") in ("update", "new"):
            return data
    return None


def apply_update(
    path: Path,
    description: str,
    observation: str,
    session_id: str,
    session_mtime: float | None = None,
) -> bool:
    """Append a dated observation and refresh `description:`. Body prose is never rewritten.

    The body is append-only by design: distillation reconstructs text from a lossy,
    tool-stripped transcript, so exact paths and commands that lived in tool output
    cannot be regenerated faithfully. The description is replaced because that is the
    field that loads into every session, and therefore the one that does damage when
    it goes stale.
    """
    content = path.read_text(encoding="utf-8")

    # Re-distilling a session must not append the same observation twice.
    if session_id and f"session {session_id}" in content:
        print(f"[distill] Observation from session {session_id} already in {path.name}")
        return False

    import datetime as _dt
    date = _dt.datetime.now(_dt.timezone.utc).date().isoformat()
    block = f"\n## Observed {date} (distilled, session {session_id})\n\n{observation.strip()}\n"
    new = content.rstrip("\n") + "\n" + block

    if description:
        one_line = " ".join(description.split())
        new = re.sub(r"^description:.*$", f"description: {one_line}", new, count=1, flags=re.M)

    # Same hand-edit protection as apply_action: a description swap is a real overwrite.
    if session_mtime is not None and path.stat().st_mtime > session_mtime:
        sidecar = path.with_name(path.name + ".suggested")
        sidecar.write_text(new, encoding="utf-8")
        print(f"[distill] Skipped update (hand-edited after session): {path.name} "
              f"→ wrote {sidecar.name} for review")
        return False

    path.write_text(new, encoding="utf-8")
    print(f"[distill] Updated (observation appended): {path.name}")
    return True


def handle_action(
    action: dict,
    session_mtime: float | None = None,
    provenance: str = "",
    session_id: str = "",
    search_fn=None,
    call_fn=None,
) -> str:
    """Route one distilled action. Returns "updated", "created" or "skipped".

    Every failure in the merge path falls through to creation: this can add
    updates, it can never lose a memory.
    """
    related = find_related(action, search_fn=search_fn)
    if related is not None:
        path, score = related
        try:
            existing = path.read_text(encoding="utf-8")
        except OSError as e:
            print(f"[distill] cannot read merge candidate {path.name} ({e})", file=sys.stderr)
            existing = None
        if existing is not None:
            decision = decide_merge(existing, action, call_fn=call_fn)
            if decision and decision["verdict"] == "update":
                print(f"[distill] merge candidate {path.name} ({score:.3f}) → update")
                if apply_update(path, decision.get("description", ""),
                                decision.get("observation", ""), session_id, session_mtime):
                    return "updated"
                return "skipped"

    return "created" if apply_action(action, session_mtime, provenance) else "skipped"


# ── MEMORY.md index ───────────────────────────────────────────────────────────

_TYPE_TAG = {
    "user":      "[U]",
    "feedback":  "[F]",
    "project":   "[P]",
    "reference": "[R]",
}

# MEMORY.md is auto-loaded into every session and truncated at 200 LINES — not at a
# byte size. Measured 2026-08-15 against claude-code 2.1.220 by loading a synthetic
# index through the `autoMemoryDirectory` setting: a 260-line / 1838-byte MEMORY.md
# arrived cut at exactly line 200, with NO truncation marker in context. The same run
# proves the byte path is irrelevant here — a real 14975-byte index loads complete.
#
# CORRECTION: the "~24.4KB auto-load cap" this block used to cite does not exist for
# this file, so neither this cap nor the 2026-07-13 / 2026-08-04 reductions below ever
# bought a single line of headroom. One memory is one index line, so the ONLY thing
# that creates headroom is FEWER MEMORY FILES — merging or pruning. Shortening hooks
# cannot help. Do not lower INDEX_HOOK_MAX again hoping to reclaim margin.
#
# The cap is still worth keeping for what it actually does: holding index lines short
# enough to stay readable and cheap in context. Full description stays in the memory
# file; the index is only a pointer.
#
# The real limit is enforced by memory_check.py (LINE_LIMIT=200, warn at 170); see
# reference_memory_system.md for the measurement.
INDEX_HOOK_MAX = 42  # readability/context-cost cap only — NOT a truncation guard (see above)


def _index_hook(description: str) -> str:
    """Trim a memory's description to a short index hook at a word boundary."""
    d = description.strip()
    if len(d) >= 2 and d[0] == d[-1] == '"':   # drop wrapping quotes the distiller adds
        d = d[1:-1].strip()
    if len(d) <= INDEX_HOOK_MAX:
        return d
    return d[:INDEX_HOOK_MAX].rsplit(" ", 1)[0].rstrip(" ,;.—-") + "…"


def _stale_marker(content: str) -> str:
    """Return a visible confidence flag for the index line, or "".

    The failure this exists for: on 2026-08-12 a push resolved a repo divergence
    and the memory describing it stayed present-tense. Its index line still read
    "is 80 commits behind origin", and MEMORY.md is what loads into every
    session — so the stale claim was the first thing read and acted on. A queue
    nobody reads would not have prevented that; the warning has to be where the
    reading happens.

    Three sources, checked in order of authority:

      1. `stale_since:`         written by the state watcher when a fingerprint moves;
                                superseded once `verified:`/`observed:` is later
      2. `decay:` + `observed:` decay classes (never/event/slow/fast/live)
      3. `volatility:`+`verified:`  legacy scheme, still used by memory_audit.py

    Both schemes are supported so migration can be gradual; 13 memories carried
    the legacy fields on 2026-08-13 and are not broken by this.

    This never alters the memory's claim — it only marks confidence in it.
    """
    import datetime as _dt

    # Fields come from the frontmatter only — the block memory_audit.py and memory_mark.py
    # read — so a `verified:` or `ttl_days:` line quoted in a memory's body cannot change
    # the marker (found in review, 2026-09-10).
    end = content.find("\n---", 3) if content.startswith("---") else -1
    fm = content[:end + 1] if end != -1 else ""

    def _when(field):
        v = re.search(rf"^\s*{field}:\s*(\S+)", fm, re.M)
        if not v:
            return None
        try:
            d = _dt.datetime.fromisoformat(v.group(1).replace("Z", "+00:00"))
        except ValueError:
            return None
        if d.tzinfo is None:
            d = d.replace(tzinfo=_dt.timezone.utc)
        return d

    def _age(field):
        d = _when(field)
        return None if d is None else (_dt.datetime.now(_dt.timezone.utc) - d).days

    # A mark is closed by re-deriving: a `verified:`/`observed:` later than the mark
    # supersedes it. Until 2026-09-10 only `memory_mark.py --clear` removed a mark and
    # nothing user-facing said so, while the memory-check skill's remediation ("update
    # verified:") left the flag in place. A bare date reads as 00:00 UTC, so re-verifying
    # on the day of the mark keeps the flag — `--clear` covers that case.
    # memory_mark.py applies the same rule when deciding whether to re-mark.
    m = re.search(r"^\s*stale_since:\s*(\S+)", fm, re.M)
    if m:
        marked = _when("stale_since")
        confirmed = [d for d in (_when("verified"), _when("observed")) if d]
        if not (marked and confirmed and max(confirmed) > marked):
            return f"  **STALE since {m.group(1)[:10]} — re-derive**"

    decay = re.search(r"^\s*decay:\s*(\w+)", fm, re.M)
    if decay:
        cls = decay.group(1).lower()
        if cls == "never":
            return ""                       # a past-tense record cannot rot
        if cls == "event":
            return ""                       # only stale_since flags these; no time component
        if cls == "live":
            return "  **LIVE — derive, do not trust this line**"
        ttl = {"fast": 7, "slow": 90}.get(cls)
        age = _age("observed")
        if ttl and age is not None and age > ttl:
            return f"  **UNVERIFIED {age}d (ttl {ttl}d)**"
        return ""

    vol = re.search(r"^\s*volatility:\s*(\w+)", fm, re.M)
    if vol:
        ttl = {"high": 3, "medium": 7, "low": 30}.get(vol.group(1).lower())
        # Per-file override, as memory_audit.py applies it — `ttl_days: 0` included, which
        # the audit treats as "stale after a day". Without it the two disagreed: measured
        # 2026-09-10, kraken_funded_capital_pnl_baseline (low, ttl_days: 14, 15 days old)
        # was stale in the audit and unflagged here.
        override = re.search(r"^\s*ttl_days:\s*[\"']?(\d+)[\"']?\s*$", fm, re.M)
        if ttl is not None and override:
            ttl = int(override.group(1))
        age = _age("verified")
        if ttl is not None and age is not None and age > ttl:
            return f"  **UNVERIFIED {age}d (ttl {ttl}d)**"
    return ""


def rebuild_index() -> None:
    """
    Rebuild MEMORY.md from all .md files in the memory directory.

    Each entry is prefixed with a type tag ([U]ser, [F]eedback, [P]roject, [R]eference)
    so Claude can scan the index without opening files. Project entries also include
    the file's modification date so stale memories are immediately visible.
    """
    import datetime

    # Non-recursive by design: archive/ holds resolved memories and must not be
    # indexed. PLAN-* are design documents that live here for convenience.
    candidates = sorted(
        f for f in MEMORY_DIR.glob("*.md")
        if f.name not in NON_MEMORY and not f.name.startswith("PLAN-")
    )

    # A dot-prefixed .md that is not in NON_MEMORY is a mistake, not a memory:
    # every generator that writes one here (audit, lint) is listed there. Path.glob
    # matches dotfiles, so indexing it produces an entry memory_check.py can never
    # resolve — its glob.glob does not match dotfiles, so the file is invisible to
    # it and the entry reads as "index entry points to a missing file" forever.
    # Measured 2026-09-08: .claude_ai-memory-system-setup.md, a memory saved with a
    # leading dot, did exactly that. Skip it and say so — a silent skip is how the
    # name would stay wrong.
    files = []
    for f in candidates:
        if f.name.startswith("."):
            print(f"[distill] skipped dot-prefixed {f.name} — rename it without the "
                  "leading dot if it is a memory, add it to NON_MEMORY if it is not")
            continue
        files.append(f)

    entries = []
    for f in files:
        content = f.read_text(encoding="utf-8")
        name        = f.stem.replace("_", " ")
        description = ""
        mem_type    = ""

        if content.startswith("---"):
            name_m = re.search(r"^name:\s*(.+)$",        content, re.MULTILINE)
            desc_m = re.search(r"^description:\s*(.+)$", content, re.MULTILINE)
            type_m = re.search(r"^[ \t]*type:\s*(.+)$",  content, re.MULTILINE)
            if name_m:
                name = name_m.group(1).strip()
            if desc_m:
                description = desc_m.group(1).strip()
            if type_m:
                mem_type = type_m.group(1).strip()

        tag = _TYPE_TAG.get(mem_type, "   ")

        # Show a date for project and feedback memories — both decay over time.
        # Reference and user memories are more timeless so dates add noise there.
        #
        # Prefer the date the FACT was observed over the file's mtime. mtime is a
        # file property, not a claim property: editing a memory for any reason —
        # adding a tag, fixing a typo — resets it and makes a stale fact look
        # fresh. Measured 2026-08-13: coinbase_zec_bot_stopped carried
        # `verified: 2026-05-09` while its index line read (2026-08-13), because
        # it had been touched that morning to add a volatility tag. 96 days of
        # staleness rendered as same-day.
        date_suffix = ""
        if mem_type in ("project", "feedback"):
            observed = re.search(r"^\s*(?:observed|verified):\s*(\d{4}-\d\d-\d\d)",
                                 content, re.MULTILINE)
            mdate = (observed.group(1) if observed
                     else datetime.date.fromtimestamp(f.stat().st_mtime))
            date_suffix = f" ({mdate})"

        # MEMORY.md is a POINTER index, not a summary. Dropping the description hook
        # saves ~1,580 tokens of EVERY session's context, and nothing is lost — the
        # description still lives in each memory's frontmatter, one Read away. That
        # context saving is the whole justification and it still stands.
        #
        # The original 2026-08-13 rationale also claimed the hook "pushed the file to
        # 91% of the 24.4KB auto-load cap". That cap does not exist for this file
        # (measured 2026-08-15 — truncation is at 200 LINES, bytes are not checked),
        # so the byte-percentage half of the argument was never load-bearing. Keep the
        # change for the token cost; do not cite a byte cap to justify further trims.
        line = f"- {tag} [{name}]({f.name}){date_suffix}{_stale_marker(content)}"
        entries.append(line)

    index_content = "\n".join(entries) + "\n"
    (MEMORY_DIR / "MEMORY.md").write_text(index_content, encoding="utf-8")
    print(f"[distill] MEMORY.md rebuilt: {len(entries)} entr{'y' if len(entries)==1 else 'ies'}")


# ── Session processing ────────────────────────────────────────────────────────

def process_session(jsonl_path: Path) -> bool:
    """
    Distill one session JSONL → apply memory actions → return True on success.
    """
    if not jsonl_path.exists():
        print(f"[distill] JSONL not found: {jsonl_path}", file=sys.stderr)
        return False

    print(f"[distill] Processing: {jsonl_path.name}")

    # Derive session date from the JSONL file's modification time.
    import datetime
    session_date = datetime.date.fromtimestamp(jsonl_path.stat().st_mtime).isoformat()

    conversation = extract_conversation(jsonl_path)
    if not conversation.strip():
        print("[distill] No conversation content extracted, skipping.")
        return True  # Not an error — just an empty/system-only session

    actions = run_distillation(conversation, session_date)
    if actions is None:
        print("[distill] Distillation failed (request/parse error).", file=sys.stderr)
        return False  # Don't mark as processed — allow retry
    if not actions:
        print("[distill] No memories to save.")
        rebuild_index()  # Always rebuild — manual deletions must be reflected
        return True

    session_mtime = jsonl_path.stat().st_mtime
    provenance = build_provenance(jsonl_path)
    saved = updated = 0
    for action in actions:
        outcome = handle_action(action, session_mtime, provenance, jsonl_path.stem)
        if outcome == "created":
            saved += 1
        elif outcome == "updated":
            updated += 1

    print(f"[distill] Saved {saved} memory file(s), updated {updated}.")
    rebuild_index()  # Always rebuild regardless of save count
    return True


# ── Queue processing ──────────────────────────────────────────────────────────

def process_queue() -> None:
    """
    Process all sessions listed in .distill_queue that haven't been processed yet.
    Uses a lock file to prevent concurrent runs. Marks processed sessions in
    .distill_processed so they're skipped on subsequent runs.
    """
    if LOCK_FILE.exists():
        age = time.time() - LOCK_FILE.stat().st_mtime
        if age < 600:  # 10 min — stale lock if older
            print("[distill] Another distillation is running, exiting.")
            return
        print("[distill] Removing stale lock file.")
        LOCK_FILE.unlink()

    if not QUEUE_FILE.exists():
        print("[distill] Queue is empty.")
        return

    queued = [
        l.strip() for l in QUEUE_FILE.read_text().splitlines()
        if l.strip()
    ]

    processed = set()
    if PROCESSED_FILE.exists():
        processed = set(PROCESSED_FILE.read_text().splitlines())

    pending = [p for p in queued if p not in processed]
    if not pending:
        # Queue may still have stale entries even if nothing is pending —
        # prune it now so it doesn't grow indefinitely.
        still_queued = [p for p in queued if p not in processed]
        if len(still_queued) < len(queued):
            QUEUE_FILE.write_text("\n".join(still_queued) + ("\n" if still_queued else ""))
        print("[distill] All queued sessions already processed.")
        return

    # Load per-session failure counts so repeatedly failing sessions don't block the queue.
    failures: dict[str, int] = {}
    if FAILURES_FILE.exists():
        try:
            failures = json.loads(FAILURES_FILE.read_text())
        except (json.JSONDecodeError, OSError):
            failures = {}

    print(f"[distill] Processing {len(pending)} queued session(s).")
    LOCK_FILE.write_text(str(time.time()))

    try:
        newly_processed = []
        for path_str in pending:
            fail_count = failures.get(path_str, 0)
            if fail_count >= MAX_RETRIES:
                print(
                    f"[distill] Giving up on {Path(path_str).name} "
                    f"(failed {fail_count}×) — marking processed.",
                    file=sys.stderr,
                )
                newly_processed.append(path_str)
                failures.pop(path_str, None)
                continue

            success = process_session(Path(path_str))
            if success:
                newly_processed.append(path_str)
                failures.pop(path_str, None)  # reset on success
            else:
                failures[path_str] = fail_count + 1
                print(
                    f"[distill] {Path(path_str).name} failed "
                    f"({failures[path_str]}/{MAX_RETRIES})",
                    file=sys.stderr,
                )

        # Persist updated failure counts.
        if failures:
            FAILURES_FILE.write_text(json.dumps(failures, indent=2))
        elif FAILURES_FILE.exists():
            FAILURES_FILE.unlink()

        if newly_processed:
            processed.update(newly_processed)
            still_pending = [p for p in queued if p not in processed]
            QUEUE_FILE.write_text("\n".join(still_pending) + ("\n" if still_pending else ""))
            PROCESSED_FILE.write_text("\n".join(sorted(processed)) + "\n")

    finally:
        LOCK_FILE.unlink(missing_ok=True)


# ── CLI ───────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Distill Claude Code session memories",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "session",
        nargs="?",
        type=Path,
        help="Path to session .jsonl file to process directly",
    )
    parser.add_argument(
        "--queue",
        action="store_true",
        help="Process all sessions in .distill_queue",
    )
    parser.add_argument(
        "--rebuild-index",
        action="store_true",
        help="Rebuild MEMORY.md without distilling",
    )
    args = parser.parse_args()

    if args.rebuild_index:
        rebuild_index()
        return

    if args.queue:
        process_queue()
        return

    if args.session:
        ok = process_session(args.session)
        sys.exit(0 if ok else 1)

    parser.print_help()
    sys.exit(1)


if __name__ == "__main__":
    main()
