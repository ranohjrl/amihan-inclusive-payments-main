"""Chaser list: open Cases whose borrower has gone silent, for a loan officer to follow up.

Deterministic code only, replayed from each Case timeline (Hard rule 1); no model is called.
A Case is listed when all of these hold:

  * no final officer decision (approved / declined). A "more info requested" Case is still
    waiting on the borrower, so it is listed, marked more_info_requested;
  * at least one open checklist item (CaseEngine.outstanding: the latest gap list, any loan-file
    row that is not "present", and an open officer request);
  * no borrower event (documents_submitted, borrower_reply, application_received) for at least
    N whole days (default 3, CHASER_SILENT_DAYS, or the caller's `days`).

Each row gives facts only, each with its source (Hard rule 5): the Case ID, the applicant, whole
days since the last borrower event, that event's kind, time and timeline seq, and every open item
with its checklist clauses. Rows are in Case ID order: no rank, priority or score (Hard rule 2).

Building the list sends nothing and writes nothing. Reminding a borrower automatically is
ADR 0004 (proposed, not accepted); here the officer decides whether and how to follow up.

Synthetic data only.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict

from lookup import PH_TZ

DAYS_ENV = "CHASER_SILENT_DAYS"
DEFAULT_DAYS = 3
MAX_DAYS = 365
BORROWER_EVENT_KINDS = ("documents_submitted", "borrower_reply", "application_received")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class BorrowerEvent(_Strict):
    kind: Literal[BORROWER_EVENT_KINDS]
    at: str          # ISO timestamp from the Case timeline, PH time
    seq: int         # its position on the Case timeline (the citation)


class OpenItem(_Strict):
    item: str                         # checklist item id, or "<field>_record"
    clauses: tuple[str, ...]          # checklist / policy clauses behind it
    requested_by: Literal["agent", "officer"]


class ChaserRow(_Strict):
    case_id: str
    sample_case: str
    applicant: str
    days_silent: int                  # whole days since last_borrower_event
    last_borrower_event: BorrowerEvent
    open_items: tuple[OpenItem, ...]
    more_info_requested: bool         # an officer's request is still waiting on the borrower


class ChaserList(_Strict):
    as_of: str                        # when the list was built, PH time
    days: int                         # the silence threshold used
    synthetic: bool = True
    sends_nothing: bool = True        # nothing goes to any borrower from this list
    cases: tuple[ChaserRow, ...]


def _now() -> datetime:
    return datetime.now(PH_TZ)


def configured_days() -> int:
    raw = os.environ.get(DAYS_ENV, "").strip()
    if not raw:
        return DEFAULT_DAYS
    try:
        return _check_days(int(raw))
    except ValueError:
        raise ValueError(f"{DAYS_ENV} must be a whole number of days from 0 to {MAX_DAYS}") from None


def _check_days(days: int) -> int:
    if isinstance(days, bool) or not isinstance(days, int) or not 0 <= days <= MAX_DAYS:
        raise ValueError(f"days must be a whole number from 0 to {MAX_DAYS}")
    return days


def _row(engine, case_id: str, now: datetime, days: int) -> Optional[ChaserRow]:
    st = engine.get(case_id)
    if st.officer_decision != "pending" or not st.visits:
        return None
    outstanding, _ = engine.outstanding(st)
    if not outstanding:
        return None
    last = None
    for e in engine.events(case_id):
        if e.kind in BORROWER_EVENT_KINDS and e.actor == "borrower":
            last = e
    if last is None:
        return None  # nothing from the borrower yet: there is no silence to measure
    silent = now - datetime.fromisoformat(last.at)
    if silent < timedelta(days=days):
        return None
    return ChaserRow(case_id=st.case_id, sample_case=st.sample_case, applicant=st.applicant,
                     days_silent=silent.days,
                     last_borrower_event=BorrowerEvent(kind=last.kind, at=last.at, seq=last.seq),
                     open_items=tuple(OpenItem(item=o.key, clauses=o.clauses, requested_by=o.source)
                                      for o in outstanding),
                     more_info_requested=st.open_request is not None)


def silent_cases(engine, days: Optional[int] = None, now: Optional[datetime] = None) -> ChaserList:
    """Open Cases whose borrower has sent nothing for at least `days` whole days (see module doc)."""
    days = configured_days() if days is None else _check_days(days)
    now = now or _now()
    rows = []
    for case_id in sorted(engine.case_ids()):
        try:
            row = _row(engine, case_id, now, days)
        except Exception:
            continue  # an unreadable Case timeline is reported by verify(), not listed here
        if row is not None:
            rows.append(row)
    return ChaserList(as_of=now.isoformat(timespec="seconds"), days=days, cases=tuple(rows))
