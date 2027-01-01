# Order-path inventory

This is a read-only inventory of the order path as the code stands today.
It names files and functions so each claim can be checked. Nothing in
this document is wired into the public API. `docs/adr/` currently holds
only `.gitkeep`. The engine design notes used here are in
`docs/ARCHITECTURE.md` and `docs/DECISIONS.md`.

## 1. From "buy X on accounts A and B" to a stored action

There is no function today that takes a user request such as "buy X on
accounts A and B" and turns it into a stored action. The public API in
`apps/api/src/pluri_api/main.py` mounts only health, session, and, when
wired, connect, account list, and disconnect. `apps/api/src/pluri_api/routers/`
has no order route.

What already exists, and could be called by a later API, is the storage
step after the legs are already built:

- `EngineRepository.create_action` in
  `apps/api/src/pluri_api/engine/repository.py`. Implemented by
  `PostgresEngineRepository.create_action` in
  `apps/api/src/pluri_api/engine/postgres_repository.py` and by
  `InMemoryEngineRepository.create_action` in
  `apps/api/src/pluri_api/engine/memory_repository.py`.
- Inputs: `user_id`, an `Action` of fresh `PENDING` legs, `RequestType`,
  a request fingerprint, `now_ms`, and one `LegSpec` per leg. For OPEN
  and CLOSE that spec is an `OrderSpec` in
  `apps/api/src/pluri_api/engine/specs.py`. `OrderSpec.from_intent`
  copies an `OrderIntent` from `apps/api/src/pluri_api/domain/models.py`
  and drops `client_order_id`.
- Returns: `(ActionRecord, Action, created)`. A repeat of the same user,
  request id, and fingerprint returns the stored action with
  `created=False`. A reused request id with a different fingerprint
  raises `RequestIdConflict`.
- Writes, in one transaction: `engine_actions`, `engine_legs`, and
  `engine_leg_orders`. See
  `supabase/migrations/20261219154000_engine_schema.sql` and
  `supabase/migrations/20261219180000_engine_leg_orders.sql`.
  `create_action` does not write `engine_events`. Events start later,
  when `apply_event` records the first machine event.
- `docs/ARCHITECTURE.md` still lists older table names
  `execution_requests` and `execution_legs` in its data-model bullet.
  The code and migrations use `engine_actions`, `engine_legs`,
  `engine_events`, and `engine_leg_orders`.

`create_action` does **not** take guardrails, a price guard, an account
cap, or pause flags. Those run later, at send time, if an executor is
wired:

- Pause: `StorePauseGate.check` in
  `apps/api/src/pluri_api/engine/pause.py`, called from
  `Executor._pre_session_pause`. Stores: `MemoryPauseStore` and
  `PostgresPauseStore` in `apps/api/src/pluri_api/pause_store.py`.
- OPEN price, size, and account exposure: `GuardrailPreflightChecker.check`
  and `GuardrailPreSendChecker.check` in
  `apps/api/src/pluri_api/engine/guardrails.py`. Price comes from
  `HyperliquidReferencePriceSource.prices_for` in
  `apps/api/src/pluri_api/exchanges/hyperliquid/reference_price.py`.
  Defaults on `GuardrailConfig`: max order notional 10000 USD, max
  account notional 50000 USD, max limit distance 500 bps, max source
  gap 100 bps, max price age 15 seconds.
- CLOSE snapshot check: `ClosePreSendChecker.check` in
  `apps/api/src/pluri_api/engine/presend.py`. Close planning itself is
  `build_close_spec` and `plan_close_specs` in
  `apps/api/src/pluri_api/engine/close_plan.py`.
- CANCEL, CANCEL_ALL, SET_LEVERAGE: `CancelPreSendChecker`,
  `CancelAllPreSendChecker`, and `SetLeverageChecker` in the same
  `presend.py` file.

Missing today: account-ownership checks for a multi-account order, plan
and risk limits, a preview token, construction of one `Leg` and one
`OrderSpec` per account, and any API that calls `create_action`. An API
route cannot call a finished "submit order" service, because that
service does not exist. It could call `create_action` only after new
code builds the action, legs, and specs.

## 2. How a stored action is executed

The send entry points are on `Executor` in
`apps/api/src/pluri_api/engine/executor.py`:

- `execute_stored_action(user_id, request_id)` loads the stored action
  and specs, then fans out. OPEN uses `_execute_open_action` and
  `send_leg`. CLOSE uses `_execute_close_action` and `send_close_leg`
  only when a close checker is configured. CANCEL, CANCEL_ALL, and
  SET_LEVERAGE use `_execute_operation_action` only when the matching
  checker is configured. With no checker those kinds return
  `KIND_NOT_SUPPORTED` and stay `PENDING`.
- `execute_action(user_id, request_id, plan)` is OPEN-only and uses a
  caller-supplied plan. `execute_stored_action` rebuilds that plan from
  stored specs with placeholder client ids. The executor then ignores
  any client id on the plan and derives one with
  `derive_client_order_id`.
- `send_leg` is the per-leg OPEN send.

The executor needs a `LegSessionProvider`. The real one is
`CredentialSessionProvider.open` in
`apps/api/src/pluri_api/credentials/session_provider.py`. It loads the
stored credential with `open_for_session`, which writes a `SESSION_OPEN`
audit row before returning the sealed blob. Only after that does
`EnvelopeOpener.open_secret` unwrap. Then it yields `(adapter, session)`.
`HyperliquidRuntimeFactory.build` builds one TESTNET adapter per
account. A trading `HyperliquidAdapter` cannot be constructed on
mainnet: `adapter.py` `__init__` refuses trading dependencies unless
the network is TESTNET.

`Executor.__init__` requires `pause_gate` and `open_checker`. CLOSE,
CANCEL, CANCEL_ALL, and SET_LEVERAGE checkers are optional; without
them those kinds stay `KIND_NOT_SUPPORTED`.

Account lock: `Executor.send_leg` takes `_AccountLockTable.acquire` for
`(exchange_code, account_ref)` before the OPEN pre-send check and
releases it after the send. Timeout returns `CHECK_UNAVAILABLE`. The
lock is in-process only. CLOSE, CANCEL, CANCEL_ALL, and SET_LEVERAGE
sends do not take this lock. UNSURE whether that is intended.

Unclear results: anything that is not a clear refusal and not proven
unsent becomes `AdapterUnclear`, and the leg goes to `UNCLEAR`. A
timeout or `UnknownOutcome` is unclear. Recovery is
`RecoveryJob.run_once` in `apps/api/src/pluri_api/engine/recovery.py`
for OPEN and CLOSE, and `OperationRecoveryJob` in
`apps/api/src/pluri_api/engine/recovery_ops.py` for CANCEL, CANCEL_ALL,
and SET_LEVERAGE. Recovery looks up. It never sends. Fill updates come
from `FillTracker.run_once` in
`apps/api/src/pluri_api/engine/tracking.py`. There is no automatic
re-send. Explicit re-send is `ResendService.resend` in
`apps/api/src/pluri_api/engine/resend.py`, OPEN only.

Hyperliquid adapter support today, in
`apps/api/src/pluri_api/exchanges/hyperliquid/adapter.py`:

- Order types: LIMIT and MARKET. MARKET is an IOC limit with
  `max_slippage_bps`. Time in force: GTC, IOC, ALO.
- Reduce-only: supported on place.
- `place_order`: trading adapter only, testnet only. LIVE placement is
  refused.
- `cancel_order`: by client id, trading adapter only.
- `cancel_all`: perpetual orders, optional instrument filter, batches of
  50. Batch size and mainnet are VERIFY.
- `close_position`: reduce-only IOC market with a slippage cap, one-way
  mode. Mainnet VERIFY.
- `set_leverage`: cross only. Isolated raises `NotSupported`. Live
  `get_leverage` is still marked VERIFY in the adapter comments.
- `set_tp_sl` and `subscribe_private`: `NotSupported`. An intent that
  carries `take_profit` or `stop_loss` is `ValidationFailed` in
  `HyperliquidAdapter._validate_intent`.
- Positions, balances, open orders, fills: implemented as reads.
- Without trading dependencies the adapter is read-only and write
  methods raise `NotSupported`.
- A GTC or ALO partial fill is returned as `OrderStatus.UNKNOWN` with
  `raw_status filled_partial`. The executor maps that to
  `AdapterUnclear`. An IOC partial fill is `CANCELLED` with
  `raw_status filled_partial`. The IOC partial-fill reply shape is
  VERIFY. Several weights remain VERIFY. See
  `docs/EXCHANGE_MATRIX.md` and the module docstring in `adapter.py`.
- `docs/ARCHITECTURE.md` still says "The engine does not exist yet" in
  the adapter section. That sentence is stale: `pluri_api.engine`
  exists, and it is not wired.

## 3. Reads the UI will need

Hyperliquid info reads go through `HyperliquidInfoClient.post_info` in
`apps/api/src/pluri_api/exchanges/hyperliquid/info_client.py`. That
client has no key and cannot post to `/exchange`. Account reads still
need the master address.

Adapter methods in `adapter.py`:

| Read | Function | Returns | Freshness | Key session |
| --- | --- | --- | --- | --- |
| Instruments | `list_instruments` | `list[Instrument]` | Each call reloads `meta` through `_load_universe`. Later `_coins` lookups reuse the in-adapter maps until a missing coin forces a reload. | Adapter session required by `_session`. Info call itself is public. |
| Prices | `HyperliquidReferencePriceSource.prices_for` | oracle, mid, `fetched_at` | `metaAndAssetCtxs` cached 5 seconds. `allMids` fetched each call. Guardrails refuse prices older than `max_price_age_s` (default 15). | No key. Info client only. |
| MARKET cap mid | `HyperliquidAdapter._market_cap` | slippage limit from live `allMids` | Live call at placement preflight, separate from the guardrail price source. Can be a few seconds old at send. | Uses the info client on the already-opened adapter. |
| Ping / mids | `ping` | none, posts `allMids` | Live call | Session object required; no signing |
| Balances | `get_balances` | `list[Balance]` | Live `spotClearinghouseState` and `clearinghouseState`. Requires unified account. Available margin is `None`. | Session required. Info uses master address, not the agent key. |
| Positions | `get_positions` | `list[Position]` | Live `clearinghouseState` | Same as balances |
| Open orders | `get_open_orders` | `list[ExchangeOrder]` | Live `frontendOpenOrders`. A coin missing from the loaded universe raises in `_coins`. Architecture says this read fails closed on unsupported rows. | Same |
| Fills | `get_fills` | `list[Fill]` | Live history since a time | Same |
| Order lookup | `get_order_by_client_id`, `get_order_by_venue_id` | `ExchangeOrder` or `None` | Live `orderStatus`. `None` is never proof. Client-id lookup needs a trading adapter. | Session required |
| Leverage | `get_leverage` | `LeverageSetting` | Live `activeAssetData`. Weight VERIFY. | Session required |

None of these reads is exposed by an API route today. The UI cannot
call them through `main.py`.

Public market data (`allMids`, `metaAndAssetCtxs`, instrument universe)
does not need the agent key. Positions, balances, and open orders need
the master address. The current session provider still unwraps the
stored key to build an `AdapterSession` before those account reads.
UNSURE whether a later read path will open a session without unwrap.

## 4. Who may unwrap a key

Design in `docs/DESIGN_CREDENTIALS.md`: the public API may wrap and
generate a data key, and must never unwrap. The trading worker unwraps.
`KeyWrapper` and `KeyUnwrapper` in
`apps/api/src/pluri_api/credentials/key_service.py` encode that split.
`test_api_role_cannot_unwrap` in
`apps/api/tests/test_credentials_roles.py` checks the fake service.

`CredentialSessionProvider.open` is the unwrap path. It needs a worker
store and an `EnvelopeOpener`. Production must therefore run the
executor and any key-session reads in a worker process that holds the
unwrap role. The public API may store an order and serve status from
the engine tables without unwrapping.

`apps/api/scripts/run_dev_api.py` already holds both roles in one
process: `FakeKeyService` API handle for connect, WORKER handle for
activation, and the in-memory credential store. It does not build an
engine repository, session provider, or executor. It could, in that
same dev process, unwrap and send, because the process already opens
worker material for activation. That would be a local exception, not
the production split.

## 5. Written but not wired

Nothing in `main.py`, the routers, or `run_dev_api.py` calls these:

- `EngineRepository.create_action`, `get_action`, `get_leg`,
  `list_events`, and the Postgres and memory repositories
- `Executor.execute_stored_action`, `execute_action`, `send_leg`, and
  the close, cancel, cancel-all, and leverage send paths
- `CredentialSessionProvider.open` and `HyperliquidRuntimeFactory.build`
  for trading sessions. The dev API builds a runtime factory only for
  credential activation.
- `GuardrailPreflightChecker`, `GuardrailPreSendChecker`,
  `ClosePreSendChecker`, and the cancel, cancel-all, and leverage
  pre-send checkers
- `StorePauseGate` on the send path. Pause storage exists; the executor
  is not started.
- `RecoveryJob`, `OperationRecoveryJob`, `FillTracker`,
  `ResendService`, `ManualResolutionService`
- `build_close_spec` and `plan_close_specs`
- `HyperliquidReferencePriceSource`
- Hyperliquid `place_order`, `cancel_order`, `cancel_all`,
  `close_position`, `set_leverage`, and the account reads, except where
  activation uses `check_agent_approval`
- Redis locks, ARQ/Dramatiq jobs, WebSocket gateway, market-data
  process, account-stream process

The hand-run script `apps/api/scripts/engine_live_check.py` does wire
an in-memory engine store, guardrails, pause store, recovery, fill
tracking, and an executor for a local testnet check. That script uses
its own `DevLegSessionProvider`, not `CredentialSessionProvider`. CI
does not run that script. It is not the product API.

`run_dev_api.py` already constructs `HyperliquidRuntimeFactory` for
credential activation. It does not construct `CredentialSessionProvider`
or the executor.

## 6. Gaps

### (a) API route that accepts a multi-account order and stores it

Exists to reuse: auth guards, account ownership from the credential
store, `OrderIntent` / `OrderSpec`, `create_action`, Postgres engine
tables, idempotent request id.

Must be new: the route, request validation, ownership check per
account, building one leg and spec per account, a fingerprint, and a
choice of store. Production must use `PostgresEngineRepository`. The
API must not unwrap a key or call the exchange on submit.

### (b) Route that reads each leg's status

Exists to reuse: `get_action`, `get_leg`, `list_events`,
`derive_action_status` in `engine/machine.py`. Reads already take
`user_id` first.

Must be new: the route and a response allowlist. No engine read is
mounted.

### (c) Runner that executes stored actions

Exists to reuse: `Executor.execute_stored_action`, session provider,
runtime factory, pre-send checkers, recovery jobs, fill tracker, pause
gate.

Must be new: a worker process, Postgres repository wiring, unwrap-capable
key service, pause store, price source, and a loop that picks up stored
PENDING actions. Nothing polls for work today.

### (d) Market data read

Exists to reuse: `HyperliquidInfoClient`, `list_instruments`,
`HyperliquidReferencePriceSource.prices_for`, `ping`.

Must be new: an API or market-data process and a cache policy. No
route serves prices or instruments. Architecture plans a separate
market-data process. That process is not built.

### (e) Positions, open orders, and balances reads

Exists to reuse: `get_positions`, `get_open_orders`, `get_balances`,
`get_fills`.

Must be new: a read path that proves account ownership, a process
allowed to open a session, and API responses that never return keys or
addresses beyond what the UI is allowed to see. Whether those reads
must unwrap is UNSURE: Hyperliquid info reads use the master address,
but `CredentialSessionProvider.open` always unwraps today.

## 7. Risks

- Duplicate sending: Hyperliquid does not reject a reused client id.
  Safety depends on write-ahead `AttemptStarted`, derived ids, and
  recovery lookup. A second executor in another process would not share
  the in-process account lock or the adapter placement ledger.
- Stale prices: MARKET caps use a live `allMids` read in
  `HyperliquidAdapter._market_cap`. Guardrails refuse prices older than
  15 seconds, but that mid can still be a few seconds old when the
  order goes out. The 8 second `expiresAfter` bounds that delay.
  Mainnet clock and price behaviour remain VERIFY.
- Partial fills: a GTC or ALO partial fill is UNKNOWN and becomes
  UNCLEAR. IOC partial fill shape is VERIFY. Fill tracking polls by
  client id and is not wired.
- Timeouts: an unclear send must not be retried with the same id.
  Recovery is not running, so a stuck SENDING or UNCLEAR leg would stay
  stuck.
- Pause flags: the executor fail-closes if pause state cannot be read,
  but only after a runner exists. The API has no pause check on submit
  because submit does not exist.
- Session reuse: `CredentialSessionProvider` caches one runtime per
  account id. A revoked or rotated credential must not keep using a
  cached adapter. UNSURE how a live worker would drop that cache after
  disconnect.
- Account lock covers OPEN sends only. A close or cancel on the same
  account can overlap an OPEN send in the same process.
- `create_action` stores legs before any exchange call, which is the
  right order, but nothing yet stops a caller from building legs for
  an account the user does not own. That check is still missing.
