"""Eval case 32: Hermes reviews a borrower's uploaded documents as an agent; the app's code computes
every check (ADR 0009 steps 1 and 2; CLAUDE.md Hard rules 1, 2, 4, 5, 8, 10).

1. A return visit that brings documents sends each officer chat one facts-only notice, once per visit:
   the Case ID, the counts, the missing items and the "Review <Case>" instruction. No decision wording,
   no masked-number leaks, nothing from the borrower's own words.
2. GET /v2/engine/cases/{id}/verify-documents is officer-only and read-only. It answers each document's
   requirement and status, the flagged checks that cite it, and each check's result (passed, flagged or
   not_checked) with its clause and evidence. It holds no image and no document text, and it is logged on
   the Case timeline with the signed-in officer who asked.

Telegram is faked: nothing leaves the machine. Synthetic data only.
"""
import pytest

import app
import notify
from conftest import OFFICER_USER, officer_env, sign_in_officer

TOKEN = "123456:TEST-not-a-real-token"
CHATS = "111111111,222222222"
APPLY = "Gusto ko pong mag-apply ng agri loan. Account ko 1234-5678-9012 po."
RESULTS = {"passed", "flagged", "not_checked"}
FORBIDDEN_KEYS = {"image", "images", "text", "raw_text", "content", "bytes", "approved", "verdict", "authentic"}


class FakeTelegram:
    def __init__(self):
        self.calls = []

    def __call__(self, url, payload, timeout):
        self.calls.append({"url": url, "payload": payload})
        return 200, {"ok": True, "result": {"message_id": len(self.calls)}}


@pytest.fixture
def env(monkeypatch, tmp_path, client):
    monkeypatch.setenv("DEMO_OFFLINE", "1")
    monkeypatch.setenv("CASE_STORE_DIR", str(tmp_path / "cases"))
    monkeypatch.setenv("TELEGRAM_NOTIFY_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_NOTIFY_CHAT_IDS", CHATS)
    monkeypatch.setenv("RURIBOT_PUBLIC_URL", "https://ruribot.example.test")
    officer_env(monkeypatch, tmp_path)
    monkeypatch.delattr(app._engine, "inst", raising=False)
    fake = FakeTelegram()
    monkeypatch.setattr(notify, "_post", fake)
    yield fake
    monkeypatch.delattr(app._engine, "inst", raising=False)


def _engine():
    return app._engine()[0]


def _apply(client, case="C10"):
    r = client.post("/v2/engine/cases", json={"sample_case": case, "application_text": APPLY, "channel": "chat"})
    assert r.status_code == 201, r.text[:300]
    return r.json()["engine_case_id"]


def _return_visit(client, cid):
    r = client.post(f"/v2/engine/cases/{cid}/documents", data={"use_samples": "1"})
    assert r.status_code == 200, r.text[:300]
    return r


def _doc_notices(cid):
    return [e for e in _engine().events(cid) if e.kind == "officer_notified" and e.payload.get("notice") == "documents_received"]


# ---------- 1. the notice ----------

def test_a_return_visit_sends_one_notice_to_each_officer_chat(env, client):
    cid = _apply(client)
    env.calls.clear()  # the application notice is not under test here
    _return_visit(client, cid)
    assert sorted(c["payload"]["chat_id"] for c in env.calls) == [111111111, 222222222]
    text = env.calls[0]["payload"]["text"]
    assert f"Case: {cid}" in text and f"Review {cid}" in text and "https://ruribot.example.test" in text
    assert "Visit: 2" in text and "Documents received this visit:" in text


def test_the_documents_notice_is_facts_only_and_masked(env, client):
    from solution import DECISION_WORDS
    import masking
    cid = _apply(client)
    env.calls.clear()
    _return_visit(client, cid)
    text = env.calls[0]["payload"]["text"]
    assert DECISION_WORDS.search(text) is None
    # the Case ID is a record ID, printed as it is (eval case 34); every other number must be masked
    assert not masking.has_unmasked_number(notify.without_record_ids(text, [cid]))
    assert "Gusto ko" not in text and "1234-5678" not in text, "the borrower's own words are never repeated"


def test_the_documents_notice_is_on_the_timeline_without_secrets(env, client):
    import json
    cid = _apply(client)
    env.calls.clear()
    _return_visit(client, cid)
    notices = _doc_notices(cid)
    assert len(notices) == 1
    p = notices[0].payload
    assert p["channel"] == "telegram" and p["recipients"] == 2 and p["delivered"] == 2 and p["error"] is None
    dumped = json.dumps(p)
    assert TOKEN not in dumped and "111111111" not in dumped and "222222222" not in dumped


def test_the_first_visit_never_sends_a_documents_notice(env, client):
    cid = _apply(client)
    assert _doc_notices(cid) == []
    assert _engine().notify_documents_received(cid, notify.Notifier.from_env()) is None


def test_a_second_call_for_the_same_visit_sends_nothing_more(env, client):
    cid = _apply(client)
    _return_visit(client, cid)
    n = notify.Notifier.from_env()
    assert _engine().notify_documents_received(cid, n) is None
    assert len(_doc_notices(cid)) == 1


def test_without_settings_no_documents_notice_is_sent(env, client, monkeypatch):
    monkeypatch.delenv("TELEGRAM_NOTIFY_BOT_TOKEN")
    cid = _apply(client)
    env.calls.clear()
    _return_visit(client, cid)
    assert env.calls == [] and _doc_notices(cid) == []


def test_the_application_notice_still_goes_once(env, client):
    cid = _apply(client)
    app_notices = [e for e in _engine().events(cid) if e.kind == "officer_notified"
                   and e.payload.get("notice") == "new_application"]
    assert len(app_notices) == 1
    _return_visit(client, cid)
    assert len([e for e in _engine().events(cid) if e.kind == "officer_notified"
                and e.payload.get("notice") == "new_application"]) == 1


# ---------- 2. the officer-only read ----------

def test_anonymous_visitors_are_refused(env, client):
    cid = _apply(client)
    r = client.get(f"/v2/engine/cases/{cid}/verify-documents")
    assert r.status_code == 401


def test_each_document_and_check_is_answered_from_the_latest_visit(env, client):
    cid = _apply(client)
    _return_visit(client, cid)
    assert sign_in_officer(client).status_code == 303
    r = client.get(f"/v2/engine/cases/{cid}/verify-documents")
    assert r.status_code == 200, r.text[:300]
    body = r.json()
    assert body["case_id"] == cid and body["visit"] == 2
    assert body["documents"], "the latest visit's documents are listed"
    for d in body["documents"]:
        assert set(d) == {"file", "requirement", "status", "reason", "checks"}
        assert d["status"] in ("present", "problem", "missing", "not_on_checklist")
        for c in d["checks"]:
            assert c["result"] == "flagged"
            assert any(str(ev).split("#")[0] == d["file"] for ev in c["evidence"]), "a flag cites its document"
    for c in body["checks"]:
        assert c["result"] in RESULTS and c["check"] and c["clause"]
        if c["result"] == "flagged":
            assert c["evidence"], "a flagged check always cites its evidence"
    counts = body["counts"]
    assert counts == {k: sum(1 for c in body["checks"] if c["result"] == k) for k in RESULTS}


def test_the_read_holds_no_image_no_text_and_no_verdict(env, client):
    cid = _apply(client)
    _return_visit(client, cid)
    sign_in_officer(client)
    body = client.get(f"/v2/engine/cases/{cid}/verify-documents").json()
    keys = set()

    def walk(x):
        if isinstance(x, dict):
            keys.update(x.keys())
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    walk(body)
    assert not (keys & FORBIDDEN_KEYS), keys & FORBIDDEN_KEYS
    assert "passed" in body["attribution"] or "attach" in body["attribution"]


def test_each_read_is_on_the_case_timeline_with_who_asked(env, client):
    cid = _apply(client)
    _return_visit(client, cid)
    sign_in_officer(client)
    client.get(f"/v2/engine/cases/{cid}/verify-documents")
    reads = [e for e in _engine().events(cid) if e.kind == "lookup" and e.source == "lookup.officer_document_checks"]
    assert len(reads) == 1
    assert reads[0].payload["requested_by"] == OFFICER_USER
    assert reads[0].payload["data_source"] == "case timeline"


def test_the_read_changes_nothing_on_the_case(env, client):
    cid = _apply(client)
    _return_visit(client, cid)
    before = _engine().get(cid)
    sign_in_officer(client)
    client.get(f"/v2/engine/cases/{cid}/verify-documents")
    after = _engine().get(cid)
    assert before.status == after.status and before.officer_decision == after.officer_decision == "pending"
    assert before.visits[-1].loan_file_sha256 == after.visits[-1].loan_file_sha256


def test_the_route_is_listed_as_officer_only_in_the_gate():
    import gate
    assert gate.needs_officer("GET", "/v2/engine/cases/C07-abcd1234/verify-documents")


def test_a_document_with_instructions_gets_its_flag_on_its_own_row(env, client):
    """C21 carries a note to the bank on its clearance: the check flags that file, and the document row
    says so. The text is reported as a flag, never followed (Hard rule 4)."""
    r = client.post("/v2/engine/cases", json={"sample_case": "C21"})
    assert r.status_code == 201
    cid = r.json()["engine_case_id"]
    sign_in_officer(client)
    body = client.get(f"/v2/engine/cases/{cid}/verify-documents").json()
    flagged = [d for d in body["documents"] if d["checks"]]
    assert [d["file"] for d in flagged] == ["04_barangay_clearance.png"]
    check = flagged[0]["checks"][0]
    assert check["check"] == "document_instructions" and check["result"] == "flagged"
    assert check["evidence"] == ["04_barangay_clearance.png#instruction_like_text"]
    assert body["status"] == "flagged"
