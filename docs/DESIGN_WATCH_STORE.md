# Watch store (M1-c)

This library stores watcher cursors and the alert log. It is offline code
only. It is not wired into the application.

## Tables

`watch_cursors` holds one JSON state document per account and watcher
(`LEDGER`, `AGENTS`, `STAKING`, `VAULTS`). The primary key is
`(account_ref, watcher)`. `row_version` starts at 0 and must increase by
exactly 1 on every update. Delete and truncate are rejected.

`watch_alerts` is the append-only alert log and the delivery outbox. Each
row stores the account ref, kind, severity, event time, and a SHA-256
`event_key`. The unique key is `(account_ref, event_key)`. Delete and
truncate are rejected. The only columns that may change later are
`delivered_ms`, `attempts` and `last_attempt_ms`.

Both tables have row-level security on and no policies.

## Alerts first, cursor second

The watchers already emit alerts before they move the in-memory cursor.
The store keeps that order. If the process crashes after the alerts are
written and before the cursor is saved, the next poll repeats the same
events. The unique key makes that replay harmless: the second insert adds
no new rows.

## Outbox

`list_undelivered` returns undelivered alerts oldest first.
`record_attempt` increases `attempts`. `mark_delivered` sets `delivered_ms`
once. There is no delivery sender in this task.

## Conflicts

One process should poll one account at a time. `save_cursor` still uses
`row_version`. A first save inserts. A later save updates only when the
expected version matches. A mismatch raises CursorConflict and does not
overwrite the row.

## Not included

- No delivery sender
- No rate limit
- No scheduler
- No cleanup rule

Alerts are kept forever during the closed beta. A retention rule is needed
before real customers.
