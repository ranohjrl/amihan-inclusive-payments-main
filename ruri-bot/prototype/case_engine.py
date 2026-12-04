"""Case Engine: stateful loan-file cases, each with an append-only, hash-chained Case timeline.

A case is a sequence of visits. Visit 1 is the first submission; each later visit adds or
replaces documents. Each time something reaches the case (opened, documents, a chat reply) the
agent loop runs once: planner.py writes a "plan" event (what the file still needs, the exact tool
calls, which documents to read and which earlier readings to reuse), the plan is carried out, and a
"plan_outcome" event records whether it was followed, what was resolved, and the next move.
Every visit runs lookup -> process -> solution and appends events for every
lookup, extraction, check, gap, flag, status change, borrower message and loan file, plus every
time an officer opens the file. The case's state is rebuilt by replaying its events.

Append-only and tamper-evident:
  - the store only appends; there is no update API, and no way to delete single events:
    retention (purge_expired) only ever removes whole Cases past CASE_RETENTION_DAYS, so every
    remaining Case timeline still verifies
  - every live model call is a "model_call" event (tokens, estimated cost; see model_usage.py), and
    every live call the caps refuse is a "live_call_refused" event (actor system, no names or files)
  - each Case records the policy and reader prompt versions it was opened with (policy_sha,
    prompt_sha), in its case_opened event and in the store's Case summary
  - each event stores the hash of the previous event (a hash chain) and its own hash; a head file
    keeps the last seq and hash, so a truncated tail is detected too. verify() checks all of it.
  - events are frozen models when read back

Agents prepare, people decide:
  - agent statuses are only open -> incomplete | flagged | ready_for_review. There is no approved
    or declined status and no score. The agent's loan file always carries officer_decision "pending".
  - every agent payload is scanned for decision wording before it is written. A violation raises
    and nothing is written.
  - an officer opening a file is logged (who, which visit, which loan-file hash).
  - the officer's own decision (approved | declined | more_info_requested) is one event kind,
    "officer_decision", that only actor "officer" can write, through record_officer_decision().
    It is bound to the exact loan-file hash that officer opened, so a decision always refers to a
    file a person has seen. Approved or declined closes the case: no more visits or decisions.
    "more_info_requested" reopens the loop: the borrower gets a cited message for the checklist
    items the officer chose, and the next visit is checked again from the start.

Policy search (policy_search.py): after each check the agent searches the manual and circulars for
every need it leaves open and attaches the passage IDs (never the text) to the need; each search
is a "lookup" event. An officer's own search is an "officer_search" event with their query.

Borrower chat replies (replies.py): record_borrower_reply() logs the borrower's own words
("borrower_reply", actor borrower, stored as written and never scanned or rewritten), then the
agent's reading of them ("reply_interpreted": item, intent and a character span per claim), then
the bank's cited answer (a "borrower_message"). Replies never change the loan file or the status:
only documents do. Anything the agent cannot answer from policy is marked for a loan officer.


Storage: every Case timeline read and write goes through a CaseStore (case_store.py). The default
is the file store under CASE_STORE_DIR, default ruri-bot/prototype/.case_store/ (git-ignored by its
own .gitignore). With DATABASE_URL set, the Postgres store (pg_store.py, Neon in deployment) is
used instead; on Vercel there is no other. Uploaded document bytes are kept only while the request
that brought them runs: later Visits reuse stored extractions. Synthetic data only. The file store
is not a production store for Case timelines.
"""
from __future__ import annotations

import contextlib
import copy
import functools
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Literal, Optional

from pydantic import BaseModel, ConfigDict

import time

import autonomy
import lookup
import masking
import metrics as metrics_mod
import model_usage
import planner
import process
import replies
import solution
import case_store
import outbox as outbox_mod
import supervision
from case_store import CaseStore
from lookup import PH_TZ, Timeline

log = logging.getLogger("case_engine")

BASE = Path(__file__).parent
SAMPLES_20 = BASE / "samples_20"
GENESIS = case_store.GENESIS

CASE_STATUSES = ("open", "incomplete", "flagged", "ready_for_review")  # agent statuses: no decision states, by design
EVENT_KINDS = ("case_opened", "documents_submitted", "lookup", "extraction", "check", "gap", "flag",
               "status_changed", "borrower_message", "loan_file_assembled", "officer_viewed", "officer_decision",
               "borrower_reply", "reply_interpreted", "plan", "plan_outcome", "officer_search", "model_call",
               "live_call_refused", "application_received",
               # supervised autonomy (ADR 0004, proposed): a borrower follow-up's way out of the app
               "message_queued", "message_sent", "message_held", "message_cancelled", "message_reviewed",
               # ADR 0006 (proposed): an officer asked for a translation of a borrower's reply
               "reply_translated",
               # ADR 0007: the app told the officers on Telegram that a borrower applied
               "officer_notified",
               # ADR 0008: a write tool's proposal, and what became of it (only an officer applies one)
               "action_proposed", "action_approved", "action_rejected", "action_expired",
               # ADR 0010: an officer opened a paper the borrower attached (who, which hash; never the bytes)
               "attachment_viewed")
MODEL_CALL_KEYS = {"call", "model", *model_usage.TOKEN_FIELDS, "cost_usd"}  # tokens and estimated cost only
REFUSAL_KEYS = {"call", "reason", "calls_needed", "detail"}  # which call, why, how many: no names or files
PLANNER_KINDS = ("plan", "plan_outcome")                    # written only by actor "planner", and it writes nothing else
PERSON_KINDS = {"officer_viewed": "officer", "officer_decision": "officer", "officer_search": "officer",
                "borrower_reply": "borrower", "application_received": "borrower",
                "message_cancelled": "officer", "message_reviewed": "officer",
                "action_approved": "officer", "action_rejected": "officer", "attachment_viewed": "officer"}
OFFICER_KINDS = ("officer_viewed", "officer_decision", "officer_search",  # the only kinds actor "officer" may write
                 "message_sent", "message_cancelled", "message_reviewed", "action_approved", "action_rejected",
                 "attachment_viewed")
# The dispatcher queues a borrower follow-up and sends or holds it, as autonomy.decide() says; it writes nothing else.
# Only it queues or holds; a message is sent by the dispatcher (supervised) or by an officer (a held message).
DISPATCHER_KINDS = ("message_queued", "message_sent", "message_held")
MESSAGE_QUEUED_KEYS = {"message_id", "key", "kind", "text", "generator", "language", "items", "citations", "note"}
MESSAGE_SENT_KEYS = {"message_id", "channel", "delivery_id", "sent_by", "mode"}
MESSAGE_HELD_KEYS = {"message_id", "reasons"}
MESSAGE_CANCELLED_KEYS = {"message_id", "officer"}
MESSAGE_REVIEWED_KEYS = {"message_id", "officer", "verdict"}
REVIEW_VERDICTS = ("right", "wrong")
SEND_FAILED = "send_failed"
OFFICER_SEARCH_KEYS = {"officer", "query", "corpus_sha256", "hits"}
OFFICER_NOTIFIED_KEYS = {"notice", "channel", "recipients", "delivered", "error", "text"}  # never a token or chat ID
CORE_LOOKUPS = ("customer", "loans", "deposits")  # officer reads of a Case's own borrower (ADR 0005)
# ADR 0008: write tools only propose; an officer approves on the officer screen; then the app applies.
WRITE_TOOLS = ("draft_loan_packet",)  # built so far; the others in CLAUDE.md come one at a time
AGENT_KINDS = ("action_proposed",)    # the only kind actor "agent" (Hermes, through the MCP server) may write
ACTION_PROPOSED_KEYS = {"proposal_id", "tool", "inputs", "inputs_sha256", "requested_by", "loan_file_sha256"}
ACTION_APPROVED_KEYS = {"proposal_id", "officer", "inputs_sha256", "result"}
ACTION_REJECTED_KEYS = {"proposal_id", "officer", "reason"}
ACTION_EXPIRED_KEYS = {"proposal_id", "why"}
EXPIRY_REASONS = ("older than one working day", "loan file changed", "case closed")
PROPOSAL_TTL = timedelta(hours=10)    # one working day, like an officer session (gate.SESSION_SECONDS)
PROPOSAL_ID_RE = re.compile(r"P-[0-9a-f]{12}")
BORROWER_KINDS = ("documents_submitted", "borrower_reply", "application_received")  # the only kinds actor "borrower" may write
BORROWER_REPLY_KEYS = {"reply_id", "text", "channel"}
REPLY_INPUTS = ("text", "voice")  # typed, or spoken and checked by the borrower before sending (ADR 0006)
REPLY_TRANSLATED_KEYS = {"reply_id", "target", "text", "requested_by", "translator"}
APPLICATION_KEYS = {"text", "channel", "language"}  # the borrower's own application message, as written
# What the chat asks the borrower one question at a time before the Case opens, confirmed by the
# borrower on a summary (Hard rule 3). Code checks the shape; the mobile number is kept masked (Hard rule 9).
DETAIL_KEYS = ("full_name", "mobile", "crop", "loan_amount", "place")
DETAIL_TEXT_MAX = 100
LOAN_AMOUNT_MAX = 10_000_000  # pesos
_MOBILE_RE = re.compile(r"(?:\+?63|0)(9\d{9})")


def clean_details(details: dict) -> dict:
    """The borrower's answers, checked and normalised by code. Raises ValueError on a bad answer."""
    if not isinstance(details, dict) or set(details) != set(DETAIL_KEYS):
        raise ValueError(f"application details must be exactly {list(DETAIL_KEYS)}")
    out = {}
    for k in ("full_name", "crop", "place"):
        v = details[k]
        if not isinstance(v, str) or not 0 < len(v.strip()) <= DETAIL_TEXT_MAX:
            raise ValueError(f"{k} must be 1-{DETAIL_TEXT_MAX} characters")
        out[k] = masking.mask_numbers(" ".join(v.split()))
    mobile = details["mobile"]
    m = _MOBILE_RE.fullmatch(re.sub(r"[\s-]", "", mobile)) if isinstance(mobile, str) else None
    if not m:
        raise ValueError("mobile must be a Philippine mobile number, e.g. 0917 123 4567")
    out["mobile"] = masking.mask_numbers("0" + m.group(1))  # Hard rule 9: only the last 4 digits are kept
    amount = details["loan_amount"]
    if isinstance(amount, bool) or not isinstance(amount, int) or not 0 < amount <= LOAN_AMOUNT_MAX:
        raise ValueError(f"loan_amount must be a whole number of pesos, 1-{LOAN_AMOUNT_MAX:,}")
    out["loan_amount"] = amount
    return {k: out[k] for k in DETAIL_KEYS}


def _details_logged_shape(d) -> bool:
    """What clean_details() returns, as the Case timeline accepts it: nothing unchecked, nothing unmasked."""
    if not isinstance(d, dict) or list(d) != list(DETAIL_KEYS):
        return False
    texts = [d[k] for k in ("full_name", "crop", "place")]
    return all(isinstance(v, str) and 0 < len(v) <= DETAIL_TEXT_MAX and not masking.has_unmasked_number(v) for v in texts) \
        and isinstance(d["mobile"], str) and re.fullmatch(r"X{7}\d{4}", d["mobile"]) is not None \
        and type(d["loan_amount"]) is int and 0 < d["loan_amount"] <= LOAN_AMOUNT_MAX


def _same_name(a: str, b: str) -> bool:
    norm = lambda x: " ".join(re.sub(r"[^\w\s]", " ", x.casefold()).split())
    return norm(a) == norm(b)
RETRY_KEY_RE = re.compile(r"[A-Za-z0-9_-]{8,64}")  # one per submission, made by the client (e.g. a UUID)
OPENED_VIA = ("officer_screen", "borrower_chat")
REPLY_ANSWER_SOURCE = "replies.answer"
OFFICER_DECISIONS = ("approved", "declined", "more_info_requested")
FINAL_DECISIONS = ("approved", "declined")
OFFICER_DECISION_KEYS = {"officer", "decision", "reason", "items", "loan_file_sha256", "status", "underwriting_reviewed"}
OFFICER_REQUEST_SOURCE = "solution.compose_officer_request"
Actor = Literal["system", "borrower", "officer", "lookup", "process", "solution", "planner", "dispatcher", "agent"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Event(_Strict):
    seq: int
    at: str              # ISO timestamp, PH time
    case_id: str
    visit: int
    actor: Actor
    kind: Literal[EVENT_KINDS]
    source: str          # module/function or person that produced it
    citations: tuple[str, ...]
    payload: dict[str, Any]
    prev_hash: str
    hash: str


class VisitView(_Strict):
    visit: int
    files: tuple[str, ...]
    new_files: tuple[str, ...]
    superseded: tuple[str, ...]
    status: str
    message: Optional[dict]
    loan_file: dict
    loan_file_sha256: str


class CaseState(_Strict):
    case_id: str
    sample_case: str
    applicant: str
    borrower_id: Optional[str]
    application_id: Optional[str]
    preferred_language: Optional[str]
    language: Optional[str]
    reader: str
    message_mode: str
    as_of: date
    status: str
    status_history: tuple[tuple[int, str, str], ...]  # (visit, from, to)
    files: tuple[str, ...]                             # current document paths
    visits: tuple[VisitView, ...]
    officer_views: tuple[dict, ...]
    events: int
    head_hash: str
    policy_sha: Optional[str] = None        # policy version the Case was opened with
    prompt_sha: Optional[str] = None        # reader prompt version the Case was opened with
    officer_decision: Literal["pending", "approved", "declined"] = "pending"  # set only by a person
    officer_actions: tuple[dict, ...] = ()  # every officer_decision event, oldest first
    open_request: Optional[dict] = None     # a "more info" request the borrower has not answered yet
    replies: tuple[dict, ...] = ()          # borrower chat replies with the agent's reading and answer
    replies_for_officer: int = 0            # replies marked for an officer since an officer last opened the file
    pending_questions: tuple[str, ...] = () # their reply ids
    plans: tuple[dict, ...] = ()            # every loop iteration: {visit, at, seq, plan, outcome}
    open_needs: tuple[dict, ...] = ()       # what the file still needs, from the latest plan outcome
    loop: dict = {}                         # loop metrics for pilot reporting
    opened_via: str = "officer_screen"      # who started the Case: an officer, or the borrower applying by chat
    application: Optional[dict] = None      # the borrower's application message, as written (borrower_chat only)
    outbox: tuple[dict, ...] = ()           # borrower follow-ups on their way out of the app: queued, sent, held, cancelled
    proposals: tuple[dict, ...] = ()        # ADR 0008: write-tool proposals: waiting, applied, rejected, expired
    last_at: Optional[str] = None           # when the latest event on the Case timeline was written


class DecisionGuardError(ValueError):
    """Raised when something would record an automated decision. Nothing is written."""


class AttachmentChangedError(RuntimeError):
    """ADR 0010: a kept paper no longer matches the SHA-256 it is kept under. Refused, never served."""


def attachments_on() -> bool:
    """ADR 0010: papers are kept only when ATTACHMENT_STORE=local (off by default)."""
    return (os.environ.get("ATTACHMENT_STORE") or "").strip().lower() == "local"


class CaseConflictError(ValueError):
    """The request conflicts with the case's current state (closed case, newer loan file)."""


# ---------- helpers ----------

def _officer_name(officer: str) -> str:
    officer = (officer or "").strip()
    if not officer or len(officer) > 80:
        raise ValueError("officer name required (max 80 characters)")
    return officer


def _item_labels(items) -> tuple[str, ...]:
    labels = []
    for i in items:
        r = lookup.policy().clause(i) if i else None
        if r is not None and r.found:
            labels.append(r.rules[0].label)
        elif i in planner.RECORD_QUERIES:
            labels.append(planner.RECORD_QUERIES[i])
    return tuple(dict.fromkeys(labels))


def _plan_citations(plan: planner.Plan, intake: process.CaseIntake) -> list[str]:
    cites = [c for s in plan.steps for c in s.citations] + [c for n in plan.needs for c in n.clauses]
    return list(dict.fromkeys(cites)) or [intake.ref]


def _outcome_citations(plan: planner.Plan, outcome: planner.PlanOutcome, intake: process.CaseIntake) -> list[str]:
    cites = [c for n in outcome.open_needs for c in n.clauses] + \
            [c for n in plan.needs if n.key in outcome.resolved for c in n.clauses]
    return list(dict.fromkeys(cites)) or [intake.ref]


def _loop_metrics(plans: list[dict], open_needs) -> dict:
    """Per-case figures for pilot reporting: loop iterations, documents read versus reused, how
    many borrower items were asked for and resolved, and processing time."""
    outs = [p["outcome"] for p in plans if p["outcome"]]
    asked = {n["key"] for o in outs for n in o["open_needs"] if n["owner"] == "borrower"}
    still = {n["key"] for n in open_needs if n["owner"] == "borrower"}
    handed = next((o["iteration"] for o in outs if o["next"] == "hand_to_officer"), None)
    return {"iterations": len(plans), "documents_read": sum(o["reads"] for o in outs),
            "documents_reused": sum(o["reused"] for o in outs),
            "needs_resolved": sum(len(o["resolved"]) for o in outs),
            "borrower_items_asked": len(asked), "borrower_items_resolved": len(asked - still),
            "first_handed_to_officer_iteration": handed,
            "plans_not_followed": sum(1 for o in outs if not o["followed"]),
            "processing_ms": sum(o["elapsed_ms"] for o in outs)}

_canon = case_store.canon
_sha = case_store.sha


def _strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield str(k)
            yield from _strings(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _strings(v)


def sample_sidecar_index() -> dict[str, Path]:
    """sha256 of every samples_20 image -> its sidecar, so uploaded copies of synthetic samples
    can be read offline. Other uploads have no sidecar and read as unreadable offline."""
    if not hasattr(sample_sidecar_index, "cache"):
        sample_sidecar_index.cache = {hashlib.sha256(p.read_bytes()).hexdigest(): p.with_suffix(".json")
                                      for p in SAMPLES_20.rglob("*.png") if p.with_suffix(".json").is_file()}
    return sample_sidecar_index.cache


def default_store() -> Path:
    """Root of the default file store (CASE_STORE_DIR, else .case_store/)."""
    return case_store.default_file_root()


# ---------- batched writes ----------

class _Pending:
    """Appends to one Case not yet in the store: `events`, chained on `base`, and the `fields` each
    was built from, so they can be chained again on a moved head."""
    __slots__ = ("base", "from_cache", "fields", "events")

    def __init__(self, base: "case_store.Head", from_cache: bool):
        self.base, self.from_cache, self.fields, self.events = base, from_cache, [], []


class _BatchingStore:
    """The Case engine's view of its CaseStore: appends are held per Case and written with one
    append_many, so an engine operation costs one store round trip for its whole burst of events.

    Nothing observes the store without the held events: every read of a Case (events, head, meta,
    existence, extractions) first writes that Case's held events, and listing or purging writes all
    of them; every public engine operation writes them when it ends, also when it fails (the work
    that happened, e.g. a live model call, is on the record). Held events are dropped once a write
    is attempted, so a failed write never leaks into a later operation.

    Heads: the head this process last wrote or read for a Case is reused to chain new events. If
    another process moved it, the store refuses the batch; the head is read fresh and the batch
    chained again on it, once. A second refusal (or a refusal of a batch chained on a head just
    read) is a real concurrent change: CaseConflictError.

    During an operation, the thread running it reuses the Case timeline it already read (extended
    with what it wrote) instead of reading it again: one read per operation. Other threads always
    read the store."""

    def attachment_dir(self, case_id: str) -> Optional[Path]:
        """ADR 0010: the file store's kept-papers folder for a Case; None on a store that keeps no papers."""
        fn = getattr(self.store, "attachment_dir", None)
        return None if fn is None else fn(case_id)

    def __init__(self, store: CaseStore):
        self.store = store
        self._lock = threading.RLock()
        self._heads: dict[str, case_store.Head] = {}
        self._pending: dict[str, _Pending] = {}
        self._pending_ext: dict[str, list[tuple[int, str, str]]] = {}  # readings held with the Case's events
        self._seen: dict[str, list[dict]] = {}  # Case timelines read in the current operation
        self._owner: Optional[int] = None
        self._depth = 0

    # ----- operation scope (the caller holds the engine lock) -----
    def enter(self) -> None:
        with self._lock:
            self._owner, self._depth = threading.get_ident(), self._depth + 1

    def exit(self, ok: bool) -> None:
        with self._lock:
            self._depth -= 1
            if self._depth:
                return
            try:
                self.flush_all()
            except Exception as e:
                if ok:
                    raise
                # the operation's own error is the one to report
                log.warning("could not write the Case timeline of a failed operation: %s", type(e).__name__)
            finally:
                self._owner = None
                self._seen.clear()

    def _in_operation(self) -> bool:
        return self._depth > 0 and self._owner == threading.get_ident()

    # ----- writes -----
    def append(self, case_id: str, fields: dict) -> "Event":
        with self._lock:
            p = self._pending.get(case_id)
            if p is None:
                cached = self._heads.get(case_id)
                p = _Pending(cached if cached is not None else self.store.head(case_id), cached is not None)
            tip = case_store.Head(p.events[-1]["seq"], p.events[-1]["hash"]) if p.events else p.base
            body = case_store.chain_event(tip, fields)
            ev = Event.model_validate(body)  # validate before holding it
            p.fields.append(fields)
            p.events.append(body)
            self._pending[case_id] = p
            if not self._in_operation():
                self.flush(case_id)  # no operation to end: write now
            return ev

    def flush(self, case_id: str) -> None:
        with self._lock:
            held = self._pending_ext.pop(case_id, None)  # dropped whatever happens next
            p = self._pending.pop(case_id, None)  # dropped whatever happens next
            ext_error: Optional[BaseException] = None
            if held:
                # readings first, in one write: an event that records a reading comes after it (the cut below)
                try:
                    self.store.save_extractions(case_id, {k: b for _, k, b in held})
                except Exception as e:
                    ext_error = e
                    cut = min(i for i, _, _ in held)  # events from the first held reading on are not written
                    if p is not None:
                        del p.events[cut:]
                        del p.fields[cut:]
            if p is None or not p.events:
                if ext_error is not None:
                    raise ext_error
                return
            events = p.events
            try:
                try:
                    self.store.append_many(case_id, events, expected_prev_hash=p.base.hash)
                except case_store.StaleHeadError as e:
                    self._heads.pop(case_id, None)
                    self._seen.pop(case_id, None)
                    if not p.from_cache:
                        raise CaseConflictError(f"case {case_id} changed while this step ran; try again") from e
                    head = self.store.head(case_id)
                    events = []
                    for f in p.fields:
                        events.append(case_store.chain_event(
                            case_store.Head(events[-1]["seq"], events[-1]["hash"]) if events else head, f))
                        Event.model_validate(events[-1])
                    try:
                        self.store.append_many(case_id, events, expected_prev_hash=head.hash)
                    except case_store.StaleHeadError as e2:
                        raise CaseConflictError(f"case {case_id} changed while this step ran; try again") from e2
            except BaseException:
                self._heads.pop(case_id, None)
                self._seen.pop(case_id, None)
                raise
            self._heads[case_id] = case_store.Head(events[-1]["seq"], events[-1]["hash"])
            if case_id in self._seen:
                self._seen[case_id].extend(copy.deepcopy(events))
            if ext_error is not None:
                raise ext_error

    def flush_all(self) -> None:
        with self._lock:
            errors = []
            for case_id in list(set(self._pending) | set(self._pending_ext)):
                try:
                    self.flush(case_id)
                except Exception as e:
                    errors.append(e)
            if errors:
                raise errors[0]

    def create(self, case_id: str, meta) -> None:
        with self._lock:
            self.store.create(case_id, meta)
            self._heads[case_id] = case_store.Head(0, case_store.GENESIS)
            if self._in_operation():
                self._seen[case_id] = []

    def save_extraction(self, case_id: str, key: str, body: str) -> None:
        # held with the Case's events: written in one statement before them (see flush)
        with self._lock:
            p = self._pending.get(case_id)
            self._pending_ext.setdefault(case_id, []).append((len(p.events) if p else 0, key, body))

    # ----- reads: held events are written first -----
    def events(self, case_id: str) -> list[dict]:
        with self._lock:
            self.flush(case_id)
            if self._in_operation() and case_id in self._seen:
                return copy.deepcopy(self._seen[case_id])
            rows = self.store.events(case_id)
            self._heads[case_id] = (case_store.Head(rows[-1]["seq"], rows[-1]["hash"]) if rows
                                    else case_store.Head(0, case_store.GENESIS))
            if self._in_operation():
                self._seen[case_id] = copy.deepcopy(rows)
            return rows

    def head(self, case_id: str) -> "case_store.Head":
        with self._lock:
            self.flush(case_id)
            return self.store.head(case_id)

    def meta(self, case_id: str) -> dict:
        with self._lock:
            self.flush(case_id)
            return self.store.meta(case_id)

    def exists(self, case_id: str) -> bool:
        with self._lock:
            if case_id in self._pending:
                self.flush(case_id)
            return self.store.exists(case_id)

    def load_extraction(self, case_id: str, key: str) -> Optional[str]:
        with self._lock:
            self.flush(case_id)
            return self.store.load_extraction(case_id, key)

    def list_case_ids(self) -> list[str]:
        with self._lock:
            self.flush_all()
            return self.store.list_case_ids()

    def purge_created_before(self, cutoff) -> list[str]:
        with self._lock:
            self.flush_all()
            purged = self.store.purge_created_before(cutoff)
            for case_id in purged:
                self._heads.pop(case_id, None)
                self._seen.pop(case_id, None)
            return purged

    def verify(self, case_id: str) -> tuple[bool, list[str]]:
        with self._lock:
            self.flush(case_id)
        return case_store.verify_chain(self.store, case_id)  # always the store itself, never a reused read


def mask_account_id(account_id: str) -> str:
    """Hard rule 9 for core-banking account IDs, which are too short for masking.mask_numbers():
    every digit but the last 4 becomes X ("SA-10001" -> "SA-X0001")."""
    total = sum(c.isdigit() for c in account_id)
    out, seen = [], 0
    for c in account_id:
        if c.isdigit():
            seen += 1
            out.append(c if seen > total - 4 else "X")
        else:
            out.append(c)
    return "".join(out)


def _operation_method(fn):
    """A public engine operation: runs under the engine lock, and its Case timeline appends are
    written in one store write when it ends, also when it fails (CaseEngine._operation)."""
    @functools.wraps(fn)
    def run(self, *args, **kwargs):
        with self._operation():
            return fn(self, *args, **kwargs)
    return run


# ---------- the engine ----------

def _without(text: str, case_id: Optional[str]) -> str:
    """The text with this Case's ID taken out: a record ID, not a number to mask (eval case 34)."""
    return text.replace(case_id, " ") if case_id else text


class CaseEngine:
    def __init__(self, store: "CaseStore | Path | str | None" = None):
        """`store` is a CaseStore, or a directory for a file store. None: case_store.from_env()."""
        if store is None:
            store = case_store.from_env()
        elif isinstance(store, (str, Path)):
            store = case_store.FileCaseStore(store)
        self.store: CaseStore = store
        self._lock = threading.RLock()
        self._db = _BatchingStore(store)  # every timeline read and write of the engine goes through it
        # supervised autonomy (ADR 0004, proposed): who may send, where it goes, and the clock limits are read against
        self.settings = supervision.from_env()
        self.sender: outbox_mod.Sender = outbox_mod.TestOutbox()
        self.clock: Callable[[], datetime] = lambda: datetime.now(PH_TZ)

    @contextlib.contextmanager
    def _operation(self):
        """One public engine operation: its appends reach the store in one write when it ends
        (also when it fails), or earlier if anything reads that Case first."""
        with self._lock:
            self._db.enter()
            ok = False
            try:
                yield
                ok = True
            finally:
                self._db.exit(ok)

    # ----- storage: every timeline read and write goes through self._db (batching self.store) -----
    def exists(self, case_id: str) -> bool:
        return self._db.exists(case_id)

    def _read_raw(self, case_id: str) -> list[dict]:
        return self._db.events(case_id)

    def events(self, case_id: str) -> tuple[Event, ...]:
        return tuple(Event.model_validate(e) for e in self._read_raw(case_id))

    def _guard(self, kind: str, payload: dict, citations, actor: str, case_id: Optional[str] = None) -> None:
        if kind not in EVENT_KINDS:
            raise DecisionGuardError(f"event kind {kind!r} is not allowed")
        if (kind in PERSON_KINDS and PERSON_KINDS[kind] != actor) or (actor == "officer" and kind not in OFFICER_KINDS) \
                or (actor == "borrower" and kind not in BORROWER_KINDS) \
                or (actor == "dispatcher" and kind not in DISPATCHER_KINDS) \
                or ((actor == "agent") != (kind in AGENT_KINDS)) \
                or (kind == "action_expired" and actor != "system") \
                or (kind in ("message_queued", "message_held") and actor != "dispatcher") \
                or ((kind in PLANNER_KINDS) != (actor == "planner")):
            raise DecisionGuardError(f"actor {actor!r} cannot write a {kind} event")
        if kind == "officer_search":
            # The officer's own query: checked for shape, not wording (like their decision reason).
            if set(payload) != OFFICER_SEARCH_KEYS or not isinstance(payload["query"], str) \
                    or not 0 < len(payload["query"]) <= 500:
                raise DecisionGuardError(f"officer_search payload must be {sorted(OFFICER_SEARCH_KEYS)}, query 1-500 chars")
            return
        if kind in DISPATCHER_KINDS + ("message_cancelled", "message_reviewed"):
            self._guard_message(kind, payload, actor)  # shape; message_queued text then gets the decision-word scan below
        if kind in ("application_received", "borrower_reply") and masking.has_unmasked_number(str(payload.get("text", ""))):
            raise DecisionGuardError(f"{kind} text holds an ID or account number that was not masked (Hard rule 9)")
        if kind == "application_received":
            # The borrower's own words when they apply: checked for shape, not wording (like a reply).
            if "details" in payload and not _details_logged_shape(payload["details"]):
                raise DecisionGuardError("application_received details must be the checked answers "
                                         f"{list(DETAIL_KEYS)}, with the mobile number masked (Hard rule 9)")
            if set(payload) - {"details"} != APPLICATION_KEYS or not isinstance(payload["text"], str)                     or not 0 < len(payload["text"]) <= replies.MAX_REPLY or payload["channel"] not in ("chat", "sms"):
                raise DecisionGuardError(f"application_received payload must be {sorted(APPLICATION_KEYS)}, "
                                         f"text 1-{replies.MAX_REPLY} chars, channel chat or sms")
            return
        if kind == "officer_notified":
            # A fixed notice the app's code sent (ADR 0007): shape checked here; its text then gets the
            # decision-wording scan below, like any agent output.
            if set(payload) != OFFICER_NOTIFIED_KEYS or actor != "system" or payload["channel"] != "telegram"                     or masking.has_unmasked_number(_without(str(payload["text"]), case_id)):  # the Case ID is a record ID (eval case 34)
                raise DecisionGuardError(f"officer_notified payload must be {sorted(OFFICER_NOTIFIED_KEYS)}, "
                                         "by system, on telegram, masked")
        if kind == "reply_translated":
            # A translation of the borrower's own words for an officer: checked for shape, not wording
            # (it may repeat what the borrower said), and never read for facts (ADR 0006).
            if set(payload) != REPLY_TRANSLATED_KEYS or actor != "process" or not isinstance(payload["text"], str) \
                    or masking.has_unmasked_number(payload["text"]):
                raise DecisionGuardError(f"reply_translated payload must be {sorted(REPLY_TRANSLATED_KEYS)}, masked, by process")
            return
        if kind == "borrower_reply":
            # The borrower's own words, kept exactly as written: checked for shape, not wording.
            if payload.get("input", "text") not in REPLY_INPUTS:
                raise DecisionGuardError(f"borrower_reply input must be one of {REPLY_INPUTS}")
            payload = {k: v for k, v in payload.items() if k != "input"}
            if set(payload) != BORROWER_REPLY_KEYS or not isinstance(payload["text"], str) \
                    or not 0 < len(payload["text"]) <= replies.MAX_REPLY:
                raise DecisionGuardError(f"borrower_reply payload must be {sorted(BORROWER_REPLY_KEYS)}, text 1-{replies.MAX_REPLY} chars")
            return
        if kind == "model_call" and (set(payload) - {"failed"} != MODEL_CALL_KEYS
                                     or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,80}", str(payload.get("failed", "ok")))
                                     or payload["call"] not in model_usage.CALLS
                                     or actor != model_usage.CALLS[payload["call"]][0]):
            raise DecisionGuardError(f"model_call payload must be {sorted(MODEL_CALL_KEYS)} (plus 'failed': an error "
                                     "class name, for a call that raised), written by its step's actor")
        if kind == "live_call_refused" and (set(payload) != REFUSAL_KEYS or actor != "system"
                                            or payload["call"] not in model_usage.CALLS
                                            or payload["reason"] not in model_usage.REFUSAL_REASONS.values()):
            raise DecisionGuardError(f"live_call_refused payload must be {sorted(REFUSAL_KEYS)}, written by actor system")
        if kind in ("action_proposed", "action_approved", "action_rejected", "action_expired"):
            self._guard_action(kind, payload)
            if kind == "action_rejected":
                return  # the officer's own reason: checked for shape, not wording
            if kind == "action_approved":
                # what the app applied is code output: scanned like any agent text (not the officer's name)
                for s in _strings(payload["result"]):
                    m = solution.DECISION_WORDS.search(s)
                    if m:
                        raise DecisionGuardError(f"decision wording {m.group(0)!r} in what an approval applies")
                return
        if kind == "officer_decision":
            # A person's decision and their own words: checked for shape, not for decision wording.
            if set(payload) != OFFICER_DECISION_KEYS:
                raise DecisionGuardError(f"officer_decision payload keys must be {sorted(OFFICER_DECISION_KEYS)}")
            if payload["decision"] not in OFFICER_DECISIONS:
                raise DecisionGuardError(f"decision {payload['decision']!r} is not one of {OFFICER_DECISIONS}")
            return
        for s in _strings({"payload": payload, "citations": list(citations)}):
            m = solution.DECISION_WORDS.search(s)
            if m:
                raise DecisionGuardError(f"decision wording {m.group(0)!r} in {kind} event")
        if kind == "status_changed" and payload.get("to") not in CASE_STATUSES:
            raise DecisionGuardError(f"status {payload.get('to')!r} is not a case status")
        if kind == "loan_file_assembled" and payload["loan_file"].get("officer_decision") != "pending":
            raise DecisionGuardError("a loan file must carry officer_decision 'pending'")
        if kind == "officer_viewed" and set(payload) - {"officer", "loan_file_sha256", "status"}:
            raise DecisionGuardError("officer_viewed records who looked, not what they decided")
        if kind == "attachment_viewed" and set(payload) != {"officer", "attachment_sha256"}:
            raise DecisionGuardError("attachment_viewed records who opened which paper, never its bytes")

    @staticmethod
    def _guard_action(kind: str, payload: dict) -> None:
        keys = {"action_proposed": ACTION_PROPOSED_KEYS, "action_approved": ACTION_APPROVED_KEYS,
                "action_rejected": ACTION_REJECTED_KEYS, "action_expired": ACTION_EXPIRED_KEYS}[kind]
        if set(payload) != keys or not PROPOSAL_ID_RE.fullmatch(str(payload["proposal_id"])):
            raise DecisionGuardError(f"{kind} payload keys must be {sorted(keys)}, with a proposal ID")
        if kind == "action_proposed" and (payload["tool"] not in WRITE_TOOLS or not isinstance(payload["inputs"], dict)):
            raise DecisionGuardError(f"action_proposed tool must be one of {WRITE_TOOLS}")
        if kind == "action_approved" and not isinstance(payload["result"], dict):
            raise DecisionGuardError("action_approved result must be what the app applied")
        if kind == "action_rejected" and (not isinstance(payload["reason"], str) or len(payload["reason"]) > 500):
            raise DecisionGuardError("action_rejected reason is up to 500 characters")
        if kind == "action_expired" and payload["why"] not in EXPIRY_REASONS:
            raise DecisionGuardError(f"action_expired why must be one of {EXPIRY_REASONS}")

    @staticmethod
    def _guard_message(kind: str, payload: dict, actor: str) -> None:
        keys = {"message_queued": MESSAGE_QUEUED_KEYS, "message_sent": MESSAGE_SENT_KEYS, "message_held": MESSAGE_HELD_KEYS,
                "message_cancelled": MESSAGE_CANCELLED_KEYS, "message_reviewed": MESSAGE_REVIEWED_KEYS}[kind]
        if set(payload) != keys:
            raise DecisionGuardError(f"{kind} payload keys must be {sorted(keys)}")
        if kind == "message_queued":
            if payload["kind"] not in autonomy.KINDS or payload["generator"] != "template":
                raise DecisionGuardError("only template text is queued to leave the app (ADR 0004, D7)")
            if masking.has_unmasked_number(str(payload["text"])):
                raise DecisionGuardError("a queued message holds an ID or account number that was not masked (Hard rule 9)")
        if kind == "message_held" and (not payload["reasons"]
                                       or set(payload["reasons"]) - set(autonomy.HOLD_REASONS) - {SEND_FAILED}):
            raise DecisionGuardError("message_held reasons must come from autonomy.HOLD_REASONS")
        if kind == "message_sent" and (actor == "dispatcher") != (payload["sent_by"] == "dispatcher"):
            raise DecisionGuardError("message_sent names who sent it: the dispatcher, or the officer")
        if kind == "message_reviewed" and payload["verdict"] not in REVIEW_VERDICTS:
            raise DecisionGuardError(f"verdict must be one of {REVIEW_VERDICTS}")

    def _append(self, case_id: str, visit: int, actor: str, kind: str, source: str,
                citations=(), payload: Optional[dict] = None) -> Event:
        payload = payload or {}
        self._guard(kind, payload, citations, actor, case_id)
        # Held and chained by self._db, validated before it is held; written with the rest of the
        # operation's events in one store write (see _BatchingStore).
        return self._db.append(case_id, {
            "at": self.clock().astimezone(PH_TZ).isoformat(timespec="milliseconds"),  # real time unless a test sets the clock
            "case_id": case_id, "visit": visit, "actor": actor, "kind": kind, "source": source,
            "citations": list(dict.fromkeys(citations)), "payload": payload})

    @contextlib.contextmanager
    def _metered(self, case_id: str, visit: int):
        """Every live model call made inside this block becomes a "model_call" event (tokens and
        estimated cost) on the Case timeline, also when the operation fails after the call: the
        spend happened. Every call the caps refused becomes a "live_call_refused" event. Sidecar
        reads, reuses and templates make no call and add no event."""
        with model_usage.meter() as m:
            failed = False
            try:
                yield
            except BaseException:
                failed = True
                raise
            finally:
                writes = [(*model_usage.CALLS[c["call"]][::-1], "model_call", c) for c in m.calls]
                writes += [("caps", "system", "live_call_refused", r) for r in m.refusals]
                for step, actor, kind, payload in writes:
                    source = f"{step}[live:{payload['model']}]" if kind == "model_call" else f"caps[{payload['call']}]"
                    try:
                        self._append(case_id, visit, actor, kind, source, [], payload)
                    except Exception:
                        if not failed:
                            raise  # a failed operation's own error is the one to report

    @_operation_method
    def record_live_call_refusal(self, case_id: str, refusal: dict) -> None:
        """A request refused before any work (its live calls did not fit the caps, or usage could
        not be counted) on an existing Case: a "live_call_refused" event on its Case timeline.
        Best effort: the refusal itself is what the person sees, even if this cannot be written."""
        try:
            st = self.get(case_id)
            visit = st.visits[-1].visit if st.visits else 1
            self._append(case_id, visit, "system", "live_call_refused", f"caps[{refusal['call']}]", [], refusal)
            self._db.flush(case_id)  # written here, so a failed write stays best effort
        except Exception as e:
            log.warning("could not record a refused live call: %s", type(e).__name__)

    @_operation_method
    def purge_expired(self, now: Optional[datetime] = None) -> list[str]:
        """Retention: delete Cases created more than CASE_RETENTION_DAYS ago (default 30; "off"
        keeps everything), with their events and extractions. Runs on every open_case, on any
        store; whole Cases go, so every remaining timeline still verifies. A failed purge never
        blocks the request: it is tried again on the next open."""
        cutoff = case_store.retention_cutoff(now)
        if cutoff is None:
            return []
        try:
            with self._lock:
                purged = self._db.purge_created_before(cutoff)
        except Exception as e:
            log.warning("retention purge failed (%s); tried again on the next open", type(e).__name__)
            return []
        if purged:
            log.info("retention: purged %d Case(s) past CASE_RETENTION_DAYS", len(purged))  # counts only, no ids
        return purged

    def verify(self, case_id: str) -> tuple[bool, list[str]]:
        """Recompute the hash chain and compare with the recorded chain head."""
        return self._db.verify(case_id)

    # ----- extraction cache: lets the planner reuse a reading instead of reading a file again -----
    # The full extraction lives in the store's extraction cache, outside the Case timeline; the extraction
    # event stores its sha256, so a cached reading is only reused if it still matches what the timeline recorded.
    def _store_extraction(self, case_id: str, doc: process.ExtractedDocument, file_sha: str, reader: str,
                          stored_sha: Optional[str] = None) -> str:
        """Save the reading; skipped when it is the body just loaded from the store and matched to
        `stored_sha` (a reuse): the store already holds exactly these bytes."""
        body = _canon({k: v for k, v in doc.model_dump(mode="json").items() if k != "file"})
        body_sha = hashlib.sha256(body.encode()).hexdigest()
        if body_sha != stored_sha:
            self._db.save_extraction(case_id, f"{file_sha}_{reader}", body)
        return body_sha

    def _extraction_index(self, case_id: str) -> dict[tuple[str, str], dict]:
        """(file sha256, reader) -> the latest extraction event that recorded a hash for it."""
        idx = {}
        for e in self.events(case_id):
            if e.kind == "extraction" and e.payload.get("extraction_sha256"):
                idx[(e.payload["file_sha256"], e.payload["read_mode"])] = {
                    "seq": e.seq, "visit": e.visit, "extraction_sha256": e.payload["extraction_sha256"]}
        return idx

    def _load_extraction(self, case_id: str, file_sha: str, reader: str, hit: dict) -> Optional[process.ExtractedDocument]:
        body = self._db.load_extraction(case_id, f"{file_sha}_{reader}")
        if body is None:
            return None
        if hashlib.sha256(body.encode()).hexdigest() != hit["extraction_sha256"]:
            return None  # changed since it was logged: read the file again
        return process.ExtractedDocument.model_validate({**json.loads(body), "file": "cached"})

    # ----- lookups and policy search -----
    def _append_lookup(self, case_id: str, visit: int, e) -> None:
        extra = {k: e.outputs[k] for k in ("hits", "corpus_sha256") if k in e.outputs}
        self._append(case_id, visit, "lookup", "lookup", f"lookup.{e.step}", e.outputs.get("citations", []),
                     {"query": e.inputs, "found": e.outputs.get("found"), "data_source": e.outputs.get("source"),
                      **extra, "logged_at": e.at})

    def _search_for_needs(self, case_id: str, visit: int, outcome, reply_items) -> "planner.PlanOutcome":
        """The plan's search_policy step: one logged search per distinct need query."""
        tl = Timeline(case_id)
        outcome = planner.attach_references(outcome, tl, reply_items)
        for e in tl.events:
            self._append_lookup(case_id, visit, e)
        return outcome

    def _reply_items(self, st: CaseState) -> dict[str, tuple[str, ...]]:
        """reply id -> labels of the checklist items it named, so a question's search uses policy
        labels instead of the borrower's own words."""
        return {r["reply_id"]: _item_labels(l["item"] for l in (r["reading"] or {}).get("links", []))
                for r in st.replies}

    @_operation_method
    def record_officer_search(self, case_id: str, officer: str, query: str, k: int = 5) -> "policy_search.SearchResult":
        """An officer searching the manual and circulars while reviewing a case: logged with the
        officer's own query and the passage IDs returned."""
        import policy_search
        officer = (officer or "").strip()
        if not officer or len(officer) > 80:
            raise ValueError("officer name required (max 80 characters)")
        st = self.get(case_id)
        res = policy_search.search_policy(query, k=k)  # ValueError for an empty or long query
        visit = st.visits[-1].visit if st.visits else 1
        self._append(case_id, visit, "officer", "officer_search", f"officer:{officer}", list(res.citations),
                     {"officer": officer, "query": res.query, "corpus_sha256": res.corpus_sha256,
                      "hits": [{"passage_id": h.passage_id, "score": h.score} for h in res.hits]})
        return res

    @_operation_method
    def notify_new_application(self, case_id: str, notifier) -> Optional[dict]:
        """ADR 0007: tell the officers on Telegram that a borrower applied. Once per Case: a retry, or a
        Case an officer opened, sends nothing. The text is built by code from the Case (never the
        borrower's own words); the attempt is logged with its result, never the token or chat IDs.
        Never raises because of Telegram: the application already stands."""
        import notify
        evs = self.events(case_id)
        if not evs or evs[0].payload.get("opened_via") != "borrower_chat":
            return None
        if any(e.kind == "officer_notified" and e.payload.get("notice") == "new_application" for e in evs):
            return None
        st = self.get(case_id)
        items, _ = self.outstanding(st)
        text = notify.new_application_text(case_id, st.applicant, evs[0].payload.get("product") or "",
                                           st.status, [it.key for it in items], notifier.public_url)
        sent = notifier.send(text, record_ids=(case_id,))
        payload = {"notice": "new_application", "channel": "telegram", "recipients": sent.recipients,
                   "delivered": sent.delivered, "error": sent.error, "text": text}
        visit = st.visits[-1].visit if st.visits else 1
        self._append(case_id, visit, "system", "officer_notified", "notify.telegram", [], payload)
        return payload

    @_operation_method
    def notify_documents_received(self, case_id: str, notifier) -> Optional[dict]:
        """ADR 0009 step 1: tell the officers on Telegram that a return visit brought documents. Once per
        visit. The text is built by code from the Case's counts (never the borrower's words, no
        decision); the attempt is logged with its result, never the token or chat IDs. Never raises
        because of Telegram: the upload already stands."""
        import notify
        st = self.get(case_id)
        last = st.visits[-1]
        if last.visit < 2:
            return None
        evs = self.events(case_id)
        if any(e.kind == "officer_notified" and e.payload.get("notice") == "documents_received" and e.visit == last.visit
               for e in evs):
            return None
        lf = last.loan_file
        open_items = [r["label"] for r in lf.get("document_matrix", []) if r.get("status") != "present"]
        text = notify.documents_received_text(case_id, last.visit, len(last.new_files), len(lf.get("flags", [])),
                                              open_items, notifier.public_url)
        sent = notifier.send(text, record_ids=(case_id,))
        payload = {"notice": "documents_received", "channel": "telegram", "recipients": sent.recipients,
                   "delivered": sent.delivered, "error": sent.error, "text": text}
        self._append(case_id, last.visit, "system", "officer_notified", "notify.telegram", [], payload)
        return payload

    @_operation_method
    def verify_documents(self, case_id: str, officer: str) -> dict:
        """ADR 0009 step 2: the latest visit's document checks, read from the Case's own loan file and
        check trace, for an officer (or Hermes acting for one). Per document: its requirement, status
        and the flagged checks that cite it. Per check: passed, flagged or not_checked, with its clause
        and evidence. Facts only: no image, no document text, no verdict. Logged on the Case timeline
        with who asked. Reads only."""
        officer = (officer or "").strip()
        if not officer or len(officer) > 80:
            raise ValueError("officer name required (max 80 characters)")
        st = self.get(case_id)
        last = st.visits[-1]
        lf = last.loan_file
        names = [Path(f).name for f in last.files]
        rows = {r["file"]: r for r in lf.get("document_matrix", []) if r.get("file")}
        flags = lf.get("flags", [])
        checks, clauses = [], []
        for e in self.events(case_id):
            if e.visit != last.visit or e.kind != "check" or "result" not in e.payload:
                continue
            name = e.source.split("check:", 1)[-1]
            if name == "completeness":
                continue
            clause = e.citations[0] if e.citations else None
            clauses.extend(e.citations)
            result = {"pass": "passed", "flag": "flagged", "not_checked": "not_checked"}[e.payload["result"]]
            mine = [f for f in flags if f.get("check") == name]
            if result == "not_checked":
                detail = e.payload.get("reason", "")
            elif result == "flagged":
                detail = "; ".join(f["detail"] for f in mine)
            else:
                detail = "no flag raised on this visit"
            checks.append({"check": name, "clause": clause, "result": result, "detail": detail,
                           "evidence": sorted({ev for f in mine for ev in f.get("evidence", [])})})
        documents = []
        for name in names:
            r = rows.get(name)
            cites = [f for f in flags if any(str(ev).split("#")[0] == name for ev in f.get("evidence", []))]
            documents.append({
                "file": name,
                "requirement": {"item": r["item"], "label": r["label"], "clause": r["clause"]} if r else None,
                "status": r["status"] if r else "not_on_checklist",
                "reason": (r or {}).get("reason", ""),
                "checks": [{"check": f["check"], "clause": f["clause"], "result": "flagged", "detail": f["detail"],
                            "evidence": list(f.get("evidence", []))} for f in cites],
            })
        counts = {k: sum(1 for c in checks if c["result"] == k) for k in ("passed", "flagged", "not_checked")}
        self._append(case_id, last.visit, "lookup", "lookup", "lookup.officer_document_checks", sorted(set(clauses)),
                     {"query": {"visit": last.visit}, "found": bool(names), "data_source": "case timeline",
                      "requested_by": officer, "documents": len(documents), **counts,
                      "loan_file_sha256": last.loan_file_sha256})
        return {"case_id": case_id, "visit": last.visit, "status": last.status,
                "loan_file_sha256": last.loan_file_sha256, "policy_version": lf.get("policy_version"),
                "documents": documents, "checks": checks, "counts": counts,
                "attribution": "A passing check is reported for the Case: the engine does not record which "
                               "document each passing check read, so it is not attached to a document.",
                "requested_by": officer}

    @_operation_method
    def officer_core_lookup(self, case_id: str, officer: str, what: str) -> dict:
        """An officer (or the MCP server acting for one, ADR 0005) reading the core-banking record of
        a Case's own borrower: "customer", "loans" or "deposits". Exact by the Case's borrower ID,
        never a search (Hard rule 11). Logged on the Case timeline with who asked (Hard rule 8).
        A Case with no borrower record answers "no record found" (Hard rule 6). Account numbers are
        masked (Hard rule 9). Reads only: nothing else on the Case changes."""
        if what not in CORE_LOOKUPS:
            raise ValueError(f"what must be one of {CORE_LOOKUPS}")
        officer = (officer or "").strip()
        if not officer or len(officer) > 80:
            raise ValueError("officer name required (max 80 characters)")
        st = self.get(case_id)
        visit = st.visits[-1].visit if st.visits else 1
        bank = lookup.core_banking()
        bid = st.borrower_id
        if not bid:
            self._append(case_id, visit, "lookup", "lookup", f"lookup.officer_{what}", [],
                         {"query": {"borrower_id": None}, "found": False, "data_source": bank.source,
                          "requested_by": officer, "note": "no record found"})
            return {"case_id": case_id, "what": what, "found": False, "note": "no record found",
                    "data_source": bank.source, "citations": []}
        tl = Timeline(case_id)
        if what == "customer":
            res = bank.borrower(bid, tl)
            rec = res.record.model_dump(mode="json") if res.record else None
            if rec:
                rec["deposit_account_id"] = mask_account_id(rec["deposit_account_id"])
            out = {"record": rec, "citations": list(res.citations)}
        else:
            res = bank.financial_history(bid, timeline=tl)
            if what == "loans":
                out = {"loans": [l.model_dump(mode="json") for l in res.loans],
                       "citations": [l.loan_id for l in res.loans]}
            else:
                out = {"deposits": [{**d.model_dump(mode="json"), "account_id": mask_account_id(d.account_id)}
                                    for d in res.deposits],
                       "citations": [d.deposit_id for d in res.deposits]}
        if not res.found:
            out = {"citations": []}
        self._append(case_id, visit, "lookup", "lookup", f"lookup.officer_{what}", out["citations"],
                     {"query": {"borrower_id": bid}, "found": res.found, "data_source": res.source,
                      "requested_by": officer, "logged_at": tl.events[-1].at if tl.events else None})
        return {"case_id": case_id, "what": what, "found": res.found,
                **({} if res.found else {"note": "no record found"}),
                "data_source": res.source, **out}

    # ----- ADR 0008: write tools propose; an officer approves on the officer screen; the app applies -----
    @staticmethod
    def _inputs_sha(tool: str, inputs: dict) -> str:
        return hashlib.sha256(_canon({"tool": tool, "inputs": inputs}).encode()).hexdigest()

    @_operation_method
    def propose_action(self, case_id: str, tool: str, inputs: dict, requested_by: str) -> dict:
        """A write tool's call (Hermes, through the MCP server): recorded as a proposal on the Case
        timeline, bound to the latest loan file. Nothing else changes. A retry of a waiting proposal
        for the same thing on the same file returns that proposal (no duplicates)."""
        if tool not in WRITE_TOOLS:
            raise ValueError(f"tool must be one of {WRITE_TOOLS}")
        if not isinstance(inputs, dict) or (tool == "draft_loan_packet" and inputs):
            raise ValueError("draft_loan_packet takes no inputs besides the Case")
        requested_by = (requested_by or "").strip()
        if not requested_by or len(requested_by) > 80:
            raise ValueError("who asked is required (max 80 characters)")
        st = self.get(case_id)
        if st.officer_decision != "pending":
            raise CaseConflictError(f"case {case_id} is already closed ({st.officer_decision})")
        if not st.visits:
            raise CaseConflictError(f"case {case_id} has no loan file yet")
        last = st.visits[-1]
        sha = self._inputs_sha(tool, inputs)
        now = self.clock()
        for p in st.proposals:
            if p["status"] == "waiting" and p["tool"] == tool and p["inputs_sha256"] == sha \
                    and p["loan_file_sha256"] == last.loan_file_sha256 and now < datetime.fromisoformat(p["expires_at"]):
                return p
        pid = "P-" + uuid.uuid4().hex[:12]
        self._append(case_id, last.visit, "agent", "action_proposed", f"mcp:{tool}", [last.loan_file["case_id"]],
                     {"proposal_id": pid, "tool": tool, "inputs": inputs, "inputs_sha256": sha,
                      "requested_by": requested_by, "loan_file_sha256": last.loan_file_sha256})
        return next(p for p in self.get(case_id).proposals if p["proposal_id"] == pid)

    def _waiting_proposal(self, st: CaseState, proposal_id: str) -> dict:
        p = next((p for p in st.proposals if p["proposal_id"] == proposal_id), None)
        if p is None:
            raise KeyError(f"unknown proposal {proposal_id!r} on case {st.case_id}")
        if p["status"] != "waiting":
            raise CaseConflictError(f"proposal {proposal_id} is already {p['status']}")
        return p

    def _expire_if_stale(self, st: CaseState, p: dict) -> None:
        """Closes a proposal that may no longer be applied, on the Case timeline, then refuses."""
        why = ("case closed" if st.officer_decision != "pending"
               else "loan file changed" if p["loan_file_sha256"] != st.visits[-1].loan_file_sha256
               else "older than one working day" if self.clock() >= datetime.fromisoformat(p["expires_at"])
               else None)
        if why:
            self._append(st.case_id, st.visits[-1].visit, "system", "action_expired", "proposals.expiry", [],
                         {"proposal_id": p["proposal_id"], "why": why})
            raise CaseConflictError(f"proposal {p['proposal_id']} can no longer be applied: {why}")

    def _apply(self, st: CaseState, p: dict) -> dict:
        """What an approved proposal does: code only, no model. draft_loan_packet: the latest loan
        file as a packet for the officer, decision still pending."""
        last = st.visits[-1]
        md = self.markdown(st.case_id, last.visit)
        head = ["# Draft loan packet (synthetic pilot)",
                f"Case: {st.case_id} · {st.applicant}",
                f"Loan file: visit {last.visit}, version {last.loan_file_sha256[:12]}",
                f"Case status: {last.status.replace('_', ' ')}",
                "Officer decision: pending. RuriBot prepares the file. The loan officer decides.", ""]
        text = "\n".join(head) + "\n" + md
        return {"packet": {"visit": last.visit, "loan_file_sha256": last.loan_file_sha256, "markdown": text,
                           "sha256": hashlib.sha256(text.encode()).hexdigest()}}

    @_operation_method
    def apply_proposal(self, case_id: str, proposal_id: str, officer: str) -> CaseState:
        """An officer, signed in on the officer screen, approves a proposal: the app applies exactly
        what was proposed and records who approved it. Never the account that proposed it. A stale,
        old or closed-Case proposal is closed as expired instead, and nothing is applied."""
        officer = (officer or "").strip()
        if not officer or len(officer) > 80:
            raise ValueError("officer name required (max 80 characters)")
        st = self.get(case_id)
        p = self._waiting_proposal(st, proposal_id)
        if officer == p["requested_by"]:
            raise ValueError("the account that proposed a change cannot approve it; another officer must")
        self._expire_if_stale(st, p)
        if self._inputs_sha(p["tool"], p["inputs"]) != p["inputs_sha256"]:
            raise DecisionGuardError("a proposal's inputs no longer match what was proposed")
        result = self._apply(st, p)
        self._append(case_id, st.visits[-1].visit, "officer", "action_approved", f"officer:{officer}",
                     [st.visits[-1].loan_file["case_id"]],
                     {"proposal_id": proposal_id, "officer": officer, "inputs_sha256": p["inputs_sha256"],
                      "result": result})
        return self.get(case_id)

    @_operation_method
    def refuse_proposal(self, case_id: str, proposal_id: str, officer: str, reason: str = "") -> CaseState:
        """An officer rejects a proposal on the officer screen: nothing is applied, with their reason."""
        officer = (officer or "").strip()
        if not officer or len(officer) > 80:
            raise ValueError("officer name required (max 80 characters)")
        reason = (reason or "").strip()
        if len(reason) > 500:
            raise ValueError("reason is limited to 500 characters")
        st = self.get(case_id)
        p = self._waiting_proposal(st, proposal_id)
        self._append(case_id, st.visits[-1].visit if st.visits else 1, "officer", "action_rejected",
                     f"officer:{officer}", [], {"proposal_id": p["proposal_id"], "officer": officer, "reason": reason})
        return self.get(case_id)

    # ----- running a visit: Plan -> Act -> Check -----
    def _run_visit(self, case_id: str, visit: int, intake: process.CaseIntake, as_of: date, reader: str,
                   message_mode: str, language: Optional[str], prev_status: str, trigger: str = "case_opened",
                   fresh: Optional[dict] = None) -> None:
        t0 = time.perf_counter()
        st = self.get(case_id)
        fresh, index = fresh or {}, self._extraction_index(case_id)
        recorded, last_types = self._recorded_shas(case_id), None
        files, known, reused = [], {}, {}
        for p in intake.files:
            # the sha256 logged when the file was submitted: earlier uploads' bytes may be gone
            # (another server instance, or a restart), and the Case must not need them
            name = Path(p).name
            sha = recorded.get(p) or hashlib.sha256(Path(p).read_bytes()).hexdigest()
            if p in fresh:
                files.append(planner.FileInfo(path=p, name=name, sha256=sha, action="read",
                                              note="new upload: read once at intake, which also decides what it replaces"))
                known[p] = fresh[p]
                continue
            hit = index.get((sha, reader))
            doc = self._load_extraction(case_id, sha, reader, hit) if hit else None
            if doc:
                files.append(planner.FileInfo(path=p, name=name, sha256=sha, action="reuse", from_visit=hit["visit"],
                                              from_seq=hit["seq"], note=f"same file already read on visit {hit['visit']} "
                                              f"(event {hit['seq']}); stored reading matches its logged hash"))
                known[p], reused[p] = doc, {"reused_from_seq": hit["seq"], "reused_from_visit": hit["visit"]}
            elif not Path(p).is_file():
                if last_types is None:
                    last_types = self._last_doc_types(case_id)
                known[p] = process.unavailable_document(name, last_types.get(name, "other"))
                files.append(planner.FileInfo(path=p, name=name, sha256=sha, action="read",
                                              note="earlier upload not kept on this server and its stored reading is "
                                              "missing or changed: the borrower is asked to upload it again"))
            else:
                files.append(planner.FileInfo(path=p, name=name, sha256=sha, action="read",
                                              note="earlier reading missing or changed: read again" if hit else "not read yet"))
        prior = [planner.Need(**n) for n in st.open_needs] if st.plans else planner.initial_needs()
        plan = planner.plan_visit(len(st.plans) + 1, trigger, intake, files, prior)
        self._append(case_id, visit, "planner", "plan", "planner.plan_visit", _plan_citations(plan, intake),
                     plan.model_dump(mode="json"))

        tl = Timeline(case_id)
        out = solution.run_case(intake, as_of, reader=reader, mode=message_mode, language=language, timeline=tl,
                                known=known, reused=reused)
        shas = {f.name: f.sha256 for f in files}
        docs = {d.file: d for d in out.result.documents}
        for e in tl.events:  # every lookup, extraction and check, as it happened
            if e.actor == "lookup":
                self._append_lookup(case_id, visit, e)
            elif e.step in ("extract_document", "reuse_extraction"):
                name = e.inputs["file"]
                loaded = (index.get((shas[name], reader)) or {}).get("extraction_sha256") \
                    if e.step == "reuse_extraction" else None
                ext_sha = self._store_extraction(case_id, docs[name], shas[name], reader, stored_sha=loaded)
                tool = "read_document" if e.step == "extract_document" else "reuse_extraction"
                self._append(case_id, visit, "process", "extraction", f"process.{tool}[{e.inputs['reader']}]",
                             [f"{name}#{f}" for f in e.outputs.get("fields", [])],
                             {"file": name, **e.outputs, "file_sha256": shas[name], "read_mode": reader,
                              "extraction_sha256": ext_sha, "reused_from_seq": e.inputs.get("reused_from_seq"),
                              "logged_at": e.at})
            elif e.step.startswith("check:"):
                cites = e.inputs.get("clauses") or ([e.inputs["clause"]] if "clause" in e.inputs else [])
                self._append(case_id, visit, "process", "check", f"process.{e.step}", cites,
                             {**e.outputs, "logged_at": e.at})
        res, msg, lf = out.result, out.message, out.loan_file
        for g in res.gaps:
            self._append(case_id, visit, "process", "gap", "process.completeness",
                         [g.clause] + ([f"{g.file}#doc_type"] if g.file else []), g.model_dump(mode="json"))
        for f in res.flags:
            self._append(case_id, visit, "process", "flag", f"process.check:{f.check}",
                         [f.clause, *f.evidence], f.model_dump(mode="json"))
        if res.status != prev_status:
            # the clauses behind the new status: the gaps and flags, or (nothing outstanding) the
            # checklist clauses that are now all met
            basis = list(res.gap_clauses) + list(res.flag_clauses) or [r.clause for r in res.checklist]
            self._append(case_id, visit, "system", "status_changed", "case_engine", basis,
                         {"from": prev_status, "to": res.status})
        if msg:
            self._append(case_id, visit, "solution", "borrower_message", f"solution.compose_borrower_message[{msg.generator}]",
                         msg.citations, msg.model_dump(mode="json"))
        lf_json = lf.model_dump(mode="json")
        self._append(case_id, visit, "solution", "loan_file_assembled", "solution.assemble_loan_file",
                     [r.clause for r in lf.cited_rules],
                     {"loan_file": lf_json, "loan_file_sha256": _sha(lf_json),
                      "loan_file_markdown": solution.to_markdown(lf), "status": lf.status})
        outcome = planner.review_visit(plan, tl.events, res, msg, list(st.pending_questions),
                                       int((time.perf_counter() - t0) * 1000))
        outcome = self._search_for_needs(case_id, visit, outcome, self._reply_items(st))
        self._append(case_id, visit, "planner", "plan_outcome", "planner.review_visit",
                     _outcome_citations(plan, outcome, intake), outcome.model_dump(mode="json"))
        if msg:  # the gap list on its way out: sent, or held for an officer (ADR 0004)
            self._queue_follow_up(case_id, visit, "gap_list", msg.model_dump(mode="json"), intake.applicant)

    # ----- borrower follow-ups leaving the app (ADR 0004, proposed) -----
    def _queue_follow_up(self, case_id: str, visit: int, kind: str, msg: dict, applicant: str) -> Optional[str]:
        """Queue one follow-up and dispatch it. Only template text leaves the app (D7): a live
        rewrite stays in the Borrower view and its template is queued instead. Returns the
        message id, or None when this exact follow-up was already queued today (no duplicates)."""
        now = self.clock()
        items = [solution.MessageItem(**i) for i in msg["items"]]
        if msg["generator"] == "template":
            text, lang, note = msg["text"], msg["language_used"], ""
        else:
            lang = msg["language_requested"] if msg["language_requested"] in solution.OFFLINE_LANGS \
                else solution.FALLBACK[msg["language_requested"]]
            text, note = solution.render_template(lang, applicant, items), "template text queued; the live rewrite is shown in the Borrower view only"
        key = hashlib.sha256(json.dumps([case_id, visit, kind, sorted(i.key for i in items),
                                         now.astimezone(PH_TZ).date().isoformat()]).encode()).hexdigest()[:16]
        st = self.get(case_id)
        if any(m["key"] == key for m in st.outbox):
            return None
        message_id = f"M{len(st.outbox) + 1}"
        self._append(case_id, visit, "dispatcher", "message_queued", "outbox.queue", list(msg["citations"]),
                     {"message_id": message_id, "key": key, "kind": kind, "text": masking.mask_numbers(text),
                      "generator": "template", "language": lang, "items": [i.key for i in items],
                      "citations": list(msg["citations"]), "note": note})
        self._dispatch(case_id, message_id, now)
        return message_id

    def _dispatch(self, case_id: str, message_id: str, now: datetime) -> None:
        st = self.get(case_id)
        m = next(x for x in st.outbox if x["message_id"] == message_id)
        mode = self.settings.mode_for(case_id)
        sent = [autonomy.Sent(kind=x["kind"], visit=x["visit"], at=datetime.fromisoformat(x["sent_at"]))
                for x in st.outbox if x["status"] == "sent"]
        out = autonomy.Outgoing(kind=m["kind"], visit=m["visit"], generator=m["generator"], text=m["text"],
                                item_clauses=tuple((c,) for c in m["citations"]) if m["items"] else ())
        decision = autonomy.decide(mode, out, outbox_mod.case_facts(st), sent, now)
        if not decision.send:
            if tuple(m["reasons"]) != decision.reasons:  # log a hold once per set of reasons
                self._append(case_id, m["visit"], "dispatcher", "message_held", "autonomy.decide", m["citations"],
                             {"message_id": message_id, "reasons": list(decision.reasons)})
            return
        self._deliver(case_id, m, "dispatcher", "dispatcher", mode, now)

    def _deliver(self, case_id: str, m: dict, actor: str, sent_by: str, mode: str, now: datetime) -> None:
        try:
            d = self.sender.send(case_id, m["message_id"], m["text"], now)
        except Exception as e:  # a failed send never breaks the visit: the message waits for an officer
            log.warning("follow-up send failed (%s)", type(e).__name__)
            self._append(case_id, m["visit"], "dispatcher", "message_held", "outbox.send", m["citations"],
                         {"message_id": m["message_id"], "reasons": [SEND_FAILED]})
            return
        self._append(case_id, m["visit"], actor, "message_sent", f"outbox.{d.channel}", m["citations"],
                     {"message_id": m["message_id"], "channel": d.channel, "delivery_id": d.delivery_id,
                      "sent_by": sent_by, "mode": mode})

    def _held(self, st: CaseState, message_id: str) -> dict:
        m = next((x for x in st.outbox if x["message_id"] == message_id), None)
        if m is None:
            raise KeyError(f"no message {message_id!r} on case {st.case_id}")
        if m["status"] != "held":
            raise CaseConflictError(f"message {message_id} is {m['status']}, not held")
        return m

    @_operation_method
    def send_held(self, case_id: str, message_id: str, officer: str) -> CaseState:
        """The manual path: an officer sends a held message. Their action, logged with their name."""
        officer = _officer_name(officer)
        with self._lock:
            st = self.get(case_id)
            m = self._held(st, message_id)
            if st.officer_decision != "pending":
                raise CaseConflictError(f"case {case_id} is closed; open a new case for a new application")
            self._deliver(case_id, m, "officer", officer, self.settings.mode_for(case_id), self.clock())
        return self.get(case_id)

    @_operation_method
    def cancel_message(self, case_id: str, message_id: str, officer: str) -> CaseState:
        officer = _officer_name(officer)
        with self._lock:
            m = self._held(self.get(case_id), message_id)
            self._append(case_id, m["visit"], "officer", "message_cancelled", f"officer:{officer}", m["citations"],
                         {"message_id": message_id, "officer": officer})
        return self.get(case_id)

    @_operation_method
    def review_message(self, case_id: str, message_id: str, officer: str, verdict: str) -> CaseState:
        """An officer checks a message the agent sent on its own. One marked wrong puts the action back
        to manual for every Case (autonomy.yaml: wrong_turns_off), logged with the officer's name."""
        officer = _officer_name(officer)
        if verdict not in REVIEW_VERDICTS:
            raise ValueError(f"verdict must be one of {REVIEW_VERDICTS}")
        with self._lock:
            st = self.get(case_id)
            m = next((x for x in st.outbox if x["message_id"] == message_id), None)
            if m is None or m["status"] != "sent" or m["sent_by"] != "dispatcher":
                raise CaseConflictError("only a message the agent sent on its own is reviewed")
            if m["review"]:
                raise CaseConflictError(f"message {message_id} was already reviewed")
            self._append(case_id, m["visit"], "officer", "message_reviewed", f"officer:{officer}", m["citations"],
                         {"message_id": message_id, "officer": officer, "verdict": verdict})
        if verdict == "wrong" and autonomy.policy().wrong_turns_off:
            self.settings.set(supervision.ALL, "manual", officer, f"message {message_id} on {case_id} marked wrong")
        return self.get(case_id)

    @_operation_method
    def queue_reminder(self, case_id: str) -> Optional[str]:
        """A reminder for checklist items still open: the latest gap list's template text again.
        Plain code, no model (the 2pm chaser runs it). None when there is nothing to remind."""
        with self._lock:
            st = self.get(case_id)
            last = st.visits[-1] if st.visits else None
            if not last or not last.message or st.officer_decision != "pending" or st.open_request:
                return None
            this_visit = [m for m in st.outbox if m["visit"] == last.visit]
            # remind only after the borrower got this visit's gap list, and never stack on a message still waiting
            if not any(m["status"] == "sent" for m in this_visit) or any(m["status"] in ("queued", "held") for m in this_visit):
                return None
            return self._queue_follow_up(case_id, last.visit, "reminder", last.message, st.applicant)

    @_operation_method
    def release_due(self, case_id: str) -> bool:
        """Try again a message held only for reasons that pass with time (sending hours, the daily
        limit). True if one was sent."""
        with self._lock:
            st = self.get(case_id)
            for m in st.outbox:
                if m["status"] == "held" and m["reasons"] and set(m["reasons"]) <= autonomy.TIME_REASONS:
                    self._dispatch(case_id, m["message_id"], self.clock())
                    return self.get(case_id).outbox[st.outbox.index(m)]["status"] == "sent"
        return False

    # ----- public API -----
    @_operation_method
    def open_case(self, sample_case: str, language: Optional[str] = None, reader: str = "offline",
                  message_mode: str = "offline", actor: str = "borrower",
                  application_text: Optional[str] = None, channel: str = "chat",
                  retry_key: Optional[str] = None, details: Optional[dict] = None,
                  documents: Optional[list[str]] = None, upload_names: Optional[list[str]] = None) -> CaseState:
        """Open a Case. With `application_text` the borrower started it by applying in chat: their
        words are logged as written ("application_received", actor borrower) right after
        case_opened, and the agent loop then runs on the first visit as usual.

        `retry_key` (one per submission, made by the client) makes a retry safe: the Case ID is
        derived from it, so a retry of the same submission gets the existing Case back with nothing
        written, and the store refuses a second Case even when two requests race. The same key
        with a different application raises CaseConflictError. Without a key every call opens a
        new Case, as the demo and the officer screen expect.

        `details` are the answers the chat collected one question at a time and the borrower
        confirmed (DETAIL_KEYS); they need `application_text` and are logged with it.

        `documents` are the papers the borrower attached when applying: visit 1 reads these instead
        of the sample borrower's documents. Like a return visit, files outside samples_20 are named
        for this visit in a temporary directory removed when the visit is done (bytes are never
        kept), and each is read once here. Without `documents` the sample documents are used, as the
        officer screen and the 6-document demo expect."""
        intake = process.load_case(sample_case)  # KeyError for unknown cases
        if documents is not None and not documents:
            raise ValueError("no documents submitted")
        if language is not None and language not in solution.LANG_NAMES:
            raise ValueError(f"unsupported language {language!r}")
        if application_text is not None:
            application_text = masking.mask_numbers(application_text.strip())  # Hard rule 9
            if not 0 < len(application_text) <= replies.MAX_REPLY:
                raise ValueError(f"the application message must be 1-{replies.MAX_REPLY} characters")
        if details is not None:
            if application_text is None:
                raise ValueError("application details come with the borrower's application message")
            details = clean_details(details)
        application = None if application_text is None else \
            {"text": application_text, "channel": channel, "language": language or intake.preferred_language}
        if details is not None:
            application["details"] = details
        if retry_key is not None:
            if not RETRY_KEY_RE.fullmatch(retry_key):
                raise ValueError("the retry key must be 8-64 letters, digits, '-' or '_'")
            case_id = f"{sample_case}-r{hashlib.sha256(retry_key.encode()).hexdigest()[:12]}"
            if self._db.exists(case_id):
                return self._retried(case_id, application)
        else:
            case_id = f"{sample_case}-{uuid.uuid4().hex[:8]}"
        opened_via = "borrower_chat" if application_text is not None else "officer_screen"
        as_of = date.fromisoformat(json.loads((SAMPLES_20 / "cases.json").read_text())["as_of"])
        self.purge_expired()  # opportunistic retention: before the new Case exists, so it is never a candidate
        versions = {"policy_sha": lookup.policy().sha256[:12], "prompt_sha": process.PROMPT_SHA}
        with self._lock:
            try:
                self._db.create(case_id, {"sample_case": sample_case, "applicant": intake.applicant,
                                          "borrower_id": intake.borrower_id, "application_id": intake.application_id,
                                          "language": language, "reader": reader, "message_mode": message_mode,
                                          **versions})
            except case_store.CaseExistsError:
                if retry_key is None:
                    raise
                return self._retried(case_id, application)  # another request with this key got there first
        with self._lock, tempfile.TemporaryDirectory(prefix="ruribot_visit_") as tmp, self._metered(case_id, 1):
            fresh, covers = None, None
            if documents is not None:
                staged = self._stage(tmp, 1, documents, upload_names)
                fresh = {f: process.read_document(Path(f), reader) for f in staged}  # read once here
                covers = sorted({i for i in (solution._item_for_doctype(d.doc_type) for d in fresh.values()) if i})
                intake = intake.model_copy(update={"files": tuple(staged)})
                self._keep_attachments(case_id, staged)
            self._append(case_id, 1, "system", "case_opened", "case_engine.open_case", [f"{intake.ref}.applicant"],
                         {"sample_case": sample_case, "applicant": intake.applicant, "borrower_id": intake.borrower_id,
                          "application_id": intake.application_id, "product": intake.product,
                          "preferred_language": intake.preferred_language, "language": language,
                          "reader": reader, "message_mode": message_mode, "as_of": as_of.isoformat(),
                          "intake_ref": intake.ref, "opened_via": opened_via, **versions})
            if application is not None:
                self._append(case_id, 1, "borrower", "application_received", f"borrower.{channel}",
                             [f"{intake.ref}.application_id"], dict(application))
            submitted = {"files": self._describe(intake.files), "superseded": []}
            if covers is not None:
                submitted["covers"] = covers
            self._append(case_id, 1, actor, "documents_submitted", f"{actor}.upload",
                         [Path(f).name for f in intake.files], submitted)
            self._run_visit(case_id, 1, intake, as_of, reader, message_mode, language, "open", trigger="case_opened",
                            fresh=fresh)
        return self.get(case_id)

    def _retried(self, case_id: str, application: Optional[dict]) -> CaseState:
        """A retry of a submission that already opened `case_id`: the same application gets that
        Case back and nothing is written; a different one under the same key is refused."""
        st = self.get(case_id)
        prev = None if st.application is None else \
            {k: st.application[k] for k in APPLICATION_KEYS | {"details"} if k in st.application}
        if prev != application:
            raise CaseConflictError(f"this retry key was already used for a different application (case {case_id}); "
                                    "send a new key for a new application")
        return st

    def sample_document_images(self, case_id: str) -> dict[str, Path]:
        """Document name on this Case -> the synthetic sample image with the same content, for the
        officer view. Matched by the sha256 recorded on the Case timeline, never by file name, so a
        real upload named like a sample matches nothing. Document bytes themselves are never kept:
        only synthetic samples (which live in samples_20) can be shown. Reads only."""
        index, out = sample_sidecar_index(), {}
        for e in self.events(case_id):
            if e.kind == "documents_submitted":
                for f in e.payload["files"]:
                    side = index.get(f["sha256"])
                    if side is not None and side.with_suffix(".png").is_file():
                        out[f["name"]] = side.with_suffix(".png")
                    else:
                        out.pop(f["name"], None)  # a later non-sample file with the same name
        return out

    @staticmethod
    def _stage(tmp: str, visit: int, paths: list[str], upload_names: Optional[list[str]] = None) -> list[str]:
        """Name each upload for this visit in `tmp` (removed when the visit is done); synthetic
        samples in samples_20 are used where they are."""
        stored = []
        for i, p in enumerate(paths, start=1):
            p = Path(p)
            if SAMPLES_20.resolve() in p.resolve().parents:
                stored.append(str(p))
                continue
            name = (upload_names[i - 1] if upload_names else p.name)
            stem = re.sub(r"[^A-Za-z0-9_.-]", "_", Path(name).stem)[:60] or "file"
            dest = Path(tmp) / f"visit{visit}_{i:02d}_{stem}{Path(name).suffix[:8] or '.bin'}"
            shutil.copyfile(p, dest)
            stored.append(str(dest))
        return stored

    def _describe(self, paths) -> list[dict]:
        return [{"name": Path(p).name, "path": str(p), "sha256": hashlib.sha256(Path(p).read_bytes()).hexdigest()}
                for p in paths]

    @_operation_method
    def submit_documents(self, case_id: str, paths: list[str], actor: str = "borrower",
                         upload_names: Optional[list[str]] = None) -> CaseState:
        """A return visit. Files outside samples_20 are named for this visit in a temporary
        directory that is removed when the visit is done: document bytes are never kept. Each is
        read once here (synthetic sample bytes from their sidecar); later visits reuse that stored
        reading, matched by the sha256 recorded on the Case timeline."""
        if not paths:
            raise ValueError("no documents submitted")
        st = self.get(case_id)
        if st.officer_decision != "pending":
            raise CaseConflictError(f"case {case_id} is closed ({st.officer_decision} by a loan officer); "
                                    "open a new case for a new application")
        visit = len(st.visits) + 1
        with self._lock, tempfile.TemporaryDirectory(prefix="ruribot_visit_") as tmp, self._metered(case_id, visit):
            stored = self._stage(tmp, visit, paths, upload_names)
            self._keep_attachments(case_id, stored)
            intake = self._intake(st)
            prior_types = self._last_doc_types(case_id)  # doc type of each current file, from extraction events
            covered, fresh = set(), {}
            for p in stored:  # read once here; the visit reuses this reading
                fresh[p] = process.read_document(Path(p), st.reader)
                item = solution._item_for_doctype(fresh[p].doc_type)
                if item:
                    covered.add(item)
            superseded = [f for f in st.files if solution._item_for_doctype(prior_types.get(Path(f).name, "other")) in covered]
            files = tuple(f for f in st.files if f not in superseded) + tuple(stored)
            self._append(case_id, visit, actor, "documents_submitted", f"{actor}.upload",
                         [Path(f).name for f in stored],
                         {"files": self._describe(stored), "superseded": [Path(f).name for f in superseded],
                          "covers": sorted(covered)})
            self._run_visit(case_id, visit, intake.model_copy(update={"files": files}), st.as_of, st.reader,
                            st.message_mode, st.language, st.status, trigger="documents_submitted", fresh=fresh)
        return self.get(case_id)

    def _keep_attachments(self, case_id: str, paths) -> None:
        """ADR 0010: with ATTACHMENT_STORE=local, keep each paper the app read under its SHA-256, in
        the Case's folder. Synthetic samples in samples_20 are not copied. Off by default."""
        if not attachments_on() or not paths:
            return
        d = self._db.attachment_dir(case_id)
        if d is None:
            raise RuntimeError("ATTACHMENT_STORE=local needs the file store; the database store does not keep "
                               "papers yet (ADR 0010)")
        d.mkdir(parents=True, exist_ok=True)
        for p in paths:
            p = Path(p)
            if SAMPLES_20.resolve() in p.resolve().parents:
                continue
            data = p.read_bytes()
            sha = hashlib.sha256(data).hexdigest()
            dest = d / sha
            if not dest.exists():
                tmp = d / f".{sha}.tmp"
                tmp.write_bytes(data)
                tmp.replace(dest)

    def kept_attachments(self, case_id: str) -> dict[str, str]:
        """ADR 0010: the papers kept for a Case, file name -> SHA-256 (the latest upload of each name that is
        still kept). Empty unless the local store is on. Lists names and hashes only; reads no paper."""
        if not attachments_on():
            return {}
        folder = self._db.attachment_dir(case_id)
        if folder is None:
            return {}
        out: dict[str, str] = {}
        for e in self.events(case_id):
            if e.kind == "documents_submitted":
                for f in e.payload["files"]:
                    if (folder / f["sha256"]).is_file():
                        out[f["name"]] = f["sha256"]
                    else:
                        out.pop(f["name"], None)
        return out

    @_operation_method
    def read_attachment(self, case_id: str, sha256: str, officer: str) -> Optional[bytes]:
        """ADR 0010: one paper the borrower attached, for a signed-in officer. None when no paper is kept
        under that hash. AttachmentChangedError when the bytes no longer match the hash. Logged as
        attachment_viewed with the officer and the hash, never the bytes."""
        officer = (officer or "").strip()
        if not officer or len(officer) > 80:
            raise ValueError("officer name required (max 80 characters)")
        st = self.get(case_id)  # KeyError for an unknown Case
        if not re.fullmatch(r"[0-9a-f]{64}", sha256 or "") or not attachments_on():
            return None
        folder = self._db.attachment_dir(case_id)
        if folder is None:
            return None
        path = folder / sha256
        if not path.is_file():
            return None
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != sha256:
            raise AttachmentChangedError("the kept file no longer matches its hash")
        visit = st.visits[-1].visit if st.visits else 1
        self._append(case_id, visit, "officer", "attachment_viewed", f"officer:{officer}", [],
                     {"officer": officer, "attachment_sha256": sha256})
        return data

    @_operation_method
    def record_officer_view(self, case_id: str, officer: str) -> CaseState:
        officer = (officer or "").strip()
        if not officer or len(officer) > 80:
            raise ValueError("officer name required (max 80 characters)")
        st = self.get(case_id)
        last = st.visits[-1]
        self._append(case_id, last.visit, "officer", "officer_viewed", f"officer:{officer}",
                     [last.loan_file["case_id"]], {"officer": officer, "loan_file_sha256": last.loan_file_sha256,
                                                   "status": last.status})
        return self.get(case_id)

    @_operation_method
    def record_officer_decision(self, case_id: str, officer: str, decision: str, loan_file_sha256: str,
                                reason: str = "", items: Optional[list[str]] = None,
                                underwriting_reviewed: bool = False) -> CaseState:
        """Records a loan officer's own decision on the latest loan file. RuriBot never calls this:
        it is the officer's action, made in the UI, and it is logged like everything else.

        approved / declined   closes the case. A reason is required to decline, and to approve a
                              file the agent left incomplete or flagged. The officer must confirm
                              they reviewed Higala's underwriting result for this file: the loan
                              file goes to Higala's rules engine as today, and RuriBot produces no
                              score of its own (underwriting_reviewed is that confirmation).
        more_info_requested   needs a reason and at least one checklist item; the borrower gets a
                              cited message for those items and can return with documents."""
        officer = (officer or "").strip()
        if not officer or len(officer) > 80:
            raise ValueError("officer name required (max 80 characters)")
        if decision not in OFFICER_DECISIONS:
            raise ValueError(f"decision must be one of {', '.join(OFFICER_DECISIONS)}")
        reason = (reason or "").strip()
        if len(reason) > 1000:
            raise ValueError("reason is limited to 1000 characters")
        items = list(dict.fromkeys(i.strip() for i in (items or []) if i and i.strip()))
        with self._lock, contextlib.ExitStack() as metered:
            st = self.get(case_id)
            if st.officer_decision != "pending":
                raise CaseConflictError(f"case {case_id} is already closed ({st.officer_decision})")
            last = st.visits[-1]
            metered.enter_context(self._metered(case_id, last.visit))
            if loan_file_sha256 != last.loan_file_sha256:
                raise CaseConflictError(f"the loan file changed since it was opened (now visit {last.visit}); "
                                        "reload it and review the latest version")
            if not any(v["officer"] == officer and v["loan_file_sha256"] == last.loan_file_sha256
                       for v in st.officer_views):
                raise ValueError(f"{officer} has not opened this version of the loan file; open it before deciding")
            if decision in ("declined", "more_info_requested") and not reason:
                raise ValueError(f"a reason is required for {decision.replace('_', ' ')}")
            if decision == "approved" and last.status != "ready_for_review" and not reason:
                raise ValueError(f"this loan file is {last.status.replace('_', ' ')}: give a reason to approve it "
                                 "with open gaps or flags")
            if decision in FINAL_DECISIONS and underwriting_reviewed is not True:
                raise ValueError("confirm you reviewed Higala's underwriting result for this loan file before "
                                 f"recording '{decision}' (RuriBot produces no score of its own)")
            message = None
            if decision == "more_info_requested":
                if st.open_request:
                    raise CaseConflictError("more information was already requested; wait for the borrower's documents")
                if not items:
                    raise ValueError("choose at least one checklist item to request from the borrower")
                # composed before anything is written, so a bad item leaves the Case timeline untouched
                message = solution.compose_officer_request(self._intake(st), items, case_id=last.loan_file["case_id"],
                                                           language=st.language, mode=st.message_mode)
            elif items:
                raise ValueError("checklist items only apply to a request for more information")
            clauses = list(message.citations) if message else []
            self._append(case_id, last.visit, "officer", "officer_decision", f"officer:{officer}",
                         [last.loan_file["case_id"], *clauses],
                         {"officer": officer, "decision": decision, "reason": reason, "items": items,
                          "loan_file_sha256": last.loan_file_sha256, "status": last.status,
                          "underwriting_reviewed": bool(underwriting_reviewed) and decision in FINAL_DECISIONS})
            if message:
                self._append(case_id, last.visit, "solution", "borrower_message",
                             f"{OFFICER_REQUEST_SOURCE}[{message.generator}]", message.citations,
                             message.model_dump(mode="json"))
        return self.get(case_id)

    def outstanding(self, st: CaseState) -> tuple[list[replies.Outstanding], dict[str, str]]:
        """What the borrower still has to bring (from the latest visit's gap list and loan file,
        plus an open officer request), and the checklist items on file (item -> clause)."""
        last = st.visits[-1]
        out: dict[str, replies.Outstanding] = {}
        for it in (last.message or {}).get("items", []):
            out[it["key"]] = replies.Outstanding(key=it["key"], clauses=tuple(it["clauses"]), reason_code=it["reason_code"],
                                                 params=it["params"], source="agent")
        for row in last.loan_file["document_matrix"]:
            if row["status"] != "present" and row["item"] not in out:
                out[row["item"]] = replies.Outstanding(key=row["item"], clauses=(row["clause"],), reason_code=None,
                                                       params={}, source="agent")
        for it in ((st.open_request or {}).get("message") or {}).get("items", []):
            out.setdefault(it["key"], replies.Outstanding(key=it["key"], clauses=tuple(it["clauses"]), reason_code=None,
                                                          params={}, source="officer"))
        on_file = {r["item"]: r["clause"] for r in last.loan_file["document_matrix"]
                   if r["status"] == "present" and r["item"] not in out}
        return list(out.values()), on_file

    @_operation_method
    def record_borrower_reply(self, case_id: str, text: str, channel: str = "chat",
                              live: Optional[Callable[[str, list[str]], list[dict]]] = None,
                              input: str = "text") -> CaseState:
        """A borrower's chat reply: logged as written, read against the current file, answered with
        citations. It changes no document, status or loan file; anything the agent cannot answer
        from policy is marked for a loan officer. `live(text, keys)` overrides the live reader (tests)."""
        if channel not in ("chat", "sms"):
            raise ValueError("channel must be chat or sms")
        if input not in REPLY_INPUTS:
            raise ValueError(f"input must be one of {REPLY_INPUTS}")
        # Hard rule 9: an ID or account number keeps only its last 4 digits before it is logged or read
        text = masking.mask_numbers((text or "").strip())
        with self._lock, contextlib.ExitStack() as metered:
            t0 = time.perf_counter()
            st = self.get(case_id)
            last = st.visits[-1]
            metered.enter_context(self._metered(case_id, last.visit))
            closed = st.officer_decision != "pending"
            outstanding, on_file = self.outstanding(st)
            reply_id = f"R{len(st.replies) + 1}"
            intake = self._intake(st)
            prior = [planner.Need(**n) for n in st.open_needs] if st.plans else planner.initial_needs()
            plan = planner.plan_reply(len(st.plans) + 1, reply_id, prior)
            # read and answer before anything is written, so a bad reply leaves the Case timeline untouched
            reading = replies.interpret(reply_id, text, outstanding, on_file, closed=closed,
                                        mode=st.message_mode, live=live)
            language = st.language or solution.borrower_language(None, intake)
            ans = replies.answer(reading, last.loan_file["case_id"], st.applicant, language, outstanding, on_file,
                                 closed=closed)
            self._append(case_id, last.visit, "borrower", "borrower_reply", f"borrower.{channel}", [],
                         {"reply_id": reply_id, "text": text, "channel": channel, "input": input})
            self._append(case_id, last.visit, "planner", "plan", "planner.plan_reply", _plan_citations(plan, intake),
                         plan.model_dump(mode="json"))
            self._append(case_id, last.visit, "process", "reply_interpreted", f"replies.interpret[{reading.interpreter}]",
                         [reply_id, *dict.fromkeys(c for l in reading.links for c in l.clauses)],
                         reading.model_dump(mode="json"))
            self._append(case_id, last.visit, "solution", "borrower_message", f"{REPLY_ANSWER_SOURCE}[{ans.generator}]",
                         [reply_id, *ans.citations], ans.model_dump(mode="json"))
            outcome = planner.review_reply(plan, reply_id, reading.needs_officer, int((time.perf_counter() - t0) * 1000))
            items = self._reply_items(st)
            items[reply_id] = _item_labels(l.item for l in reading.links)
            outcome = self._search_for_needs(case_id, last.visit, outcome, items)
            self._append(case_id, last.visit, "planner", "plan_outcome", "planner.review_reply",
                         _outcome_citations(plan, outcome, intake), outcome.model_dump(mode="json"))
        return self.get(case_id)

    @_operation_method
    def translate_reply(self, case_id: str, reply_id: str, officer: str, target: str = "en",
                        live: Optional[Callable[[str, str], str]] = None) -> CaseState:
        """An officer asks for a translation of one borrower reply (ADR 0006, proposed). The model
        call and its result go on the Case timeline; the borrower's words stay the record."""
        import translate
        officer = _officer_name(officer)
        with self._lock, contextlib.ExitStack() as metered:
            st = self.get(case_id)
            r = next((x for x in st.replies if x["reply_id"] == reply_id), None)
            if r is None:
                raise KeyError(f"no reply {reply_id!r} on case {case_id}")
            metered.enter_context(self._metered(case_id, r["visit"]))
            text = translate.translate(r["text"], target, st.message_mode, live=live)
            self._append(case_id, r["visit"], "process", "reply_translated",
                         f"translate.{'claude_translate' if live is None else 'test'}", [],
                         {"reply_id": reply_id, "target": target, "text": text, "requested_by": officer,
                          "translator": "live:test" if live is not None else "claude"})
        return self.get(case_id)

    def _recorded_shas(self, case_id) -> dict[str, str]:
        """path -> the sha256 recorded when the file was submitted (documents_submitted events)."""
        return {f["path"]: f["sha256"] for e in self.events(case_id) if e.kind == "documents_submitted"
                for f in e.payload["files"]}

    def _last_doc_types(self, case_id) -> dict[str, str]:
        types = {}
        for e in self.events(case_id):
            if e.kind == "extraction":
                types[e.payload["file"]] = e.payload["doc_type"]
        return types

    def _intake(self, st: CaseState) -> process.CaseIntake:
        base = process.load_case(st.sample_case)
        return base.model_copy(update={"files": st.files})

    def get(self, case_id: str) -> CaseState:
        """Rebuild the case by replaying its events."""
        evs = self.events(case_id)
        if not evs or evs[0].kind != "case_opened":
            raise KeyError(f"unknown case {case_id!r}")
        o = evs[0].payload
        files: list[str] = []
        status, history, views = "open", [], []
        decision, actions, open_request = "pending", [], None
        reply_log, last_view_seq = [], 0
        plans, open_needs = [], []
        application = None
        outbox: dict[str, dict] = {}
        proposals: dict[str, dict] = {}
        visits: dict[int, dict] = {}
        for e in evs:
            v = visits.setdefault(e.visit, {"visit": e.visit, "new_files": (), "superseded": (), "message": None})
            if e.kind == "documents_submitted":
                new = [f["path"] for f in e.payload["files"]]
                gone = set(e.payload["superseded"])
                files = [f for f in files if Path(f).name not in gone] + new
                v.update(new_files=tuple(Path(f).name for f in new), superseded=tuple(e.payload["superseded"]),
                         files=tuple(Path(f).name for f in files))
                open_request = None  # the borrower came back: the agent checks everything again
            elif e.kind == "status_changed":
                history.append((e.visit, e.payload["from"], e.payload["to"]))
                status = e.payload["to"]
            elif e.kind == "borrower_message" and e.source.startswith(OFFICER_REQUEST_SOURCE):
                if actions:
                    actions[-1]["message"] = e.payload
            elif e.kind == "plan":
                plans.append({"visit": e.visit, "at": e.at, "seq": e.seq, "plan": e.payload, "outcome": None})
            elif e.kind == "plan_outcome":
                if plans:
                    plans[-1]["outcome"] = e.payload
                    open_needs = e.payload["open_needs"]
            elif e.kind == "message_queued":
                p = e.payload
                outbox[p["message_id"]] = {**{k: p[k] for k in ("message_id", "key", "kind", "text", "generator", "language",
                                                                "items", "citations", "note")},
                                           "visit": e.visit, "queued_at": e.at, "status": "queued", "reasons": [],
                                           "sent_at": None, "sent_by": None, "channel": None, "mode": None,
                                           "cancelled_by": None, "review": None}
            elif e.kind == "message_held" and e.payload["message_id"] in outbox:
                outbox[e.payload["message_id"]].update(status="held", reasons=list(e.payload["reasons"]))
            elif e.kind == "message_sent" and e.payload["message_id"] in outbox:
                outbox[e.payload["message_id"]].update(status="sent", sent_at=e.at, sent_by=e.payload["sent_by"],
                                                       channel=e.payload["channel"], mode=e.payload["mode"])
            elif e.kind == "message_cancelled" and e.payload["message_id"] in outbox:
                outbox[e.payload["message_id"]].update(status="cancelled", cancelled_by=e.payload["officer"])
            elif e.kind == "message_reviewed" and e.payload["message_id"] in outbox:
                outbox[e.payload["message_id"]]["review"] = {"verdict": e.payload["verdict"],
                                                             "officer": e.payload["officer"], "at": e.at}
            elif e.kind == "action_proposed":
                p = e.payload
                proposals[p["proposal_id"]] = {
                    **{k: p[k] for k in ("proposal_id", "tool", "inputs", "inputs_sha256", "requested_by",
                                         "loan_file_sha256")},
                    "visit": e.visit, "proposed_at": e.at,
                    "expires_at": (datetime.fromisoformat(e.at) + PROPOSAL_TTL).isoformat(timespec="milliseconds"),
                    "status": "waiting", "decided_by": None, "decided_at": None, "reason": None, "why": None,
                    "result": None}
            elif e.kind in ("action_approved", "action_rejected", "action_expired") \
                    and e.payload["proposal_id"] in proposals:
                p = proposals[e.payload["proposal_id"]]
                p.update(status={"action_approved": "applied", "action_rejected": "rejected",
                                 "action_expired": "expired"}[e.kind], decided_at=e.at,
                         decided_by=e.payload.get("officer"), reason=e.payload.get("reason"),
                         why=e.payload.get("why"), result=e.payload.get("result"))
            elif e.kind == "application_received":
                application = {**e.payload, "at": e.at, "seq": e.seq}
            elif e.kind == "borrower_reply":
                reply_log.append({"input": "text", **e.payload, "visit": e.visit, "at": e.at, "seq": e.seq,
                                  "reading": None, "answer": None, "translation": None})
            elif e.kind == "reply_translated":
                for r in reply_log:
                    if r["reply_id"] == e.payload["reply_id"]:
                        r["translation"] = {"target": e.payload["target"], "text": e.payload["text"],
                                            "requested_by": e.payload["requested_by"], "at": e.at}
            elif e.kind == "reply_interpreted":
                if reply_log:
                    reply_log[-1]["reading"] = e.payload
            elif e.kind == "borrower_message" and e.source.startswith(REPLY_ANSWER_SOURCE):
                if reply_log:
                    reply_log[-1]["answer"] = e.payload
            elif e.kind == "borrower_message":
                v["message"] = e.payload
            elif e.kind == "officer_decision":
                actions.append({**e.payload, "visit": e.visit, "at": e.at, "seq": e.seq, "message": None})
                if e.payload["decision"] in FINAL_DECISIONS:
                    decision = e.payload["decision"]
                else:
                    open_request = actions[-1]
            elif e.kind == "loan_file_assembled":
                v.update(loan_file=e.payload["loan_file"], loan_file_sha256=e.payload["loan_file_sha256"],
                         status=e.payload["status"])
            elif e.kind == "officer_viewed":
                last_view_seq = e.seq
                views.append({"officer": e.payload["officer"], "visit": e.visit, "at": e.at,
                              "loan_file_sha256": e.payload["loan_file_sha256"]})
        done = [VisitView(**v) for _, v in sorted(visits.items()) if "loan_file" in v]
        pending = [r["reply_id"] for r in reply_log
                   if r["seq"] > last_view_seq and r["reading"] and r["reading"]["needs_officer"]]
        if application and application.get("details"):  # computed by code, never stored (Hard rule 1)
            application["checks"] = {"name_matches_record": _same_name(application["details"]["full_name"], o["applicant"])}
        return CaseState(case_id=case_id, sample_case=o["sample_case"], applicant=o["applicant"],
                         borrower_id=o["borrower_id"], application_id=o["application_id"],
                         preferred_language=o["preferred_language"], language=o["language"], reader=o["reader"],
                         message_mode=o["message_mode"], as_of=date.fromisoformat(o["as_of"]), status=status,
                         status_history=tuple(history), files=tuple(files), visits=tuple(done),
                         officer_views=tuple(views), events=len(evs), head_hash=evs[-1].hash,
                         policy_sha=o.get("policy_sha"), prompt_sha=o.get("prompt_sha"),
                         officer_decision=decision, officer_actions=tuple(actions), open_request=open_request,
                         replies=tuple(reply_log), replies_for_officer=len(pending),
                         pending_questions=tuple(pending), plans=tuple(plans), open_needs=tuple(open_needs),
                         loop=_loop_metrics(plans, open_needs),
                         opened_via=o.get("opened_via", "officer_screen"), application=application,
                         outbox=tuple(outbox.values()), proposals=tuple(proposals.values()), last_at=evs[-1].at)

    def metrics(self, case_id: str) -> metrics_mod.CaseMetrics:
        """Per-case metrics, replayed from the Case timeline (see metrics.py)."""
        return metrics_mod.case_metrics(case_id, [e.model_dump() for e in self.events(case_id)])

    def all_metrics(self) -> list[metrics_mod.CaseMetrics]:
        out = []
        for c in self.list_cases():
            try:
                out.append(self.metrics(c["case_id"]))
            except Exception:
                continue  # an unreadable Case timeline is reported by verify(), not counted here
        return out

    def markdown(self, case_id: str, visit: Optional[int] = None) -> str:
        for e in reversed(self.events(case_id)):
            if e.kind == "loan_file_assembled" and (visit is None or e.visit == visit):
                return e.payload["loan_file_markdown"]
        raise KeyError("no loan file yet")

    def chaser_list(self, now: datetime, silent_days: Optional[int] = None) -> list[dict]:
        """Officer's chaser list: open Cases whose borrower has been silent for `silent_days` or more,
        with something still outstanding and no officer decision yet. Facts only, in Case order, read
        from each timeline (CLAUDE.md Hard rules 1, 2, 5). Nothing is sent and nothing is written.

        The same list decides who the scheduled reminder run reminds (chaser.py), so an officer sees
        exactly who the agent would chase. `silent_days` defaults to autonomy.yaml's
        remind_after_silent_days. Each row's `follow_up` shows where that chasing stands."""
        if silent_days is None:
            silent_days = autonomy.policy().silent_days
        if silent_days < 0:
            raise ValueError("silent_days must be 0 or more")
        rows = []
        for cid in sorted(self._db.list_case_ids()):
            try:
                st = self.get(cid)
            except Exception:
                continue
            if st.officer_decision != "pending" or not st.visits:
                continue  # a Case whose opening failed has no visit yet: nothing to chase
            items, _ = self.outstanding(st)
            if not items:
                continue
            evs = self.events(cid)
            borrower = [e for e in evs if e.actor == "borrower" and e.kind in BORROWER_KINDS]
            last = datetime.fromisoformat((borrower[-1] if borrower else evs[0]).at)
            silent = now - last
            if silent < timedelta(days=silent_days):
                continue
            rows.append({"case_id": st.case_id, "applicant": st.applicant, "days_silent": silent.days,
                         "last_borrower_event": last.isoformat(timespec="seconds"),
                         "open_items": [{"item": it.key, "clauses": list(it.clauses), "source": it.source}
                                        for it in items],
                         "more_info_requested": st.open_request is not None,
                         "follow_up": self._follow_up_state(st)})
        return rows

    def _follow_up_state(self, st: CaseState) -> dict:
        """Where chasing stands for one Case, from its outbox (officer-only: hold reasons included)."""
        pol = autonomy.policy()
        visit = st.visits[-1].visit if st.visits else None
        sent = [m for m in st.outbox if m["status"] == "sent"]
        reminders = [m for m in sent if m["kind"] == "reminder" and m["visit"] == visit]
        return {"mode": self.settings.mode_for(st.case_id),
                "last_sent_at": max((m["sent_at"] for m in sent), default=None),
                "reminders_sent": len(reminders),
                "reminders_left": max(0, pol.reminders_per_visit - len(reminders)),
                "waiting": [{"message_id": m["message_id"], "kind": m["kind"], "status": m["status"],
                             "reasons": [autonomy.HOLD_REASONS.get(r, r) for r in m["reasons"]]}
                            for m in st.outbox if m["status"] in ("queued", "held")],
                "messages_stopped": outbox_mod.case_facts(st).opted_out}

    def list_cases(self) -> list[dict]:
        out = []
        for cid in self._db.list_case_ids():
            try:
                st = self.get(cid)
            except Exception:
                continue
            out.append({"case_id": st.case_id, "sample_case": st.sample_case, "applicant": st.applicant,
                        "status": st.status, "visits": len(st.visits), "events": st.events,
                        "officer_views": len(st.officer_views), "officer_decision": st.officer_decision,
                        "more_info_requested": st.open_request is not None,
                        "replies": len(st.replies), "replies_for_officer": st.replies_for_officer,
                        "next": st.plans[-1]["outcome"]["next"] if st.plans and st.plans[-1]["outcome"] else None,
                        "loop": st.loop,
                        # what needs an officer, for the worklist: counts from the timeline, no ranking
                        "open_needs": len(st.open_needs),
                        "flags": len(st.visits[-1].loan_file.get("flags", [])) if st.visits else 0,
                        "waiting_approvals": sum(1 for p in st.proposals if p["status"] == "waiting"),
                        "last_at": st.last_at})
        return out
