# Account state watch (M1-b2)

This library watches Hyperliquid approved keys, staking, and vault membership
for one account. It is offline code only. It is not wired into the application.

M1-c (storage, which needs a new migration) is not part of this task.

## Purpose

Poll `extraAgents`, `delegatorSummary` and `userVaultEquities` and raise an
alert when an approved key, a staking balance, or a vault membership changes,
when a reply cannot be read, or when a watcher itself is blind.

## What each watcher compares

- Agents: every approved key whose address is not this account's own agent is
  treated as new. There is no list of known other keys. If the own agent is
  missing, or its `validUntil` is not strictly after the watcher clock, the
  watcher emits OUR_AGENT_MISSING. Address comparison is case-insensitive.
- Staking: after a silent first snapshot, a rise in `delegated` is
  STAKING_DELEGATED_UP. A rise in `totalPendingWithdrawal` or
  `nPendingWithdrawals` is STAKING_WITHDRAWAL_PENDING. Decreases give no event.
- Vaults: after a silent first snapshot, a vault address digest that was not
  in the previous snapshot is VAULT_POSITION_NEW.

## Severity

| Kind | Severity |
|---|---|
| AGENT_ADDED, OUR_AGENT_MISSING, VAULT_POSITION_NEW, STATE_UNPARSEABLE, WATCH_BLIND | HIGH |
| STAKING_DELEGATED_UP, STAKING_WITHDRAWAL_PENDING | MEDIUM |

## Fail closed

- Any approved key other than our own is HIGH, even if it was seen before and
  then removed.
- A missing or expired own agent is HIGH.
- A reply or item that cannot be parsed is STATE_UNPARSEABLE HIGH. Agent
  reported keys, the staking snapshot, and the vault set stay unchanged.
- After three failed reads, each watcher emits one WATCH_BLIND HIGH alert.
- An empty extraAgents list is valid and means our agent is missing.
- An empty vault list is valid.

## Baselines

The first successful staking poll and the first successful vault poll store
the snapshot and emit nothing. Later polls compare against that snapshot.
Agent watching has no silent baseline: an unknown key on the first poll is
already HIGH.

## Day-bucket repeat

OUR_AGENT_MISSING uses a key made from the account ref and the current UTC
day of the watcher clock. While the own agent is still missing or expired,
the alert repeats once a day. STATE_UNPARSEABLE keys also include the day
bucket.

## Cursor

Delivery is at-least-once: cursor state changes only after the sink accepts
the batch. Agent reported keys keep only keys still present in the latest
successful snapshot, so a remove-then-re-add alerts again. Vault digests that
disappear are dropped for the same reason. The caller must run only one poll
per account at a time.

An alert never carries an address, name, amount, hash, or raw reply.

`StateWatcher.poll_all` runs the three watchers. A failure in one does not
stop the others.

## VERIFY

- `extraAgents` is not on the official info pages
- The userVaultEquities item shape: the only capture is an empty list
  (`VAULT_ITEM_SHAPE_CONFIRMED` stays false). An item is accepted only when
  it is an object with a string `vaultAddress`
- Request weights for `delegatorSummary` and `userVaultEquities`

## Known limits

- Polling only. There is no websocket watch.
- Cursors are in memory until M1-c.
- Each poll spends the shared per-IP info rate budget.
