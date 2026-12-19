# Live testnet check for the Hyperliquid adapter

This runbook is for the project owner. Run every command from `apps/api`.
The script talks only to Hyperliquid testnet. It never uses mainnet.

Do not paste keys, addresses, order ids, or raw exchange replies back.

## Before you start

1. `apps/api/.env.local` must already hold the testnet master address, agent
   address, and agent key. Do not put those values in chat.
2. Use the project virtualenv Python.
3. Run the stages in order. Stop if a stage prints `STAGE FAIL` or
   `MANUAL CHECK NEEDED`.
4. Each stage takes under a minute.
5. Never press Ctrl+C or close the window during a stage. If that happens
   anyway, run stage 1 afterwards and tell me. Its open orders and positions
   counts show what is left.
6. Paste text only. Do not send screenshots of the terminal.
7. If a line says `STAGE FAIL`, paste the `PASTE` block and stop.

## Commands

Dry run. Prints the plan and sends nothing:

```
.\.venv\Scripts\python.exe scripts\check_hyperliquid_adapter_live.py
```

Stage 1, read-only:

```
.\.venv\Scripts\python.exe scripts\check_hyperliquid_adapter_live.py --run --stage 1
```

Stage 2, resting BTC limit, then cancel:

```
.\.venv\Scripts\python.exe scripts\check_hyperliquid_adapter_live.py --run --allow-orders --stage 2
```

Stage 3, small BTC market buy, then flatten:

```
.\.venv\Scripts\python.exe scripts\check_hyperliquid_adapter_live.py --run --allow-orders --stage 3
```

Stage 4, expected rejections:

```
.\.venv\Scripts\python.exe scripts\check_hyperliquid_adapter_live.py --run --allow-orders --stage 4
```

Stage 5, BTC leverage round trip:

```
.\.venv\Scripts\python.exe scripts\check_hyperliquid_adapter_live.py --run --allow-orders --stage 5
```

Stage 5 changes BTC leverage on the testnet account, then puts it back.
It refuses to start unless BTC leverage is cross, there is no open order,
and there is no BTC position. It sets BTC to cross 5, or to cross 4 if
the starting value is already 5. It reads that value back, restores the
starting leverage, and reads it back. If the first send is unclear, it
waits until that send is conclusive (about 20 seconds) before deciding
whether a restore send is needed. It places no order.

PASS looks like `STAGE PASS`, with PASS lines for the test leverage and
for the restored starting value. The PASTE block must not contain a key,
an address, or an order id.

If stage 5 prints `MANUAL CHECK NEEDED (BTC leverage may have changed)`
or `MANUAL CHECK NEEDED (BTC leverage may still be at the test value)`,
stop. Do not retry. BTC leverage on the testnet account may no longer be
the starting value. Run stage 1 and paste its block. Tell me the line
appeared. Do not change leverage by hand unless I ask.

Stage 6, cancel every open order:

```
.\.venv\Scripts\python.exe scripts\check_hyperliquid_adapter_live.py --run --allow-orders --stage 6
```

Stage 6 with one website order you placed by hand just before:

```
.\.venv\Scripts\python.exe scripts\check_hyperliquid_adapter_live.py --run --allow-orders --stage 6 --include-website-order
```

Stage 6 places two small far-from-market BTC buy orders, then calls
cancel_all once. cancel_all cancels EVERY open order on the account.
Without the flag it refuses unless there are zero open orders. With the
flag it expects exactly one open order that you placed on the website,
with no Pluri client id. It never retries cancel_all. After a clear
cancel it reads open orders again and calls cancel_all once more on the
empty account, which must send nothing.

PASS looks like `STAGE PASS`, with `cancel by order id reply ok` and
zero open orders afterwards. The PASTE block must not contain a key,
an address, an order id, a price, or a size.

If stage 6 prints `MANUAL CHECK NEEDED`, stop. Do not retry. An order
may still be open. Run stage 1 and paste its block.

Stage 7, close a small BTC position:

```
.\.venv\Scripts\python.exe scripts\check_hyperliquid_adapter_live.py --run --allow-orders --stage 7
```

Stage 7 opens a BTC long of about 24 USD, closes half of it, then closes
the rest. It then repeats the full close with the same client id, and
checks two refusals that must send nothing. It refuses to start if a BTC
position or any open order already exists. It never touches an existing
ETH position. After a clear failure it may send one cleanup close. After
an unclear send it sends no cleanup order.

PASS looks like `STAGE PASS`, with PASS lines for the BTC long, the half
close, the full close, the replay, and both refusals. The PASTE block
must not contain a key, an address, an order id, a price, a size, or an
amount.

If stage 7 prints `MANUAL CHECK NEEDED (a BTC position may remain)`,
stop. Do not retry. A BTC position may still be open. The script waits,
reads positions, and prints whether a BTC position is present or absent.
It does not send a cleanup order. Run stage 1 and paste its block.

## What to paste back

The script prints one `PASTE` ... `END PASTE` block. Paste that whole block
and nothing else. That block has no key, no address, and no order id.

## If you see MANUAL CHECK NEEDED

Stop. Do not run the next stage. Do not retry the script. Tell me that the
line appeared and paste the `PASTE` block only.

If a line says `MANUAL CHECK NEEDED` because an order may be open: do not
run any other stage. Run stage 1 (it prints the count of open orders and
positions) and paste its block. To remove a leftover testnet order or
position, use the Hyperliquid testnet web app with the same wallet
(Open Orders, Cancel), or tell me and I will give you a small safe cleanup
script. Never trade on mainnet for this.

## Stage order

Dry run

1. Stage 1
2. Stage 2
3. Stage 3
4. Stage 4
5. Stage 5
6. Stage 6
7. Stage 7
