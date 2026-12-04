# ADR 0011: Keep the borrower's papers in the database store (Neon)

Status: approved by Jhonar on 2026-12-04; team sign-off still needed. Not accepted. Synthetic data only, as ADR 0010.
Builds on ADR 0010, which keeps papers in the local file store only and refuses `ATTACHMENT_STORE=local`
on Postgres. Nothing here is built yet.

## Context

ADR 0010 keeps the borrower's papers in `<CASE_STORE_DIR>/<case_id>/attachments/<sha256>`. The pilot
database (Neon, Postgres) has no such store, so turning the switch on with `DATABASE_URL` set is refused.
The team asked for an attachment store in a data store (2026-12-04). This ADR proposes that store.

## Decision (proposed)

1. **Opt-in, as ADR 0010.** Nothing is kept unless `ATTACHMENT_STORE` is set to a database value agreed by
   the team. The default keeps today's behaviour.
2. **Table.** One table, `case_attachments`: `case_id` (FK to the Case, `ON DELETE CASCADE`), `sha256`
   (primary key with `case_id`), `file_name`, `media_type`, `byte_size`, `encrypted_bytes` (`bytea`),
   `created_at`. The bytes are keyed by SHA-256 of the plain bytes, so the timeline hash still finds them.
3. **Encryption at rest, in the app.** The bytes are encrypted before they are written, with a key that is
   not in the database. Key source and rotation are an open question (see below). A read that fails to
   decrypt, or whose plain bytes do not match `sha256`, is refused (409), as ADR 0010 does on disk.
4. **Retention.** Deleting a Case deletes its rows by cascade. The existing purge (`CASE_RETENTION_DAYS`,
   whole Cases only) therefore removes the papers too. No other delete path.
5. **Reading.** The same officer-only route and `attachment_viewed` event as ADR 0010. The borrower's
   routes never serve a kept file. The event payload holds the officer and the hash, never the bytes.
6. **Migration.** Additive: a new table, created by the schema step the app already runs. Existing Cases
   have no papers in the database; nothing is copied from the local store.
7. **Real papers stay out.** CLAUDE.md Hard rule 10 still applies. Real borrower files are not stored until
   the pilot bank's compliance team approves.

## Open questions for the team

- **Key:** where the encryption key lives (an environment variable on the host, or a managed key service),
  who can read it, and how it is rotated. Until this is answered the table is not built.
- **Size:** how large the Neon database may grow with papers in it, and whether to cap the file size per
  upload (ADR 0010 has no cap).
- **Backups:** whether Neon backups hold the encrypted papers, and for how long; this must match the
  retention in point 4.
- **Read path:** whether reads should stream from the database or be capped in size.

## Consequences

- Hard rules 8 and 9 hold as in ADR 0010: every read is on the timeline, and the timeline and notices hold
  no bytes.
- Contract change: the new table and the attachment route's behaviour on Postgres (currently refused).
  Teammates review both before any code is written.
- Not in this ADR: any change to what is sent to the model, and any use of the papers for decisions.
