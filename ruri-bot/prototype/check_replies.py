"""Validation of borrower chat replies (replies.py + case_engine.record_borrower_reply), offline.

  reading     22 synthetic replies in English, Tagalog, Cebuano, Taglish and Ilocano are linked to
              the expected (item, intent) pairs, and go to an officer exactly when they should
  answers     every answer line cites a clause (or the reply id when it goes to an officer), no
              decision or officer-only wording, the borrower's words are never copied into it
  engine      a reply logs borrower_reply -> reply_interpreted -> borrower_message, changes no
              status or loan file, replays identically, keeps the borrower's text as written,
              follows an officer's request and a closed case, and refuses bad input unchanged
  guards      only actor "borrower" writes a reply, only with the fixed shape; a borrower cannot
              write agent events
  live        a live reading is used only when every quote is verbatim and every item offered

    python check_replies.py
"""
import json
import shutil
import sys
import tempfile
from pathlib import Path

import _venv

_venv.ensure()

import case_engine  # noqa: E402
import case_store  # noqa: E402
import replies  # noqa: E402
import solution  # noqa: E402

BASE = Path(__file__).parent
S = BASE / "samples_20"
store_dir = Path(tempfile.mkdtemp(prefix="ruribot_replies_"))
store = case_store.scratch_store(store_dir)  # a fresh Postgres schema when DATABASE_URL is set, else files in store_dir
eng = case_engine.CaseEngine(store)
fails: list[str] = []


def fail(m):
    fails.append(m)


# ---------- reading: (case, text) -> expected links and officer routing ----------
# C10 is missing income_evidence and application_form; C12 has a barangay clearance for another name;
# C01's file is complete, so nothing is outstanding.
c10, c12, c01 = eng.open_case("C10"), eng.open_case("C12"), eng.open_case("C01")
ctx = {c: eng.outstanding(st) for c, st in (("C10", c10), ("C12", c12), ("C01", c01))}
W, A, D, Q, O = "will_bring", "already_sent", "does_not_have", "question", "other"
CASES = [
    ("C10", "Dadalhin ko po bukas ang application form.", {("application_form", W)}, False),
    ("C10", "Dadalhin ko po lahat sa Lunes.", {("income_evidence", W), ("application_form", W)}, False),
    ("C10", "Wala pa po akong GCash statement, pero dadalhin ko yung resibo ng buyer bukas.",
     {("income_evidence", D), ("income_evidence", W)}, False),
    ("C10", "Wala po akong GCash.", {("income_evidence", D)}, False),             # alternatives exist: no officer
    ("C10", "I will bring the application form tomorrow.", {("application_form", W)}, False),
    ("C10", "I already sent my GCash statement.", {("income_evidence", A)}, False),
    ("C10", "Dad-on nako ugma ang application form.", {("application_form", W)}, False),
    ("C10", "Gipadala na nako ang GCash statement.", {("income_evidence", A)}, False),
    ("C10", "Wala koy GCash. Unsa may lain?", {("income_evidence", D), (None, Q)}, True),
    ("C10", "Naipadala ko na po yung form at yung GCash.", {("application_form", A), ("income_evidence", A)}, False),
    ("C10", "Pwede po bang resibo na lang ng buyer?", {("income_evidence", Q)}, True),
    ("C10", "Kailan po ma-aaprubahan yung loan ko?", {(None, Q)}, True),
    ("C10", "Approved na po ba?", {(None, Q)}, True),
    ("C10", "Salamat po!", set(), False),                                           # thanks only: nothing to check
    ("C10", "Okay po.", set(), False),
    ("C10", "Nasa probinsya po ako ngayon.", {(None, O)}, True),                     # nothing recognisable
    ("C10", "Yung application form po.", {("application_form", O)}, True),          # item, no intent
    ("C10", "Wala akong ID.", {("identity", D)}, False),                             # on file: answered from the file
    ("C10", "Dadalhin ko ang marriage certificate.", {("name_record", W)}, True),    # not part of this file
    ("C12", "Dadalhin ko po bukas ang bagong clearance.", {("barangay_clearance", W)}, False),
    ("C12", "Wala po akong clearance.", {("barangay_clearance", D)}, True),           # single document type
    ("C12", "Awan ti RSBSA ko.", {("farmer_registration", D)}, False),               # Ilocano, item on file
    # eval case 31: a complete file. "I'll bring everything" is answered from the file, not sent to an officer
    ("C01", "Dadalhin ko po bukas lahat.", {(None, W)}, False),
    ("C01", "I already sent everything.", {(None, A)}, False),
    ("C01", "Kailan po ako babalik?", {(None, Q)}, True),                            # a question still goes to an officer
]
read_ok = 0
ALL_ON_FILE = {lang: t["all_on_file"] for lang, t in replies.R.items()} if all("all_on_file" in t for t in replies.R.values()) else {}
for cid, text, want, want_officer in CASES:
    out, on_file = ctx[cid]
    r = replies.interpret("R1", text, out, on_file)
    got = {(l.item, l.intent) for l in r.links}
    spans_ok = all(0 <= l.span[0] < l.span[1] <= len(text) for l in r.links)
    if got != want or r.needs_officer != want_officer or not spans_ok:
        fail(f"read {cid} {text!r}: got {sorted(got, key=str)} officer={r.needs_officer} {r.officer_reasons}")
        continue
    a = replies.answer(r, cid, "Test Borrower", "tl", out, on_file)
    if replies.check_answer(a.text, a.citations):
        fail(f"answer {text!r}: {replies.check_answer(a.text, a.citations)}")
        continue
    if want_officer != ("[R1]" in a.text):
        fail(f"answer {text!r}: officer line present={'[R1]' in a.text}")
        continue
    if cid == "C01" and not want_officer and (not ALL_ON_FILE or ALL_ON_FILE["tl"] not in a.text
                                              or set(a.citations) != set(on_file.values())):
        fail(f"answer {text!r}: a complete file should say nothing more is needed, citing the file: {a.text!r}")
        continue
    read_ok += 1

# ---------- engine ----------
eng_checks = {}
st0 = eng.get(c10.case_id)
st = eng.record_borrower_reply(c10.case_id, "Dadalhin ko po bukas ang application form.")
evs = [e for e in eng.events(c10.case_id) if e.source != "lookup.search_policy"]  # policy searches checked elsewhere
tail = [(e.kind, e.actor) for e in evs[-5:]]
ans = st.replies[-1]["answer"]
eng_checks["reply logs its events in loop order"] = tail == [
    ("borrower_reply", "borrower"), ("plan", "planner"), ("reply_interpreted", "process"),
    ("borrower_message", "solution"), ("plan_outcome", "planner")]
evs = [e for e in evs if e.actor != "planner"]
eng_checks["reply changes no status or file"] = (st.status == st0.status and st.visits == st0.visits
                                                 and st.status_history == st0.status_history)
eng_checks["answer cites the item and what is still needed"] = (
    set(ans["citations"]) == {"POL-AGRI-1.6", "POL-AGRI-1.5"} and ans["language_used"] == "tl"
    and ans["needs_translation_review"] and evs[-1].citations[0] == "R1")  # C10 prefers Ilocano: Tagalog used
eng_checks["agent events carry no borrower text"] = all(
    "Dadalhin" not in json.dumps(e.payload) for e in evs[-2:])

text = "Approved na po ba? Kailan po ilalabas?"
st = eng.record_borrower_reply(c10.case_id, text)
r2 = st.replies[-1]
eng_checks["borrower's words kept as written"] = r2["text"] == text and r2["reply_id"] == "R2"
eng_checks["decision question goes to an officer, answer has no decision words"] = (
    r2["reading"]["needs_officer"] and not solution.DECISION_WORDS.search(r2["answer"]["text"])
    and not solution.DECISION_WORDS.search(json.dumps(r2["reading"])) and st.replies_for_officer == 1)
st = eng.record_officer_view(c10.case_id, "demo-officer")
eng_checks["officer view clears the unseen count"] = st.replies_for_officer == 0

n = len(eng.events(c10.case_id))
for bad in ("", "   ", "x" * 1001):
    try:
        eng.record_borrower_reply(c10.case_id, bad)
        fail(f"engine accepted reply {bad[:10]!r}")
    except ValueError:
        pass
try:
    eng.record_borrower_reply(c10.case_id, "ok", channel="email")
    fail("engine accepted channel email")
except ValueError:
    pass
eng_checks["bad replies leave the log unchanged"] = len(eng.events(c10.case_id)) == n

# an officer's request adds its items to what the borrower still owes
eng.record_officer_view(c12.case_id, "demo-officer")
sha = eng.get(c12.case_id).visits[-1].loan_file_sha256
eng.record_officer_decision(c12.case_id, "demo-officer", "more_info_requested", sha, "Need RSBSA again", ["farmer_registration"])
st = eng.record_borrower_reply(c12.case_id, "Dadalhin ko po ang RSBSA at clearance bukas.")
links = {(l["item"], l["item_state"]) for l in st.replies[-1]["reading"]["links"]}
eng_checks["officer-requested item is outstanding"] = links == {("farmer_registration", "outstanding"),
                                                                 ("barangay_clearance", "outstanding")}

# a closed case: every reply goes to an officer, nothing else is claimed
c03 = eng.open_case("C03")
eng.record_officer_view(c03.case_id, "demo-officer")
eng.record_officer_decision(c03.case_id, "demo-officer", "approved", eng.get(c03.case_id).visits[-1].loan_file_sha256, underwriting_reviewed=True)
st = eng.record_borrower_reply(c03.case_id, "Dadalhin ko po bukas ang clearance.")
r3 = st.replies[-1]
eng_checks["closed case: officer only"] = (r3["reading"]["needs_officer"] and r3["answer"]["citations"] == ["R1"]
                                           and "case closed by a loan officer" in r3["reading"]["officer_reasons"])

# replay and audit
eng2 = case_engine.CaseEngine(store)
eng_checks["replay identical"] = all(eng2.get(c["case_id"]) == eng.get(c["case_id"]) for c in eng.list_cases())
eng_checks["hash chains verify"] = all(eng.verify(c["case_id"])[0] for c in eng.list_cases())
for c in eng.list_cases():
    st = eng.get(c["case_id"])
    rid = {r["reply_id"] for r in st.replies}
    for e in eng.events(c["case_id"]):
        if e.kind in ("reply_interpreted",) or e.source.startswith(case_engine.REPLY_ANSWER_SOURCE):
            for cite in e.citations:
                if not (cite in rid or solution.CLAUSE_RE.fullmatch(cite)):
                    fail(f"{c['case_id']} event {e.seq} cites {cite}, which does not resolve")
            if solution.DECISION_WORDS.search(json.dumps(e.payload, ensure_ascii=False)):
                fail(f"{c['case_id']} event {e.seq}: decision wording in agent output")

# ---------- guards ----------
guard = {}
cid = c10.case_id
n = len(eng.events(cid))
attempts = {
    "agent writes a borrower reply": lambda: eng._append(cid, 1, "solution", "borrower_reply", "x", [],
                                                         {"reply_id": "R9", "text": "hi", "channel": "chat"}),
    "reply with extra fields": lambda: eng._append(cid, 1, "borrower", "borrower_reply", "x", [],
                                                   {"reply_id": "R9", "text": "hi", "channel": "chat", "intent": "x"}),
    "reply over the length limit": lambda: eng._append(cid, 1, "borrower", "borrower_reply", "x", [],
                                                       {"reply_id": "R9", "text": "x" * 1001, "channel": "chat"}),
    "borrower writes an agent event": lambda: eng._append(cid, 1, "borrower", "flag", "x", ["POL-AGRI-1.1"], {"n": 1}),
    "borrower writes an officer decision": lambda: eng._append(cid, 1, "borrower", "officer_decision", "x", [], {
        "officer": "x", "decision": "approved", "reason": "", "items": [], "loan_file_sha256": "y", "status": "flagged"}),
}
for name, fn in attempts.items():
    try:
        fn()
        guard[name] = False
        fail(f"guard: {name} was written")
    except case_engine.DecisionGuardError:
        guard[name] = True
if len(eng.events(cid)) != n:
    fail("guard: a refused event changed the log")

# ---------- live reader validation ----------
out, on_file = ctx["C10"]
live = {}
r = replies.interpret("R1", "Dadalhin ko bukas ang form.", out, on_file,
                      live=lambda t, k: [{"item": "application_form", "intent": "will_bring", "quote": "dadalhin ko bukas ang form"}])
live["verbatim quote used"] = r.interpreter == "live:test" and r.links[0].span == (0, 26)
r = replies.interpret("R1", "Dadalhin ko bukas ang form.", out, on_file,
                      live=lambda t, k: [{"item": "application_form", "intent": "will_bring", "quote": "I will bring the signed form"}])
live["invented quote rejected"] = r.interpreter == "keywords" and "quote is not in the reply" in r.note
r = replies.interpret("R1", "Dadalhin ko bukas ang form.", out, on_file,
                      live=lambda t, k: [{"item": "approved_loan", "intent": "will_bring", "quote": "form"}])
live["unknown item rejected, model text not logged"] = r.interpreter == "keywords" and "approved" not in r.note
r = replies.interpret("R1", "Dadalhin ko bukas ang form.", out, on_file, live=lambda t, k: 1 / 0)
live["reader failure falls back"] = r.interpreter == "keywords" and "ZeroDivisionError" in r.note
for k, ok in live.items():
    if not ok:
        fail(f"live: {k}")
for k, ok in eng_checks.items():
    if not ok:
        fail(f"engine: {k}")

# ---------- report ----------
print(f"replies read as expected      {read_ok}/{len(CASES)}  (en, tl, ceb, taglish, ilo)")
print(f"engine checks                 {sum(eng_checks.values())}/{len(eng_checks)}")
print(f"borrower-reply guards         {sum(guard.values())}/{len(attempts)}")
print(f"live reader validation        {sum(live.values())}/{len(live)}")
shutil.rmtree(store_dir, ignore_errors=True)
if fails:
    print("\nFAIL:")
    for m in fails[:30]:
        print("  " + m)
    sys.exit(1)
print("\nPASS: replies linked to checklist items, re-checked against the file, cited, and logged")
