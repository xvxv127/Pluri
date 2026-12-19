# Engine live testnet check

This runbook is for the project owner. The script talks only to Hyperliquid
testnet. It never uses mainnet. It uses a temporary in-memory store, not the
database.

Do not paste keys, addresses, order ids, prices, sizes, leverage values, or
anything from `apps/api/.env.local` or `apps/api/captures_raw`.

## Before you start

1. `apps/api/.env.local` must already hold the testnet master address, agent
   address, and agent key. Do not put those values in chat.
2. Use the project virtualenv Python.
3. Run the stages in this order: **1, then 2, then 5, then 3, then 4**.
   The test account may already hold an ETH position, and stage 1 opens one.
   The leverage check refuses with POSITION_OPEN before it looks at orders,
   so stage 5 (close) must run before stage 3. Then stage 3 can prove the
   OPEN_ORDERS refusal on a flat account. Stage 4 needs no position and no
   open order.
   On a flat account, stage 3 should show PRESEND_REFUSED with OPEN_ORDERS.
   If the account still holds a position, stage 3 shows PRESEND_REFUSED with
   POSITION_OPEN. That is a PASS, but it means the OPEN_ORDERS branch was
   not exercised live.
4. Stop if a stage prints `STAGE FAIL` or `MANUAL CHECK NEEDED`.
5. Never press Ctrl+C or close the window during a stage.
6. Paste text only. Do not send screenshots of the terminal.
7. Testnet books can be thin. A small order may fill oddly, rest, or be
   rejected. If that happens, stop and paste only the summary lines.

## Open the terminal

In Cursor, press **Ctrl+`** to open the terminal. Then go to the API folder:

```
cd apps\api
```

## Commands

Run one stage at a time. After each command the script asks you to type a
confirmation. Nothing is sent until you type that line exactly.

Stage 1, small ETH market buy through the engine:

```
.\.venv\Scripts\python.exe scripts\engine_live_check.py --stage 1
```

Stage 2, far ETH limit order, then cancel:

```
.\.venv\Scripts\python.exe scripts\engine_live_check.py --stage 2
```

Stage 5, close the ETH position from stage 1:

```
.\.venv\Scripts\python.exe scripts\engine_live_check.py --stage 5
```

Stage 3, refuse leverage while an order is open, then cancel all ETH orders:

```
.\.venv\Scripts\python.exe scripts\engine_live_check.py --stage 3
```

Stage 4, change ETH leverage and put it back. Run this last, after stage 3:

```
.\.venv\Scripts\python.exe scripts\engine_live_check.py --stage 4
```

## What the confirmation looks like

For stage 1 the script prints:

```
stage 1 will send real TESTNET orders
type YES STAGE 1 SEND REAL TESTNET ORDERS to continue
```

Type exactly:

```
YES STAGE 1 SEND REAL TESTNET ORDERS
```

and press Enter. For the other stages, use the same words with that stage
number. If you type anything else, the script refuses and sends nothing.

## What PASS and FAIL mean

`STAGE PASS` means every step of that stage matched the expected status and
result code.

`STAGE FAIL` means a step did not match. The script stops. It does not retry
and it does not send another order.

The `PASTE` block contains only stage names, statuses, result codes, reason
codes, and PASS/FAIL lines.

## What to paste back

Paste only the `PASTE` block, from the line `PASTE` through `END PASTE`.

Never paste:

- anything from `apps/api/.env.local`
- anything from `apps/api/captures_raw`
- keys, addresses, order ids, prices, sizes, or leverage values

The script saves raw venue replies under `apps/api/captures_raw`. Those files
must never be attached to chats.

## If a stage stops half way

Do not run the next stage. Do not retry the failed stage unless asked.

Look at the `cleanup` line. It says what may still be left on the account.

- If an ETH order may still be open, cancel it by hand on the Hyperliquid
  testnet website.
- If an ETH position may still be open, close it by hand on that same
  testnet website.
- If stage 4 says leverage may have changed, set ETH leverage back by hand
  only if asked.

Then paste the `PASTE` block and stop.
