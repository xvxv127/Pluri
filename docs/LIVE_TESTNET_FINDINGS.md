# Hyperliquid live testnet findings, 2026-12-19

These notes summarise the four live testnet stages of the Hyperliquid adapter check on 2026-12-19. They contain no keys, no addresses, no order ids, and no raw replies. Everything observed here is testnet only. Mainnet stays VERIFY.

The check talks only to Hyperliquid testnet. Stage 1 is read-only. Stages 2 to 4 place or attempt orders.

## Stage 1, read-only

What it did: clock probe, credential check, BTC listing, balances, position and open-order counts, recent fills, raw fill cloid counts, and unified account mode. It placed no order.

What was confirmed: the recorded live facts do not include the stage 1 numbers themselves (clock offset, equity, counts).

What stays VERIFY for mainnet: every stage 1 read, including the clock Date header on mainnet.

## Stage 2, resting limit then cancel

What it did: one far-from-market BTC GTC buy of about 12 USD, lookup by client id, open orders, a repeat place with the same id, then cancel by client id, lookup, and open orders.

What was confirmed: the recorded live facts used for later mapping do not quote the stage 2 PASTE lines, so this note does not add a new lookup or cancel observation.

What stays VERIFY for mainnet: resting placement, lookup by client id, same-id replay, and cancel by client id.

## Stage 3, market buy then flatten

What it did: one small BTC market buy, fill reads, then a reduce-only market sell to flatten.

What was confirmed: an IOC limit with a slippage cap filled on testnet, and the position was flattened by a reduce-only market order. Fill rows of `userFillsByTime` carried `cloid` equal to `0x` plus the 32 hex client id when the order was placed with one. Older website fills had no cloid.

What stays VERIFY for mainnet: market placement, fill cloid, and flatten by reduce-only market order. The live run happened before the adapter started surfacing fill client ids; the confirmed fact is the venue cloid on the fill row.

## Stage 4, expected rejections

What it did: one oversized margin order, expected to be rejected, and one small order signed with a throwaway key that is not an approved agent.

What was confirmed: a too-small margin rejection used the per-order text `Insufficient margin to place order. asset=3`. An action signed by a wallet that is not an approved agent returned a top-level error `User or API Wallet 0x<40 hex address> does not exist.`

What stays VERIFY for mainnet: both rejection texts, and the later adapter mapping of those texts.

## Not confirmed by this run

- Mainnet behaviour of any stage.
- That an agent key cannot withdraw.
- Partial immediate-fill reply shape.
- Reuse of a client id after cancel.
