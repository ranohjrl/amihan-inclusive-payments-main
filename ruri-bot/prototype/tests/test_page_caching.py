"""The screens always show the latest version after an update (no stale cached page).

The officer screen, the Borrower view, the sign-in page and their static scripts and styles are
sent with Cache-Control: no-cache, so a browser checks for a newer copy each time. A response that
already sets its own caching rule (a document image) keeps it.
"""
import pytest

import app
from conftest import officer_env, sign_in_officer


@pytest.fixture
def signed_in(monkeypatch, tmp_path, client):
    monkeypatch.setenv("DEMO_OFFLINE", "1")
    monkeypatch.setenv("CASE_STORE_DIR", str(tmp_path / "cases"))
    officer_env(monkeypatch, tmp_path)
    monkeypatch.delattr(app._engine, "inst", raising=False)
    assert sign_in_officer(client).status_code == 303
    yield client
    monkeypatch.delattr(app._engine, "inst", raising=False)


@pytest.mark.parametrize("path", ["/borrower", "/login", "/static/ruri.js", "/static/ruri.css",
                                  "/static/borrower.html"])
def test_open_pages_and_assets_are_revalidated(path, client, monkeypatch, tmp_path):
    officer_env(monkeypatch, tmp_path)
    r = client.get(path)
    assert r.status_code == 200, path
    assert r.headers.get("cache-control") == "no-cache"


@pytest.mark.parametrize("path", ["/", "/static/officer.html"])
def test_officer_pages_are_revalidated(path, signed_in):
    r = signed_in.get(path)
    assert r.status_code == 200, path
    assert r.headers.get("cache-control") == "no-cache"


def test_an_unchanged_asset_answers_304(client, monkeypatch, tmp_path):
    officer_env(monkeypatch, tmp_path)
    first = client.get("/static/ruri.js")
    etag = first.headers.get("etag")
    assert etag
    again = client.get("/static/ruri.js", headers={"If-None-Match": etag})
    assert again.status_code == 304


def test_api_answers_are_not_touched(client):
    r = client.get("/healthz")
    assert r.headers.get("cache-control") != "no-cache"
