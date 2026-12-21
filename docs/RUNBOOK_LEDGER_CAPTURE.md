# Ledger and staking capture (testnet)

This runbook is for the project owner. The script talks only to Hyperliquid
testnet. It never uses mainnet. It does not sign, place orders, or use a key.

Do not paste keys, addresses, hashes, amounts, order ids, raw replies, or
anything from `apps/api/.env.local`. Do not send screenshots of the terminal.

## Before you start

1. `apps/api/.env.local` must already hold the testnet master address, the
   same way the other capture does. Do not put that value in chat.
2. Use the project virtualenv Python.
3. Run the command from `apps\api`.
4. Paste text only.

## Command

```
.\.venv\Scripts\python.exe scripts\capture_hyperliquid_ledger.py
```

The script takes no arguments. It waits two seconds between requests.

## What to paste back

Paste back ONLY the printed summary lines.

Never attach anything from `apps/api/captures_raw`.

If a line says `shape: unexpected`, or a request was rejected, that is useful
information. Paste the line and stop.

## After it finishes

The raw replies stay in `apps/api/captures_raw/ledger`. That folder is not
committed. Sanitized copies are written under
`apps/api/tests/fixtures/hyperliquid/testnet_ledger` only if the final guard
accepts them. If the script prints `refusing to write sanitized files`, stop
and paste that line.
