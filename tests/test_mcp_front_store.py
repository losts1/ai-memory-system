"""Instance front door: settings, state store, client registry (offline; no graph, no network)."""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

ENV = {
    "AI_MEMORY_MCP_PUBLIC_URL": "https://mcp.example.net/mcp",
    "AI_MEMORY_MCP_PASSPHRASE": "correct horse battery staple",
    "AI_MEMORY_MCP_AUTH_STATE": "/tmp/does-not-matter.json",
    "AI_MEMORY_MCP_SHARED_SECRET": "s3cret-shared-with-home",
}


def test_pyproject_declares_mcp_front_extra_and_console_script():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    extras = data["project"]["optional-dependencies"]
    assert "mcp-front" in extras
    assert any(d.startswith("mcp>=2.1") for d in extras["mcp-front"])
    # the graph client must NOT be dragged onto the instance
    assert not any("neo4j" in d or "ollama" in d or "faiss" in d for d in extras["mcp-front"])
    assert data["project"]["scripts"]["ai-memory-mcp-front"] == "ai_memory_front.cli:main"


def test_mcp_front_never_imports_the_graph_client():
    """The instance holds no Bolt driver. ai_memory_front is a top-level package precisely
    so importing it can never execute ai_memory/__init__.py, which eagerly imports neo4j,
    ai_memory.search, ai_memory.learn, and friends (docs/MCP-SECURITY.md §4.1).

    Run in a fresh subprocess: this test process's sys.modules is already polluted by every
    other test module that imports ai_memory, so an in-process check can't distinguish a real
    violation from leftover cache — it would pass even if ai_memory_front did the import.

    Every module of the package is imported, not just config: importing one module proves
    nothing about the graph import someone adds to another.
    """
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys\n"
            "import ai_memory_front\n"
            "import ai_memory_front.config\n"
            "import ai_memory_front.store\n"
            "import ai_memory_front.clients\n"
            "import ai_memory_front.provider\n"
            "import ai_memory_front.consent\n"
            "import ai_memory_front.metadata\n"
            "import ai_memory_front.proxy\n"
            "import ai_memory_front.logging\n"
            "import ai_memory_front.cli\n"
            "import ai_memory_front.params\n"
            "assert 'neo4j' not in sys.modules, 'neo4j' in sys.modules\n"
            "leaked = [m for m in sys.modules if m.startswith('ai_memory.')]\n"
            "assert not leaked, leaked\n",
        ],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr


def test_load_settings_derives_issuer_resource_and_path():
    from ai_memory_front.config import load_settings
    s = load_settings(ENV)
    assert s.issuer == "https://mcp.example.net"
    assert s.resource == "https://mcp.example.net/mcp"
    assert s.mcp_path == "/mcp"


def test_load_settings_defaults_the_optional_variables():
    from ai_memory_front.config import load_settings
    s = load_settings(ENV)
    assert s.upstream == "http://127.0.0.1:8765"
    assert "claude.ai" in s.cimd_allowlist


def test_load_settings_reports_every_missing_required_variable():
    from ai_memory_front.config import ConfigError, load_settings
    with pytest.raises(ConfigError) as exc:
        load_settings({"AI_MEMORY_MCP_PUBLIC_URL": "https://mcp.example.net/mcp"})
    message = str(exc.value)
    assert "AI_MEMORY_MCP_PASSPHRASE" in message
    assert "AI_MEMORY_MCP_SHARED_SECRET" in message


def test_load_settings_rejects_a_non_https_public_url():
    from ai_memory_front.config import ConfigError, load_settings
    with pytest.raises(ConfigError, match="https"):
        load_settings(dict(ENV, AI_MEMORY_MCP_PUBLIC_URL="http://mcp.example.net/mcp"))


def test_load_settings_rejects_a_public_url_without_a_path():
    from ai_memory_front.config import ConfigError, load_settings
    with pytest.raises(ConfigError, match="path"):
        load_settings(dict(ENV, AI_MEMORY_MCP_PUBLIC_URL="https://mcp.example.net"))


def test_load_settings_parses_a_custom_cimd_allowlist():
    from ai_memory_front.config import load_settings
    s = load_settings(dict(ENV, AI_MEMORY_MCP_CIMD_ALLOWLIST=" claude.ai , example.test "))
    assert s.cimd_allowlist == ("claude.ai", "example.test")


def test_load_settings_rejects_a_public_url_with_userinfo():
    from ai_memory_front.config import ConfigError, load_settings
    with pytest.raises(ConfigError):
        load_settings(dict(ENV, AI_MEMORY_MCP_PUBLIC_URL="https://u:p@mcp.example.net/mcp"))


# --- state store -----------------------------------------------------------

import os
import stat


def test_token_hash_is_sha256_hex_and_never_the_token():
    import hashlib
    from ai_memory_front.store import token_hash
    assert token_hash("abc") == hashlib.sha256(b"abc").hexdigest()
    assert "abc" not in token_hash("abc")


def test_new_token_is_long_and_unique():
    from ai_memory_front.store import new_token
    a, b = new_token(), new_token()
    assert a != b and len(a) >= 40


def test_store_file_is_created_mode_600(tmp_path):
    from ai_memory_front.store import AuthStore
    path = tmp_path / "auth.json"
    store = AuthStore(str(path))
    store.put_client("c1", {"client_id": "c1", "kind": "dcr", "expires_at": 1e12})
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_store_refuses_a_second_write_through_a_permissive_file(tmp_path):
    """A file widened after the first write is refused, not silently re-secured: the
    store must never read (and thereby carry forward into a new write) a file another
    user or process could have altered. Supersedes the old
    test_store_file_stays_600_after_a_second_write, which asserted the store would
    silently repair a 0o644 file -- that is exactly the fail-open behaviour fix round 1
    (Important #4) removes. Initial-write permissions are still covered by
    test_store_file_is_created_mode_600."""
    from ai_memory_front.store import AuthStore
    path = tmp_path / "auth.json"
    store = AuthStore(str(path))
    store.put_client("c1", {"client_id": "c1", "expires_at": 1e12})
    os.chmod(path, 0o644)
    with pytest.raises(PermissionError):
        store.put_client("c2", {"client_id": "c2", "expires_at": 1e12})


def test_store_persists_across_instances(tmp_path):
    from ai_memory_front.store import AuthStore
    path = str(tmp_path / "auth.json")
    AuthStore(path).put_client("c1", {"client_id": "c1", "expires_at": 1e12})
    assert AuthStore(path).get_client("c1")["client_id"] == "c1"


def test_store_never_writes_a_raw_token_to_disk(tmp_path):
    from ai_memory_front.store import AuthStore
    path = tmp_path / "auth.json"
    store = AuthStore(str(path))
    store.put_token("super-secret-token", {"subject": "owner", "scopes": ["memory:read"],
                                           "audience": "https://mcp.example.net/mcp",
                                           "expires_at": 1e12, "kind": "access"})
    assert "super-secret-token" not in path.read_text(encoding="utf-8")


def test_get_token_round_trips_and_expires(tmp_path):
    from ai_memory_front.store import AuthStore
    store = AuthStore(str(tmp_path / "auth.json"))
    store.put_token("t", {"subject": "owner", "scopes": ["memory:read"],
                          "audience": "https://mcp.example.net/mcp",
                          "expires_at": 1000.0, "kind": "access"})
    assert store.get_token("t", now=999.0)["subject"] == "owner"
    assert store.get_token("t", now=1001.0) is None


def test_delete_token_removes_it(tmp_path):
    from ai_memory_front.store import AuthStore
    store = AuthStore(str(tmp_path / "auth.json"))
    store.put_token("t", {"expires_at": 1e12, "kind": "access"})
    store.delete_token("t")
    assert store.get_token("t") is None


def test_pop_code_is_single_use(tmp_path):
    from ai_memory_front.store import AuthStore
    store = AuthStore(str(tmp_path / "auth.json"))
    store.put_code("code-1", {"client_id": "c1", "expires_at": 1e12})
    assert store.pop_code("code-1")["client_id"] == "c1"
    assert store.pop_code("code-1") is None


def test_pop_pending_is_single_use_and_expires(tmp_path):
    from ai_memory_front.store import AuthStore
    store = AuthStore(str(tmp_path / "auth.json"))
    store.put_pending("st", {"client_id": "c1", "expires_at": 1000.0})
    assert store.pop_pending("st", now=1001.0) is None
    store.put_pending("st2", {"client_id": "c1", "expires_at": 1000.0})
    assert store.pop_pending("st2", now=999.0)["client_id"] == "c1"
    assert store.pop_pending("st2", now=999.0) is None


def test_live_dcr_client_count_ignores_expired_and_cimd_clients(tmp_path):
    from ai_memory_front.store import AuthStore
    store = AuthStore(str(tmp_path / "auth.json"))
    store.put_client("a", {"kind": "dcr", "expires_at": 2000.0})
    store.put_client("b", {"kind": "dcr", "expires_at": 500.0})     # expired at now=1000
    store.put_client("https://claude.ai/x", {"kind": "cimd", "expires_at": 2000.0})
    assert store.live_dcr_client_count(now=1000.0) == 1


def test_touch_client_extends_the_expiry(tmp_path):
    from ai_memory_front.store import AuthStore
    from ai_memory_front.store import CLIENT_TTL_S
    store = AuthStore(str(tmp_path / "auth.json"))
    store.put_client("a", {"kind": "dcr", "expires_at": 1100.0})
    store.touch_client("a", now=1000.0)
    assert store.get_client("a", now=1000.0)["expires_at"] == 1000.0 + CLIENT_TTL_S


def test_purge_drops_expired_entries_of_every_kind(tmp_path):
    from ai_memory_front.store import AuthStore
    store = AuthStore(str(tmp_path / "auth.json"))
    store.put_client("a", {"kind": "dcr", "expires_at": 500.0})
    store.put_token("t", {"expires_at": 500.0, "kind": "access"})
    store.put_code("c", {"expires_at": 500.0})
    store.put_pending("p", {"expires_at": 500.0})
    assert store.purge(now=1000.0) == 4
    assert store.get_client("a") is None and store.get_token("t") is None


# --- final fix wave: the store reaps itself (B1) ----------------------------
#
# `purge()` existed, was tested, and was called from nowhere. Expired records read as
# absent but were never removed, and only revisited records are ever deleted -- an
# abandoned unauthenticated `GET /authorize` is never revisited. Every store operation is a
# whole-file load + dump + fsync, so the file grew without bound and the only recovery was
# deleting it, which revokes every live credential. The sweep now runs inside `_mutate`.

def _sections(store):
    return json.loads(store.path.read_text(encoding="utf-8"))


def test_an_ordinary_write_sweeps_expired_records_with_no_purge_call(tmp_path):
    """The regression test for B1: remove the `_reap` call from `_mutate` and this fails.

    Nothing here calls `purge()`. One unrelated write has to be enough, because the write
    behind an unauthenticated `/authorize` is the only thing an attacker gives us.
    """
    from ai_memory_front.store import AuthStore, REAP_INTERVAL_S
    store = AuthStore(str(tmp_path / "auth.json"))
    for i in range(20):
        store.put_pending(f"abandoned-{i}", {"expires_at": 500.0})
    assert len(_sections(store)["pending"]) == 20        # parked, not yet swept

    store._last_reap = 1000.0 - REAP_INTERVAL_S - 1      # the interval has elapsed
    store.put_pending("live-one", {"expires_at": 9e9})

    remaining = _sections(store)["pending"]
    assert len(remaining) == 1
    assert store.pop_pending("live-one") is not None      # the live record survived


def test_a_fresh_store_sweeps_on_its_very_first_write(tmp_path):
    """`_last_reap` starts at 0.0 so the first write after a restart always sweeps.

    That is what clears a file a crash or a past flood left bloated, and the store docstring
    claims it -- but starting `_last_reap` at `time.time()` instead passes every other test
    in the suite, and the bloat would then persist a further REAP_INTERVAL_S. No fixture
    touches `_last_reap` here: a brand-new AuthStore over an existing file is exactly the
    restart case.
    """
    from ai_memory_front.store import AuthStore, token_hash
    path = tmp_path / "auth.json"

    seeder = AuthStore(str(path))
    for i in range(10):
        seeder.put_token(f"stale-{i}", {"kind": "access", "expires_at": 1.0})
    assert len(_sections(seeder)["tokens"]) == 10

    restarted = AuthStore(str(path))                  # a new process, same file
    assert restarted._last_reap == 0.0
    restarted.put_token("first-write", {"kind": "access", "expires_at": 9e9})

    assert list(_sections(restarted)["tokens"]) == [token_hash("first-write")]


def test_the_in_line_sweep_runs_at_most_once_per_interval(tmp_path):
    """Bounded cost: a flood of writes must not each pay an O(n) sweep.

    Asserted on the count of sweeps, not on timing, so it cannot flake.
    """
    from ai_memory_front.store import AuthStore, REAP_INTERVAL_S
    store = AuthStore(str(tmp_path / "auth.json"))
    swept = []
    real = store._drop_expired

    def _counting(data, t):
        swept.append(t)
        return real(data, t)

    store._drop_expired = _counting
    store._last_reap = 0.0

    for i in range(50):
        store.put_pending(f"p{i}", {"expires_at": 9e9})
    assert len(swept) == 1                                # the first write, then silence

    store._last_reap = time.time() - REAP_INTERVAL_S - 1
    store.put_pending("later", {"expires_at": 9e9})
    assert len(swept) == 2


def test_purge_ignores_the_interval_and_honours_the_callers_cutoff(tmp_path):
    """`purge()` passes `reap=False`, and both halves of that matter.

    The existing purge test writes and purges within one interval, so the in-line sweep has
    not yet re-armed and the flag is invisible to it. Drop `reap=False` and two things break
    in the operator's normal case: the sweep runs first and takes the records, so `purge()`
    reports 0 instead of 4; and the sweep uses real wall time, so an explicit `now=` cutoff
    stops being exclusive -- a caller asking "what is dead as of t" gets whatever is dead
    now instead.
    """
    from ai_memory_front.store import AuthStore, REAP_INTERVAL_S
    store = AuthStore(str(tmp_path / "auth.json"))
    store.put_client("a", {"kind": "dcr", "expires_at": 500.0})
    store.put_token("t", {"expires_at": 500.0, "kind": "access"})
    store.put_code("c", {"expires_at": 500.0})
    store.put_pending("p", {"expires_at": 500.0})

    # The operator's case: the box has been idle, so the in-line sweep is re-armed.
    store._last_reap = time.time() - REAP_INTERVAL_S - 1
    assert store.purge(now=1000.0) == 4                # not 0: purge did the work itself

    # And the cutoff is the caller's, not the clock's.
    store._last_reap = time.time() - REAP_INTERVAL_S - 1
    store.put_token("live", {"expires_at": 9e9, "kind": "access"})
    store._last_reap = time.time() - REAP_INTERVAL_S - 1
    assert store.purge(now=1.0) == 0                   # nothing is expired as of t=1
    assert store.get_token("live") is not None


def test_the_sweep_never_removes_a_live_record_written_concurrently(tmp_path):
    """The sweep shares `fn`'s flock, so a writer racing it cannot lose its record.

    Every thread forces the interval open before writing, so each write really does try to
    sweep; without the shared lock a sweep reading the file before another thread's write
    and writing after it would drop that record.
    """
    from ai_memory_front.store import AuthStore
    store = AuthStore(str(tmp_path / "auth.json"))
    for i in range(30):
        store.put_token(f"dead-{i}", {"kind": "access", "expires_at": 1.0})

    errors = []

    def _writer(i):
        try:
            store._last_reap = 0.0                       # every writer sweeps
            store.put_token(f"live-{i}", {"kind": "access", "expires_at": 9e9})
        except Exception as e:                            # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=_writer, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    tokens = _sections(store)["tokens"]
    assert len(tokens) == 20                              # 20 live in, 30 dead swept out
    for i in range(20):
        assert store.get_token(f"live-{i}") is not None
    for i in range(30):
        assert store.get_token(f"dead-{i}") is None




# --- fix round 1: fail-closed reads, DCR expiry, fsync + lock --------------


def test_truncated_file_is_quarantined_and_raises(tmp_path):
    from ai_memory_front.store import AuthStore
    path = tmp_path / "auth.json"
    path.write_text('{"clients": {"a": {}', encoding="utf-8")  # truncated JSON
    os.chmod(path, 0o600)
    store = AuthStore(str(path))
    with pytest.raises(ValueError):
        store.get_client("a")
    assert not path.exists()  # moved aside, not overwritten
    corrupt = list(tmp_path.glob("auth.json.corrupt-*"))
    assert len(corrupt) == 1
    assert corrupt[0].read_text(encoding="utf-8") == '{"clients": {"a": {}'


def test_a_non_dict_json_top_level_is_quarantined_and_raises(tmp_path):
    from ai_memory_front.store import AuthStore
    path = tmp_path / "auth.json"
    path.write_text("[]", encoding="utf-8")
    os.chmod(path, 0o600)
    store = AuthStore(str(path))
    with pytest.raises(ValueError):
        store.get_client("a")


def test_a_non_dict_section_is_quarantined_and_raises(tmp_path):
    from ai_memory_front.store import AuthStore
    path = tmp_path / "auth.json"
    path.write_text('{"tokens": "x"}', encoding="utf-8")
    os.chmod(path, 0o600)
    store = AuthStore(str(path))
    with pytest.raises(ValueError):
        store.get_client("a")


def test_get_token_raises_and_leaves_the_file_untouched_on_a_transient_os_error(tmp_path, monkeypatch):
    from ai_memory_front import store as store_mod
    path = tmp_path / "auth.json"
    st = store_mod.AuthStore(str(path))
    st.put_token("t", {"expires_at": 1e12, "kind": "access"})
    before = path.read_bytes()

    real_stat = os.stat

    def flaky_stat(p, *a, **kw):
        if os.fspath(p) == os.fspath(path):
            raise OSError(5, "simulated I/O error")
        return real_stat(p, *a, **kw)

    monkeypatch.setattr(store_mod.os, "stat", flaky_stat)
    with pytest.raises(OSError):
        st.get_token("t")
    assert path.read_bytes() == before  # no empty state was ever persisted


def test_get_client_treats_expired_and_missing_expiry_as_absent(tmp_path):
    from ai_memory_front.store import AuthStore
    store = AuthStore(str(tmp_path / "auth.json"))
    store.put_client("expired", {"kind": "dcr", "expires_at": 500.0})
    store.put_client("no_expiry", {"kind": "dcr"})
    assert store.get_client("expired", now=1000.0) is None
    assert store.get_client("no_expiry", now=1000.0) is None


def test_get_client_refuses_a_permissive_state_file(tmp_path):
    from ai_memory_front.store import AuthStore
    path = tmp_path / "auth.json"
    store = AuthStore(str(path))
    store.put_client("a", {"kind": "dcr", "expires_at": 1e12})
    os.chmod(path, 0o644)
    with pytest.raises(PermissionError):
        store.get_client("a")


def test_purge_completes_when_a_record_has_no_expires_at(tmp_path):
    from ai_memory_front.store import AuthStore
    store = AuthStore(str(tmp_path / "auth.json"))
    store.put_code("c", {"expires_at": None})
    assert store.purge(now=1000.0) == 1


def test_two_sequential_instances_round_trip_through_the_lock(tmp_path):
    from ai_memory_front.store import AuthStore
    path = str(tmp_path / "auth.json")
    AuthStore(path).put_client("a", {"kind": "dcr", "expires_at": 1e12})
    AuthStore(path).put_client("b", {"kind": "dcr", "expires_at": 1e12})
    store = AuthStore(path)
    assert store.get_client("a") is not None
    assert store.get_client("b") is not None


# --- CIMD + DCR ------------------------------------------------------------

import anyio

ALLOW = ("claude.ai", "anthropic.com")

# A stub "the host resolved fine" address. It must be genuinely routable: Python's
# ipaddress module classes RFC 5737 documentation space (203.0.113.0/24) as private, and
# check_cimd_url refuses every non-globally-routable address by design.
GLOBAL_ADDR = "93.184.216.34"


def _client_info(redirect_uris):
    from mcp.shared.auth import OAuthClientInformationFull
    return OAuthClientInformationFull(
        client_id="generated-id",
        client_secret="generated-secret",
        redirect_uris=redirect_uris,
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        scope="memory:read memory:write",
        token_endpoint_auth_method="client_secret_post",
    )


class _FakeResp:
    """A streamed response. `bytes_read` records how much of the body the fetch actually
    pulled, so a test can prove an oversized body is abandoned rather than materialised."""

    def __init__(self, status_code, content, chunk_size=8192):
        self.status_code, self.content = status_code, content
        self._chunk_size = chunk_size
        self.bytes_read = 0

    async def aiter_bytes(self):
        for start in range(0, len(self.content), self._chunk_size):
            chunk = self.content[start:start + self._chunk_size]
            self.bytes_read += len(chunk)
            yield chunk


def _fake_httpx(monkeypatch, response, captured):
    import ai_memory_front.clients as C

    class _Stream:
        async def __aenter__(self): return response
        async def __aexit__(self, *a): return False

    class _Client:
        def __init__(self, **kw): captured.update(kw)
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def stream(self, method, url, **kw):
            captured["method"], captured["url"] = method, url
            return _Stream()

    monkeypatch.setattr(C.httpx2, "AsyncClient", _Client)


def test_is_cimd_client_id_only_for_https_urls():
    from ai_memory_front.clients import is_cimd_client_id
    assert is_cimd_client_id("https://claude.ai/api/mcp/client-metadata.json") is True
    assert is_cimd_client_id("http://claude.ai/x") is False
    assert is_cimd_client_id("6f0b1e1c-1111-2222-3333-444455556666") is False


def test_check_cimd_url_accepts_an_allowlisted_domain_and_subdomain(monkeypatch):
    import ai_memory_front.clients as C
    monkeypatch.setattr(C, "_resolve", lambda host: [GLOBAL_ADDR])
    C.check_cimd_url("https://claude.ai/x.json", ALLOW)
    C.check_cimd_url("https://cdn.claude.ai/x.json", ALLOW)


def test_check_cimd_url_rejects_a_domain_off_the_allowlist(monkeypatch):
    import ai_memory_front.clients as C
    monkeypatch.setattr(C, "_resolve", lambda host: [GLOBAL_ADDR])
    with pytest.raises(C.CimdError, match="allowlist"):
        C.check_cimd_url("https://evil.test/x.json", ALLOW)


def test_check_cimd_url_rejects_a_lookalike_suffix(monkeypatch):
    """notclaude.ai must not pass as a subdomain of claude.ai."""
    import ai_memory_front.clients as C
    monkeypatch.setattr(C, "_resolve", lambda host: [GLOBAL_ADDR])
    with pytest.raises(C.CimdError, match="allowlist"):
        C.check_cimd_url("https://notclaude.ai/x.json", ALLOW)


def test_check_cimd_url_rejects_plain_http():
    import ai_memory_front.clients as C
    with pytest.raises(C.CimdError, match="https"):
        C.check_cimd_url("http://claude.ai/x.json", ALLOW)


@pytest.mark.parametrize("addr", ["127.0.0.1", "10.0.0.5", "192.168.1.9", "169.254.169.254",
                                  "::1", "fd00::1"])
def test_check_cimd_url_rejects_private_and_link_local_addresses(monkeypatch, addr):
    import ai_memory_front.clients as C
    monkeypatch.setattr(C, "_resolve", lambda host: [addr])
    with pytest.raises(C.CimdError, match="not a global address"):
        C.check_cimd_url("https://claude.ai/x.json", ALLOW)


def test_check_cimd_url_rejects_an_ip_literal_host():
    import ai_memory_front.clients as C
    with pytest.raises(C.CimdError, match="allowlist"):
        C.check_cimd_url("https://169.254.169.254/x.json", ALLOW)


def test_check_cimd_url_rejects_a_host_where_any_resolved_address_is_private(monkeypatch):
    """Every resolved address must clear the check, not just the first: a DNS answer that
    pairs one public A record with 127.0.0.1 must be refused outright."""
    import ai_memory_front.clients as C
    monkeypatch.setattr(C, "_resolve", lambda host: [GLOBAL_ADDR, "127.0.0.1"])
    with pytest.raises(C.CimdError, match="not a global address"):
        C.check_cimd_url("https://claude.ai/x.json", ALLOW)


@pytest.mark.parametrize("host", [".claude.ai", "claude.ai..", "..claude.ai"])
def test_check_cimd_url_rejects_a_host_with_an_empty_label(monkeypatch, host):
    """An empty DNS label must be refused, not normalised into an allowlist match, and the
    resolver must never be reached."""
    import ai_memory_front.clients as C

    def _boom(h):
        raise AssertionError(f"_resolve reached for {h!r}")

    monkeypatch.setattr(C, "_resolve", _boom)
    with pytest.raises(C.CimdError, match="allowlist"):
        C.check_cimd_url(f"https://{host}/x.json", ALLOW)


def test_check_cimd_url_turns_a_resolution_failure_into_a_cimd_error(monkeypatch):
    """A remote caller must not be able to pick the exception type: a DNS failure leaves as
    CimdError so the caller answers 400, not 500."""
    import socket
    import ai_memory_front.clients as C

    def _boom(host):
        raise socket.gaierror(-2, "Name or service not known")

    monkeypatch.setattr(C, "_resolve", _boom)
    with pytest.raises(C.CimdError, match="cannot resolve"):
        C.check_cimd_url("https://claude.ai/x.json", ALLOW)


def test_check_cimd_url_turns_an_unparseable_address_into_a_cimd_error(monkeypatch):
    import ai_memory_front.clients as C
    monkeypatch.setattr(C, "_resolve", lambda host: ["not-an-ip"])
    with pytest.raises(C.CimdError, match="not a usable IP address"):
        C.check_cimd_url("https://claude.ai/x.json", ALLOW)


def test_check_cimd_url_rejects_a_host_that_resolves_to_nothing(monkeypatch):
    import ai_memory_front.clients as C
    monkeypatch.setattr(C, "_resolve", lambda host: [])
    with pytest.raises(C.CimdError, match="no address"):
        C.check_cimd_url("https://claude.ai/x.json", ALLOW)


def test_fetch_cimd_sends_no_redirects_and_returns_the_document(monkeypatch):
    import ai_memory_front.clients as C
    monkeypatch.setattr(C, "_resolve", lambda host: [GLOBAL_ADDR])
    captured = {}
    _fake_httpx(monkeypatch, _FakeResp(
        200, b'{"client_name": "Claude", "redirect_uris": ["https://claude.ai/cb"]}'), captured)
    doc = anyio.run(lambda: C.fetch_cimd("https://claude.ai/x.json", ALLOW))
    assert doc["client_name"] == "Claude"
    assert captured["follow_redirects"] is False
    assert captured["url"] == "https://claude.ai/x.json"


def test_fetch_cimd_rejects_a_non_200(monkeypatch):
    import ai_memory_front.clients as C
    monkeypatch.setattr(C, "_resolve", lambda host: [GLOBAL_ADDR])
    _fake_httpx(monkeypatch, _FakeResp(302, b""), {})
    with pytest.raises(C.CimdError, match="302"):
        anyio.run(lambda: C.fetch_cimd("https://claude.ai/x.json", ALLOW))


def test_fetch_cimd_rejects_an_oversized_body(monkeypatch):
    import ai_memory_front.clients as C
    monkeypatch.setattr(C, "_resolve", lambda host: [GLOBAL_ADDR])
    _fake_httpx(monkeypatch, _FakeResp(200, b"x" * (C.CIMD_MAX_BYTES + 1)), {})
    with pytest.raises(C.CimdError, match="too large"):
        anyio.run(lambda: C.fetch_cimd("https://claude.ai/x.json", ALLOW))


def test_fetch_cimd_stops_reading_an_oversized_body_instead_of_buffering_it(monkeypatch):
    """The cap must bound what is read, not merely what is accepted: a body far over the
    limit is abandoned mid-stream, so at most one chunk past the cap is ever in memory."""
    import ai_memory_front.clients as C
    monkeypatch.setattr(C, "_resolve", lambda host: [GLOBAL_ADDR])
    chunk = 8192
    resp = _FakeResp(200, b"x" * (C.CIMD_MAX_BYTES * 8), chunk_size=chunk)
    _fake_httpx(monkeypatch, resp, {})
    with pytest.raises(C.CimdError, match="too large"):
        anyio.run(lambda: C.fetch_cimd("https://claude.ai/x.json", ALLOW))
    assert resp.bytes_read <= C.CIMD_MAX_BYTES + chunk
    assert resp.bytes_read < len(resp.content)


def test_fetch_cimd_accepts_a_body_exactly_at_the_cap(monkeypatch):
    """Pins the boundary: the limit is `> CIMD_MAX_BYTES`, not `>=`."""
    import ai_memory_front.clients as C
    monkeypatch.setattr(C, "_resolve", lambda host: [GLOBAL_ADDR])
    head = b'{"redirect_uris": ["https://claude.ai/cb"], "client_name": "'
    tail = b'"}'
    body = head + b"n" * (C.CIMD_MAX_BYTES - len(head) - len(tail)) + tail
    assert len(body) == C.CIMD_MAX_BYTES
    _fake_httpx(monkeypatch, _FakeResp(200, body), {})
    doc = anyio.run(lambda: C.fetch_cimd("https://claude.ai/x.json", ALLOW))
    assert doc["redirect_uris"] == ["https://claude.ai/cb"]


def test_fetch_cimd_rejects_a_non_json_body(monkeypatch):
    import ai_memory_front.clients as C
    monkeypatch.setattr(C, "_resolve", lambda host: [GLOBAL_ADDR])
    _fake_httpx(monkeypatch, _FakeResp(200, b"<html>not json</html>"), {})
    with pytest.raises(C.CimdError, match="not JSON"):
        anyio.run(lambda: C.fetch_cimd("https://claude.ai/x.json", ALLOW))


def test_fetch_cimd_rejects_a_json_array_body(monkeypatch):
    import ai_memory_front.clients as C
    monkeypatch.setattr(C, "_resolve", lambda host: [GLOBAL_ADDR])
    _fake_httpx(monkeypatch, _FakeResp(200, b'["not", "an", "object"]'), {})
    with pytest.raises(C.CimdError, match="not a JSON object"):
        anyio.run(lambda: C.fetch_cimd("https://claude.ai/x.json", ALLOW))


def test_cimd_to_client_requires_https_redirect_uris():
    from ai_memory_front.clients import CimdError, cimd_to_client
    with pytest.raises(CimdError, match="https"):
        cimd_to_client("https://claude.ai/x.json",
                       {"redirect_uris": ["http://claude.ai/cb"]}, now=1000.0)


def test_cimd_to_client_builds_a_public_client_record():
    from ai_memory_front.clients import cimd_to_client
    from ai_memory_front.store import CLIENT_TTL_S
    rec = cimd_to_client("https://claude.ai/x.json",
                         {"client_name": "Claude", "redirect_uris": ["https://claude.ai/cb"]},
                         now=1000.0)
    assert rec["kind"] == "cimd"
    assert rec["client_id"] == "https://claude.ai/x.json"
    assert rec["token_endpoint_auth_method"] == "none"
    assert rec["client_secret"] is None
    assert rec["redirect_uris"] == ["https://claude.ai/cb"]
    assert rec["expires_at"] == 1000.0 + CLIENT_TTL_S


def test_cimd_to_client_scope_comes_from_the_config_scope_list():
    from ai_memory_front.clients import cimd_to_client
    from ai_memory_front.config import ALL_SCOPES
    rec = cimd_to_client("https://claude.ai/x.json",
                         {"redirect_uris": ["https://claude.ai/cb"]}, now=1000.0)
    assert rec["scope"] == " ".join(ALL_SCOPES)


def test_cimd_to_client_rejects_redirect_uris_that_are_not_a_list():
    """A bare string would otherwise iterate character by character."""
    from ai_memory_front.clients import CimdError, cimd_to_client
    with pytest.raises(CimdError, match="array"):
        cimd_to_client("https://claude.ai/x.json",
                       {"redirect_uris": "https://claude.ai/cb"}, now=1000.0)


def test_cimd_to_client_rejects_a_document_with_no_redirect_uris():
    from ai_memory_front.clients import CimdError, cimd_to_client
    with pytest.raises(CimdError, match="no redirect_uris"):
        cimd_to_client("https://claude.ai/x.json", {"client_name": "Claude"}, now=1000.0)
    with pytest.raises(CimdError, match="no redirect_uris"):
        cimd_to_client("https://claude.ai/x.json", {"redirect_uris": []}, now=1000.0)


def test_dcr_record_rejects_a_url_shaped_client_id():
    """A registered client must not be able to claim a CIMD URL identity, which
    is_cimd_client_id would later route down the metadata-document path."""
    from mcp.server.auth.provider import RegistrationError
    from ai_memory_front.clients import dcr_record
    info = _client_info(["https://claude.ai/cb"])
    info.client_id = "https://claude.ai/impersonated.json"
    with pytest.raises(RegistrationError) as exc:
        dcr_record(info, now=1000.0, live_dcr_clients=0)
    assert exc.value.error == "invalid_client_metadata"


def test_dcr_record_rejects_a_non_https_redirect_uri():
    from mcp.server.auth.provider import RegistrationError
    from ai_memory_front.clients import dcr_record
    with pytest.raises(RegistrationError) as exc:
        dcr_record(_client_info(["http://claude.ai/cb"]), now=1000.0, live_dcr_clients=0)
    assert exc.value.error == "invalid_redirect_uri"


def test_dcr_record_refuses_past_the_cap():
    from mcp.server.auth.provider import RegistrationError
    from ai_memory_front.clients import dcr_record
    from ai_memory_front.store import MAX_DCR_CLIENTS
    with pytest.raises(RegistrationError) as exc:
        dcr_record(_client_info(["https://claude.ai/cb"]), now=1000.0,
                   live_dcr_clients=MAX_DCR_CLIENTS)
    assert exc.value.error == "invalid_client_metadata"


def test_dcr_record_sets_a_thirty_day_expiry():
    from ai_memory_front.clients import dcr_record
    from ai_memory_front.store import CLIENT_TTL_S
    rec = dcr_record(_client_info(["https://claude.ai/cb"]), now=1000.0, live_dcr_clients=0)
    assert rec["kind"] == "dcr"
    assert rec["expires_at"] == 1000.0 + CLIENT_TTL_S


# --- step 1 hardening: a mutation that changes nothing must not write -------
#
# `_mutate` wrote unconditionally, so a *missed* pop still paid a whole-file
# dump + fsync + atomic rename under the flock. GET /consent pops on every
# request, which made that write loop reachable by an unauthenticated caller.

def _count_writes(monkeypatch):
    """Count real `_write` calls, and keep doing them.

    The file's inode is NOT a usable signal: `_write` renames a fresh temp file over the
    old one, and the filesystem hands the just-freed inode number straight back, so
    before and after can match even though the file was rewritten. Measured while writing
    these tests -- an inode-based version of this test passed against the unfixed code.
    """
    from ai_memory_front.store import AuthStore
    calls = []
    real = AuthStore._write

    def _spy(self, data):
        calls.append(1)
        return real(self, data)

    monkeypatch.setattr(AuthStore, "_write", _spy)
    return calls


def test_a_missed_pop_does_not_rewrite_the_store(tmp_path, monkeypatch):
    from ai_memory_front.store import AuthStore
    store = AuthStore(str(tmp_path / "auth.json"))
    store.put_pending("live", {"expires_at": 9e9})
    store._last_reap = time.time()               # no sweep is due
    writes = _count_writes(monkeypatch)

    assert store.pop_pending("absent") is None

    assert writes == []


def test_a_pop_that_removes_a_record_still_rewrites_the_store(tmp_path, monkeypatch):
    from ai_memory_front.store import AuthStore
    store = AuthStore(str(tmp_path / "auth.json"))
    store.put_pending("live", {"expires_at": 9e9})
    store._last_reap = time.time()
    writes = _count_writes(monkeypatch)

    assert store.pop_pending("live") is not None

    assert len(writes) == 1
    assert store.pop_pending("live") is None     # single use is unchanged


def test_a_missed_pop_still_writes_when_the_sweep_removed_records(tmp_path, monkeypatch):
    """The condition is `reaped or changed`, never `changed` alone: a miss that
    coincides with a due sweep must still persist the sweep, or the bloat the
    reaper exists to clear survives until some later write happens to change
    something."""
    from ai_memory_front.store import AuthStore
    store = AuthStore(str(tmp_path / "auth.json"))
    for i in range(5):
        store.put_pending(f"stale-{i}", {"expires_at": 500.0})
    store._last_reap = 0.0                       # a sweep is due
    writes = _count_writes(monkeypatch)

    assert store.pop_pending("absent") is None

    assert len(writes) == 1
    assert _sections(store)["pending"] == {}


def test_a_delete_that_removes_nothing_does_not_rewrite_the_store(tmp_path, monkeypatch):
    from ai_memory_front.store import AuthStore
    store = AuthStore(str(tmp_path / "auth.json"))
    store.put_token("t", {"kind": "access", "client_id": "c1", "expires_at": 9e9})
    store._last_reap = time.time()
    writes = _count_writes(monkeypatch)

    assert store.delete_client_tokens("no-such-client") == 0

    assert writes == []
    assert store.get_token("t") is not None


# --- per-source pending cap / CIMD cache cap --------------------------------

def _rec(source, expires_at=9e9):
    return {"source": source, "expires_at": expires_at}


def test_add_pending_caps_one_source_and_leaves_another_alone(tmp_path):
    from ai_memory_front.store import AuthStore
    store = AuthStore(str(tmp_path / "auth.json"))
    for i in range(3):
        assert store.add_pending(f"a-{i}", _rec("8.8.8.8"), max_per_source=3) is True

    assert store.add_pending("a-3", _rec("8.8.8.8"), max_per_source=3) is False
    assert store.get_pending("a-3") is None
    assert store.add_pending("b-0", _rec("9.9.9.9"), max_per_source=3) is True
    assert store.pending_for_source("8.8.8.8") == (3, 9e9)
    assert store.pending_for_source("9.9.9.9") == (1, 9e9)
    assert store.pending_for_source("1.1.1.1") == (0, None)


def test_add_pending_counts_live_records_and_drops_the_sources_own_dead_ones(tmp_path):
    """A slot comes back when its record expires, not when the sweep next runs -- and the
    dead records go with it, so one source never holds more than the cap in the file."""
    from ai_memory_front.store import AuthStore
    store = AuthStore(str(tmp_path / "auth.json"))
    for i in range(3):
        store.add_pending(f"a-{i}", _rec("8.8.8.8", expires_at=1000.0), max_per_source=3, now=500.0)
    store.put_pending("other", _rec("9.9.9.9", expires_at=1000.0))
    store._last_reap = time.time()                      # no sweep due: this is add_pending's own work

    assert store.pending_for_source("8.8.8.8", now=999.0) == (3, 1000.0)
    assert store.pending_for_source("8.8.8.8", now=1001.0) == (0, None)
    assert store.add_pending("a-new", _rec("8.8.8.8", expires_at=2000.0),
                             max_per_source=3, now=1001.0) is True

    sources = [r["source"] for r in _sections(store)["pending"].values()]
    assert sorted(sources) == ["8.8.8.8", "9.9.9.9"]    # its 3 dead gone; the other source's kept


def test_a_refused_add_pending_does_not_rewrite_the_store(tmp_path, monkeypatch):
    from ai_memory_front.store import AuthStore
    store = AuthStore(str(tmp_path / "auth.json"))
    store.add_pending("a-0", _rec("8.8.8.8"), max_per_source=1)
    store._last_reap = time.time()
    writes = _count_writes(monkeypatch)

    assert store.add_pending("a-1", _rec("8.8.8.8"), max_per_source=1) is False
    assert writes == []


def test_put_cimd_client_evicts_the_soonest_to_expire_and_never_a_dcr_client(tmp_path):
    from ai_memory_front.store import AuthStore
    store = AuthStore(str(tmp_path / "auth.json"))
    store.put_client("dcr-1", {"kind": "dcr", "expires_at": 1.0})     # older than everything
    for i, expires_at in enumerate([9e9 + 3, 9e9 + 1, 9e9 + 2]):
        store.put_cimd_client(f"https://claude.ai/{i}", {"kind": "cimd", "expires_at": expires_at},
                              max_clients=3)

    store.put_cimd_client("https://claude.ai/new", {"kind": "cimd", "expires_at": 9e9 + 9},
                          max_clients=3)
    assert set(_sections(store)["clients"]) == {
        "dcr-1", "https://claude.ai/0", "https://claude.ai/2", "https://claude.ai/new"}

    # Re-resolving an id that already holds a slot is an update and evicts nobody.
    store.put_cimd_client("https://claude.ai/0", {"kind": "cimd", "expires_at": 9e9 + 10},
                          max_clients=3)
    assert set(_sections(store)["clients"]) == {
        "dcr-1", "https://claude.ai/0", "https://claude.ai/2", "https://claude.ai/new"}
