from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "rlm"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from ai_memory.embed import EMBED_DIM


class _Res:
    def __init__(self, rows): self.rows = rows
    def single(self): return self.rows[0] if self.rows else None
    def __iter__(self): return iter(self.rows)


class _Sess:
    def __init__(self, rows): self.calls = []; self.rows = list(rows)
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def run(self, q, **params):
        self.calls.append((q, params)); return _Res(self.rows.pop(0) if self.rows else [])


class _Drv:
    def __init__(self, s): self.s = s
    def session(self): return self.s


def test_sync_topics_passes_the_embedder_to_sync_facts(monkeypatch):
    """Spec §4: text and vector land in ONE statement. This replaces the earlier controller
    ruling (sync_facts(embed_fn=None) then a second update_neo4j_vector/embed_fact pass, two
    transactions per Fact): sync_facts is now the script's single embedding pass, so the
    embedder is handed to it and the separate pass is gone — still one embed per topic."""
    import neo4j_learn_sync as LS
    calls = []

    def fake_sync_facts(topics, *, assistant=None, embed_fn=None):
        calls.append({"topics": topics, "assistant": assistant, "embed_fn": embed_fn})
        return len(topics)

    embedder = lambda t: [0.1] * EMBED_DIM
    monkeypatch.setattr(LS, "sync_facts", fake_sync_facts)
    monkeypatch.setattr(LS, "NEO4J_VECTOR_AVAILABLE", True)
    n = LS._sync_topics([{"name": "A"}], "Nova", embed_fn=embedder)
    assert n == 1
    assert len(calls) == 1
    assert calls[0]["embed_fn"] is embedder
    assert calls[0]["assistant"] == "Nova"
    assert not hasattr(LS, "update_neo4j_vector") and not hasattr(LS, "_sync_text_only")
    assert not hasattr(LS, "_get_embedding_with_cache")


def test_sync_topics_defaults_to_embed_text(monkeypatch):
    import neo4j_learn_sync as LS
    from ai_memory.embed import embed_text
    seen = []
    monkeypatch.setattr(LS, "sync_facts", lambda topics, *, assistant=None, embed_fn=None: seen.append(embed_fn) or len(topics))
    monkeypatch.setattr(LS, "NEO4J_VECTOR_AVAILABLE", True)
    assert LS._sync_topics([{"name": "A"}], None) == 1
    assert seen == [embed_text]


def test_sync_topics_writes_text_only_without_ollama(monkeypatch):
    """No ollama package -> the embedder is not tried; the text write still happens."""
    import neo4j_learn_sync as LS
    seen = []
    monkeypatch.setattr(LS, "sync_facts", lambda topics, *, assistant=None, embed_fn=None: seen.append(embed_fn) or len(topics))
    monkeypatch.setattr(LS, "NEO4J_VECTOR_AVAILABLE", False)
    assert LS._sync_topics([{"name": "A"}], "Nova", embed_fn=lambda t: [0.1] * EMBED_DIM) == 1
    assert seen == [None]


def test_post_sync_step_has_no_second_embedding_pass(monkeypatch):
    """_update_indexes_and_optional_extraction must not open a session to embed: with FAISS
    off and no --extract-params it touches the driver not at all."""
    import neo4j_learn_sync as LS
    monkeypatch.setattr(LS, "EMBEDDING_INDEX_AVAILABLE", False)
    monkeypatch.setattr(LS, "NEO4J_VECTOR_AVAILABLE", True)
    s = _Sess([])
    LS._update_indexes_and_optional_extraction([{"name": "A"}], _Drv(s), False)
    assert s.calls == []
