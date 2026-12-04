# Contract changes for team review (2026-12-04, local only)

Status: **approved by Jhonar on 2026-12-04; team sign-off still needed.** The team reviewers have not signed off. CLAUDE.md asks for a teammate's sign-off before any
endpoint, MCP tool or shared name changes. Nothing here is committed. Each item says what changed, who
depends on it, and what to check.

## 1. Document checks: `verify_documents` (ADR 0009)

- **New:** `GET /v2/engine/cases/{id}/verify-documents` (officer-only) and the MCP tool `verify_documents`.
- **Read-only.** Returns each document's requirement and status, the flagged checks that cite it, and each
  check's result (`passed`, `flagged`, `not_checked`) with clause and evidence. No document text, no image.
- **Depends on it:** Hermes (`SOUL.md` rule 12, `ec2-setup.md` tool list, eval H26-H28).
- **Check:** the MCP tool count is now 8; the answer holds no `loan_file_markdown`, no `requested_by`.

## 2. Officer notice text: Case IDs are printed as they are (eval case 34)

- **Changed:** the Case ID in the application and documents notices is no longer masked. Before, a Case ID
  with 9 digits in a row printed as `C10-raXXXXX9191ef`, so `Review <Case ID>` could not find the Case.
- **Depends on it:** Hermes `Review <Case ID>` (ADR 0009) and anyone who copies the ID from Telegram.
- **Check:** only the Case ID and the record IDs are unmasked; borrower text (name, outstanding items)
  is still masked. Other unmasked numbers are still refused by the send guard and the timeline guard.

## 3. Borrower's own papers at application (eval case 33)

- **New:** `POST /v2/engine/cases` also accepts `multipart/form-data`: `application` (the same JSON as
  before), `synthetic_ack` and `files`. JSON is unchanged, so the officer screen and the 6-document demo
  keep attaching the sample set.
- **Depends on it:** the borrower page (`borrower.html`, photo step) and any client that posts an application.
- **Check:** a request with no files or no acknowledgement opens nothing; a retry with the same key returns the
  same Case; visit 1 reads only the files sent.

## 4. Kept papers: attachment store and officer route (ADR 0010, eval case 35)

- **New, switched on by `ATTACHMENT_STORE=local`** (off by default; `.env.example` lists it):
  - `GET /v2/engine/cases/{id}/attachments/{sha256}`: officer-only, returns the paper with its own media type.
    401 when anonymous, 404 when no paper is kept under that hash, 409 when the file no longer matches its hash.
  - `GET /v2/engine/cases/{id}` for officers: a new `attachments` field (file name -> SHA-256). Empty for borrowers.
  - New event kind `attachment_viewed`: payload `officer` and `attachment_sha256` only, never bytes.
- **Depends on it:** the officer screen ("View paper" button, `officer.html`), and the Case timeline readers.
- **Not built:** the database store. Turning the switch on with Postgres is refused with an error.
- **Check:** whether papers should be kept at all (ADR 0010 decision 3), and whether `attachment_viewed`
  should be a new event kind or reuse `officer_viewed`.

## Not changed

- The MCP server's read tools (other than `verify_documents`) and the Hermes allowlist.
- What is sent to the model (live mode is unchanged, and Hard rule 10 still applies to real files).

## Questions for the team

1. Do we accept papers being kept on the local file store, switched on for synthetic data only (ADR 0010)?
2. Do we accept the Case ID being printed unmasked in notices (eval case 34)?
3. Do we accept a multipart request on `POST /v2/engine/cases` for the borrower's own papers?
4. Is `attachment_viewed` the right event for an officer opening a paper?

Reviewer: ______   Date: ______   Decision: ______
