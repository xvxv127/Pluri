# How the owner applies the migrations to Supabase

**DRAFT. NOTHING HAS BEEN APPLIED to any real Supabase project. Do not apply until a human has reviewed this runbook and the owner has said go.**

This runbook is for the project owner. Follow it step by step later, after review. Do not apply anything while this page is still a draft.

## What the migrations are

A migration is a SQL file that creates or changes tables in the database. The six files live in `supabase/migrations`. Apply them in the timestamp order below.

| Order | File | What it adds | Tables it creates or changes | Depends on |
|---|---|---|---|---|
| 1 | `20261219154000_engine_schema.sql` | Creates the engine tables that store trading actions, current legs, and the append-only event log. | Creates `engine_actions`, `engine_legs`, and `engine_events`. | None. This is the first file. |
| 2 | `20261219180000_engine_leg_orders.sql` | Creates the table that stores the immutable order spec for each engine leg. | Creates `engine_leg_orders`. | The engine tables from the first file. |
| 3 | `20261219210000_engine_done_status.sql` | Adds the `DONE` status to the existing engine status checks. The file header says it is safe to apply twice. | Changes `engine_legs` and `engine_events`. Creates no new table. | The engine tables from the first file. |
| 4 | `20261220120000_credentials_schema.sql` | Creates the tables that store exchange accounts, encrypted credentials, and the credential audit log. The file header says it does not depend on the engine tables. | Creates `exchange_accounts`, `exchange_credentials`, and `credential_audit`. | Independent of the engine tables, as the file header says. |
| 5 | `20261220150000_pause_flags.sql` | Creates the pause flags and the pause audit log, and inserts the initial global "not paused" row. The file header says it does not depend on the engine or credential tables. | Creates `pause_flags` and `pause_events`. | Independent of the engine and credential tables, as the file header says. |
| 6 | `20261221120000_watch_schema.sql` | Creates the watcher cursor table and the append-only alert log. The file header says it does not depend on the earlier tables. | Creates `watch_cursors` and `watch_alerts`. | Independent of the earlier tables, as the file header says. |

Every table created by these files turns row-level security on and creates no policies. That is default deny: an ordinary role cannot read or write the table. Browser roles `anon` and `authenticated` are revoked if they exist.

## Rules

- Apply **all six** files, in timestamp order, **once each**.
- The third file is safe to apply twice, according to its header. Still apply it once, in order, with the others.
- Never edit a migration that has already been applied.
- Any later change goes in a **new** migration file.
- These files have no down-scripts. Undoing an apply means restoring the database from a backup. Whether backups or point-in-time recovery are available on the owner's Supabase plan is **VERIFY** against the official Supabase docs.

## Before applying

Do not start until every item below is true.

- [ ] A human has reviewed this runbook.
- [ ] A rehearsal has been done on a throwaway Supabase project first. This is recommended.
- [ ] A backup or restore point exists. How to make one on the owner's plan is **VERIFY** against the official Supabase docs.
- [ ] The owner knows which Supabase project is production. Write that down privately. Do not put the project URL, project ref, password, or connection string in this file, in chat, or in Cursor.
- [ ] Nobody is using the app.
- [ ] CI is green on `main`.
- [ ] The `main` commit hash being applied has been recorded.

## How to apply

There are two usual routes:

1. Paste each file into the Supabase SQL editor, one file at a time, in the timestamp order above.
2. Use the Supabase command-line tool to apply the files in that same order.

The exact screens, button names, and commands are **VERIFY** against the official Supabase docs in the deployment stage. This runbook does not invent those names.

The repository does not already document a preferred route. The choice is open.

Use placeholders such as `<project-ref>` if a later reviewed version needs to name a project. Never paste a real project URL, project ref, key, password, account id, or ARN into this runbook.

## After applying

Run this read-only check. It lists the tables in the public schema and whether row-level security is on. It is standard Postgres.

```sql
SELECT tablename, rowsecurity
FROM pg_tables
WHERE schemaname = 'public'
ORDER BY tablename;
```

These eleven tables must all be present, and every one must show row-level security **on**:

- `credential_audit`
- `engine_actions`
- `engine_events`
- `engine_leg_orders`
- `engine_legs`
- `exchange_accounts`
- `exchange_credentials`
- `pause_events`
- `pause_flags`
- `watch_alerts`
- `watch_cursors`

If a table is missing, or row-level security is off: **stop**. Change nothing else. Report it.

## Open item: backend database role

The backend must connect with a database role that bypasses row-level security. Default deny would block any ordinary role. Which Supabase role to use is **VERIFY** against the official Supabase docs.

Browser, `anon`, and `authenticated` roles must have no access to these tables.

## Never do

- Never apply to production first.
- Never paste a database password or connection string into chat or Cursor.
- Never edit a migration.
- Never apply only some of the six files.

## Status of applied migrations

| File | Status |
|---|---|
| `20261219154000_engine_schema.sql` | Not applied |
| `20261219180000_engine_leg_orders.sql` | Not applied |
| `20261219210000_engine_done_status.sql` | Not applied |
| `20261220120000_credentials_schema.sql` | Not applied |
| `20261220150000_pause_flags.sql` | Not applied |
| `20261221120000_watch_schema.sql` | Not applied |
