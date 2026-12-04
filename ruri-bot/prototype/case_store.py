"""Case store: where each Case's hash-chained Case timeline is kept.

The Case engine (case_engine.py) reads and writes timelines only through the CaseStore interface.
Implementations:
  - FileCaseStore: one directory per Case (events.jsonl + head.json), the local default.
  - PostgresCaseStore (pg_store.py): Neon in deployment, selected whenever DATABASE_URL is set.
    On Vercel it is the only store: without DATABASE_URL there is no store (StoreUnavailable),
    unless DEMO_EPHEMERAL_STORE=1 opts in to a temporary, offline-only demo store (a FileCaseStore
    in the instance's temp folder, seeded with synthetic Cases by app.py).

No store keeps document bytes: uploads live only for the request that brought them. A later Visit
reuses a document's stored extraction, matched by the sha256 recorded on the Case timeline.

The contract every store must meet is tests/test_case_store_contract.py (spec test seam 2):
events read back in append order, the chain head advances with each append, an append whose
expected previous hash is not the current head is refused (StaleHeadError), append_many() writes
a whole chain of events atomically or nothing, and verify_chain() detects a tampered or missing
event. The Case engine holds each operation's appends and writes them with one append_many, so an
operation costs one write round trip however many events it records.

Events are plain dicts as written: seq, at, case_id, visit, actor, kind, source, citations,
payload, prev_hash, hash. `hash` is the sha256 of the canonical JSON of every other field, so
the chain can be recomputed from the stored rows alone. Stores never compute or change hashes;
they store what they are given and refuse appends that do not extend the current head.
"""
from __future__ import annotations

import atexit
import contextlib
try:  # POSIX file locks; Windows uses msvcrt instead (see FileCaseStore._locked)
    import fcntl
    msvcrt = None
except ModuleNotFoundError:  # Windows
    fcntl = None
    import msvcrt
import hashlib
import json
import os
import re
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, NamedTuple, Optional, Protocol, runtime_checkable

BASE = Path(__file__).parent
GENESIS = "0" * 64
RETENTION_ENV = "CASE_RETENTION_DAYS"
DEFAULT_RETENTION_DAYS = 30
CASE_ID_RE = re.compile(r"[A-Za-z0-9-]{3,64}")
# The Case summary every store keeps (pg_store's `cases` columns; the file store's created.json).
META_FIELDS = ("sample_case", "applicant", "borrower_id", "application_id", "language", "reader",
               "message_mode", "policy_sha", "prompt_sha")


class Head(NamedTuple):
    """The chain head of a Case: last seq and its hash. (0, GENESIS) before the first event."""
    seq: int
    hash: str


class StaleHeadError(RuntimeError):
    """An append whose expected previous hash is not the Case's current chain head."""


class CaseExistsError(RuntimeError):
    """create() for a case id that already exists."""


class StoreUnavailable(RuntimeError):
    """No Case store can be used here (on Vercel without DATABASE_URL): fail closed."""


def canon(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def sha(obj) -> str:
    return hashlib.sha256(canon(obj).encode()).hexdigest()


def chain_event(head: Head, fields: Mapping[str, Any]) -> dict:
    """Build the next event on top of `head`: sets seq, prev_hash and hash."""
    body = {**fields, "seq": head.seq + 1, "prev_hash": head.hash}
    body.pop("hash", None)
    return {**body, "hash": sha(body)}


def check_links(events) -> None:
    """Refuse (StaleHeadError) a batch whose events do not form one chain: consecutive seq, each
    prev_hash the hash of the event before. Whether the first extends the head is the store's check."""
    for prev, ev in zip(events, events[1:]):
        if ev.get("seq") != prev.get("seq", 0) + 1 or ev.get("prev_hash") != prev.get("hash"):
            raise StaleHeadError(f"batch is not one chain at seq {ev.get('seq')}")


def check_extends(head: "Head", events, expected_prev_hash: str, case_id: str) -> None:
    """Refuse (StaleHeadError) unless `events` is one chain whose first event extends `head`, and
    `head` is the one the writer expected."""
    check_links(events)
    first = events[0]
    if head.hash != expected_prev_hash or first.get("prev_hash") != head.hash or first.get("seq") != head.seq + 1:
        raise StaleHeadError(f"case {case_id}: append does not extend the current head (seq {head.seq})")


@runtime_checkable
class CaseStore(Protocol):
    def create(self, case_id: str, meta: Mapping[str, Any]) -> None:
        """Register a new Case with no events. `meta` is the Case's summary (META_FIELDS: sample
        case, applicant, policy and prompt versions, ...), kept by every store; the Case timeline
        is the record. Raises CaseExistsError if the id is taken, KeyError for a malformed id."""

    def meta(self, case_id: str) -> dict:
        """The summary given to create(), as META_FIELDS -> str or None. KeyError if unknown."""

    def append(self, case_id: str, event: Mapping[str, Any], expected_prev_hash: str) -> None:
        """Append one event. Refused with StaleHeadError unless expected_prev_hash is the
        current head hash and the event extends it (seq = head.seq + 1, prev_hash = head.hash).
        KeyError for an unknown Case."""

    def append_many(self, case_id: str, events: list[Mapping[str, Any]], expected_prev_hash: str) -> None:
        """Append a chain of events atomically, all or nothing: the first must extend the current
        head (as for append), each later one the event before it (seq + 1, prev_hash = its hash).
        StaleHeadError otherwise (nothing written), KeyError for an unknown Case. An empty list
        writes nothing. One store round trip, so a Case engine operation costs one write."""

    def events(self, case_id: str) -> list[dict]:
        """Every stored event of the Case, in seq order, as written. KeyError if unknown."""

    def head(self, case_id: str) -> Head:
        """The recorded chain head. KeyError if unknown."""

    def exists(self, case_id: str) -> bool: ...

    def list_case_ids(self) -> list[str]:
        """Every Case id, sorted."""

    # Reading cache: a document's full extraction, kept outside the timeline. The timeline's
    # extraction event records the sha256 of this body, so a changed body is never reused.
    def save_extraction(self, case_id: str, key: str, body: str) -> None: ...

    def save_extractions(self, case_id: str, items: dict[str, str]) -> None:
        """Several readings for one Case, saved together (one round trip on Postgres)."""

    def load_extraction(self, case_id: str, key: str) -> Optional[str]: ...

    # Retention: synthetic Case data must not grow without bound.
    def purge_created_before(self, cutoff: datetime) -> list[str]:
        """Delete every Case created before `cutoff` (timezone-aware) with all its events and
        extractions; return their ids. Whole Cases only: no remaining Case's
        events change, so every remaining timeline still verifies."""


def retention_cutoff(now: Optional[datetime] = None) -> Optional[datetime]:
    """now - CASE_RETENTION_DAYS (default 30; fractions allowed). None when CASE_RETENTION_DAYS is
    "off" (keep everything). A malformed or negative value falls back to the default."""
    raw = (os.environ.get(RETENTION_ENV) or "").strip().lower()
    if raw == "off":
        return None
    try:
        days = float(raw) if raw else DEFAULT_RETENTION_DAYS
    except ValueError:
        days = DEFAULT_RETENTION_DAYS
    if not days >= 0:
        days = DEFAULT_RETENTION_DAYS
    return (now or datetime.now(timezone.utc)) - timedelta(days=days)


def verify_chain(store: CaseStore, case_id: str) -> tuple[bool, list[str]]:
    """Recompute the hash chain from the stored events and compare with the recorded head."""
    problems, prev = [], GENESIS
    try:
        raw = store.events(case_id)
        head = store.head(case_id)
    except (KeyError, ValueError) as e:
        return False, [f"cannot read the Case timeline: {e}"]
    for i, e in enumerate(raw, start=1):
        body = {k: v for k, v in e.items() if k != "hash"}
        if e.get("seq") != i:
            problems.append(f"event {i}: seq {e.get('seq')}")
        if e.get("prev_hash") != prev:
            problems.append(f"event {i}: chain broken (prev_hash)")
        if sha(body) != e.get("hash"):
            problems.append(f"event {i}: content changed (hash mismatch)")
        prev = e.get("hash")
    if head.seq != len(raw) or head.hash != prev:
        problems.append(f"head says seq {head.seq}, Case timeline has {len(raw)} events: "
                        "Case timeline truncated or head altered")
    return not problems, problems


# ---------- file store ----------

class FileCaseStore:
    """<root>/<case_id>/events.jsonl (the append-only Case timeline) + head.json, created.json
    (creation time and the Case summary) and extractions/. No document bytes.
    Not a production store for Case timelines: single host. Appends to one Case are serialised with an
    exclusive lock on <case_id>/.lock (POSIX flock), across threads and processes on this host."""

    def __init__(self, root: Path | str):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        gi = self.root / ".gitignore"
        if not gi.exists():
            gi.write_text("# Case timelines of synthetic demo cases: never commit\n*\n")

    def _dir(self, case_id: str) -> Path:
        if not CASE_ID_RE.fullmatch(case_id):
            raise KeyError(f"bad case id {case_id!r}")
        return self.root / case_id

    def _log(self, case_id: str) -> Path:
        return self._dir(case_id) / "events.jsonl"

    def attachment_dir(self, case_id: str) -> Path:
        """ADR 0010: the Case's kept papers, by SHA-256. Inside the Case folder, so retention removes them."""
        return self._dir(case_id) / "attachments"

    def _head_file(self, case_id: str) -> Path:
        return self._dir(case_id) / "head.json"

    def _known(self, case_id: str) -> Path:
        p = self._log(case_id)
        if not p.is_file():
            raise KeyError(f"unknown case {case_id!r}")
        return p

    def create(self, case_id: str, meta: Mapping[str, Any]) -> None:
        if self.exists(case_id):
            raise CaseExistsError(f"case {case_id!r} exists")
        self._dir(case_id).mkdir(parents=True, exist_ok=True)
        (self._dir(case_id) / "created.json").write_text(
            json.dumps({"created_at": datetime.now(timezone.utc).isoformat(), "meta": meta_values(meta)}))
        self._log(case_id).touch()

    def meta(self, case_id: str) -> dict:
        self._known(case_id)
        try:
            saved = json.loads((self._dir(case_id) / "created.json").read_text()).get("meta") or {}
        except (OSError, ValueError):
            saved = {}
        return {k: saved.get(k) for k in META_FIELDS}

    def exists(self, case_id: str) -> bool:
        try:
            return self._log(case_id).is_file()
        except KeyError:
            return False

    def events(self, case_id: str) -> list[dict]:
        p = self._known(case_id)
        return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]

    def head(self, case_id: str) -> Head:
        self._known(case_id)
        h = self._head_file(case_id)
        if not h.is_file():
            return Head(0, GENESIS)
        d = json.loads(h.read_text())
        return Head(d.get("seq"), d.get("hash"))

    @contextlib.contextmanager
    def _locked(self, case_id: str):
        self._known(case_id)
        with (self._dir(case_id) / ".lock").open("a+") as lf:
            if fcntl is not None:  # Linux / macOS
                fcntl.flock(lf, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lf, fcntl.LOCK_UN)
            else:  # Windows: lock the first byte (locking past the end of an empty file is allowed)
                lf.seek(0)
                msvcrt.locking(lf.fileno(), msvcrt.LK_LOCK, 1)  # retries for about 10 s, then raises OSError
                try:
                    yield
                finally:
                    lf.seek(0)
                    msvcrt.locking(lf.fileno(), msvcrt.LK_UNLCK, 1)

    def append(self, case_id: str, event: Mapping[str, Any], expected_prev_hash: str) -> None:
        self.append_many(case_id, [event], expected_prev_hash)

    def append_many(self, case_id: str, events: list[Mapping[str, Any]], expected_prev_hash: str) -> None:
        if not events:
            self._known(case_id)
            return
        with self._locked(case_id):
            check_extends(self.head(case_id), events, expected_prev_hash, case_id)
            with self._log(case_id).open("a", encoding="utf-8") as f:
                f.write("".join(canon(dict(e)) + "\n" for e in events))  # one write: the whole chain
            last = events[-1]
            self._head_file(case_id).write_text(json.dumps({"seq": last["seq"], "hash": last["hash"]}))

    def list_case_ids(self) -> list[str]:
        return [d.name for d in sorted(self.root.iterdir()) if d.is_dir() and (d / "events.jsonl").is_file()]

    def _ext(self, case_id: str, key: str) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,160}", key):
            raise KeyError(f"bad extraction key {key!r}")
        return self._dir(case_id) / "extractions" / f"{key}.json"

    def save_extraction(self, case_id: str, key: str, body: str) -> None:
        p = self._ext(case_id, key)
        p.parent.mkdir(parents=True, exist_ok=True)
        if not p.is_file() or p.read_text(encoding="utf-8") != body:
            p.write_text(body, encoding="utf-8")

    def save_extractions(self, case_id: str, items: dict[str, str]) -> None:
        for key, body in items.items():
            self.save_extraction(case_id, key, body)

    def load_extraction(self, case_id: str, key: str) -> Optional[str]:
        p = self._ext(case_id, key)
        return p.read_text(encoding="utf-8") if p.is_file() else None

    def _created_at(self, case_id: str) -> datetime:
        """created.json; for a Case written before it existed, its first event's time, else the
        Case timeline file's modification time."""
        d = self._dir(case_id)
        try:
            return datetime.fromisoformat(json.loads((d / "created.json").read_text())["created_at"])
        except (OSError, ValueError, KeyError, TypeError):
            pass
        try:
            first = next((line for line in self._log(case_id).read_text(encoding="utf-8").splitlines() if line.strip()), None)
            if first:
                return datetime.fromisoformat(json.loads(first)["at"])
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return datetime.fromtimestamp(self._log(case_id).stat().st_mtime, timezone.utc)

    def purge_created_before(self, cutoff: datetime) -> list[str]:
        purged = []
        for case_id in self.list_case_ids():
            try:
                if self._created_at(case_id) >= cutoff:
                    continue
                d = self._dir(case_id)
                with self._locked(case_id):  # waits for an append in progress
                    # Delete the Case timeline first, so the Case is gone (exists() is False and
                    # appends are refused) while the lock is still held. Everything but the open
                    # lock file goes here: Windows cannot delete a file that is still open.
                    self._log(case_id).unlink()
                    for p in d.iterdir():
                        if p.name == ".lock":
                            continue
                        if p.is_dir():
                            shutil.rmtree(p)
                        else:
                            p.unlink()
            except (OSError, KeyError):
                continue  # gone already, or unreadable: try again next time
            # The lock is released and its file closed, so the folder can go now. A leftover
            # folder holding only .lock is not a Case (no events.jsonl); a later run removes it.
            shutil.rmtree(d, ignore_errors=True)
            purged.append(case_id)
        return purged


# ---------- selection ----------

def meta_values(meta: Mapping[str, Any]) -> dict:
    """META_FIELDS from `meta`, as text or None (what every store keeps)."""
    return {k: None if meta.get(k) is None else str(meta.get(k)) for k in META_FIELDS}


def default_file_root() -> Path:
    return Path(os.environ.get("CASE_STORE_DIR") or (BASE / ".case_store"))


def demo_store_enabled() -> bool:
    """DEMO_EPHEMERAL_STORE=1 on a server with no database and no API key: an offline, synthetic-only
    demo that keeps Cases in the instance's temporary folder. They are lost when the instance
    restarts, and each serverless instance has its own. Opt-in only, never a silent fall back."""
    return (os.environ.get("DEMO_EPHEMERAL_STORE") == "1" and not os.environ.get("DATABASE_URL")
            and not os.environ.get("ANTHROPIC_API_KEY"))


def demo_store_root() -> Path:
    import tempfile
    return Path(os.environ.get("CASE_STORE_DIR") or (Path(tempfile.gettempdir()) / "ruribot_cases"))


def store_kind() -> str:
    """What from_env() would select: "database", "temporary" (demo store), "files" or "none"."""
    if os.environ.get("DATABASE_URL"):
        return "database"
    if os.environ.get("VERCEL_ENV"):
        return "temporary" if demo_store_enabled() else "none"
    return "files"


def from_env() -> CaseStore:
    """The Case store for this process, chosen from the environment at call time:
    DATABASE_URL set -> Postgres (schema from `python pg_store.py migrate`); on Vercel without it,
    the temporary demo store if DEMO_EPHEMERAL_STORE=1 (offline only, see demo_store_enabled),
    else StoreUnavailable (never a silent fall back to files on a serverless instance); otherwise
    the file store under CASE_STORE_DIR (default .case_store/)."""
    url = os.environ.get("DATABASE_URL")
    if url:
        import pg_store
        return pg_store.PostgresCaseStore(url)
    if os.environ.get("VERCEL_ENV"):
        if demo_store_enabled():
            return FileCaseStore(demo_store_root())
        why = (" DEMO_EPHEMERAL_STORE needs no ANTHROPIC_API_KEY (offline demo only)."
               if os.environ.get("DEMO_EPHEMERAL_STORE") == "1" else
               " For an offline demo without a database, set DEMO_EPHEMERAL_STORE=1.")
        raise StoreUnavailable("Cases are unavailable: no Case database is configured (DATABASE_URL)." + why)
    return FileCaseStore(default_file_root())


def scratch_store(tmp_dir: Path | str, prefix: str = "check") -> CaseStore:
    """A fresh, empty store for a check script: with DATABASE_URL set, a new migrated schema on
    that Postgres server (dropped when the process exits); otherwise a file store in tmp_dir."""
    url = os.environ.get("DATABASE_URL")
    if not url:
        return FileCaseStore(tmp_dir)
    import pg_store
    scoped = pg_store.create_scratch_schema(url, prefix)
    atexit.register(pg_store.drop_scratch_schema, scoped)
    pg_store.migrate(scoped)
    return pg_store.PostgresCaseStore(scoped)
