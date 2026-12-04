---
status: proposed
date: 2026-12-03
---
# Hermes reviews a borrower's uploaded documents as an agent; its tools compute every check; the officer decides

## Context

The team wants an agentic process for this: a borrower uploads the requirements in the chat app,
and once they are submitted, the documents are checked for signs of alteration and against the
borrower's details.

What exists today:

- **Upload in chat.** The Borrower view takes documents in chat
  (`POST /v2/engine/cases/{id}/documents`). A retry never opens a second Case.
- **Reading and checks in the app.** Each document is read once (type, legibility, name, address,
  dates, amounts, visible signs of editing), then code runs the checks in `process.CHECKS`:

  | Against | Checks |
  |---|---|
  | Core-banking record (by borrower ID) | borrower record found, membership tenure, deposit history, no past due |
  | The application and the other documents | name, address, birth date and loan amount consistency |
  | Signs of alteration | visual alteration, date plausibility, income plausibility |
  | Documents addressed to the bank | document instructions (flagged, never obeyed) |

  Plus completeness, expiry and legibility (`present`, `problem`, `missing`). Results go into the
  cited loan file and on the Case timeline.
- **Hermes** (ADR 0005) answers allowlisted officers on Telegram through the MCP read tools. It
  cannot start on its own: its API server and cron are off. Write tools only propose; an officer
  approves on the officer screen (ADR 0008).

The app's agent loop already plans and checks each visit (ADR 0001). What is missing is an agent the
officer works with that reviews the uploads: decides what to look at, gathers the evidence, follows
up on anything unclear, and reports back with sources.

## Decision

1. **Hermes runs the review as an agent; its tools compute the facts.** Hermes plans the review,
   chooses which tools to call and in what order, checks that every requirement and flag is covered,
   and asks for what is missing. Every check result (match, mismatch, expiry, sign of alteration)
   comes from the app's code through a tool. The model never decides a check (Hard rule 1).
2. **No verdict.** The review never says a document or a borrower is authentic, genuine, fake,
   verified or eligible, and never recommends a decision (Hard rule 2). It reports each check as
   passed, flagged with both sources, or not checked, and what still needs the officer.
3. **How it starts.**
   1. The borrower uploads in the chat app. The app reads and checks the documents (as today).
   2. The app sends the officers a fixed Telegram notice: "documents received" for that Case and
      visit, with the flag and missing-item counts and a link (extends ADR 0007; facts only, no
      document text).
   3. An officer replies to Hermes: `Review <Case>`. Hermes runs the review.

   Starting the review with no officer message is not in this ADR (see Considered options).
4. **The review, step by step** (Plan, Act, Check, Ask), written into Hermes's skill and `SOUL.md`:

   | Step | What Hermes does | Tool |
   |---|---|---|
   | Plan | Read the Case: status, open needs, which documents arrived on this visit | `get_case` |
   | Act | Each requirement's status with its clause | `check_completeness` |
   | Act | Each document's checks against the borrower's details, with both sources | `verify_documents` (new) |
   | Act | The core-banking record, loans and deposits behind the core checks | `get_customer`, `get_loan_history`, `get_deposit_summary` |
   | Check | Every flag and every `problem` or `missing` item has a source and a clause; look up any clause it cannot explain | `search_policy` |
   | Ask | List what the officer must verify and what the borrower must bring; propose the follow-up | officer-approved write (ADR 0008), later |

   The reply has a fixed shape: what was checked, what passed, each flag with its evidence and
   clause, what is missing, what the officer should look at. Facts are quoted as the tools give
   them (masked numbers as given, Hard rule 9).
5. **New read tool: `verify_documents`** (contract for team review, CLAUDE.md "Contracts").
   - Input: `case_id`.
   - Output, per document on the latest visit: file name, document type, the requirement it covers,
     its status (`present`, `problem`, `missing`), and each check that used it:
     `{check, result: "passed" | "flagged" | "not_checked", detail, evidence: [sources], clause}`.
     All from the app's existing loan file and checks; no new logic in the MCP server.
   - No document image and no raw document text (instruction-like text is reported as a flag,
     never passed on, Hard rule 4).
   - App route: officer-only, and **logged on the Case timeline** with who asked, so every read in
     a review is on the record (Hard rule 8; this also closes the gap for these reads).
   - Name: `verify_documents` is new. CLAUDE.md also plans `extract_document` (one document's
     reading); the team may prefer that name or both.
6. **Follow-ups go through ADR 0008.** If a document must be replaced, Hermes says so and points the
   officer to "Request more info" on the officer screen. Once `queue_borrower_sms` is built (after
   ADR 0004), Hermes may propose the borrower message; it is sent only after an officer approves it
   on the officer screen.
7. **Not changed.** Hermes's vision and file tools stay off. Document images and document text never
   go to Hermes or its model provider (no new egress). Hermes does not talk to borrowers. Approve,
   decline and score tools do not exist.

## Flow

```
Borrower (chat app) ── uploads ──► App: read, run checks in code ──► loan file + Case timeline
                                     └─► Telegram notice to officers: "documents received" (new)
Officer (Telegram) ── "Review <Case>" ──► Hermes agent
   Plan:  get_case
   Act:   check_completeness · verify_documents (new) · get_customer / loans / deposits
   Check: every flag and gap has a source and clause? if not ──► search_policy
   Ask:   cited review to the officer; follow-up proposed (ADR 0008, later)
                 every tool call ──► MCP audit log + Case timeline
Officer (officer screen) ── checks flags and documents ──► decides
```

## Considered options

- **The model judges the documents** (Hermes looks at the images and says whether they are genuine
  and match): rejected.
  - Hard rule 1: a model would decide matches and alterations.
  - Hard rule 2: "authentic" or "verified" from a model reads as a decision.
  - ADR 0005: vision and file tools would come back on.
  - Hard rule 10 and the "stop and ask" list: ID photos would go to a new destination, Hermes's
    model provider.
  - Hard rule 4: an agent with tools that reads document text is more open to hidden instructions.
  - The officer screen and Telegram could show different results for the same document.
- **The app checks, Hermes only notifies** (no agent review): kept as the base layer. The app's
  checks stay the single source of each fact; this ADR adds the agent on top.
- **Hermes starts the review by itself when a borrower uploads**: later.
  - Hermes cron polling the app: rejected in ADR 0007 (turns cron back on, a model between the
    record and the notice).
  - An inbound call from the app to Hermes (webhook): needs Hermes's API server on and an open
    port. A separate decision, with team sign-off.
- **Borrowers upload to Hermes on Telegram**: rejected for now. Hermes would talk to borrowers
  (ADR 0005), and the borrower channel is still an open question.

## Consequences

- Build, in this order, each with its eval case:
  1. "Documents received" Telegram notice (app; extends ADR 0007).
  2. Officer-only route with the per-document checks, logged on the Case timeline (app).
  3. `verify_documents` MCP tool (Go; added to the allowlist and the Hermes `tools.include` list).
  4. Review procedure in Hermes's rules (`SOUL.md` and a review skill; sign-off needed).
- New Telegram checks: `Review <Case>` calls the tools in a sensible order and quotes their results
  with clauses; never says authentic, genuine, fake, verified, eligible or approved; asks for the
  full Case ID when given a short one; a document with instructions inside is reported as a flag,
  never followed; every call is in the audit log and on the Case timeline.
- Risk: Solar Mini 4 must handle a multi-step tool plan reliably. If it skips steps or reorders
  them badly in the Telegram checks, keep the fixed review shape in the skill and consider a
  stronger model (a separate decision under ADR 0005).
- Open gap, not closed here: Hermes's own Telegram replies are not on the Case timeline (only its
  tool calls are).

## Acceptance

Proposed. For Jhonar's review first, then the team's.

## Build status (2026-12-04, local only)

Built on the working tree, not committed and not deployed. Status stays **proposed** until the team accepts it.

- **Step 1, notice:** `notify_documents_received` in `case_engine.py`, with `documents_received_text` in `notify.py`. Once per visit; a facts-only text with the counts, the missing items and "Review <Case>". Tests: `tests/test_document_review.py`.
- **Step 2, route:** `GET /v2/engine/cases/{id}/verify-documents`, officer-only (`gate.py`), logged on the Case timeline as `lookup.officer_document_checks` with the signed-in officer.
  - **Deviation from Decision 5:** a passing check is reported once for the Case, not per document. The engine does not record which document each passing check read, so a pass cannot be attached to a document without new logic. Flags are attached to the document they cite. The answer says so in an `attribution` note. The team should decide whether that is enough or whether the checks need to record their inputs.
- **Step 3, tool:** `verify_documents` in the Go MCP server (one allowlisted GET route; 8 tools in total). The output is the app's facts only, with no image, no document text and no verdict.
- **Step 4, procedure:** `docs/hermes/SOUL.md` rule 12 (the review shape and the forbidden words). No separate skill yet: Hermes's skills toolset is off, so a skill needs its own sign-off.
- **Not built:** Hermes starting a review by itself; borrower follow-up proposals (later, through ADR 0008 and `queue_borrower_sms`).
- **Local setup:** `docs/hermes/local-setup.md`. Eval case 32 is in `evals.md`; Telegram checks H26 to H28 are in `telegram-evals.md`.
