# Pluri architecture

This is the condensed master plan. Cursor reads it at the start of work; Claude reviews changes against it. When a decision changes, update this file and `docs/DECISIONS.md` in the same commit.

## 1. Product

A SaaS terminal for managing and trading perpetual futures across many exchange accounts. The core feature is multi-account execution: one action sends orders to several accounts on several exchanges at once and shows the result of every individual order.

Launch exchanges: Hyperliquid, then MEXC (conditional, see `docs/EXCHANGE_MATRIX.md`). More exchanges are added later through adapters only.

## 2. Principles

1. Correctness and security come before features and speed.
2. Frontend and backend are separate. The browser never holds secrets and never talks to an exchange.
3. Exchanges differ. Never assume the same features, order types, account models or regions. Use capabilities.
4. Never invent exchange behavior. Anything not confirmed in official documentation is marked VERIFY.
5. Never show simulated data as real. Test doubles are labelled and enabled only in dev and test.
6. Simultaneous orders are never guaranteed to fill. Every outcome is tracked.

## 3. Stack

| Layer | Choice |
|---|---|
| Frontend | Next.js, React, TypeScript (strict), Tailwind, shadcn/ui, TanStack Query, Zustand, Lightweight Charts |
| Backend | Python, FastAPI, asyncio, Pydantic v2, SQLAlchemy 2 async, Alembic, Ruff, pytest |
| Database and auth | PostgreSQL and Auth on Supabase; backend is the only writer of trading tables; RLS as a second wall |
| Cache and jobs | Redis (cache, pub/sub, locks, rate-limit counters); ARQ or Dramatiq for background jobs |
| Realtime | Backend holds exchange WebSockets; browser connects only to our own WebSocket gateway |
| Secrets | Envelope encryption with a cloud KMS; decryption only inside the execution and stream processes |
| Hosting | Frontend on Vercel; backend on Fly.io with static egress IPs |
| Billing | Stripe with Stripe Tax; flat monthly tiers; 1-month trial, card required |
| Monitoring | Sentry, structured JSON logs, request IDs carried through every order leg |

## 4. Repository layout

```
apps/web         Next.js frontend
apps/api         FastAPI backend (api, execution engine, adapters, workers)
packages/shared  types generated from the backend OpenAPI schema
docs/            ARCHITECTURE.md, DECISIONS.md, EXCHANGE_MATRIX.md, adr/
```

## 5. Backend processes

Start as one codebase, separate processes:

- **api**: authentication, REST, validation, plan limits, creates execution requests, serves reads.
- **execution engine**: the only code that signs and sends orders.
- **market-data**: public exchange streams, normalized, published to Redis.
- **account-stream**: private streams per connected account (orders, fills, positions, balances).
- **workers**: reconciliation, equity snapshots, funding and PnL ingestion, billing webhooks, notifications.
- **ws-gateway**: authenticates browser sockets and sends each user only their own channels.

## 6. Exchange adapters

One internal interface, one adapter per exchange, plus a `capabilities` object. Adapters translate only; they contain no business logic.

Interface:

- Connection: validate credentials, read permissions, ping.
- Reference data: list instruments (tick, lot, minimum notional, maximum leverage, contract multiplier).
- Account: balances, positions, open orders, order by client order ID, order by venue order ID, fills since, funding payments since. An order or fill may have no Pluri client id. A lookup result of None, or a venue status of unknownOid, is never proof that an order was not placed.
- Trading: place order, cancel, cancel all, close position (reduce-only), set leverage, set margin mode, set TP/SL.
- Streams: public and private subscriptions with reconnect and gap recovery.
- Meta: capabilities, rate-limit policy, error mapper.

Error taxonomy: ValidationError, InsufficientMargin, RateLimited, AuthFailed, ExchangeRejected(code), UnknownOutcome, ExchangeDown, NotSupported. NotSupported means the adapter does not implement that operation. UnknownOutcome.conclusive_after_ms is the absolute local epoch time in milliseconds after which a lookup by client id is conclusive. The adapter sets it to the signed expiresAfter plus 10 seconds, and refuses to place when the local clock differs from the exchange clock by more than 2 seconds, so a plain comparison with the local clock is safe. The exchange Date header clock source was CONFIRMED on testnet on 2026-12-18 by one live probe. Mainnet is still unverified.

A read-only adapter declares `read_only` and raises NotSupported from every write method and from the private stream. The trading engine must never send orders to a read-only adapter. The engine lives in `pluri_api.engine` and is not wired into the public API yet.

### Scaling risk

Hyperliquid rate limits are per IP. At most 10 unique users can be streamed over WebSockets per IP (VERIFY). Serving many users from one server IP will not scale. Before launch, decide whether Pluri uses several egress IPs or an arrangement with the exchange.

Every adapter passes one shared contract test suite. A clearly labelled fake exchange adapter with injectable failures (latency, timeouts, partial fills, rejections) is used in tests.

## 7. Multi-account execution engine

Concepts: **Action** (one user action) has many **Legs** (one per account). A leg has **Attempts**, immutable events and fills. The pure machine lives in `pluri_api.engine`. It has no clocks, no I/O and no adapter calls. Every function that needs the time takes `now_ms`.

Leg states: PENDING, SKIPPED_INVALID, SENDING, OPEN, PARTIALLY_FILLED, FILLED, REJECTED, UNCLEAR, NOT_PLACED, CANCELLED, FAILED_NOT_SENT, NEEDS_REVIEW.

State table:

| From | Event | To |
|---|---|---|
| PENDING | AttemptStarted(1) | SENDING |
| PENDING | PreflightFailed | SKIPPED_INVALID |
| SENDING | AdapterPlaced | OPEN, PARTIALLY_FILLED, FILLED or CANCELLED |
| SENDING | AdapterRejected | REJECTED |
| SENDING | AdapterNotSent | FAILED_NOT_SENT |
| SENDING | AdapterUnclear | UNCLEAR |
| UNCLEAR | LookupFound | OPEN, PARTIALLY_FILLED, FILLED or CANCELLED |
| UNCLEAR | LookupNotFound at or after max(conclusive_after_ms, not_before_lookup_ms) | NOT_PLACED |
| UNCLEAR | LookupNotFound before that time | unchanged |
| UNCLEAR | LookupRejected | REJECTED |
| OPEN or PARTIALLY_FILLED | FillUpdate | OPEN, PARTIALLY_FILLED or FILLED, fills never decrease |
| OPEN or PARTIALLY_FILLED | CancelConfirmed | CANCELLED, filled quantity kept |
| REJECTED, NOT_PLACED or FAILED_NOT_SENT | ResendRequested then AttemptStarted | PENDING then SENDING, next attempt number |
| NEEDS_REVIEW or UNCLEAR | ManualResolved FILLED | FILLED, last attempt PLACED |
| NEEDS_REVIEW or UNCLEAR | ManualResolved CANCELLED | CANCELLED, last attempt PLACED |
| NEEDS_REVIEW or UNCLEAR | ManualResolved NOT_PLACED | NOT_PLACED, if the last attempt is not PLACED |

UNCLEAR is resolved by lookup events or by ManualResolved. Lookup events are LookupFound, LookupNotFound, and LookupRejected. LookupRejected is a refusal, not an order report. A lookup that finds nothing before `max(conclusive_after_ms, not_before_lookup_ms)` is not proof. A resend or an adapter result may not move an UNCLEAR leg.

Contradictions go to NEEDS_REVIEW instead of being ignored: an order report for an attempt already marked NOT_PLACED, REJECTED or NOT_SENT; a fill above the leg quantity; an order report that lowers the filled quantity; a FillUpdate, AdapterPlaced or LookupFound on FILLED or CANCELLED whose filled quantity is greater than the recorded fill; any order report on SKIPPED_INVALID; any order report naming an attempt that does not exist. NEEDS_REVIEW absorbs every event except ManualResolved. Equal or lower reports on FILLED or CANCELLED stay absorbed, except a lower filled quantity, which is a contradiction.

Manual resolution is the human override for a stuck leg. Only a leg in NEEDS_REVIEW or UNCLEAR may be resolved. The API stage (E5) must enforce authorization: in the beta only operators may call it, and the caller must pass the verified actor id. `ManualResolutionService` does not check who may call it. The operator reports FILLED, CANCELLED or NOT_PLACED, a filled quantity, an optional exchange order id, a note, the actor and the actor kind. After the eligibility check the service reads the action kind. If that kind read raises StorageBusy, StorageIntegrityError or NotFound, the error is raised, nothing is written, and the result is never RESOLVED or INVALID.

| Resolution | Rule | Result |
|---|---|---|
| FILLED | filled quantity equals the leg quantity | leg FILLED, last attempt PLACED |
| CANCELLED | filled quantity is at most the leg quantity | leg CANCELLED, last attempt PLACED |
| NOT_PLACED | filled quantity is 0, and the last attempt is not PLACED | leg NOT_PLACED and re-sendable |

The operator's filled quantity replaces the recorded fill, even when it is lower. The human report is the truth. The previous value stays in the event log. ManualResolved is a normal machine event: it is stored with the actor, actor kind, note, resolution and quantities. It is not subject to the contradiction rules. An identical repeat is a no-op. A different decision on the same sequence is EventConflict. Logs carry the leg id, result code and actor kind only.

ActionStatus is derived, never stored as truth: any NEEDS_REVIEW -> NEEDS_ATTENTION; all PENDING -> PENDING; any working leg, or PENDING mixed with a started leg -> IN_PROGRESS; all FILLED -> COMPLETED; all terminal with at least one leg whose filled_quantity is greater than zero, and not every leg FILLED -> COMPLETED_WITH_FAILURES; all terminal with no fill -> FAILED.

Pluri client ids come from domain/ids.py derive_client_order_id(request_id, leg_id, attempt): 32 lowercase hex, mapped to the Hyperliquid cloid as "0x" plus that id. Attempt numbers are 1..n, so the first id uses attempt 1. A client order id identifies exactly one placement attempt and is never reused, not even after cancel. The attempt number must increase for every placement attempt, including a re-attempt after UNCLEAR. The attempt is saved BEFORE sending. After a restart the engine looks up the latest attempt's id before creating a new one. The attempt is never reset while an earlier attempt may have been sent.

The repository is the storage boundary. The machine stays the only code that changes a leg. `create_action` stores only fresh legs: PENDING, no attempts, filled quantity 0, version 0, last sequence 0. Reads of a leg or its events take `user_id` first; another user's leg and a missing leg both raise NotFound. `apply_event` is engine-internal and has no `user_id`; never call it with an id that came from a client without first reading the leg through `get_leg(user_id, leg_id)`. It loads the leg, calls `machine.apply`, and commits the new leg and the event row together. It returns only after that commit, so a returned SENDING leg is already durable before any adapter call. An early LookupNotFound stores no event. A duplicate sequence with the same payload is a no-op; a different payload is EventConflict. `list_open_attempts_for_recovery` is recovery-only, reads every user, and returns each stuck leg with its owner.

Postgres tables for this boundary are `engine_actions`, `engine_legs` and `engine_events`. Actions are immutable. Events are append-only: update, delete and truncate are rejected. An event insert must use the next sequence with no gaps, and at commit that sequence cannot be ahead of the leg. A new leg must be fresh PENDING. The jsonb `leg` must match the status, version, sequence, ids and last attempt state columns; a missing key fails. A leg update must advance `last_sequence` and `version` by exactly 1, and identity columns cannot change. A deferred constraint trigger checks at commit that a leg with `last_sequence > 0` matches the event at that sequence, so the stored leg equals the end of its log. Each leg also stores `position`, its index in the action, so reads return legs in the original order. Row Level Security is enabled with no policies, so the default is deny. Only a backend role that bypasses row-level security may touch these tables. Trigger functions pin `search_path` to `public, pg_temp`. The migration is plain SQL and runs on Postgres 15+ and on Supabase.

The Postgres store runs each repository call in one transaction. `apply_event` locks the leg row, then writes the new leg and the event together. A returned SENDING leg is already committed, which is the write-ahead point before any adapter call. A crash after that commit is recovered by reading open SENDING or UNCLEAR attempts.

A lock timeout, statement timeout, deadlock, serialization failure, or unreachable database raises StorageBusy, which the caller may retry. Integrity, check, trigger and data errors raise StorageIntegrityError. If StorageBusy is raised while a commit is in flight, that commit outcome is UNKNOWN. Retrying the same event is safe because an identical duplicate of the last sequence is a no-op that returns the stored leg. On StorageBusy during the write-ahead commit (AttemptStarted), never call the exchange; re-read the leg, and retry the same event.

The executor is the send phase for opening, closing, cancel and leverage. `execute_action` stays OPEN-only: a caller-supplied intent plan never closes a position, cancels, or sets leverage. `execute_stored_action` and `send_leg` read the stored action kind before AttemptStarted. OPEN is sent with `place_order`. CLOSE is sent with `close_position` only when a PreSendChecker is configured; with no checker every CLOSE leg is KIND_NOT_SUPPORTED, stays PENDING, and nothing is written or sent. CANCEL, CANCEL_ALL and SET_LEVERAGE are sent only when the matching checker is configured; with no checker those legs stay KIND_NOT_SUPPORTED. All five kinds are executable when their checker is configured. No real checker or session wiring exists yet. A failed action read on `send_leg` is NOT_STARTED_STORAGE and nothing is sent. `execute_action` loads the action for the authenticated user, then runs `send_leg` for every PENDING leg. A leg that is not PENDING is reported as it is and is not sent. The executor never edits a leg; every change goes through `apply_event` and the machine.

Close planning is pure. `build_close_spec` takes one live position and a slippage cap and returns a reduce-only MARKET IOC OrderSpec of the full snapshotted size, on the opposite side, with the snapshotted position side stored. A missing cap, a zero or negative size, or a non-tradable instrument is refused. `plan_close_specs` plans several accounts; a flat account is NO_POSITION and gets no leg. VERIFY: Instrument has no dedicated perpetual flag, so planning currently treats `api_tradable` False as non-perp.

A CLOSE send runs the pre-send check on the fresh PENDING leg before AttemptStarted and before any send. The checker reads positions through a read-only `get_positions` port. Reason codes: NO_POSITION (flat or instrument absent), SIDE_CHANGED (live side is not the planned side), POSITION_SMALLER (live size below the stored quantity), CHECK_FAILED (any read error, timeout, RateLimited, or unmapped reply). A failed read is never a pass. A live position bigger than the snapshot is allowed; the close reduces only the snapshot and the rest stays visible. CHECK_FAILED writes nothing, leaves the leg PENDING, and reports CHECK_UNAVAILABLE. A later explicit execute may try again. NO_POSITION, SIDE_CHANGED and POSITION_SMALLER write PreflightFailed with that reason, move the leg to SKIPPED_INVALID, send nothing, and report PRESEND_REFUSED. An identical duplicate PreflightFailed is a no-op. A conflicting write re-reads the leg and reports without sending. After a pass, the existing claim, start-slack, one adapter call, outcome mapping and shielded write run unchanged. The close call uses the stored spec quantity (never None), the derived client order id, the spec position side, and the spec slippage cap. The place-order port cannot close, and the close port cannot place. A failed CLOSE is shown and never auto-retried. The retry is a new close action with a fresh position snapshot. VERIFY: Hyperliquid close_position still reads the live position inside the adapter; the engine still passes the stored quantity.

A CANCEL send looks up the stored `target_order_ref` through a read-only lookup port. Found and OPEN or PARTIALLY_FILLED is a pass. Found and FINAL (FILLED, CANCELLED, REJECTED, EXPIRED) writes PreflightFailed ALREADY_FINAL, moves the leg to SKIPPED_INVALID, and reports PRESEND_REFUSED. A None lookup writes PreflightFailed TARGET_NOT_FOUND: that is a refusal to send, not a claim that nothing exists. Any lookup error, timeout, RateLimited, or UNKNOWN status writes nothing, leaves the leg PENDING, and reports CHECK_UNAVAILABLE. After a pass the claim, start-slack, one `cancel_order(session, instrument, target_order_ref)` call and shielded write run. The attempt still mints a derived client order id; that id is never sent and never looked up. A returned CANCELLED order is OperationDone. A returned FILLED order, or any other not-cancelled final state, is AdapterRejected TARGET_NOT_CANCELLED. The original opening leg is updated by FillTracker, not by this cancel leg. ExchangeRejected is AdapterRejected. The `cancel_order` docstring does not mark any error as provably not sent, so every other error is AdapterUnclear. The cancel port cannot place or close.

A CANCEL_ALL send stores no order snapshot. The spec is the exchange code and an optional instrument. The pre-send check reads `get_open_orders` through a read-only port and keeps orders in that scope. An empty scoped book writes PreflightFailed NO_OPEN_ORDERS. A read failure, timeout, RateLimited, or unsupported-order refusal writes nothing, leaves the leg PENDING, and reports CHECK_UNAVAILABLE. After a pass the claim runs and `cancel_all(session, instrument)` is called once. Every item CANCELLED, no `local_unresolved`, and `skipped_unsupported_orders == 0` is OperationDone; an empty items list also counts. Any UNKNOWN item or `local_unresolved` is AdapterUnclear. Any other mix is AdapterRejected with reason `PARTIAL_CANCEL cancelled=N rejected=N not_sent=N unsupported=N` and no ids or prices. Every item CANCELLED with `skipped_unsupported_orders > 0` is REJECTED, not DONE. `cancel_all` raises a TradingError only when nothing was sent, so those raises are AdapterNotSent, except UnknownOutcome, which is AdapterUnclear. Any other raise is AdapterUnclear. A failed CANCEL or CANCEL_ALL is shown and never auto-retried. The retry is a new action. ResendService keeps refusing both kinds with KIND_NOT_SUPPORTED. VERIFY: mainnet, cancel_all batch size 50, cancel weights, partial-fill reply shapes, and spot orders that make `get_open_orders` fail closed and therefore refuse cancel-all.

A SET_LEVERAGE send is blocked while the account has an open position or any open order in that market. The checker reads only `get_positions`, `get_open_orders` and `get_leverage`. Reason codes: POSITION_OPEN (any position on that instrument, any size), OPEN_ORDERS (any open order on that instrument; other markets do not block), ALREADY_SET (live leverage and margin mode already equal the spec; this is a refusal, not a success), LEVERAGE_OUT_OF_RANGE (above the instrument maximum), CHECK_FAILED (any read error, timeout, RateLimited, unmapped reply, or unsupported open-order row). MODE_NOT_SUPPORTED is left to the adapter, because these reads cannot see which margin modes the adapter accepts. A failed read is never a pass. CHECK_FAILED writes nothing, leaves the leg PENDING, and reports CHECK_UNAVAILABLE. POSITION_OPEN, OPEN_ORDERS, ALREADY_SET and LEVERAGE_OUT_OF_RANGE write PreflightFailed and report PRESEND_REFUSED. After a pass the claim, start-slack, one `set_leverage(session, instrument, leverage, margin_mode)` call and shielded write run. The adapter confirms by reading; a normal return is OperationDone. ExchangeRejected is AdapterRejected. NotSupported, including isolated on Hyperliquid, is AdapterNotSent. The `set_leverage` docstring does not mark ValidationFailed or ExchangeDown as provably not sent, so those and every other error, including UnknownOutcome and the outer timeout, are AdapterUnclear. The leverage port cannot place, close or cancel. A failed SET_LEVERAGE is shown and never auto-retried. The retry is a new action. ResendService keeps refusing SET_LEVERAGE with KIND_NOT_SUPPORTED. Leverage values are never logged. VERIFY: the activeAssetData weight (assumed 20), the live bad-update rejection text, mainnet, and whether the venue permits a leverage change while a position is open. The Hyperliquid `get_leverage` read has not been run live.

`send_leg` checks ownership, opens one adapter session, then writes AttemptStarted with a fresh `claim_id` before any adapter call. The claim id makes two callers' AttemptStarted events different, so a second writer of the same sequence gets EventConflict and never sends. The send uses the attempt's derived client order id. A client order id on the plan is ignored. The adapter is called at most once per attempt. The outcome is written inside `asyncio.shield` so a cancelled caller cannot drop a result that already returned.

Start-slack rule: `now` is read once before the first AttemptStarted attempt. `not_before_lookup_ms` is `now + unclear_margin_ms + start_slack_ms`. After that commit, if the clock is later than `now + start_slack_ms`, the adapter is not called and the attempt is recorded as AdapterNotSent with reason StartedTooLate. The executor clock and the adapter's expiresAfter clock must be the same wall-clock domain (VERIFY when exchange #2 is added).

Result codes: SENT_RECORDED, REFUSED_RECORDED, NOT_SENT_RECORDED, UNCLEAR_RECORDED, NOT_STARTED_STORAGE, OUTCOME_NOT_RECORDED, CLAIMED_BY_OTHER, SKIPPED_NOT_PENDING, INTENT_MISMATCH, PROVIDER_UNAVAILABLE, UNEXPECTED_ERROR, KIND_NOT_SUPPORTED, PRESEND_REFUSED, CHECK_UNAVAILABLE.

Anything that is not a clear refusal and not proven unsent is UNCLEAR. A Hyperliquid `place_order` UNKNOWN status, including a GTC or ALO partial fill that rests on the book, maps to AdapterUnclear. E4's recovery lookup is what resolves that UNCLEAR leg.

Each leg stores an immutable order spec: the same fields as OrderIntent except `client_order_id`, including the instrument snapshot taken at submit time. Recovery needs that instrument, and a re-send needs the whole order. The stored instrument is a snapshot from submit time, because tick size, lot size and min notional can change. A re-send must re-run preflight against fresh instrument data before using the stored spec (E4b / preflight stage). `create_action` stores the action, legs and specs in one transaction. The repository refuses specs that disagree with their leg, so recovery and re-send can trust the stored spec. A well-formed repeat returns the original action and ignores the new spec contents.

The recovery job looks up stuck SENDING and UNCLEAR legs by client order id. It never sends, cancels, or re-sends. Recovery accepts OPEN and CLOSE. A CLOSE lookup uses the same derived client id and stored OrderSpec as an OPEN lookup. Any other kind is skipped as KIND_NOT_SUPPORTED: no session, no lookup, no write, and no cooldown change. The kind is cached per request_id within one run. A failed kind read is LOOKUP_FAILED and never a lookup. A SENDING leg is left alone until `not_before_lookup_ms + grace_ms`. An UNCLEAR leg is looked up on every run, because a found order is proof at any time. A found OPEN, PARTIALLY_FILLED, FILLED, CANCELLED, or EXPIRED order is recorded as placed. If that found order reports a filled quantity above the leg quantity, recovery still writes LookupFound or AdapterPlaced with the reported values and the machine moves the leg to NEEDS_REVIEW. The job then reports NEEDS_REVIEW_RECORDED. A found REJECTED order with fill 0 is recorded as LookupRejected or AdapterRejected with reason RejectedOnLookup. UNKNOWN, a REJECTED order with a fill, a status and fill that disagree without exceeding quantity, a mismatching client id, or a placed status with no exchange order id is FOUND_UNMAPPED and left for manual resolution.

A missing order is not proof on the first None. Before NOT_PLACED the job looks up twice, with `confirm_delay_s` between the two lookups, and both answers must be None at or after the conclusive time. A stale first None followed by a found order is recorded as found. A SENDING leg that is still missing after the grace moves SENDING to UNCLEAR with AdapterUnclear, then LookupNotFound. An early LookupNotFound is never stored.

Each run first reports legs still in unmapped cooldown as COOLDOWN, with no lookup and no write. The rest are sorted by the time they were last tried, then `not_before_lookup_ms`, then leg id, so the leg tried longest ago goes first and a stuck leg cannot starve the budget. At most `max_legs_per_run` of those are examined. The rest are DEFERRED_LIMIT. A FOUND_UNMAPPED result starts a cooldown of `unmapped_cooldown_ms` (300000). Any other result clears that cooldown. If one lookup raises RateLimited, that leg is LOOKUP_FAILED and the remaining legs in that run are DEFERRED_RATE_LIMIT. Hyperliquid lookup weight is 22 (userAbstraction 20 + orderStatus 2). VERIFY.

Recovery does not track fills for OPEN legs, re-send, cancel, or resolve FOUND_UNMAPPED. A FOUND_UNMAPPED leg stays UNCLEAR and may be closed by manual resolution. Open items: Hyperliquid UNKNOWN partial-fill orders stay FOUND_UNMAPPED until the live reply shape is verified.

Operation recovery is a separate job for CANCEL, CANCEL_ALL and SET_LEVERAGE legs whose last attempt is SENDING or UNCLEAR. It reuses `list_open_attempts_for_recovery`, the SENDING grace, fair rotation, `max_legs_per_run`, RateLimited stop, cooldown for unresolved legs, and shielded retried writes. Order recovery still skips CANCEL, CANCEL_ALL and SET_LEVERAGE as KIND_NOT_SUPPORTED. Fill tracking still skips those kinds. An UNCLEAR operation is read only after its conclusive time; too early writes nothing. A SENDING orphan waits `not_before_lookup_ms + grace_ms`, then writes AdapterUnclear, then reads. CANCEL looks up `target_order_ref`, never the attempt's derived id: CANCELLED is OperationDone; FILLED, OPEN, PARTIALLY_FILLED, REJECTED or EXPIRED is OperationNotApplied; None or any error leaves UNCLEAR. None is never proof, even for a cancel. CANCEL_ALL reads `get_open_orders` for the stored scope: a successful empty scoped list is OperationDone; a successful read with orders is OperationNotApplied; any read error or unsupported-order refusal leaves UNCLEAR. SET_LEVERAGE reads `get_leverage` for the stored instrument, never the derived client id: a successful read equal to the spec (leverage and margin mode) is OperationDone; a successful read that differs is OperationNotApplied; any read error, timeout or unmapped reply leaves UNCLEAR. Nothing is ever sent. The recovery read port can only read. A concurrent change is CONFLICT. Manual resolution OPERATION_DONE or NOT_PLACED remains the human way out of a stuck operation.

Re-send is explicit. `ResendService.resend` is the only path that may start another attempt on a REJECTED, NOT_PLACED or FAILED_NOT_SENT leg. There is no automatic re-send. The service does not check who may call it; the API stage (E5) must enforce authorization. Only OPEN actions may be re-sent. A failed CLOSE is never re-sent; the user sends a new close action with a fresh position snapshot. ResendService keeps refusing CLOSE with KIND_NOT_SUPPORTED. The steps fail closed, in this order:

1. Read the leg for this user. Another user's leg is NotFound. If the action kind is not OPEN, KIND_NOT_SUPPORTED, with no lookup, session or write. Any other status, or a last attempt that is SENDING or UNCLEAR, is NOT_RESENDABLE and writes nothing.
2. If the leg already has `max_attempts` (3) attempts, TOO_MANY_ATTEMPTS and no write.
3. Load the original stored spec. Side, size, price, instrument and account cannot be changed through this API.
4. Open a session. Failure is PROVIDER_UNAVAILABLE and no write.
5. Look up every previous attempt by `derive_client_order_id`. A lookup error, timeout or RateLimited is BLOCKED_LOOKUP_FAILED and is never read as not found. A found REJECTED order with fill 0 is consistent and re-send continues. A found OPEN, PARTIALLY_FILLED, FILLED or CANCELLED order is written as LookupFound on that old attempt; the machine moves the leg to NEEDS_REVIEW and the result is BLOCKED_ORDER_FOUND. UNKNOWN or an unmapped find writes nothing, returns BLOCKED_ORDER_FOUND, and leaves the leg unchanged. An empty lookup is not proof of absence. It only lets re-send continue for an attempt the engine already concluded: REJECTED, NOT_SENT, or NOT_PLACED after recovery's two empty lookups.
6. Preflight the stored spec with fresh instrument data. A stale or cached rule set must not be used. Refusal or a checker exception is PREFLIGHT_REFUSED and no write. A checker exception uses reason code CHECK_FAILED.
7. Re-read the leg. If `last_sequence` or status changed, CONFLICT and no write.
8. Commit ResendRequested with the same shielded StorageBusy retries as the executor. EventConflict or IllegalTransition is ALREADY_IN_PROGRESS when the re-read leg has left the original failed status, otherwise CONFLICT. Exhausted retries or an integrity error is WRITE_FAILED and the leg is unchanged.
9. Send through the existing executor `send_leg` path. Result codes: RESENT_SENT, RESENT_REFUSED, RESENT_NOT_SENT, RESENT_UNCLEAR, RESENT_NOT_STARTED, RESENT_OUTCOME_NOT_RECORDED, RESENT_CLAIMED_BY_OTHER. If the claim does not start after ResendRequested is committed (RESENT_NOT_STARTED), the leg stays PENDING and resend() refuses it (NOT_RESENDABLE). It must NOT be sent later by a plain execute without repeating the lookups of all previous attempts and the fresh preflight. E5/scheduler must provide a retry path that does both, or an operator must review. Not built yet.

Logs carry the leg id and result code, plus error class names.

Fill tracking polls resting orders. `FillTracker.run_once` lists legs whose status is OPEN or PARTIALLY_FILLED and whose last attempt is PLACED, through `list_open_legs_for_tracking`. It never sends, cancels, or places. Tracking accepts OPEN and CLOSE resting orders the same way. Any other kind is skipped as KIND_NOT_SUPPORTED: no session, no lookup, no write, and no cooldown change. The kind is cached per request_id within one run. A failed kind read is LOOKUP_FAILED and never a lookup. The lookup port can only look up by client order id. A leg is not polled again sooner than `min_interval_s` (60). Only a leg whose lookup was actually attempted is marked as polled. Legs deferred by a rate limit or by `max_legs_per_run` stay unmarked, so they go first on the next run. Eligible legs are ordered by last poll time, longest ago first, then leg id. At most `max_legs_per_run` (20) are looked up. A FOUND_UNMAPPED result starts `unmapped_cooldown_s` (300). If the machine refuses a found order with IllegalTransition and the leg is unchanged, the result is FOUND_UNMAPPED, not CONFLICT.

One lookup is about 22 weight (VERIFY). The venue budget per IP is about 1200 weight per minute (VERIFY), so about 54 lookups per minute per IP in total, shared with every other call. Polling every resting leg individually does not scale. The planned fix is one open-orders read per account. That is not built; it is on the before-real-money list.

| Lookup | Rule | Result |
|---|---|---|
| Session cannot open | no write | PROVIDER_UNAVAILABLE |
| Error, timeout, or RateLimited | no write; RateLimited stops further lookups in this run | LOOKUP_FAILED, then DEFERRED_RATE_LIMIT |
| None | no write. None is never cancelled | NOT_FOUND_NO_ACTION |
| OPEN or PARTIALLY_FILLED, same fill | no write | UNCHANGED |
| OPEN or PARTIALLY_FILLED, higher fill | FillUpdate | FILL_RECORDED |
| FILLED | FillUpdate to the full quantity | FILL_RECORDED |
| CANCELLED or EXPIRED | CancelConfirmed; a cancelled partial fill stays a fill. If the reported fill is higher, FillUpdate first | CANCEL_RECORDED |
| Fill decrease or over-fill | FillUpdate; the machine moves the leg to NEEDS_REVIEW | NEEDS_REVIEW_RECORDED |
| REJECTED, UNKNOWN, or any reply the classifier cannot map | no write | FOUND_UNMAPPED |

A None lookup after `stale_after_s` (86400) is added to the report's stale list only. The leg is not closed. Before a write the tracker re-reads the leg; a changed sequence or status is CONFLICT. Writes are shielded and retried on StorageBusy. Exhausted retries are WRITE_FAILED. EventConflict stays CONFLICT. Logs carry the leg id, result code, and error class names.

The executor can close when a PreSendChecker is configured, and can cancel, cancel-all or set leverage when the matching checker is configured. All five kinds are executable when their checker is configured. No real checker or session wiring exists yet. A CLOSE send never calls place_order. A cancel send never calls place_order or close_position. A leverage send never calls place_order, close_position or cancel. Manual resolution is unchanged: a human decision on any kind is allowed.

Executor safety argument: a crash before AttemptStarted leaves the leg PENDING and nothing was sent. A crash after that commit and before the adapter call leaves SENDING with the attempt; a later execute_action does not send again. A crash inside the adapter call, or after the adapter returned and before the outcome commit, also leaves SENDING; recovery finds it through `list_open_attempts_for_recovery`. A crash after the outcome commit leaves the recorded terminal or UNCLEAR state. The adapter is never called twice for the same attempt.

Submission flow:

1. **Preview** (no side effects): rounded quantity per leg, margin check, fee and liquidation estimate, warnings; returns a preview token that expires in about 30 seconds.
2. **Submit** with preview token and idempotency key: verify ownership of every account, plan limits, risk limits and kill switch. A repeated idempotency key returns the existing request.
3. **Persist first**: write the request and all legs in one transaction before contacting any exchange.
4. **Fan out**: one asyncio task per leg, each with a timeout and a per-exchange rate-limit token. Each placement attempt has a deterministic client order ID from derive_client_order_id.
5. **Record** every outcome as an event; on timeout mark UNCLEAR and query before any retry.
6. **Track fills** from private streams, with REST polling as a fallback; deduplicate by exchange trade ID.
7. **Notify** the UI per leg state change.
8. **Reconcile** until every leg is terminal.

Closing a position is a new request of type CLOSE with a reduce-only market order of the snapshotted full size. The pre-send check refuses a stale snapshot. A bigger live position is allowed and the remainder stays visible.

Cancelling one order is a new request of type CANCEL. The stored spec names the instrument and the target order's client id. Cancelling open orders is a new request of type CANCEL_ALL, per market or for the whole account. The caller supplies the account list, one leg per account. An account whose `get_open_orders` fails closed is refused; the user cancels that order on the exchange.

Leg-failure policy: leave filled legs untouched by default; unwinding is an explicit opt-in per request.

Size input: notional in USD by default; the preview shows margin and base quantity after exchange rounding.

Invariants that tests must prove:

- The same idempotency key never creates two sets of orders.
- A placement attempt is never retried with the same client order id. A re-attempt uses the next attempt number and therefore a new id.
- No leg stays non-terminal and unreconciled.
- Fills sum to the exchange position change within rounding.
- A user can never reach another user's account (API, engine and database levels).
- Rounding never exceeds the requested notional by more than a defined tolerance.
- The kill switch stops new submissions within one request cycle.

The engine live testnet check (`apps/api/scripts/engine_live_check.py`) drives the real Hyperliquid testnet adapter through the executor, recovery job, operation recovery job and fill tracker, using the in-memory engine store. It proves that OPEN, CLOSE, CANCEL, CANCEL_ALL and SET_LEVERAGE can be sent and read back on testnet when the operator runs each stage by hand, in the order 1, 2, 5, 3, 4 so stage 3 can refuse leverage for OPEN_ORDERS on a flat account. It does not inject an unclear exchange outcome, and it never talks to mainnet. Production wiring, encryption and the Postgres store are out of scope for that check. See `docs/RUNBOOK_ENGINE_LIVE_CHECK.md`.

## 8. Data model (summary)

Conventions: UUID keys, UTC timestamps, `numeric` for money and quantities, RLS on user-owned tables.

- Identity and billing: profiles, user_settings, plans, subscriptions, billing_events (unique event ID), trial_claims (keyed hashes, survives account deletion).
- Accounts: exchanges, exchange_accounts, exchange_credentials (ciphertext only, never readable by the browser role), account_snapshots.
- Instruments: instruments, exchange_instruments.
- Execution: engine_actions, engine_legs, engine_events, engine_leg_orders, orders, order_events (append-only), fills.
- Positions and PnL: positions_current, position_cycles, funding_payments, equity_snapshots_user.
- Platform: notifications, audit_log (append-only), risk_events, system_flags (kill switches).

A given exchange account can be connected to only one platform user at a time.

## 9. Security

- Trade-only credentials; never request or store withdrawal permission; refuse keys that have it where detectable.
- Secrets never logged, never returned by an API, never sent to the frontend, never committed.
- Envelope encryption with KMS and key versions for rotation. Design: `docs/DESIGN_CREDENTIALS.md`.
- Every query scoped by user; account ownership verified on every trading call; cross-tenant tests are automated.
- Short-lived JWTs; step-up 2FA for connecting accounts and for close-all.
- Rate limiting, strict CORS and CSP, dependency and secret scanning, separate dev, staging and production environments.
- Country gating from day one; blocklist is configuration decided with a lawyer.
- Independent security and engine review before any real money.

## 10. Roadmap

0. Foundations and research (repo, docs, exchange capability matrix)
1. Auth, app shell and design system
2. Core domain models and adapter framework with fake exchange
3. Hyperliquid read-only adapter (testnet)
4. Secure account connection and credential encryption
5. Market data and terminal UI without trading
6. Single-account execution on testnet
7. Multi-account execution engine
8. Positions and orders management, reconciliation
9. Portfolio dashboard and analytics
10. Second exchange adapter
11. SaaS layer: plans, Stripe, trial rules, notifications
12. Hardening and independent review
13. Closed beta with real money and tiny limits
14. Public launch, then one exchange at a time

Each phase ends with a demo, passing automated tests and a written decision to proceed.

## 11. Conventions

- Small changes, one feature per branch, CI must pass.
- Trading-critical modules (engine, adapters, credential encryption, auth, billing webhooks) need tests before they count as done.
- Real exchange API responses captured from testnet or documentation become fixtures.
- Decisions that change the plan go into `docs/DECISIONS.md` or `docs/adr/`.
