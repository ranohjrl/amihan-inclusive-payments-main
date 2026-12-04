"""An in-memory CaseStore for tests: proves the contract suite and the Case engine depend only on
the CaseStore interface, not on files."""
import copy
import threading
from datetime import datetime, timezone

from case_store import CASE_ID_RE, GENESIS, CaseExistsError, Head, check_extends, meta_values


class MemoryCaseStore:
    def __init__(self):
        self.rows: dict[str, list[dict]] = {}
        self.heads: dict[str, Head] = {}
        self.extractions: dict[tuple[str, str], str] = {}
        self.created: dict[str, datetime] = {}
        self.metas: dict[str, dict] = {}
        self._lock = threading.Lock()

    def _known(self, case_id):
        if case_id not in self.rows:
            raise KeyError(f"unknown case {case_id!r}")

    def create(self, case_id, meta):
        if not CASE_ID_RE.fullmatch(case_id):
            raise KeyError(f"bad case id {case_id!r}")
        if case_id in self.rows:
            raise CaseExistsError(case_id)
        self.rows[case_id], self.heads[case_id] = [], Head(0, GENESIS)
        self.created[case_id] = datetime.now(timezone.utc)
        self.metas[case_id] = meta_values(meta)

    def meta(self, case_id):
        self._known(case_id)
        return dict(self.metas[case_id])

    def purge_created_before(self, cutoff):
        with self._lock:
            gone = sorted(c for c, at in self.created.items() if at < cutoff)
            for c in gone:
                del self.rows[c], self.heads[c], self.created[c], self.metas[c]
                for k in [k for k in self.extractions if k[0] == c]:
                    del self.extractions[k]
            return gone

    def append(self, case_id, event, expected_prev_hash):
        self.append_many(case_id, [event], expected_prev_hash)

    def append_many(self, case_id, events, expected_prev_hash):
        with self._lock:
            self._known(case_id)
            if not events:
                return
            check_extends(self.heads[case_id], events, expected_prev_hash, case_id)
            self.rows[case_id].extend(copy.deepcopy(dict(e)) for e in events)
            self.heads[case_id] = Head(events[-1]["seq"], events[-1]["hash"])

    def events(self, case_id):
        self._known(case_id)
        return copy.deepcopy(self.rows[case_id])

    def head(self, case_id):
        self._known(case_id)
        return self.heads[case_id]

    def exists(self, case_id):
        return case_id in self.rows

    def list_case_ids(self):
        return sorted(self.rows)

    def save_extraction(self, case_id, key, body):
        self.extractions[(case_id, key)] = body

    def save_extractions(self, case_id, items):
        for key, body in items.items():
            self.save_extraction(case_id, key, body)

    def load_extraction(self, case_id, key):
        return self.extractions.get((case_id, key))
