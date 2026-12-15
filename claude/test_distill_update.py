#!/usr/bin/env python3
"""
Regression tests for the retrieve-then-decide update path in distill.py.

Standalone and fully mocked: no network, no Ollama, no Claude Max proxy, and no
writes to the live memory directory. Retrieval and the decision call are both
injected, so these tests assert on distill.py's own behaviour rather than on a
model's output.

Convention matches the other tools in this directory (memory_check.py,
memory_audit.py): plain python3, no pytest, exits non-zero on failure.

Run: python3 test_distill_update.py
"""
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import distill  # noqa: E402

PASSED, FAILED = [], []


def check(name, fn):
    try:
        fn()
    except Exception as e:
        FAILED.append(name)
        print(f"  FAIL  {name}")
        print(f"          {type(e).__name__}: {e}")
    else:
        PASSED.append(name)
        print(f"  PASS  {name}")


# ── Fixtures ──────────────────────────────────────────────────────────────────

BODY = "Curated body line with an exact path /home/you/trading/x.py.\nSecond line."


def _tmpdir():
    d = Path(tempfile.mkdtemp())
    distill.MEMORY_DIR = d
    return d


def _memory(tmp, filename="existing.md", description="old description", body=BODY):
    p = tmp / filename
    p.write_text(
        f"---\nname: T\ndescription: {description}\nmetadata:\n  type: project\n---\n\n{body}\n",
        encoding="utf-8",
    )
    return p


def _action(filename="new_thing.md", description="a new finding", body="finding body"):
    return {
        "action": "create", "type": "project", "filename": filename,
        "name": "New thing", "description": description, "body": body,
    }


def _search_returning(*pairs):
    """Fake search_fn: yields (score, path, content) tuples, highest first."""
    def _fn(_query, top_n=1):
        return [(s, p, p.read_text(encoding="utf-8")) for s, p in pairs][:top_n]
    return _fn


def _decider(verdict="update", description="refreshed description", observation="- measured 274/274"):
    def _fn(_prompt):
        import json
        return json.dumps({"verdict": verdict, "description": description, "observation": observation})
    return _fn


def _failing_call(_prompt):
    raise RuntimeError("proxy down")


# ── find_related: the gate ────────────────────────────────────────────────────

def test_find_related_returns_none_below_gate():
    tmp = _tmpdir()
    existing = _memory(tmp)
    got = distill.find_related(_action(), search_fn=_search_returning((0.60, existing)))
    assert got is None, f"expected None below gate, got {got}"


def test_find_related_returns_candidate_above_gate():
    tmp = _tmpdir()
    existing = _memory(tmp)
    got = distill.find_related(_action(), search_fn=_search_returning((0.88, existing)))
    assert got is not None, "expected a candidate above the gate"
    assert got[0].name == "existing.md", f"wrong candidate: {got[0].name}"


def test_find_related_ignores_the_file_the_action_already_targets():
    tmp = _tmpdir()
    existing = _memory(tmp, "same.md")
    got = distill.find_related(_action(filename="same.md"), search_fn=_search_returning((0.95, existing)))
    assert got is None, "an action targeting its own file is not a collision"


# ── apply_update: append-only body, refreshed description ─────────────────────

def test_apply_update_preserves_body_verbatim():
    tmp = _tmpdir()
    p = _memory(tmp)
    distill.apply_update(p, "refreshed description", "- measured 274/274", "sess-1")
    after = p.read_text(encoding="utf-8")
    assert BODY in after, "curated body prose was altered"


def test_apply_update_replaces_the_description():
    tmp = _tmpdir()
    p = _memory(tmp)
    distill.apply_update(p, "refreshed description", "- measured 274/274", "sess-1")
    after = p.read_text(encoding="utf-8")
    assert "description: refreshed description" in after, "description was not refreshed"
    assert "old description" not in after, "stale description survived"


def test_apply_update_appends_observation_with_session_id():
    tmp = _tmpdir()
    p = _memory(tmp)
    distill.apply_update(p, "d", "- measured 274/274", "sess-abc")
    after = p.read_text(encoding="utf-8")
    assert "- measured 274/274" in after, "observation not appended"
    assert "sess-abc" in after, "session id not recorded in the observation block"


def test_apply_update_is_idempotent_for_the_same_session():
    tmp = _tmpdir()
    p = _memory(tmp)
    distill.apply_update(p, "d", "- measured 274/274", "sess-1")
    first = p.read_text(encoding="utf-8")
    distill.apply_update(p, "d", "- measured 274/274", "sess-1")
    assert p.read_text(encoding="utf-8") == first, "re-distilling a session double-appended"


def test_apply_update_writes_sidecar_when_target_hand_edited_after_session():
    tmp = _tmpdir()
    p = _memory(tmp)
    before = p.read_text(encoding="utf-8")
    session_mtime = time.time() - 3600          # file was touched AFTER the session
    distill.apply_update(p, "refreshed", "- obs", "sess-1", session_mtime=session_mtime)
    assert p.read_text(encoding="utf-8") == before, "hand-edited file was overwritten"
    assert (tmp / "existing.md.suggested").exists(), "no .suggested sidecar written"


# ── handle_action: routing ────────────────────────────────────────────────────

def test_handle_action_updates_existing_when_verdict_is_update():
    tmp = _tmpdir()
    existing = _memory(tmp)
    out = distill.handle_action(
        _action(), search_fn=_search_returning((0.88, existing)), call_fn=_decider("update"),
    )
    assert out == "updated", f"expected 'updated', got {out!r}"
    assert not (tmp / "new_thing.md").exists(), "a duplicate memory was created anyway"
    assert "refreshed description" in existing.read_text(encoding="utf-8")


def test_handle_action_creates_when_verdict_is_new():
    tmp = _tmpdir()
    existing = _memory(tmp)
    out = distill.handle_action(
        _action(), search_fn=_search_returning((0.88, existing)), call_fn=_decider("new"),
    )
    assert out == "created", f"expected 'created', got {out!r}"
    assert (tmp / "new_thing.md").exists(), "memory was not created"


def test_handle_action_falls_back_to_create_when_decision_call_fails():
    tmp = _tmpdir()
    existing = _memory(tmp)
    out = distill.handle_action(
        _action(), search_fn=_search_returning((0.88, existing)), call_fn=_failing_call,
    )
    assert out == "created", f"a failed decision call must not lose the memory, got {out!r}"
    assert (tmp / "new_thing.md").exists(), "memory was lost when the decision call failed"


def test_handle_action_creates_normally_when_nothing_is_related():
    tmp = _tmpdir()
    _memory(tmp)
    out = distill.handle_action(
        _action(), search_fn=_search_returning(), call_fn=_decider("update"),
    )
    assert out == "created", f"expected 'created', got {out!r}"
    assert (tmp / "new_thing.md").exists(), "memory was not created"


# ── Runner ────────────────────────────────────────────────────────────────────

TESTS = [
    ("find_related returns None below the gate", test_find_related_returns_none_below_gate),
    ("find_related returns a candidate above the gate", test_find_related_returns_candidate_above_gate),
    ("find_related ignores the action's own target file", test_find_related_ignores_the_file_the_action_already_targets),
    ("apply_update preserves body verbatim", test_apply_update_preserves_body_verbatim),
    ("apply_update replaces the description", test_apply_update_replaces_the_description),
    ("apply_update appends observation with session id", test_apply_update_appends_observation_with_session_id),
    ("apply_update is idempotent for the same session", test_apply_update_is_idempotent_for_the_same_session),
    ("apply_update writes sidecar when hand-edited", test_apply_update_writes_sidecar_when_target_hand_edited_after_session),
    ("handle_action updates on verdict=update", test_handle_action_updates_existing_when_verdict_is_update),
    ("handle_action creates on verdict=new", test_handle_action_creates_when_verdict_is_new),
    ("handle_action falls back to create on call failure", test_handle_action_falls_back_to_create_when_decision_call_fails),
    ("handle_action creates when nothing is related", test_handle_action_creates_normally_when_nothing_is_related),
]


def main():
    print("=" * 60)
    print("distill.py — retrieve-then-decide update path")
    print("=" * 60)
    for name, fn in TESTS:
        check(name, fn)
    print("=" * 60)
    print(f"Results: {len(PASSED)}/{len(TESTS)} passed, {len(FAILED)} failed")
    print("=" * 60)
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
