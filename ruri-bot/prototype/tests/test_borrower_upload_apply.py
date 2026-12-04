"""Eval case 33: the borrower attaches their own papers when they apply in chat, instead of the
sample borrower's documents being attached for them.

POST /v2/engine/cases still takes its JSON body unchanged (the officer screen and the 6-document
demo keep the sample documents). Sent as multipart, with the same JSON in an `application` field,
the synthetic acknowledgement and `files`, visit 1 reads only the uploaded files: the gap list,
the checklist and the loan file come from what the borrower sent (Hard rules 1, 5). The bytes live
only for the request (Hard rule 10), every upload carries the acknowledgement, and a retry with the
same key gets the same Case back (CLAUDE.md "No duplicates"). Synthetic data only.
"""
import io
import json
from pathlib import Path

import pytest

import app

SAMPLES = Path(__file__).resolve().parents[1] / "samples_20"
DETAILS = {"full_name": "Ana L. Santos", "mobile": "0917 000 0001", "crop": "Rice", "loan_amount": 30000,
           "place": "Brgy. San Isidro, Tarlac"}


@pytest.fixture
def engine_env(monkeypatch, tmp_path, client):
    monkeypatch.setenv("DEMO_OFFLINE", "1")
    monkeypatch.setenv("CASE_STORE_DIR", str(tmp_path / "cases"))
    monkeypatch.delattr(app._engine, "inst", raising=False)
    yield tmp_path / "cases"
    monkeypatch.delattr(app._engine, "inst", raising=False)


def _application(**over):
    body = {"sample_case": "C01", "application_text": "Good day. I want to apply for a farm loan.",
            "details": DETAILS, "channel": "chat"}
    body.update(over)
    return json.dumps(body)


def _files(case, names):
    return [("files", (n, io.BytesIO((SAMPLES / case / n).read_bytes()), "image/png")) for n in names]


def _apply(client, names, case="C01", ack="1", **over):
    data = {"application": _application(sample_case=case, **over)}
    if ack is not None:
        data["synthetic_ack"] = ack
    return client.post("/v2/engine/cases", data=data, files=_files(case, names))


def _events(cid, kind):
    return [e for e in app._engine()[0].events(cid) if e.kind == kind]


def test_visit_one_reads_only_the_papers_the_borrower_attached(client, engine_env):
    sent = ["01_national_id.png", "03_rsbsa_certificate.png"]
    r = _apply(client, sent)
    assert r.status_code == 201, r.text
    j = r.json()
    cid = j["engine_case_id"]
    # named for the visit, as return-visit uploads are: visit1_01_01_national_id.png
    assert [f.split("_", 2)[-1] for f in j["rounds"][0]["new_files"]] == sent
    subs = _events(cid, "documents_submitted")
    assert len(subs) == 1 and subs[0].visit == 1 and subs[0].actor == "borrower"
    assert len(subs[0].payload["files"]) == 2
    # C01's own sample set is complete; with two papers the file is not, and the gap list says so
    assert j["status"] != "ready_for_review" and j["open_needs"]
    assert len(_events(cid, "extraction")) == 2


def test_all_six_papers_attached_reads_like_the_sample_set(client, engine_env):
    names = sorted(p.name for p in (SAMPLES / "C01").glob("*.png"))
    j = _apply(client, names).json()
    assert j["status"] == "ready_for_review"


def test_an_upload_needs_the_synthetic_acknowledgement_and_opens_nothing_without_it(client, engine_env):
    r = _apply(client, ["01_national_id.png"], ack=None)
    assert r.status_code == 400
    assert not (engine_env.exists() and any(engine_env.glob("C01-*")))


def test_multipart_without_files_is_refused(client, engine_env):
    # multipart, but nothing under `files`
    r = client.post("/v2/engine/cases", data={"application": _application(), "synthetic_ack": "1"},
                    files=[("note", ("note.txt", io.BytesIO(b"x"), "text/plain"))])
    assert r.status_code == 400
    assert "document" in r.json()["detail"].lower()


def test_a_bad_application_field_is_a_validation_error(client, engine_env):
    r = client.post("/v2/engine/cases", data={"application": "{not json", "synthetic_ack": "1"},
                    files=_files("C01", ["01_national_id.png"]))
    assert r.status_code == 422
    r = client.post("/v2/engine/cases", data={"application": json.dumps({"language": "en"}), "synthetic_ack": "1"},
                    files=_files("C01", ["01_national_id.png"]))
    assert r.status_code == 422


def test_the_json_body_still_attaches_the_sample_documents(client, engine_env):
    r = client.post("/v2/engine/cases", json={"sample_case": "C01"})
    assert r.status_code == 201
    j = r.json()
    assert len(j["rounds"][0]["files"]) == 6 and j["status"] == "ready_for_review"


def test_a_retry_with_the_same_key_gets_the_same_case(client, engine_env):
    names = ["01_national_id.png"]
    a = _apply(client, names, retry_key="upload-retry-0001").json()["engine_case_id"]
    b = _apply(client, names, retry_key="upload-retry-0001").json()["engine_case_id"]
    assert a == b
    assert len(_events(a, "documents_submitted")) == 1


def test_document_bytes_are_not_kept_in_the_case_store(client, engine_env):
    cid = _apply(client, ["01_national_id.png"]).json()["engine_case_id"]
    data = (SAMPLES / "C01" / "01_national_id.png").read_bytes()
    for p in engine_env.rglob("*"):
        if p.is_file():
            assert data[:64] not in p.read_bytes(), p
    assert cid


def test_the_borrower_page_asks_for_photos_before_sending_and_sends_them_with_the_answers(client):
    page = client.get("/borrower").text
    start = page[page.index('id="empty"'):page.index('id="caseBox"')]
    for marker in ('id="applyFiles"', 'for="applyFiles"', 'id="applyAck"', "synthetic test documents only",
                   'id="applyNext"'):
        assert marker in start, marker
    assert "fd.append('application'" in page and "addAck(fd, $('applyAck'))" in page
    # the photo step comes after the last question: nothing may read a question past the end (found in a browser run)
    assert "!answered && QUESTIONS[intake.step].k" in page
    for word in ("askPapers:", "lblPapers:"):
        assert page.count(word) >= 3, word  # English, Tagalog, Cebuano
