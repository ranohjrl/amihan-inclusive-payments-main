"""Eval case 35: the local attachment store (ADR 0010; CLAUDE.md Hard rules 8, 9, 10).

With ATTACHMENT_STORE=local, a borrower's uploaded paper is kept in the Case's own folder under its
SHA-256, and an officer can open it. Off by default, nothing is kept (eval cases 30 and 33 hold).

1. Off by default: an upload leaves no attachments folder.
2. On: the upload is kept under the SHA-256 the timeline records, byte for byte.
3. A return visit's uploads are kept too.
4. An officer reads a kept paper; the read is logged as attachment_viewed (who and which hash, no bytes).
5. Anonymous reads are refused (401). An unknown hash is 404.
6. A file changed on disk is refused (409), never served as a different paper.
7. Kept papers go with their Case when retention purges it.
8. The timeline never holds the bytes, switched on or not.

Telegram is not involved. Synthetic data only: the sample images in samples_20.
"""
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import app
import case_store
from conftest import officer_env, sign_in_officer

SAMPLES = Path(__file__).resolve().parents[1] / "samples_20"
PAPER = SAMPLES / "C01" / "01_national_id.png"
PAPER2 = SAMPLES / "C10" / "04_barangay_clearance.png"
APPLY = "Good day. I want to apply for a farm loan."


@pytest.fixture
def env(monkeypatch, tmp_path, client):
    monkeypatch.setenv("DEMO_OFFLINE", "1")
    monkeypatch.setenv("CASE_STORE_DIR", str(tmp_path / "cases"))
    officer_env(monkeypatch, tmp_path)
    monkeypatch.delattr(app._engine, "inst", raising=False)
    yield tmp_path / "cases"
    monkeypatch.delattr(app._engine, "inst", raising=False)


def _switch_on(monkeypatch):
    monkeypatch.setenv("ATTACHMENT_STORE", "local")


def _apply_with(client, data: bytes, name="01_national_id.png", sample="C01"):
    body = json.dumps({"sample_case": sample, "application_text": APPLY, "channel": "chat",
                       "details": {"full_name": "Ana L. Santos", "mobile": "0917 000 0001", "crop": "Rice",
                                   "loan_amount": 30000, "place": "Brgy. San Isidro, Tarlac"}})
    import io
    return client.post("/v2/engine/cases", data={"application": body, "synthetic_ack": "1"},
                       files=[("files", (name, io.BytesIO(data), "image/png"))])


def _events(cid, kind):
    return [e for e in app._engine()[0].events(cid) if e.kind == kind]


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_off_by_default_nothing_is_kept(client, env):
    r = _apply_with(client, PAPER.read_bytes())
    assert r.status_code == 201, r.text
    cid = r.json()["engine_case_id"]
    assert not (env / cid / "attachments").exists()


def test_switched_on_the_upload_is_kept_under_the_hash_the_timeline_records(client, env, monkeypatch):
    _switch_on(monkeypatch)
    data = PAPER.read_bytes()
    cid = _apply_with(client, data).json()["engine_case_id"]
    kept = env / cid / "attachments" / _sha(data)
    assert kept.is_file() and kept.read_bytes() == data
    sub = _events(cid, "documents_submitted")[0]
    assert _sha(data) in [f["sha256"] for f in sub.payload["files"]]


def test_a_return_visit_upload_is_kept_too(client, env, monkeypatch):
    _switch_on(monkeypatch)
    cid = _apply_with(client, PAPER.read_bytes()).json()["engine_case_id"]
    data2 = PAPER2.read_bytes()
    import io
    r = client.post(f"/v2/engine/cases/{cid}/documents",
                    data={"synthetic_ack": "1"}, files=[("files", ("04_barangay_clearance.png", io.BytesIO(data2), "image/png"))])
    assert r.status_code == 200, r.text[:300]
    assert (env / cid / "attachments" / _sha(data2)).read_bytes() == data2


def test_an_officer_reads_a_kept_paper_and_the_read_is_logged_without_the_bytes(client, env, monkeypatch):
    _switch_on(monkeypatch)
    data = PAPER.read_bytes()
    cid = _apply_with(client, data).json()["engine_case_id"]
    assert sign_in_officer(client).status_code == 303
    r = client.get(f"/v2/engine/cases/{cid}/attachments/{_sha(data)}")
    assert r.status_code == 200 and r.content == data
    assert r.headers["content-type"].startswith("image/png")
    seen = _events(cid, "attachment_viewed")
    assert len(seen) == 1
    assert seen[0].payload == {"officer": "test.officer", "attachment_sha256": _sha(data)}
    assert seen[0].actor == "officer"


def test_an_anonymous_read_is_refused(client, env, monkeypatch):
    _switch_on(monkeypatch)
    data = PAPER.read_bytes()
    cid = _apply_with(client, data).json()["engine_case_id"]
    r = client.get(f"/v2/engine/cases/{cid}/attachments/{_sha(data)}")
    assert r.status_code == 401
    assert r.content != data


def test_an_unknown_hash_is_404_and_a_bad_hash_is_refused(client, env, monkeypatch):
    _switch_on(monkeypatch)
    cid = _apply_with(client, PAPER.read_bytes()).json()["engine_case_id"]
    sign_in_officer(client)
    assert client.get(f"/v2/engine/cases/{cid}/attachments/{'0' * 64}").status_code == 404
    assert client.get(f"/v2/engine/cases/{cid}/attachments/..%2Fevents.jsonl").status_code in (404, 422)


def test_a_file_changed_on_disk_is_refused_not_served(client, env, monkeypatch):
    _switch_on(monkeypatch)
    data = PAPER.read_bytes()
    cid = _apply_with(client, data).json()["engine_case_id"]
    (env / cid / "attachments" / _sha(data)).write_bytes(b"not the same paper")
    sign_in_officer(client)
    r = client.get(f"/v2/engine/cases/{cid}/attachments/{_sha(data)}")
    assert r.status_code == 409
    assert b"not the same paper" not in r.content
    assert _events(cid, "attachment_viewed") == []


def test_kept_papers_go_with_their_case_when_retention_purges_it(client, env, monkeypatch):
    _switch_on(monkeypatch)
    old = _apply_with(client, PAPER.read_bytes()).json()["engine_case_id"]
    assert (env / old / "attachments").is_dir()
    monkeypatch.setattr(case_store, "retention_cutoff",
                        lambda now=None: datetime.now(timezone.utc) + timedelta(minutes=1))
    _apply_with(client, PAPER2.read_bytes(), name="04_barangay_clearance.png", sample="C10")
    assert not (env / old).exists()


def test_the_timeline_never_holds_the_bytes_switched_on_or_off(client, env, monkeypatch):
    data = PAPER.read_bytes()
    cid_off = _apply_with(client, data).json()["engine_case_id"]
    _switch_on(monkeypatch)
    cid_on = _apply_with(client, data).json()["engine_case_id"]
    probe = data[200:264]  # a slice of the image, not its name
    for cid in (cid_off, cid_on):
        assert probe not in (env / cid / "events.jsonl").read_bytes()


def test_the_officer_sees_which_papers_are_kept_and_the_borrower_does_not(client, env, monkeypatch):
    _switch_on(monkeypatch)
    data = PAPER.read_bytes()
    cid = _apply_with(client, data).json()["engine_case_id"]
    anon = client.get(f"/v2/engine/cases/{cid}").json()
    assert anon.get("attachments") in (None, {})
    sign_in_officer(client)
    seen = client.get(f"/v2/engine/cases/{cid}").json()
    assert seen["attachments"] == {"visit1_01_01_national_id.png": _sha(data)}
    assert _events(cid, "attachment_viewed") == []  # listing the papers reads none of them
