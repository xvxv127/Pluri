# Hyperliquid live testnet findings, 2026-12-19

These notes summarise the live testnet stages of the Hyperliquid adapter check on 2026-12-19. The stages were run by the project owner from the live check script. They contain no keys, no addresses, no order ids, and no raw replies. Everything observed here is testnet only. Mainnet stays VERIFY.

The check talks only to Hyperliquid testnet. Stage 1 is read-only. Stages 2 to 4 place or attempt orders. Stage 5 changes BTC leverage and then restores it. Stages 3 and 4 were each run twice: once before PR #51, and once after PR #51.

## Stage 1, read-only

What it did: clock probe, credential check, BTC listing, balances, position and open-order counts, recent fills, raw fill cloid counts, and unified account mode. It placed no order. It was run twice.

What was confirmed: clock probe offsets were -440 ms and 11 ms. The exchange Date header has whole-second resolution, so the offset varies within about one second. `validate_credentials` was ok, and the agent was valid with 88 days left. BTC was listed. Equity was about 1000 USD. Account mode was unified. Recent fills were 2, and none had a cloid key; those were older fills made in the web app. The first run showed 1 position and 1 open order left over from earlier manual testing: an old resting BTC buy limit and a small ETH long. The open order was cancelled in the web app. The second run showed 0 open orders and 1 position, the ETH long, which does not block the later stages.

A later stage 1 leverage probe on 2026-12-19 read activeAssetData for BTC. The reply keys were availableToTrade, coin, leverage, markPx, maxTradeSzs, user. leverage type was cross and leverage value was 20. No amounts from that reply are recorded here.

What stays VERIFY for mainnet: every stage 1 read, including the clock Date header on mainnet.

## Stage 2, resting limit then cancel

What it did: one far-from-market BTC GTC buy of about 12 USD, lookup by client id, open orders, a repeat place with the same id, then cancel by client id, lookup, and open orders.

What was confirmed: all checks passed. `place_order` status was OPEN. Lookup by client id found the order. `get_open_orders` contained it, and its `client_order_id` equalled the id that was sent. A repeat place with the same id returned the same order, and the open-order count stayed 1. `cancel_order` returned CANCELLED. Lookup after cancel was terminal. `get_open_orders` was empty.

What stays VERIFY for mainnet: resting placement, lookup by client id, same-id replay, and cancel by client id.

## Stage 3, market buy then flatten

What it did: one BTC market buy of about 12 USD with a 100 bps slippage cap, fill reads, then a reduce-only market sell. It was run twice.

What was confirmed, both runs: the refusal check was clear, the market buy was FILLED, a new fill existed, the raw fill row had a cloid key, that cloid equalled our id, and the final position was 0. Older website fills still had no cloid.

First run, before the adapter read fill cloids: the adapter's fill client id was None.

Second run, after PR #51: the adapter's fill client id equalled our id.

What stays VERIFY for mainnet: market placement, fill cloid, adapter surfacing of that client id, and flatten by reduce-only market order.

## Stage 4, expected rejections

What it did: one oversized buy of about 200 times equity, expected to be rejected for margin, and one small order signed with a throwaway wallet that is not an approved agent. It was run twice.

What was confirmed, both runs: 4a was rejected for margin. 4b was rejected as not an approved agent.

First run, before mapping: both were `ExchangeRejected`. The venue texts were `Insufficient margin to place order. asset=3` and `User or API Wallet 0x<40 hex address> does not exist.`

Second run, after PR #51: 4a was `InsufficientMargin` with the fixed message `hyperliquid margin is not enough`. 4b was `AuthFailed` with the fixed message `hyperliquid signing wallet is not an approved agent`. No address appeared anywhere.

What stays VERIFY for mainnet: both rejection texts, and the adapter mapping of those texts.

## Leverage (2026-12-19, testnet)

These are real live testnet results from the same day. They are not simulated.

Stage 1 probe: activeAssetData keys were exactly availableToTrade, coin, leverage, markPx, maxTradeSzs, user. BTC and ETH leverage were both `{type: cross, value: 20}`. No amounts from those replies are recorded here.

Stage 5 round trip PASSED: BTC started at cross 20, was set to cross 5, was read back as cross 5, was restored to cross 20, and was read back as 20.

The live updateLeverage reply was accepted by our strict parser: status ok, response type default.

Still unknown (VERIFY):
- The live rejection text for a bad updateLeverage.
- The real rate-limit weight of activeAssetData. The adapter assumes 20.
- Mainnet behaviour of the leverage read, the updateLeverage send, and the stage 5 round trip.

## cancel_all (2026-12-19, testnet)

These are real live testnet results from the same day. They are not simulated.

Run A, stage 6 with no website order: two Pluri BTC limit orders were placed, and the open order count after placement was 2. cancel_all returned CANCELLED 2, REJECTED 0, UNKNOWN 0, NOT_SENT 0, and local_unresolved false. The cancel-by-order-id reply was accepted by the parser. An independent read showed zero open orders. A second cancel_all on the empty account returned zero items. There is no send counter live, so "sent nothing" is inferred. The stage ended PASS.

Run B, stage 6 with --include-website-order: one order was placed by hand on the testnet website, plus two Pluri orders, for three open orders. One cancel_all cancelled all three (CANCELLED 3, others 0). Exactly one item had client_order_id None. Zero open orders remained afterwards. The stage ended PASS.

Still unknown (VERIFY):
- The exchange error texts for a failed cancel by order id.
- The real maximum cancel batch length. We use 50.
- The real rate-limit weight of the cancel action for large batches, and of frontendOpenOrders.
- Behaviour when the account has a spot or other non-perpetual open order. get_open_orders, and therefore cancel_all, refuse before sending.
- All mainnet behaviour.

## close_position (2026-12-19, testnet)

These are real live testnet results from the same day. They are not simulated.

Stage 7 passed. A BTC market BUY of about 24 USD notional (IOC with a 100 bps cap) was FILLED and produced a BTC long. close_position of exactly half the position was FILLED and the other half remained. close_position with quantity None was FILLED and no BTC position remained. Repeating the full close with the same client id returned the same exchange order id, left no BTC position and did not grow the BTC fill count. Live has no send counter, so "sent nothing" is inferred. close_position with max_slippage_bps None and close_position on a flat account were both refused with ValidationFailed. The existing ETH position was untouched.

Still unknown (VERIFY):
- The live rejection text for a rejected reduce-only close.
- The IOC partial-fill reply shape.
- Behaviour for positions smaller than the 10 USD minimum.
- The real rate-limit weights.
- All mainnet behaviour.

## Not confirmed by this run

- Mainnet behaviour of any stage.
- That an agent key cannot withdraw.
- Partial immediate-fill reply shape.
- Reuse of a client id after cancel.
- The live rejection text for a bad updateLeverage.
- The real rate-limit weight of activeAssetData (assumed 20).
- Mainnet leverage reads and mainnet updateLeverage.
