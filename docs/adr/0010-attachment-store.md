# ADR 0010: Keep the borrower's uploaded papers in a store

Status: proposed, 2026-12-04. Local file store only, switched on by `ATTACHMENT_STORE=local`. Off by default.
Not accepted for the database store or for any real borrower file.

## Context

Until now RuriBot keeps no document bytes: an upload is read, its reading and its SHA-256 go on the Case
timeline, and the file is deleted when the request ends (`case_engine.py`, eval cases 30 and 33). An
officer therefore cannot open the papers themselves; the document-images route only shows synthetic
samples found by hash.

Borrowers now attach their own papers when they apply (eval case 33), so officers need the papers
themselves to check them. The team asked for an attachment store in a data store (2026-12-04).

## Decision

1. **Opt-in.** Nothing is kept unless `ATTACHMENT_STORE=local` is set. The default keeps the current
   behaviour, so the existing "bytes are never kept" tests and the demo are unchanged.
2. **Where.** Local file store only, in the Case's own folder: `<CASE_STORE_DIR>/<case_id>/attachments/<sha256>`.
   The name is the SHA-256 of the bytes, so the file is found by the hash the timeline already records,
   and a file that changes on disk is detected (served as 409, never as a different paper).
3. **What is kept.** Only files the app has read: the upload after the synthetic acknowledgement and a
   successful read. Copies of synthetic samples are kept too, as uploads.
4. **Retention.** The attachment folder sits inside the Case folder, so the existing retention purge
   (`CASE_RETENTION_DAYS`, whole Cases only) removes the papers with their Case. Nothing else deletes them.
5. **Reading.** A new officer-only route `GET /v2/engine/cases/{id}/attachments/{sha256}` (gate.py).
   Each read is logged on the timeline as `attachment_viewed`, with the officer's name and the hash, never
   the bytes. The borrower's own routes never serve a kept file.
6. **Not yet.** The database store (Neon). Turning the switch on there is refused with a clear error until a
   follow-up ADR builds it: an encrypted `bytea` table keyed by SHA-256, deleted with its Case.
7. **Real papers stay out.** CLAUDE.md Hard rule 10: real borrower files are not stored until the pilot
   bank's compliance team approves. This switch is for synthetic data only, on this machine.

## Consequences

- Hard rule 8 holds: every read of a kept paper is on the timeline. Hard rule 9 holds: the timeline holds no
  bytes, and the notices hold no paper text.
- It reverses the "bytes never kept" design for the local store. Its tests move from "no bytes kept" to "no
  bytes in the timeline, and bytes kept only when switched on".
- Contract change: a new officer route and a new event kind (`attachment_viewed`). Teammates should review
  both before the database store is built.
- Not in this ADR: encryption at rest, a database table, and any change to what is sent to the model.

## Related

- ADR 0009 (documents are data, checked by code); eval case 30 (officer sees a sample image only).
- `docs/hermes` is unaffected: Hermes does not read attachments (ADR 0009 keeps its tools to the read set).
