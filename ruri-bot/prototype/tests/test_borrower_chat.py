"""Chat plan v1 (docs/plans/2026-12-02-borrower-chat-voice): the Borrower view is one chat.

B1 one chat with a pinned summary; B2 photos from the chat through the same route and the same
synthetic acknowledgement; B3 tap replies; B4/B5 Listen reads aloud on the phone only, and hides
when the phone has no voice for the language; B10 supervised-autonomy parts still on the page.
The page is checked as served; reading aloud itself was checked in a browser (it needs a phone's voices).
"""
import re


def _page(client):
    r = client.get("/borrower")
    assert r.status_code == 200
    return r.text


def test_b1_one_chat_with_the_summary_pinned_and_no_separate_cards(client):
    page = _page(client)
    for marker in ('id="statusCard"', 'class="summary status"', 'id="sumToggle"', 'aria-controls="sumList"',
                   'id="checklist"', 'id="chat"', 'id="replyBox"'):
        assert marker in page, marker
    case_box = page[page.index('id="caseBox"'):page.index('<details class="presenter"')]
    assert case_box.count('<section class="card') == 1  # the chat is the only card; the old papers and photo cards are gone


def test_b2_photos_go_from_the_chat_through_the_same_route_with_the_same_acknowledgement(client):
    page = _page(client)
    composer = page[page.index('id="replyBox"'):]
    for marker in ('id="visitFiles"', 'id="attachBtn"', 'for="visitFiles"', 'id="visitAck"', "synthetic test documents only",
                   "Anthropic's Claude API", 'id="sendVisit"'):
        assert marker in composer, marker
    assert "/documents" in page and "addAck(fd, $('visitAck'))" in page


def test_b3_tap_replies_come_before_the_text_box(client):
    page = _page(client)
    assert page.index('id="replySamples"') < page.index('id="replyText"')


def test_b4_b5_listen_uses_only_voices_on_the_phone_and_hides_without_one(client):
    page = _page(client)
    assert "speechSynthesis" in page and "v.localService" in page          # on-phone voices only: nothing sent to be spoken
    assert re.search(r"btn\.hidden = !v;", page)                           # no voice for the language: no button
    assert "getUserMedia" not in page  # the page never records raw audio; talk-to-reply (v2) is tested in test_voice_and_translation.py
    for lang in ("en: ['en']", "tl: ['fil', 'tl']", "ceb: ['ceb']", "ilo: ['ilo']", "hil: ['hil']"):
        assert lang in page, lang
    for word in ("listen: 'Listen'", "listen: 'Pakinggan'", "listen: 'Paminawa'"):
        assert word in page, word


def test_b10_supervised_autonomy_parts_stay_on_the_chat_page(client):
    page = _page(client)
    for marker in ('id="stopMessages"', 'data-t="hoursNote"', "phoneNote(", "follow_ups"):
        assert marker in page, marker


def test_the_chat_opens_with_one_tap_to_apply_and_the_borrower_picker_is_for_the_presenter(client):
    page = _page(client)
    start = page[page.index('id="empty"'):page.index('id="caseBox"')]
    assert 'id="startApply"' in start and 'id="startChat"' in start and 'id="applyText"' in start
    for gone in ('id="applyLangs"', 'data-t="step1"', 'id="applyWho"'):   # no form, no list of borrowers
        assert gone not in start, gone
    presenter = page[page.index('<details class="presenter"'):]
    assert 'id="applyWho"' in presenter and "Synthetic borrowers only" in presenter
    for words in ("startApplyBtn: 'I want to apply for a farm loan'", "startApplyBtn: 'Gusto kong mag-apply ng pautang pansakahan'",
                  "startApplyBtn: 'Gusto ko mo-apply og pautang sa uma'"):
        assert words in page, words


def test_starting_with_the_tap_logs_the_borrowers_words_as_written(client, monkeypatch, tmp_path):
    import app
    monkeypatch.setenv("DEMO_OFFLINE", "1")
    monkeypatch.setenv("CASE_STORE_DIR", str(tmp_path))
    monkeypatch.delattr(app._engine, "inst", raising=False)
    words = "Magandang araw po. Gusto ko pong mag-apply ng pautang pansakahan."
    r = client.post("/v2/engine/cases", json={"sample_case": "C07", "application_text": words, "channel": "chat"})
    assert r.status_code == 201 and r.json()["application"]["text"] == words
    monkeypatch.delattr(app._engine, "inst", raising=False)


def test_the_presenter_can_check_what_this_phone_supports_without_recording(client):
    page = _page(client)
    box = page[page.index('<details class="presenter"'):]
    assert 'id="phoneCheckBtn"' in box and "Nothing is recorded and nothing is sent." in box
    check = page[page.index("$('phoneCheckBtn').onclick"):page.index("// a follow-up that left the app")]
    assert "SR.available" in check and "localService" in check
    assert ".start(" not in check and "getUserMedia" not in check   # it reads capabilities, never listens


# ---------- step by step: the chat asks for the borrower's details one question at a time ----------

DETAILS = {"full_name": "Maria Santos", "mobile": "0917 123 4567", "crop": "rice",
           "loan_amount": 25000, "place": "Brgy. San Isidro, Cabanatuan"}


def _fresh_engine(monkeypatch, tmp_path):
    import app
    monkeypatch.setenv("DEMO_OFFLINE", "1")
    monkeypatch.setenv("CASE_STORE_DIR", str(tmp_path))
    monkeypatch.delattr(app._engine, "inst", raising=False)


def test_the_chat_asks_each_detail_in_turn_and_waits_for_the_borrower_to_confirm(client):
    page = _page(client)
    for marker in ("const QUESTIONS", "'full_name'", "'mobile'", "'crop'", "'loan_amount'", "'place'",
                   "t('confirmYes')", "t('confirmEdit')", "details, channel: 'chat'"):
        assert marker in page, marker
    for lang in ("askName: 'Thank you!", "askName: 'Salamat po!", "askName: 'Salamat! Una"):
        assert lang in page, lang
    # nothing is sent while questions are asked: only the confirm button calls startApplication
    assert page.count("startApplication(") == 2  # its definition and the "Yes" button


def test_confirmed_details_are_stored_with_the_mobile_masked_and_the_name_checked(client, monkeypatch, tmp_path):
    import app
    _fresh_engine(monkeypatch, tmp_path)
    r = client.post("/v2/engine/cases", json={"sample_case": "C07", "application_text": "I want to apply.",
                                              "details": DETAILS, "channel": "chat"})
    assert r.status_code == 201, r.text
    a = r.json()["application"]
    assert a["details"]["mobile"] == "XXXXXXX4567"            # Hard rule 9
    assert a["details"]["loan_amount"] == 25000 and a["details"]["crop"] == "rice"
    assert a["checks"]["name_matches_record"] is False         # C07's record holds another synthetic name
    assert "0917123" not in r.text.replace(" ", "")
    monkeypatch.delattr(app._engine, "inst", raising=False)


def test_the_name_check_matches_the_record_ignoring_case_and_spacing(client, monkeypatch, tmp_path):
    import app
    _fresh_engine(monkeypatch, tmp_path)
    who = client.get("/v2/cases").json()["cases"]
    c07 = next(c for c in who if c["case_id"] == "C07")
    r = client.post("/v2/engine/cases", json={"sample_case": "C07", "application_text": "Apply",
                                              "details": {**DETAILS, "full_name": "  " + c07["applicant"].upper() + " "}})
    assert r.status_code == 201 and r.json()["application"]["checks"]["name_matches_record"] is True
    monkeypatch.delattr(app._engine, "inst", raising=False)


def test_bad_details_are_refused_and_open_no_case(client, monkeypatch, tmp_path):
    import app
    _fresh_engine(monkeypatch, tmp_path)
    for bad in ({**DETAILS, "mobile": "12345"}, {**DETAILS, "loan_amount": 0}, {**DETAILS, "crop": " "}):
        r = client.post("/v2/engine/cases", json={"sample_case": "C07", "application_text": "Apply", "details": bad})
        assert r.status_code in (400, 422), (bad, r.status_code)
    r = client.post("/v2/engine/cases", json={"sample_case": "C07", "details": DETAILS})  # details need the message
    assert r.status_code in (400, 422)
    monkeypatch.delattr(app._engine, "inst", raising=False)


def test_a_retry_with_the_same_details_gets_the_same_case_and_different_details_conflict(client, monkeypatch, tmp_path):
    import app
    _fresh_engine(monkeypatch, tmp_path)
    body = {"sample_case": "C07", "application_text": "Apply", "details": DETAILS, "retry_key": "retry-key-1234"}
    a = client.post("/v2/engine/cases", json=body)
    b = client.post("/v2/engine/cases", json=body)
    assert a.status_code == 201 and b.status_code == 201 and a.json()["engine_case_id"] == b.json()["engine_case_id"]
    c = client.post("/v2/engine/cases", json={**body, "details": {**DETAILS, "loan_amount": 30000}})
    assert c.status_code == 409
    monkeypatch.delattr(app._engine, "inst", raising=False)


def test_the_timeline_refuses_details_that_were_not_checked():
    import case_engine
    import pytest
    guard = case_engine.CaseEngine._guard
    payload = {"text": "Apply", "channel": "chat", "language": "en", "details": {**DETAILS, "loan_amount": 25000}}
    with pytest.raises(case_engine.DecisionGuardError):  # an unmasked mobile number never reaches the log
        guard(None, "application_received", payload, [], "borrower")
