"""Officer notices on Telegram (ADR 0007). Synthetic data only.

When a borrower starts an application, the app's own code sends the officers a short, fixed,
facts-only notice through the Telegram Bot API. No model writes or sends it. Off unless both
TELEGRAM_NOTIFY_BOT_TOKEN and TELEGRAM_NOTIFY_CHAT_IDS are set.

Settings (environment, never git):
  TELEGRAM_NOTIFY_BOT_TOKEN  the bot that sends (Hermes's bot or a separate notice bot)
  TELEGRAM_NOTIFY_CHAT_IDS   numeric chat IDs of the allowlisted test officers, comma-separated
  RURIBOT_PUBLIC_URL         the officer screen's address, for the link in the notice (optional)
  TELEGRAM_API_BASE          only for local tests (default https://api.telegram.org)

The token and chat IDs are never logged, stored or returned.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Optional

import masking

API_BASE = "https://api.telegram.org"
TIMEOUT = 5  # seconds per chat: a slow Telegram never holds up the borrower for long
_CHAT_ID = re.compile(r"-?\d{1,20}")
_LOCAL = {"localhost", "127.0.0.1", "::1"}


@dataclass(frozen=True)
class Sent:
    recipients: int
    delivered: int
    error: Optional[str]


def _post(url: str, payload: dict, timeout: float) -> tuple[int, dict]:
    """One HTTPS POST to the Bot API. Replaced in tests, so nothing leaves the machine."""
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 (https checked in from_env)
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, {}


class Notifier:
    def __init__(self, token: str, chat_ids: tuple[int, ...], api_base: str, public_url: str):
        self._token, self.chat_ids, self._api_base, self.public_url = token, chat_ids, api_base, public_url

    @classmethod
    def from_env(cls) -> Optional["Notifier"]:
        """None (notices off) unless the token and at least one valid numeric chat ID are set, and the
        API base is https (plain http only to localhost, for tests)."""
        token = os.environ.get("TELEGRAM_NOTIFY_BOT_TOKEN", "").strip()
        raw = os.environ.get("TELEGRAM_NOTIFY_CHAT_IDS", "").strip()
        if not token or not raw:
            return None
        parts = [p.strip() for p in raw.split(",")]
        if not all(_CHAT_ID.fullmatch(p) for p in parts):
            return None
        base = os.environ.get("TELEGRAM_API_BASE", API_BASE).rstrip("/")
        u = urllib.parse.urlparse(base)
        if not (u.scheme == "https" or (u.scheme == "http" and u.hostname in _LOCAL)):
            return None
        return cls(token, tuple(int(p) for p in parts), base, os.environ.get("RURIBOT_PUBLIC_URL", "").rstrip("/"))

    def send(self, text: str, record_ids=()) -> Sent:
        """Send `text` to every officer chat. Never raises. Refuses text with decision wording or an
        unmasked number; `record_ids` (the Case ID) are record IDs, not numbers to mask (eval case 34).
        Errors never contain the token."""
        from solution import DECISION_WORDS
        n = len(self.chat_ids)
        if DECISION_WORDS.search(text):
            return Sent(n, 0, "not sent: decision wording in the notice")
        if masking.has_unmasked_number(without_record_ids(text, record_ids)):
            return Sent(n, 0, "not sent: unmasked number in the notice")
        url = f"{self._api_base}/bot{self._token}/sendMessage"
        delivered, errors = 0, []
        for chat in self.chat_ids:
            try:
                status, body = _post(url, {"chat_id": chat, "text": text, "disable_web_page_preview": True}, TIMEOUT)
                if status == 200 and body.get("ok"):
                    delivered += 1
                else:
                    errors.append(f"telegram answered {status}")
            except Exception as e:  # network, timeout: logged by kind only, never the URL (it holds the token)
                errors.append(f"send failed: {type(e).__name__}")
        error = "; ".join(sorted(set(errors))) or None
        return Sent(n, delivered, error)


def _label(key: str) -> str:
    return key.replace("_", " ")


def without_record_ids(text: str, record_ids) -> str:
    """The text with its record IDs taken out, for the unmasked-number check. A Case ID is a record
    ID (like CIF-10001), not an account or ID number, so it is printed as it is; anything else still
    has to be masked (eval case 34)."""
    for rid in record_ids:
        text = text.replace(rid, " ")
    return text


def documents_received_text(case_id: str, visit: int, received: int, flags: int, open_items: list[str],
                             public_url: str) -> str:
    """The fixed notice for a return visit. Counts and item names only: never a document's text.
    The Case ID is printed exactly, so `Review <Case ID>` works (eval case 34)."""
    lines = ["RuriBot (synthetic pilot): documents received from borrower chat",
             f"Case: {case_id}",
             f"Visit: {visit}",
             f"Documents received this visit: {received}",
             f"Flagged checks waiting for an officer: {flags}"]
    if open_items:
        lines.append("Still missing or with a problem: " + masking.mask_numbers(", ".join(open_items)))
    lines.append(f"To review them, send Hermes: Review {case_id}")
    if public_url:
        lines.append(f"Open it on the officer screen: {public_url}/")
    lines.append("RuriBot checks the documents. The loan officer decides.")
    return "\n".join(lines)


def new_application_text(case_id: str, applicant: str, product: str, status: str,
                         outstanding: list[str], public_url: str) -> str:
    """The fixed notice. Facts from the Case only: never the borrower's own words, no decision."""
    lines = ["RuriBot (synthetic pilot): new loan application from borrower chat",
             f"Case: {case_id}",
             f"Applicant (as entered): {masking.mask_numbers(applicant)}",
             f"Product: {_label(product)}",
             f"Status: {_label(status)}"]
    if outstanding:
        lines.append("Still outstanding: " + ", ".join(_label(k) for k in outstanding))
    if public_url:
        lines.append(f"Open it on the officer screen: {public_url}/")
    lines.append("RuriBot prepares the file. The loan officer decides.")
    return "\n".join(lines)
