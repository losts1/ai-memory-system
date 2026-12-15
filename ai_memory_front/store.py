"""The front door's only persistent state: a mode-600 JSON file holding registered
clients, pending consent state, one-time authorization codes and hashed tokens.

Nothing secret is stored in the clear. Codes, consent state keys and tokens are keyed by
`token_hash(secret)`; the secret exists only in the URL or the Authorization header that
carries it. Every record carries `expires_at` (epoch seconds) and an expired record reads
as absent (spec §5 "Tokens").

The store fails closed. A corrupt, unreadable or insecurely-permissioned file is never
silently treated as empty or trustworthy -- that would let a transient read error, or a
loosened file mode, make the next write wipe or carry forward every live credential.
Only a genuinely absent file starts empty; a bad file is quarantined next to itself and
the read raises so the caller cannot mistake the failure for "no such client/token".
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import secrets
import stat
import tempfile
import threading
import time
from contextlib import contextmanager, suppress
from pathlib import Path

ACCESS_TTL_S = 8 * 3600
REFRESH_TTL_S = 30 * 24 * 3600
CLIENT_TTL_S = 30 * 24 * 3600
CODE_TTL_S = 600
STATE_TTL_S = 600
MAX_DCR_CLIENTS = 5

MAX_CIMD_CLIENTS = 5
"""How many resolved CIMD clients are cached at once (`put_cimd_client`). ASSUMPTION: it
mirrors `MAX_DCR_CLIENTS`; the one CIMD client known to exist is claude.ai's connector. The
number is cheap to get wrong because this cap *evicts* where the DCR cap rejects: a CIMD
record is a cache of a document that `provider.get_client` re-fetches on demand, so an
evicted client costs one outbound GET the next time it is used and is never refused. (A DCR
registration cannot be rebuilt from anywhere, which is why that cap has to reject.)"""

MAX_PENDING_PER_SOURCE = MAX_DCR_CLIENTS + MAX_CIMD_CLIENTS
"""How many live `pending` records one source may hold (`add_pending`; the source key is
`admission.source_key`). What can be derived: one authorization is one `/authorize` request
and one record -- `GET /consent` only reads it, a wrong passphrase pops and re-puts the same
key, a grant pops it for good -- so the floor is 1, and every further record from an honest
source is one more click on "connect" inside `STATE_TTL_S`. ASSUMPTION for the headroom: one
in-flight authorization for every client this store can hold at once, which a single owner
cannot need more than; retries against one client borrow the slots of the others. Reaching
it costs that source a 429 until its oldest record expires or completes, and nobody else."""

REAP_INTERVAL_S = 300
"""How often a write may pay for sweeping expired records out of the file.

Expired records read as absent (`_live`) but were never *removed*, and only records that
are revisited are ever deleted -- an abandoned `GET /authorize` is not revisited. That made
an unauthenticated request grow the file permanently: every operation is a whole-file
load + dump + fsync, so the cost is linear in accumulated garbage and the only recovery was
deleting the file, which revokes every live credential.

The sweep is therefore folded into `_mutate`, under the flock that write already holds, at
most once per this interval. Two properties follow from that placement:

- **It cannot be starved.** Every path that grows the file is a `_mutate` -- including the
  `put_pending` behind an unauthenticated `/authorize` -- so the traffic that fills the
  store is the same traffic that drives the reaper. There is no idle worker to miss a tick
  and nothing to schedule.
- **Its cost stays bounded.** O(n) at most once per interval rather than per request, so
  the file reaches a steady state instead of growing without limit. For `pending` -- the
  section an unauthenticated `/authorize` grows -- that state is roughly
  `rate x (REAP_INTERVAL_S + STATE_TTL_S)`.

That figure is a bound on how long garbage lives, **for `pending` only**, and it scales with
the caller's rate. It was never the bound for `clients`, whose records live `CLIENT_TTL_S`
(30 days). What bounds the caller's *input* is separate and per section:

- `pending`: at most `MAX_PENDING_PER_SOURCE` records per source (`add_pending`), so the
  section holds `min(sources x MAX_PENDING_PER_SOURCE, rate x (REAP_INTERVAL_S +
  STATE_TTL_S))`. Per source, not global: a caller with many addresses has many allowances,
  and a source `admission.source_key` will not bucket is uncapped and gets the sweep alone.
- `clients`: at most `MAX_DCR_CLIENTS` live DCR registrations (`add_dcr_client`, rejects)
  and `MAX_CIMD_CLIENTS` cached CIMD documents (`put_cimd_client`, evicts).
- `codes` and `tokens` are written only after the passphrase, so not by an anonymous caller.
"""

_SECTIONS = ("clients", "pending", "codes", "tokens")


def token_hash(token: str) -> str:
    """SHA-256 hex of an opaque, high-entropy token.

    A plain digest is right here and a password KDF would be wrong: these are 256-bit
    random strings, so there is nothing to brute-force, and the token endpoint must stay
    fast enough to answer every request.
    """
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_token() -> str:
    """An opaque bearer token: 32 random bytes, URL-safe. No JWT to get wrong (spec §5)."""
    return secrets.token_urlsafe(32)


class AuthStore:
    """JSON store shared by this worker's threads and, via an flock, by any other
    process touching the same file (an overlapping restart, a future standalone purge
    job). Reads and writes fail closed: a corrupt or insecurely-permissioned file raises
    rather than being silently treated as empty or trusted."""

    def __init__(self, path: str):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        self._last_reap = 0.0
        """Wall clock of the last in-line sweep. Starts at 0 so the first write after a
        restart always sweeps, which is what clears anything a crash left behind."""

    # --- file I/O ---------------------------------------------------------

    def _read(self) -> dict:
        try:
            st = os.stat(self.path)
        except FileNotFoundError:
            return {section: {} for section in _SECTIONS}
        except OSError as e:
            # A transient EACCES/EIO/EMFILE on an intact file must never be read as
            # "no file here" -- that would make the next write persist an empty store
            # over every live token, code and client.
            raise OSError(f"cannot stat auth store {self.path}: {e}") from e

        mode = stat.S_IMODE(st.st_mode)
        if mode & ~0o600:
            raise PermissionError(
                f"auth store {self.path} has mode {oct(mode)}, expected 0o600 or "
                "stricter; refusing to read a file another user or process could "
                "have widened or altered"
            )

        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {section: {} for section in _SECTIONS}
        except OSError as e:
            raise OSError(f"cannot read auth store {self.path}: {e}") from e

        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            corrupt_path = self._quarantine()
            raise ValueError(
                f"auth store {self.path} is corrupt (invalid JSON); moved aside to "
                f"{corrupt_path}. A fresh store will be created on the next write."
            ) from e

        if not isinstance(data, dict) or any(
            section in data and not isinstance(data[section], dict) for section in _SECTIONS
        ):
            corrupt_path = self._quarantine()
            raise ValueError(
                f"auth store {self.path} has an invalid shape; moved aside to "
                f"{corrupt_path}. A fresh store will be created on the next write."
            )

        for section in _SECTIONS:
            data.setdefault(section, {})
        return data

    def _quarantine(self) -> Path:
        """Move a bad file out of the way rather than overwrite or lose it, and hand
        back the path so the caller's error can name exactly where it went."""
        corrupt_path = self.path.with_name(self.path.name + f".corrupt-{int(time.time())}")
        os.replace(self.path, corrupt_path)
        return corrupt_path

    def _write(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.path.parent), prefix=self.path.name + ".", suffix=".tmp"
        )  # mkstemp creates the file mode 0o600 itself; no umask-dependent chmod needed
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())          # bytes durable before the rename
            os.replace(tmp_name, self.path)    # atomic: readers never see a half-write
        except BaseException:
            with suppress(OSError):
                os.unlink(tmp_name)
            raise
        os.chmod(self.path, 0o600)
        dir_fd = os.open(str(self.path.parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)                   # the rename's directory entry, too
        finally:
            os.close(dir_fd)

    @contextmanager
    def _file_lock(self):
        """An flock around a read-modify-write cycle. The in-process RLock below only
        protects this worker's own threads; this guards against an overlapping restart
        or a separate purge job racing this process on the same file."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self._lock_path, "a+") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def _mutate(self, fn, *, reap: bool = True, changed=None):
        """One flock-guarded read-modify-write, sweeping expired records on the way in.

        The sweep shares this cycle deliberately: it costs no extra lock, no extra read and
        no extra write, and because it happens inside the same lock as `fn` a concurrent
        writer can neither see a half-swept file nor lose a record it just wrote.

        `reap=False` is for `purge()` itself, which does the same work unconditionally and
        must be able to report how much it removed.

        `changed` is a predicate on `fn`'s result, for the mutations that routinely change
        nothing: a `pop` of a key that is not there, a delete that matches no token. Without
        it every such miss paid a whole-file dump + fsync + atomic rename, and `GET /consent`
        popped on every request -- so an unauthenticated caller could drive that write loop.
        A mutation with no predicate is assumed to change the file, which keeps every
        `put_*` path exactly as it was.

        The condition is `reaped or changed`, never `changed` alone: a miss that coincides
        with a due sweep must still persist the sweep, or the bloat the reaper exists to
        clear survives until some later write happens to change something.
        """
        with self._lock:
            with self._file_lock():
                data = self._read()
                reaped = self._reap(data) if reap else 0
                result = fn(data)
                if reaped or changed is None or changed(result):
                    self._write(data)
                return result

    def _reap(self, data, *, now: "float | None" = None) -> int:
        """Sweep `data` in place, at most once per REAP_INTERVAL_S. Returns the count.

        Only ever deletes records that `_live` already reports as absent, so no caller can
        observe a difference and no live credential can be lost -- the sweep changes how
        much the file costs, never what it answers.
        """
        t = time.time() if now is None else now
        if t - self._last_reap < REAP_INTERVAL_S:
            return 0
        self._last_reap = t
        return self._drop_expired(data, t)

    @classmethod
    def _drop_expired(cls, data: dict, t: float) -> int:
        removed = 0
        for section in _SECTIONS:
            dead = [k for k, r in data[section].items() if not cls._live(r, t)]
            for k in dead:
                del data[section][k]
            removed += len(dead)
        return removed

    @staticmethod
    def _live(record, now: float) -> bool:
        if not isinstance(record, dict):
            return False
        expires_at = record.get("expires_at")
        if expires_at is None:
            return False
        try:
            return float(expires_at) > now
        except (TypeError, ValueError):
            return False

    # --- clients ----------------------------------------------------------

    def get_client(self, client_id: str, *, now: "float | None" = None) -> "dict | None":
        t = time.time() if now is None else now
        with self._lock:
            record = self._read()["clients"].get(client_id)
        return record if self._live(record, t) else None

    def put_client(self, client_id: str, record: dict) -> None:
        self._mutate(lambda d: d["clients"].__setitem__(client_id, record))

    def live_dcr_client_count(self, *, now: "float | None" = None) -> int:
        t = time.time() if now is None else now
        with self._lock:
            return sum(1 for r in self._read()["clients"].values()
                       if r.get("kind") == "dcr" and self._live(r, t))

    def add_dcr_client(self, client_id: str, record: dict, *,
                       max_clients: int = MAX_DCR_CLIENTS, now: "float | None" = None) -> bool:
        """Register a DCR client only if that leaves the cap intact. Returns False if it
        does not, having written nothing.

        The count and the write happen inside one flock-guarded read-modify-write. Counting
        with `live_dcr_client_count` and then calling `put_client` is a check-then-act: two
        registrations arriving together both read a count below the cap and both write, so
        the cap is exceeded by however many raced. Re-registering an id that already holds a
        live slot is an update and consumes no second slot.
        """
        t = time.time() if now is None else now

        def _fn(d):
            clients = d["clients"]
            others = sum(1 for cid, r in clients.items()
                         if cid != client_id and self._live(r, t) and r.get("kind") == "dcr")
            if others >= max_clients:
                return False
            clients[client_id] = record
            return True

        return self._mutate(_fn)

    def put_cimd_client(self, client_id: str, record: dict, *,
                        max_clients: int = MAX_CIMD_CLIENTS) -> None:
        """Cache a resolved CIMD client, evicting the soonest-to-expire beyond the cap.

        `put_client` is a bare `__setitem__` and these records live `CLIENT_TTL_S`, so
        without this every distinct metadata URL on an allowlisted domain cost the store a
        record for 30 days. Eviction is safe *here* and would not be for `pending`: nothing
        is lost that `provider.get_client` cannot fetch again, whereas an evicted pending
        record is an authorization the owner was in the middle of. `touch_client` pushes a
        used client's expiry out, so soonest-to-expire is least recently used. Every CIMD
        record counts, live or not -- an expired one sorts first and goes first.
        """
        def _expiry(r):
            try:
                return float(r.get("expires_at"))
            except (TypeError, ValueError):
                return float("-inf")

        def _fn(d):
            clients = d["clients"]
            others = sorted((cid for cid, r in clients.items() if cid != client_id
                             and isinstance(r, dict) and r.get("kind") == "cimd"),
                            key=lambda cid: _expiry(clients[cid]))
            for cid in others[:max(0, len(others) - (max_clients - 1))]:
                del clients[cid]
            clients[client_id] = record

        self._mutate(_fn)

    def touch_client(self, client_id: str, *, now: "float | None" = None) -> None:
        """Push a client's 30-day expiry out. Called on every successful token exchange,
        so an in-use registration never expires and an unused one does (spec §5)."""
        t = time.time() if now is None else now

        def _fn(d):
            record = d["clients"].get(client_id)
            if record is not None:
                record["expires_at"] = t + CLIENT_TTL_S

        self._mutate(_fn)

    # --- pending consent state / codes ------------------------------------

    def put_pending(self, state_key: str, record: dict) -> None:
        self._mutate(lambda d: d["pending"].__setitem__(token_hash(state_key), record))

    def pending_for_source(self, source: str, *,
                           now: "float | None" = None) -> "tuple[int, float | None]":
        """How many live pending records carry `source`, and when the first of them expires.

        A read, for the admission pre-check: it must be able to refuse without writing. It
        enforces nothing on its own -- `add_pending` re-counts inside the write.
        """
        t = time.time() if now is None else now
        with self._lock:
            pending = self._read()["pending"]
        expiries = [float(r["expires_at"]) for r in pending.values()
                    if self._live(r, t) and r.get("source") == source]
        return len(expiries), min(expiries, default=None)

    def add_pending(self, state_key: str, record: dict, *,
                    max_per_source: int = MAX_PENDING_PER_SOURCE,
                    now: "float | None" = None) -> bool:
        """Park a record only if its `record["source"]` is below the cap. Returns False if
        it is not, having written nothing.

        Count and write share one flock-guarded cycle for the reason `add_dcr_client` gives.
        The source's own expired records are dropped here rather than left for the sweep, so
        a source never has more than `max_per_source` records in the file, live or dead, and
        a slot is back the moment its record expires rather than up to `REAP_INTERVAL_S`
        later. That deletes only what `_live` already reports absent, as `_reap` does. A
        refusal is not persisted (`changed=bool`): a source at its cap must not be able to
        drive the write loop, and the dead records it would have dropped are still dead.

        `put_pending` stays uncapped for the consent page, which re-parks a record it has
        just popped -- the same record, `source` included, so the count is unchanged.
        """
        t = time.time() if now is None else now
        source = record["source"]

        def _fn(d):
            pending = d["pending"]
            mine = [k for k, r in pending.items()
                    if isinstance(r, dict) and r.get("source") == source]
            dead = [k for k in mine if not self._live(pending[k], t)]
            for k in dead:
                del pending[k]
            if len(mine) - len(dead) >= max_per_source:
                return False
            pending[token_hash(state_key)] = record
            return True

        return self._mutate(_fn, changed=bool)

    def get_pending(self, state_key: str, *, now: "float | None" = None) -> "dict | None":
        """Read pending consent state without consuming it -- the `GET /consent` path.

        That page used to `pop_pending` and `put_pending` the record straight back: two
        whole-file writes to render a page, and a GET racing the owner's POST left the POST
        with nothing to pop, so the grant was lost and the owner saw "expired". A crash
        between the pop and the put dropped it permanently.
        """
        t = time.time() if now is None else now
        with self._lock:
            record = self._read()["pending"].get(token_hash(state_key))
        return record if self._live(record, t) else None

    def pop_pending(self, state_key: str, *, now: "float | None" = None) -> "dict | None":
        return self._pop("pending", state_key, now)

    def put_code(self, code: str, record: dict) -> None:
        self._mutate(lambda d: d["codes"].__setitem__(token_hash(code), record))

    def pop_code(self, code: str, *, now: "float | None" = None) -> "dict | None":
        return self._pop("codes", code, now)

    def _pop(self, section: str, secret: str, now: "float | None") -> "dict | None":
        t = time.time() if now is None else now

        def _fn(d):
            record = d[section].pop(token_hash(secret), None)
            return record if self._live(record, t) else None

        # A miss removed nothing, so there is nothing to persist. An *expired* record that
        # `pop` did remove reads as a miss too, and the sweep covers it: `_reap` deletes
        # exactly the records `_live` already reports as absent.
        return self._mutate(_fn, changed=lambda record: record is not None)

    # --- tokens -----------------------------------------------------------

    def put_token(self, token: str, record: dict) -> None:
        self._mutate(lambda d: d["tokens"].__setitem__(token_hash(token), record))

    def get_token(self, token: str, *, now: "float | None" = None) -> "dict | None":
        t = time.time() if now is None else now
        with self._lock:
            record = self._read()["tokens"].get(token_hash(token))
        return record if self._live(record, t) else None

    def pop_token(self, token: str, *, now: "float | None" = None) -> "dict | None":
        """Read a token and delete it in one flock-guarded mutation.

        The gate for refresh rotation. Reading with `get_token` and then calling
        `delete_token` is a check-then-act: concurrent presentations of one refresh token
        all read it before any of them deletes it, and each goes on to mint its own pair --
        so a stolen refresh token and the real client both keep working, which is exactly
        what rotation exists to prevent. Here at most one caller can be handed the record;
        every other gets None.
        """
        return self._pop("tokens", token, now)

    def delete_token(self, token: str) -> None:
        self._mutate(lambda d: d["tokens"].pop(token_hash(token), None),
                     changed=lambda record: record is not None)

    def delete_client_tokens(self, client_id: str) -> int:
        """Drop every token issued to one client. Returns how many were removed.

        Revocation on a single-user server means the credential leaked, so the sibling
        issued alongside the presented token has to go too (RFC 7009 §2.1): otherwise
        revoking a refresh token leaves its access token -- write scope included -- usable
        for the rest of its 8 hours.
        """
        def _fn(d):
            doomed = [k for k, r in d["tokens"].items()
                      if isinstance(r, dict) and r.get("client_id") == client_id]
            for k in doomed:
                del d["tokens"][k]
            return len(doomed)

        return self._mutate(_fn, changed=bool)

    # --- housekeeping -----------------------------------------------------

    def purge(self, *, now: "float | None" = None) -> int:
        """Drop every expired record now, ignoring the interval. Returns how many.

        `_mutate` already sweeps in line (see `_reap`); this is the unconditional form, for
        an operator or a test that wants the sweep to happen at a chosen moment.
        """
        t = time.time() if now is None else now
        return self._mutate(lambda d: self._drop_expired(d, t), reap=False)
