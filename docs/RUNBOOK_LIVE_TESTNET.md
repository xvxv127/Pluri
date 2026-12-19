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

1. Dry run
2. Stage 1
3. Stage 2
4. Stage 3
5. Stage 4
