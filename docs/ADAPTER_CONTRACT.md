# Adapter contract suite

This suite checks that an exchange adapter behaves the way Pluri expects, before that adapter is allowed to touch a real account. It does not place orders on a live exchange. It does not describe how Hyperliquid, MEXC, or any other venue works. Those facts stay in `docs/EXCHANGE_MATRIX.md`, and only after they are confirmed.

The tests live in `apps/api/tests/exchanges/contract/`. Each test talks to a harness, not to a particular exchange. The fake exchange is the harness in the list today. It runs twice: once in one-way mode and once in hedge mode.

## How to add a new exchange

1. Write a harness in `apps/api/tests/exchanges/contract/` that implements `ContractHarness` and, for a real adapter, `FaultInjector` in `harness.py`.
   - `make_adapter()` returns a fresh adapter.
   - `make_session(account_ref)` returns a test session for one account.
   - `secret_values()` lists every secret string those sessions contain.
   - `instruments()` returns at least one instrument that can be traded.
   - `set_market(symbol, mid_price, spread)` prepares a price so orders can be tested.
   - `account_position_mode(account_ref)` is the mode that account is really in.
   - `seed_account(account_ref, balance)` sets that account's margin balance.
   - `make_session_with_withdrawal_permission()` returns a session whose key is marked as allowed to withdraw, or `None` when the venue cannot express that.
   - `fault_injector` simulates timeouts, rejects, partial fills, delays and a dropped connection from recorded or replayed venue responses. A real adapter must supply one. It must not leave `fault_injector` as `None`.
2. Build the adapter from recorded venue responses or from that venue's testnet. The suite must not call the public internet.
3. Add the harness to `HARNESSES` in `harness_list.py`.
4. From `apps/api`, run `ruff check .` and `pytest`.
5. Every test that is not skipped must pass. Fix the adapter until they do. Do not weaken a test to hide a failure.

## What a skipped test means

A test marked `needs_faults` is skipped only when that harness has no fault injector. For a real adapter that skip is not allowed: the harness must supply a fault injector built on recorded or replayed venue responses. The skip does not mean the rule passed.

A single fault pair can also skip when that operation does not support that fault kind. The skip reason names the operation and the kind. That is the only skip a real adapter may have inside `needs_faults`, and only for a kind that venue cannot produce.

The skips for `TIMEOUT_AFTER_SEND` on read operations are specific to the fake. A real adapter must test a lost response on a read and get a `TradingError`.

The fake harness must provide a fault injector. A skip of a whole `needs_faults` test on the fake harness means coverage was lost, and that is a failure to fix.

`make_session_with_withdrawal_permission()` may skip only when the harness returns `None`.

## Before real accounts

No adapter is enabled for real accounts until it passes this suite on its recorded responses or its testnet fixtures. Passing the fake harness is not a substitute for that run.

Before it is enabled, its harness must also include recorded multi-page responses proving `get_fills`, `get_open_orders` and `get_positions` follow pagination until the result is complete.

## What this suite does not cover yet

- Pagination across more than one page of fills, open orders or positions.
- Rate-limit budgets and how weight is spent over time.
- Real network behaviour: timeouts, disconnects and retries against a live venue.
