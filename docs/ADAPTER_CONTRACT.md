# Adapter contract suite

This suite checks that an exchange adapter behaves the way Pluri expects, before that adapter is allowed to touch a real account. It does not place orders on a live exchange. It does not describe how Hyperliquid, MEXC, or any other venue works. Those facts stay in `docs/EXCHANGE_MATRIX.md`, and only after they are confirmed.

The tests live in `apps/api/tests/exchanges/contract/`. Each test talks to a harness, not to a particular exchange. The fake exchange is the harness in the list today. It runs twice: once in one-way mode and once in hedge mode.

## How to add a new exchange

1. Write a harness in `apps/api/tests/exchanges/contract/` that implements the same methods as the fake harness:
   - `make_adapter()` returns a fresh adapter.
   - `make_session(account_ref)` returns a test session for one account.
   - `instruments()` returns at least one instrument that can be traded.
   - `set_market(symbol, mid_price, spread)` prepares a price so orders can be tested.
   - `fault_injector` is either an object that can simulate failures, or `None` when this adapter cannot do that.
2. Build the adapter from recorded venue responses or from that venue's testnet. The suite must not call the public internet.
3. Add the harness to the harness list that the tests already loop over.
4. From `apps/api`, run `ruff check .` and `pytest`.
5. Every test that is not skipped must pass. Fix the adapter until they do. Do not weaken a test to hide a failure.

## What a skipped test means

A test marked `needs_faults` is skipped only when that harness has no fault injector. The skip means "this adapter cannot simulate a timeout, a reject, a partial fill, or a dropped connection here." It does not mean the rule passed.

The fake harness must provide a fault injector. Its tests are not allowed to skip. A skip on the fake harness means coverage was lost, and that is a failure to fix.

## Before real accounts

No adapter is enabled for real accounts until it passes this suite on its recorded responses or its testnet fixtures. Passing the fake harness is not a substitute for that run.
