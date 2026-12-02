"""Eval case 16: the officer's chaser list of silent borrowers (closes the "Timed follow-up" known gap).

An open Case lands on the list when it has no final officer decision, at least one open checklist
item, and no borrower event (documents_submitted, borrower_reply, application_received) for N
days. Every fact is computed by code from the Case timeline (Hard rule 1), each open item carries
its checklist clause (Hard rule 5), and there is no rank or score (Hard rule 2). Building the list
sends nothing and writes nothing. The route is officer-only (ADR 0003).

Synthetic data only.
"""
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

import app
import case_engine
import chasers
from conftest import officer_env, sign_in_officer
from lookup import PH_TZ

T0 = datetime(2026, 11, 20, 9, 0, tzinfo=PH_TZ)
TEXT = "Magandang araw po. Gusto ko pong mag-apply ng agri loan para sa palay."


class Clock:
    def __init__(self):
        self.now = T0

    def advance(self, **kw):
        self.now += timedelta(**kw)


@pytest.fixture
def clock(monkeypatch):
    c = Clock()

    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return c.now if tz is None else c.now.astimezone(tz)

    monkeypatch.setattr(case_engine, "datetime", FakeDatetime)
    monkeypatch.setattr(chasers, "_now", lambda: c.now)
    monkeypatch.setenv("CASE_RETENTION_DAYS", "off")
    return c


@pytest.fixture
def eng(monkeypatch, tmp_path, clock):
    monkeypatch.setenv("CASE_STORE_DIR", str(tmp_path))
    monkeypatch.delattr(app._engine, "inst", raising=False)
    yield app._engine()[0]
    monkeypatch.delattr(app._engine, "inst", raising=False)


def _ids(result):
    return [r.case_id for r in result.cases]


def test_a_case_with_gaps_is_listed_once_its_borrower_is_silent_for_n_days(eng, clock):
    st = eng.open_case("C07")
    assert eng.outstanding(st)[0], "C07 has a missing document"
    clock.advance(days=2, hours=23)
    assert _ids(chasers.silent_cases(eng, now=clock.now)) == []
    clock.advance(hours=1)
    res = chasers.silent_cases(eng, now=clock.now)
    assert _ids(res) == [st.case_id]
    assert res.days == chasers.DEFAULT_DAYS == 3
    row = res.cases[0]
    assert row.applicant == st.applicant
    assert row.days_silent == 3
    assert row.last_borrower_event.kind == "documents_submitted"
    assert row.last_borrower_event.at == T0.isoformat(timespec="milliseconds")
    ev = eng.events(st.case_id)[row.last_borrower_event.seq - 1]
    assert ev.seq == row.last_borrower_event.seq and ev.kind == "documents_submitted"


def test_every_open_item_carries_its_checklist_clause(eng, clock):
    st = eng.open_case("C10")
    clock.advance(days=4)
    row = chasers.silent_cases(eng, now=clock.now).cases[0]
    outstanding, _ = eng.outstanding(eng.get(st.case_id))
    assert [i.item for i in row.open_items] == [o.key for o in outstanding]
    for item in row.open_items:
        assert item.clauses, f"{item.item} has no clause"
        for c in item.clauses:
            assert case_engine.lookup.policy().clause(c).found, f"{c} is not a real clause"


def test_n_days_is_configurable(eng, clock, monkeypatch):
    st = eng.open_case("C07")
    clock.advance(days=1, minutes=5)
    assert _ids(chasers.silent_cases(eng, days=1, now=clock.now)) == [st.case_id]
    assert _ids(chasers.silent_cases(eng, now=clock.now)) == []
    monkeypatch.setenv(chasers.DAYS_ENV, "1")
    assert _ids(chasers.silent_cases(eng, now=clock.now)) == [st.case_id]
    with pytest.raises(ValueError):
        chasers.silent_cases(eng, days=-1, now=clock.now)


def test_a_borrower_reply_or_upload_resets_the_clock(eng, clock):
    replied = eng.open_case("C07")
    uploaded = eng.open_case("C10")
    clock.advance(days=2)
    eng.record_borrower_reply(replied.case_id, "Kailan po ako babalik?")
    eng.submit_documents(uploaded.case_id, [eng.get(uploaded.case_id).files[0]])
    clock.advance(days=2)
    assert _ids(chasers.silent_cases(eng, now=clock.now)) == []
    clock.advance(days=1)
    res = chasers.silent_cases(eng, now=clock.now)
    assert sorted(_ids(res)) == sorted([replied.case_id, uploaded.case_id])
    kinds = {r.case_id: r.last_borrower_event.kind for r in res.cases}
    assert kinds[replied.case_id] == "borrower_reply"
    assert all(r.days_silent == 3 for r in res.cases)


def test_a_chat_application_counts_as_a_borrower_event(eng, clock):
    st = eng.open_case("C07", application_text=TEXT)
    clock.advance(days=3)
    row = chasers.silent_cases(eng, now=clock.now).cases[0]
    assert row.case_id == st.case_id and row.last_borrower_event.kind in case_engine.BORROWER_KINDS


def test_complete_and_decided_cases_are_left_out(eng, clock):
    clean = eng.open_case("C01")
    assert not eng.outstanding(clean)[0], "C01 is a clean file"
    decided = eng.open_case("C07")
    eng.record_officer_view(decided.case_id, "test.officer")
    eng.record_officer_decision(decided.case_id, "test.officer", "declined", decided.visits[-1].loan_file_sha256,
                                reason="Synthetic test: borrower withdrew.", underwriting_reviewed=True)
    asked = eng.open_case("C10")
    eng.record_officer_view(asked.case_id, "test.officer")
    eng.record_officer_decision(asked.case_id, "test.officer", "more_info_requested",
                                asked.visits[-1].loan_file_sha256, reason="Synthetic test",
                                items=[eng.outstanding(asked)[0][0].key])
    clock.advance(days=5)
    res = chasers.silent_cases(eng, now=clock.now)
    assert _ids(res) == [asked.case_id], "a 'more info' request still waits on the borrower"
    assert res.cases[0].more_info_requested is True


def test_facts_only_in_case_id_order_and_nothing_written(eng, clock):
    ids = [eng.open_case(s).case_id for s in ("C19", "C07", "C13", "C10")]
    before = {cid: eng.events(cid) for cid in ids}
    clock.advance(days=6)
    res = chasers.silent_cases(eng, now=clock.now)
    assert _ids(res) == sorted(_ids(res)) and set(_ids(res)) <= set(ids)
    assert {cid: eng.events(cid) for cid in ids} == before, "building the list writes nothing"
    dumped = str(res.model_dump(mode="json")).lower()
    for word in ("score", "rank", "priority", "recommend", "approve", "risk"):
        assert word not in dumped, word
    assert res.sends_nothing is True


# ---------- the route ----------

@pytest.fixture
def officer_client(monkeypatch, tmp_path, eng):
    officer_env(monkeypatch, tmp_path)
    with TestClient(app.app) as c:
        yield c


def test_the_route_is_officer_only(officer_client):
    r = officer_client.get("/v2/chasers", follow_redirects=False)
    assert r.status_code in (302, 303, 401)


def test_the_route_lists_silent_cases_for_a_signed_in_officer(officer_client, eng, clock):
    st = eng.open_case("C07")
    clock.advance(days=3)
    assert sign_in_officer(officer_client).status_code in (302, 303)
    j = officer_client.get("/v2/chasers").json()
    assert j["days"] == 3 and j["synthetic"] is True and j["sends_nothing"] is True
    assert [r["case_id"] for r in j["cases"]] == [st.case_id]
    row = j["cases"][0]
    assert set(row) == {"case_id", "sample_case", "applicant", "days_silent", "last_borrower_event", "open_items",
                        "more_info_requested"}
    assert officer_client.get("/v2/chasers?days=4").json()["cases"] == []
    assert officer_client.get("/v2/chasers?days=-1").status_code == 422
