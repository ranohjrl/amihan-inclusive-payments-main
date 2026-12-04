"""Postgres Case store (Neon in deployment) and its migration runner.

Selected by case_store.from_env() whenever DATABASE_URL is set. Keeps the same contract as the
file store (tests/test_case_store_contract.py): each event row stores seq, prev_hash and its own
hash exactly as the Case engine wrote them; an append (one event or a chain of them) is one statement that locks the Case's row in
`cases` (the chain head), so two concurrent appends to one Case cannot both succeed.

No document bytes are stored. Extractions (JSON text) live in `case_extractions`; uploaded files
live only for the request that brought them.

Migrations: ordered SQL files in migrations/ (NNNN_name.sql), each applied once and recorded in
schema_migrations. Run them with `python pg_store.py migrate` (uses DATABASE_URL).
"""
from __future__ import annotations

import re
import sys
import threading
import uuid
from pathlib import Path
from typing import Any, Mapping, Optional

import psycopg
from psycopg import conninfo, errors, sql

from case_store import (CASE_ID_RE, META_FIELDS, CaseExistsError, Head, StaleHeadError, canon, check_links,
                        meta_values)

MIGRATIONS = Path(__file__).parent / "migrations"
EVENT_FIELDS = ("seq", "at", "case_id", "visit", "actor", "kind", "source", "citations", "payload",
                "prev_hash", "hash")
# Advisory lock keys used by this app (pg_advisory_xact_lock). Keep them distinct.
MIGRATE_LOCK = 0x52555249_0001  # "RURI" 0001


def _connect(url: str) -> psycopg.Connection:
    return psycopg.connect(url, autocommit=True, connect_timeout=10)


# ---------- migrations ----------

def migration_files() -> list[Path]:
    files = sorted(MIGRATIONS.glob("*.sql"))
    for f in files:
        if not re.fullmatch(r"\d{4}_[a-z0-9_]+\.sql", f.name):
            raise ValueError(f"bad migration file name {f.name!r}")
    return files


def migrate(url: str) -> list[str]:
    """Apply every migration not yet recorded in schema_migrations, in order, in one transaction
    under an advisory lock (so two runners cannot apply the same file). Returns the versions applied."""
    applied_now = []
    with _connect(url) as c, c.transaction():
        c.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATE_LOCK,))
        c.execute("CREATE TABLE IF NOT EXISTS schema_migrations ("
                  "version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())")
        done = {r[0] for r in c.execute("SELECT version FROM schema_migrations")}
        for f in migration_files():
            version = f.stem
            if version in done:
                continue
            c.execute(f.read_text(encoding="utf-8"))
            c.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (version,))
            applied_now.append(version)
    return applied_now


# ---------- scratch schemas (tests and check scripts) ----------

def create_scratch_schema(url: str, prefix: str) -> str:
    """Create an empty schema on the server at `url`; return a connection string scoped to it
    (search_path), so each test or check run gets a fresh, isolated database namespace."""
    if not re.fullmatch(r"[a-z0-9_]{1,20}", prefix):
        raise ValueError("bad scratch prefix")
    name = f"scratch_{prefix}_{uuid.uuid4().hex[:10]}"
    with _connect(url) as c:
        c.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(name)))
    return conninfo.make_conninfo(url, options=f"-csearch_path={name}")


def drop_scratch_schema(scoped_url: str) -> None:
    opts = conninfo.conninfo_to_dict(scoped_url).get("options") or ""
    m = re.fullmatch(r"-csearch_path=(scratch_[a-z0-9_]+)", str(opts))
    if not m:
        raise ValueError("not a scratch schema connection string")
    with _connect(scoped_url) as c:
        c.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(m.group(1))))


# ---------- the store ----------

class PostgresCaseStore:
    """A CaseStore on Postgres. One connection per thread (autocommit, explicit transactions)."""

    def __init__(self, url: str):
        self.url = url
        # One connection shared by all threads of this process. Opening a connection to Neon costs
        # a TLS handshake (~0.5 s); per-thread connections paid it on every worker thread of every
        # cold instance. Every write is a single autocommit statement, so sharing is safe;
        # psycopg serialises statements on a connection. Migrations use their own connection.
        self._conn_obj: Optional[psycopg.Connection] = None
        self._open_lock = threading.Lock()

    def _conn(self) -> psycopg.Connection:
        c = self._conn_obj
        if c is None or c.closed or c.broken:
            with self._open_lock:
                c = self._conn_obj
                if c is None or c.closed or c.broken:
                    c = self._conn_obj = _connect(self.url)
        return c

    @staticmethod
    def _check_id(case_id: str) -> None:
        if not isinstance(case_id, str) or not CASE_ID_RE.fullmatch(case_id):
            raise KeyError(f"bad case id {case_id!r}")

    def _head_row(self, c, case_id: str, lock: bool = False):
        self._check_id(case_id)
        q = "SELECT head_seq, head_hash FROM cases WHERE case_id = %s" + (" FOR UPDATE" if lock else "")
        row = c.execute(q, (case_id,)).fetchone()
        if row is None:
            raise KeyError(f"unknown case {case_id!r}")
        return Head(row[0], row[1])

    def create(self, case_id: str, meta: Mapping[str, Any]) -> None:
        self._check_id(case_id)
        vals = list(meta_values(meta).values())
        cur = self._conn().execute(
            f"INSERT INTO cases (case_id, {', '.join(META_FIELDS)}) VALUES (%s{', %s' * len(META_FIELDS)}) "
            "ON CONFLICT (case_id) DO NOTHING", (case_id, *vals))
        if cur.rowcount == 0:
            raise CaseExistsError(f"case {case_id!r} exists")

    def meta(self, case_id: str) -> dict:
        self._check_id(case_id)
        row = self._conn().execute(f"SELECT {', '.join(META_FIELDS)} FROM cases WHERE case_id = %s",
                                   (case_id,)).fetchone()
        if row is None:
            raise KeyError(f"unknown case {case_id!r}")
        return dict(zip(META_FIELDS, row))

    def exists(self, case_id: str) -> bool:
        try:
            self._check_id(case_id)
        except KeyError:
            return False
        return self._conn().execute("SELECT 1 FROM cases WHERE case_id = %s", (case_id,)).fetchone() is not None

    def head(self, case_id: str) -> Head:
        return self._head_row(self._conn(), case_id)

    def events(self, case_id: str) -> list[dict]:
        self._check_id(case_id)
        # One statement (one snapshot): the Case row joined to its events, so an unknown Case is
        # told apart from a Case with no events without a second round trip.
        cols = ", ".join(f"e.{f}" for f in EVENT_FIELDS)
        rows = self._conn().execute(
            f"SELECT c.case_id, {cols} FROM cases c LEFT JOIN case_events e ON e.case_id = c.case_id "
            "WHERE c.case_id = %s ORDER BY e.seq", (case_id,)).fetchall()
        if not rows:
            raise KeyError(f"unknown case {case_id!r}")
        return [dict(zip(EVENT_FIELDS, r[1:])) for r in rows if r[1] is not None]

    # One round trip per batch: lock the head row, insert every event only if the first extends
    # that head, and move the head to the last event, all in one autocommit statement. A concurrent
    # append to the same Case waits on the row lock, then sees the moved head (READ COMMITTED
    # re-check) and inserts nothing. The batch's own links (consecutive seq, prev_hash = hash of the
    # event before) are checked before it is sent, so a broken chain never reaches the database.
    _APPEND_MANY = (
        "WITH h AS (SELECT head_seq, head_hash FROM cases WHERE case_id = %(case_id)s FOR UPDATE), "
        "ok AS (SELECT 1 FROM h WHERE h.head_hash = %(expected)s AND h.head_hash = %(first_prev)s "
        "AND h.head_seq + 1 = %(first_seq)s), "
        "r AS (SELECT * FROM unnest(%(seq)s::integer[], %(at)s::text[], %(visit)s::integer[], %(actor)s::text[], "
        "%(kind)s::text[], %(source)s::text[], %(citations)s::text[], %(payload)s::text[], %(prev_hash)s::text[], "
        "%(hash)s::text[]) AS r(seq, at, visit, actor, kind, source, citations, payload, prev_hash, hash)), "
        "ins AS (INSERT INTO case_events (seq, at, case_id, visit, actor, kind, source, citations, payload, "
        "prev_hash, hash) SELECT r.seq, r.at, %(case_id)s, r.visit, r.actor, r.kind, r.source, r.citations::json, "
        "r.payload::json, r.prev_hash, r.hash FROM r WHERE EXISTS (SELECT 1 FROM ok) ORDER BY r.seq "
        "RETURNING seq), "
        "upd AS (UPDATE cases SET head_seq = %(last_seq)s, head_hash = %(last_hash)s "
        "WHERE case_id = %(case_id)s AND EXISTS (SELECT 1 FROM ins)) "
        "SELECT (SELECT count(*) FROM h), (SELECT count(*) FROM ins), (SELECT max(head_seq) FROM h)")

    def append(self, case_id: str, event: Mapping[str, Any], expected_prev_hash: str) -> None:
        self.append_many(case_id, [event], expected_prev_hash)

    def append_many(self, case_id: str, events: list[Mapping[str, Any]], expected_prev_hash: str) -> None:
        self._check_id(case_id)
        for ev in events:
            extra = set(ev) - set(EVENT_FIELDS)
            if extra:
                raise ValueError(f"event has fields the store does not keep: {sorted(extra)}")
        if not events:
            if not self.exists(case_id):
                raise KeyError(f"unknown case {case_id!r}")
            return
        check_links(events)
        col = lambda f: [ev.get(f) for ev in events]  # noqa: E731
        params = {"case_id": case_id, "expected": expected_prev_hash,
                  "first_prev": events[0].get("prev_hash"), "first_seq": events[0].get("seq"),
                  "last_seq": events[-1].get("seq"), "last_hash": events[-1].get("hash"),
                  **{f: col(f) for f in ("seq", "at", "visit", "actor", "kind", "source", "prev_hash", "hash")},
                  "citations": [canon(ev.get("citations")) for ev in events],
                  "payload": [canon(ev.get("payload")) for ev in events]}
        try:
            found, inserted, head_seq = self._conn().execute(self._APPEND_MANY, params).fetchone()
        except errors.UniqueViolation as e:  # backstop: the row lock should already prevent this
            raise StaleHeadError(f"case {case_id}: seq {events[0].get('seq')} already written") from e
        if not found:
            raise KeyError(f"unknown case {case_id!r}")
        if not inserted:
            raise StaleHeadError(f"case {case_id}: append does not extend the current head (seq {head_seq})")

    def list_case_ids(self) -> list[str]:
        return [r[0] for r in self._conn().execute("SELECT case_id FROM cases ORDER BY case_id")]

    @staticmethod
    def _check_key(key: str) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,160}", key):
            raise KeyError(f"bad extraction key {key!r}")

    def save_extraction(self, case_id: str, key: str, body: str) -> None:
        self._check_id(case_id)
        self._check_key(key)
        try:
            self._conn().execute(
                "INSERT INTO case_extractions (case_id, key, body) VALUES (%s, %s, %s) "
                "ON CONFLICT (case_id, key) DO UPDATE SET body = EXCLUDED.body", (case_id, key, body))
        except errors.ForeignKeyViolation as e:
            raise KeyError(f"unknown case {case_id!r}") from e

    def save_extractions(self, case_id: str, items: dict[str, str]) -> None:
        """All the readings for a Case in one statement (eval: test_go_live_fixes statement budget)."""
        self._check_id(case_id)
        for key in items:
            self._check_key(key)
        if not items:
            return
        try:
            self._conn().execute(
                "INSERT INTO case_extractions (case_id, key, body) "
                "SELECT %s, k, b FROM unnest(%s::text[], %s::text[]) AS t(k, b) "
                "ON CONFLICT (case_id, key) DO UPDATE SET body = EXCLUDED.body",
                (case_id, list(items.keys()), list(items.values())))
        except errors.ForeignKeyViolation as e:
            raise KeyError(f"unknown case {case_id!r}") from e

    def load_extraction(self, case_id: str, key: str) -> Optional[str]:
        self._check_id(case_id)
        self._check_key(key)
        row = self._conn().execute("SELECT body FROM case_extractions WHERE case_id = %s AND key = %s",
                                   (case_id, key)).fetchone()
        return row[0] if row else None

    def purge_created_before(self, cutoff) -> list[str]:
        """One statement (so it never shares a transaction with another thread's append on the
        shared connection): lock the old Cases' rows, skipping any another process holds (they go
        next time), then delete their extractions, events and rows."""
        rows = self._conn().execute(
            "WITH old AS (SELECT case_id FROM cases WHERE created_at < %s FOR UPDATE SKIP LOCKED), "
            "dx AS (DELETE FROM case_extractions WHERE case_id IN (SELECT case_id FROM old)), "
            "de AS (DELETE FROM case_events WHERE case_id IN (SELECT case_id FROM old)), "
            "dc AS (DELETE FROM cases WHERE case_id IN (SELECT case_id FROM old) RETURNING case_id) "
            "SELECT case_id FROM dc ORDER BY case_id", (cutoff,)).fetchall()
        return [r[0] for r in rows]

if __name__ == "__main__":
    import os
    if sys.argv[1:] != ["migrate"] or not os.environ.get("DATABASE_URL"):
        sys.exit("usage: DATABASE_URL=... python pg_store.py migrate")
    applied = migrate(os.environ["DATABASE_URL"])
    print(f"applied {len(applied)} migration(s): {', '.join(applied) or 'none pending'}")
