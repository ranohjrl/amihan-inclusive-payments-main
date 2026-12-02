# Agent loop, officer actions and new UI (2026-11-29 to 2026-11-30)

What was added to the RuriBot prototype (`ruri-bot/prototype`) to bring it in line with the
"Loan file agent for rural banks" flow diagram, and where each piece lives.

| Commit | What it holds |
|---|---|
| `76df4ab` | Officer actions, borrower reply handling, plan step, per-case metrics, policy search, language fallback |
| `34c098c` | Review recommendations: income rule reframed, guided demo, explicit Higala step |
| `96cf1fd` | Borrower-started application, UI redesign |

All of it follows the CLAUDE.md guardrails: the agent prepares and a person decides; every agent
statement is cited; exact lookups are separate from policy search; synthetic data only; everything is
appended to the hash-chained Case timeline.

## Coverage against the diagram

| Diagram box | Status | Section |
|---|---|---|
| Borrower applies by chat, in their own language | Done | [Borrower-started application](#7-borrower-started-application) |
| 1 Plan | Done | [Plan step](#3-plan-step) |
| 2 Act (look up records, search policy, read documents, cross-check) | Done (lookups, reading and cross-checks existed before) | [Policy search](#5-policy-search) |
| 3 Check: complete, consistent, every point cited | Done (existing checks; plan outcome records it) | [Plan step](#3-plan-step) |
| 4 Ask, and the chat loop | Done | [Borrower replies](#2-borrower-reply-handling) |
| 5 Loan file | Done (existing) | |
| Higala rules | Confirmation only, no integration | [Recommendations](#6-review-recommendations) |
| Officer decides (approve, decline, ask for more and reopen the loop) | Done | [Officer actions](#1-officer-actions) |
| Case engine: audit trail | Done (existing, extended with new event kinds) | |
| Measure from day 1 | Done | [Per-case metrics](#4-per-case-metrics) |

Still open: see [Known gaps](#known-gaps).

---

## 1. Officer actions

A loan officer records **Approve**, **Decline** or **Request more info** on the Loan file. RuriBot
never calls this; only actor `officer` can write the `officer_decision` event.

- **Code:** `CaseEngine.record_officer_decision()` in `case_engine.py`.
- **Endpoint:** `POST /v2/engine/cases/{id}/officer-decision` with `officer`, `decision`
  (`approved` | `declined` | `more_info_requested`), `loan_file_sha256`, `reason`, `items`,
  `underwriting_reviewed`.
- **Rules enforced:**
  - The officer must have opened that exact loan-file version (`officer_viewed` with the same
    sha256). A newer file returns 409.
  - A reason is required to decline, to request more info, and to approve a file that is not
    `ready_for_review`.
  - Approve or decline requires `underwriting_reviewed: true`, meaning the officer confirms they
    reviewed Higala's underwriting result.
  - Approve or decline closes the Case: no more visits or decisions.
  - Request more info needs at least one checklist item. The borrower gets one cited message for
    those items in their language, and the loop reopens on the next visit.
- **UI:** the Officer decision card on the Loan file (officer screen).

## 2. Borrower reply handling

The borrower answers the gap list in free text, for example "Dadalhin ko po bukas ang clearance".

- **Code:** `replies.py` and `CaseEngine.record_borrower_reply()`.
- **Endpoint:** `POST /v2/engine/cases/{id}/replies` with `text` (up to 1000 characters) and
  `channel` (`chat` | `sms`).
- **Events:** `borrower_reply` (the borrower's words, as written), `reply_interpreted` (item, intent
  and a character span per claim), then `borrower_message` (the bank's cited answer).
- **Reading:** offline it uses a fixed keyword lexicon (English, Tagalog, Cebuano, Taglish). In live
  mode Claude's reading is used only if every quote appears verbatim in the reply.
- **Intents:** `will_bring`, `already_sent`, `does_not_have`, `question`, `other`.
- **Goes to a loan officer:** any question, anything unrecognised, an item with no alternative
  document, and any reply after the Case is closed. The agent never answers a question itself.
- **A reply never changes the file or its status.** Only documents do.
- **UI:** the chat on the Borrower view; section 06 "Borrower replies" on the Loan file, with the
  linked words highlighted.

## 3. Plan step

Every time something reaches the Case (opened, documents, a reply), the planner writes a plan before
the agent acts, then a plan outcome after.

- **Code:** `planner.py`. Rationale: [ADR 0001](../adr/0001-deterministic-agent-loop.md).
- **Events:** `plan` and `plan_outcome`, written only by actor `planner`.
- **A plan holds:**
  - **needs:** what the file still needs, each with its clauses and who can resolve it (borrower,
    agent or officer).
  - **steps:** the exact tool calls, in order: exact lookups by ID, `read_document` only for new
    files, `reuse_extraction` for files already read (hash-verified), every policy check, then the
    message and the Loan file.
- **The outcome records:** whether the run followed the plan, which needs were resolved or appeared,
  and the next move: `ask_borrower`, `hand_to_officer` or `wait_for_borrower`.
- **Deterministic by design:** `policy.yaml` and the case data decide, never a model, so every plan is
  reproducible.
- **UI:** the loop card on the Loan file.

## 4. Per-case metrics

Every figure is replayed from the Case timeline and carries the event numbers it came from. Nothing
is stored separately or estimated.

- **Code:** `metrics.py`.
- **Endpoints:**
  - `GET /v2/engine/cases/{id}/metrics`: one Case.
  - `GET /v2/metrics`: pilot summary plus per-case rows.
  - `GET /v2/metrics.csv`: the same as CSV.
- **Measures:**
  - **Time:** to a complete file, to the officer's first look, officer review (elapsed, not staff
    hours), agent processing time.
  - **Missing items:** asked, resolved, still open, and whether the first return visit resolved
    everything (the "one visit" goal).
  - **Review:** complete at first review, officer requests for more info, replies passed to an
    officer.
  - **Agent:** documents read versus reused, loop iterations, plans not followed, live model calls,
    tokens and estimated cost.
- These measure the process only. None rates a borrower or feeds a decision.
- **UI:** the Pilot metrics tab.
- **Google Sheets export:** `GET /v2/metrics/sheet` (`sheets_export.py`) returns the same per-Case
  figures as Sheets values: one header row, one row per Case, no applicant name, IDs or evidence.
  Cells that start with `=`, `+`, `-` or `@` are escaped. `check_sheets.py` proves it matches the CSV.

## 5. Policy search

A keyword search over unstructured policy text (lending manual, BSP circulars), kept separate from
the exact lookups in `lookup.py` (CLAUDE.md guardrail 3).

- **Code:** `policy_search.py`. Corpus: `policy_docs/`. One SYNTHETIC manual ships in
  `policy_docs/manual/`; `policy_docs/bsp/` holds only a README.
- **Ranking:** BM25 with a small English, Tagalog and Cebuano synonym list. Deterministic and offline.
  Below a minimum score nothing is returned: an uncovered question goes to a person.
- **Citations:** passages are cited as `<doc id>-S<n>`, for example `MAN-AGRI-S2.2`. Agent output holds
  passage IDs only, never passage text.
- **Endpoints:**
  - `GET /v2/policy/sources`: the indexed documents.
  - `GET /v2/policy/search?q=`: a search, not logged.
  - `GET /v2/policy/passages/{id}`: one passage.
  - `POST /v2/engine/cases/{id}/policy-search`: an officer's search, logged as `officer_search`.
- **Agent use:** after each check the agent searches for every need it leaves open and attaches the
  passage IDs to the need. Each search is a `lookup` event.
- **UI:** the Policy search card on the Loan file.

## 6. Review recommendations

- **Income rule reframed.** `income_plausibility` in `policy.yaml` is a review prompt ("a threshold
  that prompts a conversation, not an eligibility limit"), not a policy maximum.
  - Set `enabled: false` to turn it off. It then reads "not checked" and raises no flag; the
    cash-flow evidence note is unaffected.
  - **Needs policy-owner sign-off before the pilot** (`signoff: pending`).
- **Higala step made explicit.** The Officer decision card shows Loan file, then Higala rules, then
  Officer decides. Approve and decline require the underwriting-reviewed confirmation (see section 1).
  RuriBot output carries no score.
- **Guided demo.** "Start the guided demo" on the officer screen walks synthetic case C10 through
  eight steps:
  1. Borrower applies
  2. Chat reply
  3. Return visit with the GCash statement
  4. Return visit with the application form
  5. Officer opens the Loan file
  6. Higala rules and the Officer decision
  7. Case timeline
  8. Pilot metrics

  Each step names the diagram box it shows.
- **Language fallback.** Offline templates cover English, Tagalog, Cebuano and Taglish. Ilocano and
  Hiligaynon fall back to Tagalog and are marked "needs translation review". In live mode Claude
  rewrites the message in those languages.

## 7. Borrower-started application

The borrower can start their own Case by applying in chat, so the diagram's **Applies** arrow
begins with the borrower and not the officer.

- **Endpoint:** `POST /v2/engine/cases` accepts an optional `application_text` (up to 1000
  characters) and `channel`. Without it, the Case is officer-opened as before.
- **Events:**
  - `case_opened` now records `opened_via`: `borrower_chat` or `officer_screen`.
  - New `application_received` (actor `borrower`, cited to the application record) holds the
    borrower's words as written. Like replies, they are checked for shape, not for decision
    wording.
- **Response:** `case.opened_via` and `application`, next to `replies`, outside the scanned agent
  payload.
- **UI:**
  - `/borrower` with no Case shows **Start my application**: pick a synthetic borrower and a
    language, then edit the prefilled message (six languages).
  - The first visit sends that borrower's sample documents.
  - The officer screen shows "started by the borrower in chat" and the application text in section
    06.
- **Limit:** the message is logged and shown, but nothing is extracted from it, such as an amount.
  Application details still come from the synthetic record.

## 8. UI redesign

The layout follows a modern product-site pattern. RuriBot's own palette, name and copy are kept;
no third-party branding is used.

- **Files:** `static/ruri.css`, `static/officer.html`, `static/borrower.html`, sign-in styles in
  `gate.py`.
- **Shell:** a dark header with a red pill call-to-action; a red gradient hero with the page
  statement. On the officer screen the hero holds the agent loop as tiles (Plan, Act, Check, Ask,
  Loan file, Officer decides).
- **Components:** rounded white cards on a light background; pill buttons, tabs and status labels;
  tinted status colours (received, problem, missing).
- **Borrower chat:** a messaging layout with large text (16.5px). Borrower messages sit on the
  right in red, the bank's on the left in white. Quick replies sit above a rounded reply box. The
  "What the bank needs" checklist sits beside the chat and moves below it on phones.
- **Officer screen:** the open-cases table now scrolls in a fixed-height box, so the Loan file is
  not pushed down.
- Still system fonts only, no external requests, so it works on weak connections.

---

## How to verify

Run these from `ruri-bot/prototype`, offline. Each check script prints PASS or FAIL.

```bash
for f in check_lookup check_process check_case_engine check_planner check_policy_search \
         check_replies check_solution check_metrics check_recommendations check_application check_sheets; do
  DEMO_OFFLINE=1 python $f.py; done
python -m pytest -q
```

| Feature | Check |
|---|---|
| Officer actions | `check_case_engine.py` |
| Borrower replies | `check_replies.py` |
| Plan step | `check_planner.py` |
| Per-case metrics | `check_metrics.py` |
| Policy search | `check_policy_search.py` |
| Recommendations, Higala step, guided demo | `check_recommendations.py` |
| Borrower-started application | `check_application.py` |
| Sheets export | `check_sheets.py` |
| Screens (borrower view holds no officer-only content) | `tests/test_screens.py` |

Status on 2026-12-02 (CI, Linux, file store and Postgres):
- All check scripts pass, and both server checks pass.
- pytest: 274 passed, 0 failed, 0 skipped.
- Since this feature shipped, officer screens and officer-only routes need an officer sign-in
  (ADR 0003, `docs/officer-accounts.md`). The Borrower view is open.

## Known gaps

- **Pending: automatic Sheets refresh.** The Pilot metrics tab is a manual snapshot. Two options are
  open: (1) an Apps Script time trigger that fetches `/v2/metrics/sheet` (needs a shared token), or
  (2) a Google service account that the app writes with (needs a Google Cloud setup). Not built; the
  MCP Sheets connector cannot run on a schedule or from the app.

1. **Timed follow-up (officer chaser list, 2026-12-02).** The agent still acts only when the
   borrower replies or uploads, and nothing is sent to a silent borrower. The officer screen's
   "Silent borrowers" section (officer-only `GET /v2/chasers?days=N`, `chasers.py`) lists open
   Cases with no final decision, at least one open item, and no borrower event for N days
   (default 3, `CHASER_SILENT_DAYS`): days silent, the last borrower event, and each open item
   with its clauses, in Case ID order. The officer follows up. Automatic reminders are ADR 0004
   (proposed, not accepted). Eval case 16.
2. **Higala integration.** There is only the officer's confirmation checkbox. Nothing is sent to or
   received from Higala.
3. **BSP circulars.** None are loaded, so policy search covers the synthetic manual only.
4. **Ilocano and Hiligaynon offline templates.** These borrowers get Tagalog offline.
5. **Windows retention purge (fixed 2026-12-01).** `FileCaseStore.purge_created_before` used to
   delete the Case folder while its lock file was open, which Windows refuses. It now deletes the
   Case's contents under the lock and removes the folder after the lock is released.
6. **Vercel (done 2026-12-02).** The live site uses Neon (`DATABASE_URL`, migrations 0001 to 0003)
   and officer sign-in (`SESSION_SECRET`, accounts in the `officers` table). Cases persist and their
   timelines verify. `DEMO_EPHEMERAL_STORE=1` still gives an offline walkthrough without a database,
   but officers cannot sign in in that mode. See the README Deploy section.
