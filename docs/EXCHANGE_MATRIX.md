# Exchange capability matrix

Status as of 2026-12-06. Status values: **CONFIRMED** (read in official documentation), **THIRD-PARTY** (seen only in a non-official source), **VERIFY** (not yet confirmed). Nothing marked VERIFY may be built on until it is confirmed from official documentation or a testnet or low-limit real call.

## Hyperliquid

Official docs: https://hyperliquid.gitbook.io/hyperliquid-docs

| Topic | Finding | Status |
|---|---|---|
| Authentication | No API key and secret. The user's main wallet approves an API (agent) wallet that signs requests. We store only the agent key. | CONFIRMED |
| Reading account data | Queries must use the real account address, not the agent address. | CONFIRMED |
| Nonces | Tracked per signer (the agent wallet). The 100 highest are stored; each new nonce must exceed the smallest stored one, be unused, and lie within 2 days before to 1 day after block time. Use an atomic counter per agent wallet. | CONFIRMED |
| Sub-accounts | One agent wallet signing for several sub-accounts shares one nonce set. Use one agent wallet per account or sub-account. | CONFIRMED |
| Agent lifecycle | Agent wallets can be deregistered, can expire, and are pruned if the registering account has no funds. Never reuse an agent address. We need an agent_expired state and a renewal flow. | CONFIRMED |
| Agent cannot withdraw | Required for our no-withdrawal promise. | VERIFY |
| Client order ID | Optional 128-bit hex string on orders. Live testnet 2026-12-19: userFillsByTime rows carry `cloid` equal to `0x` plus the 32 hex client id when the order was placed with one. Older website fills have no cloid. | OBSERVED LIVE ON TESTNET 2026-12-19. VERIFY on mainnet |
| Open orders carry the client id | frontendOpenOrders rows carried our cloid. | OBSERVED LIVE ON TESTNET 2026-12-19. VERIFY on mainnet |
| Order lookup by client order ID | Info endpoint orderStatus accepts an order ID or a client order ID; an unknown order returns unknownOid. Observed live on testnet 2026-12-18: the client id may be sent in the oid field, and the reply returns that client id on the order. | OBSERVED LIVE ON TESTNET 2026-12-18 |
| Cancel by client order ID | cancelByCloid cancelled our resting order and the lookup afterwards showed CANCELLED. | OBSERVED LIVE ON TESTNET 2026-12-19. VERIFY on mainnet |
| Cancel by order ID | Official action {"type":"cancel","cancels":[{"a":asset,"o":oid}]}. Reply statuses are "success" or {"error": text}. Pluri cancel_all is supported on Hyperliquid by exchange order id and returns a per-order result. It cancels perpetual orders only; non-perpetual open orders are counted and left in place. Live-confirmed on testnet 2026-12-19, including a website order without a Pluri id. Batch size 50 is conservative. | OBSERVED LIVE ON TESTNET 2026-12-19. Mainnet VERIFY. Batch limit VERIFY |
| Order features | ALO, IOC and GTC limit orders; trigger orders for TP/SL (market or limit); reduce-only; optional builder fee argument. | CONFIRMED |
| Market orders | An IOC limit with a slippage cap filled on testnet, and the position was flattened by a reduce-only market order. | OBSERVED LIVE ON TESTNET 2026-12-19. VERIFY on mainnet |
| Close position | Supported on Hyperliquid as a reduce-only IOC market order with a mandatory slippage cap and optional partial quantity. One-way mode only. Live-confirmed on testnet 2026-12-19. | OBSERVED LIVE ON TESTNET 2026-12-19. Mainnet VERIFY |
| Leverage and margin read (activeAssetData) | Live testnet 2026-12-19: reply keys availableToTrade, coin, leverage, markPx, maxTradeSzs, user. leverage is {type, value} with type a string and value a JSON number. Default for a fresh coin was cross 20. Weight assumed 20. | OBSERVED LIVE ON TESTNET 2026-12-19. VERIFY on mainnet |
| Set leverage (updateLeverage) | Official exchange action {type, asset, isCross, leverage}. Reply {status: ok, response: {type: default}}. Leverage must be within the coin limits. Pluri set_leverage is supported for cross only. Isolated is NotSupported. Live testnet 2026-12-19: BTC cross 20 was set to cross 5, read back as cross 5, restored to cross 20, and read back as 20. The live success reply was accepted by the strict parser. The live rejection text for a bad updateLeverage is still unknown. | OBSERVED LIVE ON TESTNET 2026-12-19. Mainnet VERIFY |
| Builder fee terms | Fee mechanics and terms for revenue sharing. | VERIFY |
| Testnet | REST https://api.hyperliquid-testnet.xyz, WebSocket wss://api.hyperliquid-testnet.xyz/ws | THIRD-PARTY (community docs), VERIFY |
| Mainnet endpoints | REST https://api.hyperliquid.xyz, WebSocket wss://api.hyperliquid.xyz/ws | CONFIRMED |
| IP rate limits | REST weight 1,200 per minute; most info requests weigh 20; exchange requests weigh 1 plus floor(batch length / 40); 100 WebSocket connections; 1,000 subscriptions; 2,000 messages per minute; 100 simultaneous in-flight post messages. | CONFIRMED |
| WebSocket private streams | Maximum 10 unique users across user-specific subscriptions. Whether this is per IP is not confirmed. | CONFIRMED limit, VERIFY scope |
| Address rate limits | 10,000 initial requests, plus 1 request per USDC traded cumulatively; when exhausted, 1 request per 10 seconds; a batch of n orders counts as n; cancels have a higher allowance; sub-accounts count as separate users. | CONFIRMED |
| Open order limit | 1,000 per user plus 1 per 5M USDC volume, capped at 5,000. | CONFIRMED |
| Tick and lot sizes | A perp price is valid when it is positive and either an integer, or it has at most 5 significant figures and at most (6 − szDecimals) decimal places. When the integer part has 5 or more digits, only a whole number is valid. Size: at most szDecimals decimal places. Source: https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/tick-and-lot-size | CONFIRMED |
| Price 97000.5 with szDecimals 5 | A third-party guide says 97000.5 is valid. The official text says it is invalid, because it is not an integer and it has more than 5 significant figures. Test with a real testnet order later. | VERIFY |
| k-prefixed coins | Names such as kPEPE start with a lowercase k and an uppercase letter. The multiple of the base unit is unconfirmed officially. | VERIFY |
| Collateral token 0 | Recorded spotMeta on the testnet and on mainnet both name token index 0 USDC. Recorded meta on both networks sets collateralToken to 0. | Recorded on testnet and mainnet |
| Minimum order value | A live testnet order below $10 was rejected with "Order must have minimum value of $10. asset=3". | OBSERVED LIVE ON TESTNET 2026-12-18 |
| Asset index | The perp asset index is the coin's position in the meta universe list. On testnet, BTC was index 3 in the recorded universe. Placement must read the index from the instrument list and never hard-code it. | OBSERVED LIVE ON TESTNET 2026-12-18 |
| Clock Date header | One live testnet probe on 2026-12-18 found the info Date header present, with offset -573 ms and round trip 348 ms. | CONFIRMED on testnet 2026-12-18. Mainnet still unverified |
| Regional restrictions | Which jurisdictions are restricted for users. | VERIFY with lawyer |

Design consequences: atomic nonce counter per agent wallet; one agent wallet per account; plan for several egress IPs because private streaming and info reads look IP-limited; small or new accounts have small address budgets, so batching and cancel handling must be careful.

## Hyperliquid account responses, observed on testnet 2026-12-17

These notes come from the sanitized files in `apps/api/tests/fixtures/hyperliquid/testnet_account/`. **OBSERVED** means the recorded testnet files show it. **VERIFY** means it is not yet proven on mainnet or in the official docs.

- **OBSERVED.** Account type comes from the info request `userAbstraction`. The recorded value is the bare string `unifiedAccount`. In a unified account, spendable equity is in `spotClearinghouseState` (USDC total about 998.96 and hold about 1.89). `clearinghouseState.marginSummary.accountValue` is only the perps view (about 1.87). A parser must not use `marginSummary.accountValue` as total equity for unified accounts. **VERIFY** for other account types.
- **OBSERVED.** `historicalOrders` is a log of status changes. The same oid appears several times (open, then filled or canceled). Market orders have the same `statusTimestamp` on the open row and the filled row, so group by oid and let a terminal status win. Never rely on timestamps to order those rows. Observed statuses: open, filled, canceled, minTradeNtlRejected.
- **VERIFY.** `orderStatus` and `historicalOrders` use the same status mapping. `open` is OPEN, or PARTIALLY_FILLED when the remaining size is greater than zero and less than the original size. An `open` row with remaining size zero is refused. `filled` is FILLED. `canceled`, `scheduledCancel`, and any status ending in `Canceled` are CANCELED. `rejected` and any status ending in `Rejected` are REJECTED. Any other status, including `triggered`, is OTHER. The reply `unknownOid` is UNKNOWN_OID. OTHER and UNKNOWN_OID are unresolved: callers must never treat them as final. In `historicalOrders`, any state other than OPEN or PARTIALLY_FILLED beats the live rows of the same oid, and the latest `statusTimestamp` wins among those rows. `filled_size` is the original size minus the remaining size, including for CANCELED and REJECTED. This is not a claim that the suffix rule matches every official status. Check the full list on the info endpoint, "Query order status by oid or cloid": https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint
- **OBSERVED.** An order worth about 9.95 USDC was rejected with `minTradeNtlRejected`, and one worth about 10.96 USDC was accepted. That is consistent with a 10 USDC minimum. **VERIFY** the exact rule.
- **OBSERVED.** Website market orders are stored as `orderType` Market and `tif` FrontendMarket, with `limitPx` about 8 percent beyond the price (1557.7 for a buy that filled at 1442.5, and 1327.0 for a sell that filled at 1442.0).
- **OBSERVED.** `orderStatus` for a known order is `{"status":"order","order":{"order":{...},"status":"filled","statusTimestamp":...}}`. An order id that does not exist for the account is `{"status":"unknownOid"}`. Canceled and rejected `orderStatus` responses are now recorded, not stand-ins: `orderStatus_canceled_oid.json` is status `canceled`, and `orderStatus_rejected_oid.json` is status `minTradeNtlRejected`. The rejected market order's `statusTimestamp` equals its order `timestamp`.
- **OBSERVED.** `openOrders` does not include `cloid`, `orderType`, `tif`, or `reduceOnly`. `frontendOpenOrders` does. `cloid` is null for orders placed on the website.
- **OBSERVED.** The funding sign is opposite in two places. `userFunding` `delta.usdc` is negative when the account paid (-0.000111). `clearinghouseState` `cumFunding` is positive when the account paid (0.000111). The amount matches size times price times rate.
- **OBSERVED.** `userRateLimit` returns `cumVlm`, `nRequestsUsed`, `nRequestsCap`, and `nRequestsSurplus`. This recording used 13 of a cap of 10030. **VERIFY** how the cap is computed in the official rate-limit docs.
- **OBSERVED.** `extraAgents` returns a list of `{name, address, validUntil}`. `validUntil` is in milliseconds and, in this recording, about 90 days after the order timestamps. API wallets expire, so Pluri must track `validUntil` and warn users before expiry. The request type is not on the current official info pages: **VERIFY**.
- **OBSERVED.** `subAccounts` is JSON null when there are none. `userAbstraction` is a bare JSON string.
- **OBSERVED.** Large integers fit in a 64-bit integer. Order ids in this recording are 11 digits and trade ids are 15 digits.
- **OBSERVED.** Both fills paid a 0.045 percent taker fee. That matches `userFees` `feeSchedule.cross` of 0.00045.

## Rate limits (official, VERIFY details)

Hyperliquid documents one REST budget shared by every request from an IP. The figures below still need a line-by-line check of the official rate-limit page.

- 1200 weight per minute per IP, shared by all REST requests from that IP. The info client keeps a local budget of 1000 of that 1200 so a burst does not sit on the official ceiling.
- Paged info types add extra weight of ceil(item count / 20) after the response is known: `userFills`, `userFillsByTime`, `historicalOrders`, and `userFunding`. **VERIFY.**
- Weights charged before that extra: `clearinghouseState`, `spotClearinghouseState`, `l2Book`, `allMids`, and `orderStatus` are 2. Every other allowlisted info type is 20. **VERIFY.** These are a conservative stand-in, not a copy of the official table.
- Address-based limits apply to actions only (the `/exchange` endpoint). The info client does not send actions.
- **OBSERVED** on testnet: `userRateLimit` cap was 10030 with cumulative volume 30.85. That is consistent with a 10,000 buffer plus 1 request per USDC traded. **VERIFY** the official formula.

## MEXC (futures)

Official docs: https://www.mexc.com/api-docs/futures/integration-guide and https://www.mexc.com/api-docs/futures/update-log

| Topic | Finding | Status |
|---|---|---|
| Availability | Official futures API is maintained; change log has entries through 2026-12-01. | CONFIRMED |
| Outages | Order and cancel endpoints were unavailable in 2022; futures trading API maintenance ended and access reopened on 2026-03-31. Adapter needs a degraded state. | CONFIRMED |
| Base URL | https://api.mexc.com (changed on 2026-01-19). Older tutorials and wrappers may be outdated. | CONFIRMED |
| KYC | Enabling futures order-placement permission on an API key requires completed KYC on the user's account. | CONFIRMED |
| Contract flag | Contract info includes apiAllowed, indicating whether API trading is supported for that contract. | CONFIRMED |
| Futures WebSocket | wss://contract.mexc.com/edge; JSON and Protobuf supported. | CONFIRMED |
| Batch orders and STP | Added 2026-01-19. | CONFIRMED |
| Client order ID support | Needed for safe retry after timeouts. Decides whether MEXC can be the second launch exchange. | VERIFY |
| Testnet | No testnet seen in official docs. A third-party library claims one. | VERIFY |
| Rate limits | Per-endpoint limits exist (for example, 20 per 2 seconds on several endpoints). Full table not yet reviewed. | VERIFY |
| Signing scheme | Requests must be signed per the futures signing rules. Exact scheme not yet reviewed. | VERIFY |
| Permissions model | API key permissions (view, order placing) and what can be restricted. | VERIFY |
| Withdrawal permission detectable | Whether the key's permissions can be read to reject withdrawal rights. | VERIFY |
| Regional restrictions | Which jurisdictions are restricted for users. | VERIFY with lawyer |

Decision rule: if client order IDs are not supported, MEXC moves to a later phase and Bybit, OKX or Bitget (each to be verified from official documentation) becomes the second exchange.

## Hyperliquid read-only adapter, 2026-12-17

`HyperliquidAdapter` reads through the info client. It stores no private key. These methods are implemented: `ping`, `list_instruments`, `get_balances`, `get_positions`, `get_open_orders`, `get_order_by_venue_id`, `get_fills`, `get_funding_payments`, `aclose`, and `map_error`.

These methods are deliberately missing and raise `NotSupported`: `validate_credentials` (there is no key), `get_order_by_client_id` (the reversible client-id mapping is not defined yet), `place_order`, `cancel_order`, `cancel_all`, `close_position`, `set_leverage`, `set_tp_sl`, and `subscribe_private`.

`unknownOid` is returned as no order. Any other unresolved venue state is returned as status `UNKNOWN` with the venue text in `raw_status`. Neither result proves an order was never placed.

OrderType must be extended to cover trigger orders before the placement work; until then accounts with trigger orders cannot be read by this adapter.

Canceled and rejected `orderStatus` responses are recorded fixtures. An unclassified venue status still has no recorded example, so tests of that case remain a stand-in.

## Order signing, 2026-12-18

Offline L1 signing lives in `exchanges/hyperliquid/signing.py`. It places no orders and talks to no network.

Scheme as implemented:

- The action hash is keccak256 of msgpack(action), then the nonce as 8 bytes big-endian, then the vault marker, then the optional expiry. With no vault the marker is one zero byte. With a vault the marker is `0x01` plus the 20 address bytes. When `expires_after` is set, the hash also includes `0x00` plus that value as 8 bytes big-endian. Addresses are lowercased before use. The action's key order is preserved.
- The hash is wrapped as a phantom agent: `source` is `a` on mainnet and `b` on testnet, and `connectionId` is the hash. The EIP-712 domain name is `Exchange`, version `1`, chain id `1337`, and verifying contract `0x0000000000000000000000000000000000000000`.
- `sign_l1_action` returns `r` and `s` as `0x` plus 64 hex characters, and `v` as 27 or 28.
- Order wires use keys `a`, `b`, `p`, `s`, `r`, `t`, and `c` only when a client id is present. An order action uses `type`, `orders`, `grouping`. A cancel uses `type` `cancel` and items `a`, `o`. A cancel by client id uses `type` `cancelByCloid` and items `asset`, `cloid`. Prices and sizes are finite Decimals formatted by `format_wire_decimal`.

VERIFY, still not confirmed from official documentation or a live exchange call:

- The byte layout above came from third-party descriptions and was then checked against the official SDK 0.24.1 oracle. It has not been confirmed by placing a signed action on Hyperliquid.
- `format_wire_decimal` keeps the exact Decimal text. The SDK first converts through a float and refuses some values that need rounding. Placement must still use values both sides can encode.

Oracle confirmed, SDK 0.24.1, eth-account 0.13.7 in the separate oracle environment:

- The action-hash layout, including the no-vault zero byte, the vault marker, and the expiry suffix.
- Phantom-agent sources `a` and `b`, domain name `Exchange`, version `1`, chain id `1337`, and the zero verifying contract.
- Order, cancel, and cancel-by-cloid key order, including client id key `c`.
- Committed vectors in `apps/api/tests/fixtures/hyperliquid/signing_vectors.json` match this implementation's hashes and signatures.

The SDK itself does not lowercase vault addresses. Hex decoding ignores case, so a mixed-case vault produced the same hash as the lowercase form. The SDK's `to_hex` sometimes omits a leading zero on `r` or `s`. This implementation pads both to 64 hex characters. The numeric values match.

## Exchange endpoint, 2026-12-18

The testnet exchange client posts to `https://api.hyperliquid-testnet.xyz/exchange`. Mainnet is refused in this task. The request body is `action`, `nonce`, and `signature` with `r`, `s`, and `v`. When `expires_after` is given, the body also carries a top-level `expiresAfter` number. The caller must have signed with that same value. The call is sent once and never retried.

A top-level `{"status":"ok", ...}` is returned to the caller. A top-level `{"status":"err","response":<text>}` is a rejection. Order replies are read as resting, filled, error, or `waitingForFill`. Cancel replies are read as `success` or error. Any other shape is UnknownOutcome.

Nonce rules: each new nonce must be unused, above the smallest of the 100 highest stored nonces, and within 2 days before to 1 day after the current time. The local manager returns `max(now_ms, last + 1)` per signer and refuses a nonce more than 1 day above its clock.

Exchange requests weigh 1 plus floor(batch length / 40). This client charges weight 1 before sending.

OBSERVED LIVE ON TESTNET 2026-12-18, from `apps/api/tests/fixtures/hyperliquid/exchange_replies/`:

- A resting order reply is `{"status":"ok","response":{"type":"order","data":{"statuses":[{"resting":{"oid":...,"cloid":...}}]}}}`. The resting object echoes the client id that was sent.
- A cancel success reply is `{"status":"ok","response":{"type":"cancel","data":{"statuses":["success"]}}}`.
- A per-order error is a status entry `{"error": "<text>"}`. The recorded minimum-value text is `Order must have minimum value of $10. asset=3`. Recorded errors end with `asset=<index>`.
- Live testnet 2026-12-19: a too-small margin rejection used `Insufficient margin to place order. asset=3`. Placement maps a case-insensitive `insufficient margin` hint to InsufficientMargin. This is a hint, not a full-text match. VERIFY on mainnet.
- Live testnet 2026-12-19: an action signed by a wallet that is not an approved agent returned a top-level error `User or API Wallet 0x<40 hex address> does not exist.` Placement maps a hint containing both `api wallet` and `does not exist` to AuthFailed, with a fixed Pluri message and no venue address. VERIFY on mainnet.
- A post-only buy priced through the book was rejected with `Post only order would have immediately matched, bbo was 44655@44700. asset=3`. The text includes the best bid and ask.
- Cancel of an already cancelled order returned the same error as a never-placed order: `Order was never placed, already canceled, or filled. asset=3`. The engine must confirm state with a status lookup and never assume the cancel result from that text alone.
- `orderStatus` accepted the client id in the `oid` field and returned that client id on the order.
- Testnet BTC asset index was 3 in this run. Read the index from the instrument list, never hard-code it.
- Signatures whose `r` or `s` had a leading zero were accepted in the minimal hex form.

VERIFY:

- The testnet host is still marked third-party in the table above.
- `waitingForFill` is accepted because this task requires it. It has not been observed in a recorded fixture.
- Weight 1 matches a one-order or one-cancel batch. Larger batches are not sent by this client yet.
- A stale action costing 5 times the address-based rate limit has not yet been observed. **VERIFY.**
- Reuse of a client id after cancel has not yet been observed. **VERIFY.**

## Expiry and duplicate findings, 2026-12-18, testnet

These findings come from the sanitized files in `apps/api/tests/fixtures/hyperliquid/expiry_replies/`. Every item is from a live testnet call on 2026-12-18.

- An action signed with an `expiresAfter` in the past is refused with HTTP 200 and a top-level err `Action already expired`. The order does not exist afterwards (`unknownOid`).
- The same order with `expiresAfter` about 8 seconds ahead rests normally.
- A second order with the same client id, while the first is open, is accepted. The two live orders have two different order ids.
- The third-party claim that duplicate client ids are rejected is false on testnet. Mainnet behaviour is **VERIFY**.

Not tested live on 2026-12-18 testnet, still **VERIFY**:

- Reuse of a client id after cancel.
- `orderStatus` by client id when two orders share that id.
- The 5x rate-limit cost of stale actions.
- The in-flight timeout case. The resolution rule stays a design.

## Clock probe, 2026-12-18

The Date header clock source was CONFIRMED on testnet on 2026-12-18. One live probe found the header present, offset -573 ms, round trip 348 ms. Mainnet is still unverified.

## Limit placement, 2026-12-18

The adapter can place LIMIT orders on testnet when trading dependencies are supplied. The in-process ledger never reuses a client id. Repeat calls for an existing id are answered from the ledger before any info request. expiresAfter is 8 seconds ahead, and conclusive_after_ms is that expiry plus 10 seconds. A restart loses the ledger, so the engine looks up the latest attempt first. A filled reply whose size is below the intent is UNKNOWN with raw_status filled_partial. That partial immediate-fill reply shape is **VERIFY**. Market orders, cancel, leverage, TP/SL and close are not in this step.

## Placement design, 2026-12-18

These are design decisions for Hyperliquid placement. Items not yet seen on a live call stay **VERIFY**.

- Pluri client ids are 32 hex characters. They are mapped to the venue as `0x` plus that id.
- Every placement and every cancel is signed with `expiresAfter` about 8 seconds ahead. Observed on testnet 2026-12-18: a past expiry is refused, and an expiry about 8 seconds ahead rests.
- After a timeout the order stays UNKNOWN until the deadline plus 5 seconds. Then look it up by client id, and also check open orders and recent fills. If it is found, the state is known. If it is not found, it was definitely not placed. A re-place uses a new client id only. **VERIFY** this resolution rule on testnet.
- A stale action costs 5 times the address-based rate limit. **VERIFY.**
- Hyperliquid testnet does not reject a second order with the same client id. Pluri must treat each client id as one placement attempt and never reuse it.

## How to use this file

- Before building any adapter feature, find its row. If it says VERIFY, confirm it first and update the row with the date and source.
- Add a fixture of the real response for every endpoint we use.
- New exchanges get their own section with the same rows.
- Every new adapter must be reviewed against the place_order error rule before real use: ExchangeDown and ValidationFailed MUST mean the request provably never reached the exchange; an adapter that cannot prove that must raise UnknownOutcome instead.
