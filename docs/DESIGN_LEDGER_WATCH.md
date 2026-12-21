# Ledger watch (M1-b1)

This library watches Hyperliquid ledger events for one account. It is offline
code only. It is not wired into the application.

M1-b2 (approved-key changes, staking and vault snapshots) and M1-c (storage,
which needs a new migration) are not part of this task.

## Purpose

Poll `userNonFundingLedgerUpdates` and raise an alert when money or a vault
position moves, when an item cannot be read, or when the watcher itself is
blind.

## Severity

| Kind | Severity |
|---|---|
| TRANSFER_OUT, SPOT_TRANSFER_OUT, TRANSFER_UNCLEAR, WITHDRAWAL, VAULT_DEPOSIT, UNKNOWN_TYPE, UNPARSEABLE, PAGING_STUCK, PAGING_LIMIT, WATCH_BLIND | HIGH |
| SUB_ACCOUNT_OUT, VAULT_WITHDRAW, LIQUIDATION | MEDIUM |
| TRANSFER_IN, SPOT_TRANSFER_IN, SUB_ACCOUNT_IN, DEPOSIT, VAULT_OTHER, BOOKKEEPING | LOW |

## Direction

The real testnet capture used `internalTransfer` for money moving between
accounts. The same type is used for money coming in and going out. Direction
is decided by comparing this account's address with `user` (the sender) and
`destination`. The same rule is used for `spotTransfer` and
`subAccountTransfer`.

## Fail closed

- An unknown delta type is HIGH.
- An item that cannot be parsed is HIGH. Other items in the same reply are
  still classified.
- After three failed reads, the watcher emits one WATCH_BLIND HIGH alert.
- If paging makes no progress, it emits PAGING_STUCK. If the page cap is
  reached, it emits PAGING_LIMIT.

## Cursor

A new cursor starts at the time the account was connected, so older history
is not alerted. The exchange `startTime` is inclusive, so events at the
boundary timestamp are de-duplicated by event key. Delivery is at-least-once:
the cursor moves only after the sink accepts the batch. The caller must run
only one poll per account at a time.

An alert never carries an address, amount, hash, or raw reply.

## VERIFY

- Delta type names other than `internalTransfer`
- Reply order
- The real 500-element cap and paging behaviour
- Ledger request weight
- Whether the ledger shows which key signed an event
