"""Eval case 34: officer notices print the Case ID exactly, so `Review <Case ID>` works (ADR 0007,
ADR 0009; CLAUDE.md Hard rules 5, 8, 9).

A Case ID is a record ID, like CIF-10001 or APP-2026-0014, not an account or ID number. The masking
rule (masking.mask_numbers) hides any run of 9 or more digits, and a hex ID can hold one (C10-ra998719191ef
was printed as C10-raXXXXX9191ef). So the notice masks only the borrower's own free text (name, the
outstanding items) and the Case ID passes through unchanged. Account and ID numbers in the
applicant's name are still masked, and the send guard and the timeline guard still refuse any other
unmasked number.

Telegram is faked: nothing leaves the machine. Synthetic data only.
"""
import re

import pytest

import app
import case_engine
import notify

TOKEN = "123456:TEST-not-a-real-token"
CHAT = "111111111"
HEX_RUN = re.compile(r"\d{9}")


class FakeTelegram:
    def __init__(self):
        self.calls = []

    def __call__(self, url, payload, timeout):
        self.calls.append(payload)
        return 200, {"ok": True, "result": {"message_id": len(self.calls)}}


def _case_id_with_a_nine_digit_run():
    """A real retry key whose Case ID carries 9 digits in a row (the ID is derived from the key)."""
    import hashlib
    for i in range(20000):
        key = f"notice-key-{i:05d}"
        cid = f"C10-r{hashlib.sha256(key.encode()).hexdigest()[:12]}"
        if HEX_RUN.search(cid):
            return key, cid
    raise AssertionError("no key found")


@pytest.fixture
def notices(monkeypatch, tmp_path):
    monkeypatch.setenv("DEMO_OFFLINE", "1")
    monkeypatch.setenv("CASE_STORE_DIR", str(tmp_path / "cases"))
    monkeypatch.setenv("TELEGRAM_NOTIFY_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_NOTIFY_CHAT_IDS", CHAT)
    monkeypatch.setenv("RURIBOT_PUBLIC_URL", "http://127.0.0.1:8011")
    monkeypatch.delattr(app._engine, "inst", raising=False)
    fake = FakeTelegram()
    monkeypatch.setattr(notify, "_post", fake)
    yield fake
    monkeypatch.delattr(app._engine, "inst", raising=False)


def test_the_application_notice_prints_the_case_id_exactly():
    cid = "C10-ra998719191ef"
    text = notify.new_application_text(cid, "Danilo F. Castillo", "agri_production_loan", "incomplete",
                                       ["barangay_clearance"], "http://127.0.0.1:8011")
    assert f"Case: {cid}" in text
    assert "X" not in text.split("Case:")[1].split("\n")[0]


def test_the_documents_notice_prints_the_case_id_and_the_review_command_exactly():
    cid = "C10-ra998719191ef"
    text = notify.documents_received_text(cid, 2, 2, 1, ["proof of income"], "http://127.0.0.1:8011")
    assert f"Case: {cid}" in text
    assert f"send Hermes: Review {cid}" in text


def test_an_account_number_in_the_applicants_name_is_still_masked():
    text = notify.new_application_text("C10-ra998719191ef", "Ana 1234-5678-9012", "agri_production_loan",
                                       "incomplete", [], "")
    assert "1234-5678-9012" not in text
    assert "XXXX-XXXX-9012" in text


def test_the_send_guard_still_refuses_an_unmasked_number_outside_the_case_id():
    n = notify.Notifier("123456:TEST", (111111111,), "https://api.telegram.org", "")
    sent = n.send("Case C10-ra998719191ef. Account 1234567890123")
    assert sent.delivered == 0 and "unmasked" in (sent.error or "")


def test_the_send_guard_accepts_the_case_id_it_is_told_is_a_record_id(notices):
    n = notify.Notifier.from_env()
    cid = "C10-ra998719191ef"
    sent = n.send(f"Case: {cid}\nRuriBot checks the documents. The loan officer decides.", record_ids=(cid,))
    assert sent.delivered == 1 and sent.error is None
    assert cid in notices.calls[0]["text"]


def test_a_real_application_whose_case_id_holds_nine_digits_is_noticed_and_recorded(client, notices):
    key, cid = _case_id_with_a_nine_digit_run()
    r = client.post("/v2/engine/cases", json={"sample_case": "C10", "retry_key": key,
                                              "application_text": "Good day. I want to apply for a farm loan.",
                                              "channel": "chat"})
    assert r.status_code == 201, r.text
    assert r.json()["engine_case_id"] == cid
    sent = [e for e in app._engine()[0].events(cid) if e.kind == "officer_notified"]
    assert len(sent) == 1, "the notice must be recorded, not refused by the timeline guard"
    assert sent[0].payload["delivered"] == 1 and sent[0].payload["error"] is None
    assert f"Case: {cid}" in sent[0].payload["text"]
    assert f"Case: {cid}" in notices.calls[0]["text"]
