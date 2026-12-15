"""Reads an MCP tool can hold open must carry a Cypher timeout.

`search_vector`/`search_hybrid` already pass `timeout=get_query_timeout()`. `traverse`,
`trace_parameter`, `graph_stats` and `edge_stats` did not, so a worker thread abandoned
at the MCP 10 s deadline held its Bolt session until the *server* finished the query —
`connection_acquisition_timeout` bounds pool checkout, not an in-flight query.
"""
from neo4j import Query

import ai_memory.graph as G
import ai_memory.wordindex as W
from ai_memory._config import get_query_timeout


class _Res:
    def __init__(self, rows):
        self.rows = list(rows)

    def single(self):
        return self.rows[0] if self.rows else None

    def __iter__(self):
        return iter(self.rows)


class _Session:
    """Records every query object it is handed; returns canned rows by substring."""

    def __init__(self, script=None):
        self.queries = []
        self.script = dict(script or {})

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def run(self, query, params=None, **kw):
        self.queries.append(query)
        text = query.text if isinstance(query, Query) else query
        for key, rows in self.script.items():
            if key in text:
                return _Res(rows)
        return _Res([])


class _Driver:
    def __init__(self, session):
        self._session = session

    def session(self):
        return self._session

    def close(self):
        pass


def _assert_all_timed(session):
    assert session.queries, "no queries were issued"
    untimed = [q for q in session.queries if not isinstance(q, Query)]
    assert not untimed, f"queries issued without a timeout: {untimed}"
    assert {q.timeout for q in session.queries} == {get_query_timeout()}


def test_traverse_queries_carry_the_query_timeout():
    s = _Session({"RETURN f.name": [{"f.name": "A", "name": "A"}]})
    G.traverse("A", driver=_Driver(s), depth=1)
    _assert_all_timed(s)


def test_trace_parameter_queries_carry_the_query_timeout():
    s = _Session({"RETURN f.name AS name": [{"name": "A"}]})
    G.trace_parameter("A", "gamma", driver=_Driver(s))
    _assert_all_timed(s)


def test_graph_stats_queries_carry_the_query_timeout():
    s = _Session({"count(f) AS total_facts": [{"avg_degree": 1.0, "total_facts": 3}]})
    G.graph_stats(driver=_Driver(s))
    _assert_all_timed(s)


def test_edge_stats_queries_carry_the_query_timeout():
    s = _Session({
        "RETURN rv AS rule_version": [{"rule_version": 4, "edges": 2, "edges_current_rule": 2}],
        "AS degree": [{"degree": 1}, {"degree": 0}],
    })
    W.edge_stats(s)
    _assert_all_timed(s)


def test_edge_stats_still_returns_its_counts():
    """The timeout must not change what the stats report."""
    s = _Session({
        "RETURN rv AS rule_version": [{"rule_version": 4, "edges": 5, "edges_current_rule": 5}],
        "AS degree": [{"degree": 2}, {"degree": 0}],
    })
    out = W.edge_stats(s)
    assert out["edges"] == 5 and out["edges_stale_rule"] == 0
    assert out["rule_version"] == 4 and out["isolated"] == 1 and out["n_facts"] == 2
