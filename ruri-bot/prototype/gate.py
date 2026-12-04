"""Loan officer sign-in (ADR 0003, which replaces the shared password of ADR 0002).

Officer screens and officer-only routes need a signed-in officer account (officers.py). The
simulated Borrower view and the borrower's own routes stay open: they hold only synthetic data.

Session: a signed, HTTP-only, same-site cookie valid for one working day. The token carries the
username and expiry, signed with SESSION_SECRET. Every request re-checks that the account still
exists and is not disabled, so disabling an officer ends their session at once.

SESSION_SECRET: a random 32+ byte secret set in the environment. On Vercel it is required: without
it, officer routes fail closed. Locally, a random one is made per process (sessions end on restart).
Rotating SESSION_SECRET signs every officer out.
"""
import base64
import logging
import hashlib
import hmac
import os
import re
import secrets
import time

from fastapi import APIRouter, Form, HTTPException
from pydantic import BaseModel, ConfigDict
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse

import officers

COOKIE = "ruri_officer"
SESSION_SECONDS = 10 * 3600  # one working day
OPEN_PATHS = {"/login", "/healthz", "/logout", "/borrower", "/status"}
# Static files a borrower or the sign-in page needs. Any other static file is officer-only.
OPEN_STATIC = {"/static/ruri.css", "/static/ruri.js", "/static/borrower.html",
               # the Borrower view's Higala look: its stylesheet and self-hosted fonts
               "/static/higala-base.css", "/static/higala.css",
               *(f"/static/fonts/{name}.woff2" for name in (
                   "poppins-600-latin", "poppins-600-latin-ext", "poppins-700-latin", "poppins-700-latin-ext",
                   "hanken-grotesk-latin", "hanken-grotesk-latin-ext"))}
OFFICER_PAGES = {"/", "/static/officer.html"}
# Officer-only API: the queue, all-Case metrics and policy routes, and per-Case officer actions.
# A Case's own read and the borrower's create, upload and reply routes stay open.
OFFICER_CASE_RE = re.compile(r"/v2/engine/cases/[^/]+/(officer-view|officer-decision|metrics|events|policy-search"
                             r"|messages/[^/]+/(send|cancel|review)|replies/[^/]+/translate|core/(customer|loans|deposits)|verify-documents"
                             r"|proposals|proposals/[^/]+|proposals/[^/]+/(approve|reject)|document-images/[^/]+|attachments/[^/]+)")

router = APIRouter()
log = logging.getLogger("gate")
_LOCAL_SECRET = secrets.token_urlsafe(32)  # used only off Vercel, when SESSION_SECRET is not set


def needs_officer(method: str, path: str) -> bool:
    if path in OFFICER_PAGES or path in ("/v2/queue", "/v2/chaser-list")             or path.startswith(("/v2/metrics", "/v2/policy/", "/v2/autonomy", "/v2/officer/")):
        return True
    if method == "GET" and path == "/v2/engine/cases":
        return True
    if OFFICER_CASE_RE.fullmatch(path):
        return True
    return path.startswith("/static/") and path not in OPEN_STATIC


def _session_key() -> bytes | None:
    secret = os.environ.get("SESSION_SECRET", "")
    if secret:
        return hashlib.sha256(b"ruri-officer-session-v1\0" + secret.encode()).digest()
    if os.environ.get("VERCEL_ENV"):
        return None  # fail closed: no session can be made or checked without the secret
    return hashlib.sha256(b"ruri-officer-session-v1\0" + _LOCAL_SECRET.encode()).digest()


def _sign(key: bytes, payload: str) -> str:
    return hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()


def make_token(username: str, now: float | None = None) -> str | None:
    key = _session_key()
    if key is None:
        return None
    expires = int(now if now is not None else time.time()) + SESSION_SECONDS
    payload = f"{username}|{expires}"
    return base64.urlsafe_b64encode(payload.encode()).decode() + "." + _sign(key, payload)


def officer_for_token(token: str | None, now: float | None = None) -> str | None:
    """The signed-in officer's username, or None when the session is missing, forged, expired,
    or the account is gone or disabled."""
    key = _session_key()
    if key is None or not token or "." not in token:
        return None
    encoded, _, sig = token.rpartition(".")
    try:
        payload = base64.urlsafe_b64decode(encoded.encode()).decode()
    except (ValueError, UnicodeDecodeError):
        return None
    username, _, expires = payload.rpartition("|")
    if not username or not expires.isdigit() or not hmac.compare_digest(sig, _sign(key, payload)):
        return None
    if int(expires) <= (now if now is not None else time.time()):
        return None
    store = officers.from_env()
    account = store.get(username) if store else None
    if account is None or account.disabled:
        return None
    return username


def _secure(request: Request) -> bool:
    return (request.url.scheme == "https" or bool(os.environ.get("VERCEL_ENV"))
            or request.headers.get("x-forwarded-proto") == "https")


WRONG = "The username or password is not right. Check with the demo team and try again."
UNAVAILABLE = "Officer sign-in is not set up on this server (no account store or SESSION_SECRET)."

# Styled by the shared stylesheet (DESIGN.md), the one static file open before sign-in. Only
# what is particular to this page is inline.
PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sign in · RuriBot officer</title>
<link rel="stylesheet" href="/static/ruri.css">
<style>
main.signin{max-width:26rem;margin-top:8vh}
main.signin form{background:var(--paper);border-radius:var(--r-lg);box-shadow:var(--shadow);padding:22px 24px}
main.signin button{width:100%;justify-content:center;margin-top:14px}
main.signin .err{border:1px solid var(--red-ink);border-radius:var(--r-sm);background:var(--red-wash);padding:12px 16px;margin:0 0 20px}
</style></head><body>
<header class="band"><div class="in"><span class="mark">RuriBot</span></div></header>
<main class="signin">
<h1>Loan officer sign in</h1>
<p class="lede">Synthetic data only. Sign in with your officer account. The Borrower view needs no sign in.</p>
{message}
<form method="post" action="/login">
<label for="username">Username</label>
<input id="username" name="username" type="text" autocomplete="username" autocapitalize="none" spellcheck="false" required autofocus>
<label for="password">Password</label>
<input id="password" name="password" type="password" autocomplete="current-password" required>
<button type="submit">Sign in</button>
</form></main></body></html>"""


def page(message: str = "", status: int = 200) -> HTMLResponse:
    msg = f'<p class="err" role="alert">{message}</p>' if message else ""
    return HTMLResponse(PAGE.replace("{message}", msg), status_code=status)


@router.get("/healthz")
def healthz():
    return {"ok": True}


@router.get("/login")
def login_page():
    return page()


@router.post("/login")
def login(request: Request, username: str = Form(""), password: str = Form("")):
    store = officers.from_env()
    if store is None or _session_key() is None:
        return page(UNAVAILABLE, status=503)
    account = store.get(username.strip().lower())
    ok = officers.verify_password(password, account.password_hash if account else None)
    if not ok or account is None or account.disabled:
        return page(WRONG, status=401)
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie(COOKIE, make_token(account.username), max_age=SESSION_SECONDS, path="/",
                    httponly=True, samesite="lax", secure=_secure(request))
    return resp


class PasswordChange(BaseModel):
    """No username: only the signed-in officer's own account can change."""
    model_config = ConfigDict(extra="forbid")
    current_password: str
    new_password: str


def _officer_or_401(request: Request) -> str:
    who = officer_for_token(request.cookies.get(COOKIE))
    if not who:  # the gate already refuses; this keeps the routes closed if the gate changes
        raise HTTPException(401, "Sign in as a loan officer to use this.")
    return who


@router.get("/v2/officer/me")
def officer_me(request: Request):
    return {"username": _officer_or_401(request)}


@router.post("/v2/officer/password")
def officer_change_password(request: Request, body: PasswordChange):
    """The signed-in officer changes their own password (eval case 28). The current password is
    checked first; the new one follows the account rule and must differ. Passwords are never
    returned or logged. The officer's session stays signed in."""
    who = _officer_or_401(request)
    store = officers.from_env()
    account = store.get(who) if store else None
    if account is None or account.disabled:
        raise HTTPException(401, "Sign in as a loan officer to use this.")
    if not officers.verify_password(body.current_password, account.password_hash):
        raise HTTPException(400, "The current password is not right.")
    if len(body.new_password) < officers.MIN_PASSWORD:
        raise HTTPException(400, f"The new password needs at least {officers.MIN_PASSWORD} characters.")
    if body.new_password == body.current_password:
        raise HTTPException(400, "The new password must be different from the current one.")
    store.set_password(who, officers.hash_password(body.new_password))
    # warning level: the app sets no log config, so only warnings reach the log (Vercel included);
    # an account change is a security event and must be on record (Hard rule 8). Never the password.
    log.warning("account: officer %s changed their password", who)
    return {"changed": True}


@router.post("/logout")
def logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(COOKIE, path="/")
    return resp


async def middleware(request: Request, call_next):
    if request.url.path in OPEN_PATHS or not needs_officer(request.method, request.url.path):
        return await call_next(request)
    if officer_for_token(request.cookies.get(COOKIE)):
        return await call_next(request)
    wants_page = request.method == "GET" and (
        request.url.path in OFFICER_PAGES or "text/html" in request.headers.get("accept", ""))
    if wants_page:
        return RedirectResponse("/login", status_code=303)
    return JSONResponse(status_code=401, content={"detail": "Sign in as a loan officer to use this."})
