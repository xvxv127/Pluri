# Terminal design

This file records the owner-facing terminal surfaces. It does not replace
`docs/ARCHITECTURE.md`.

## Market data

`GET /v1/markets` returns the public Hyperliquid testnet market list for a
signed-in user. The reply has `fetched_at_ms` and `markets`. Each market has
only these fields: `exchange_code`, `environment`, `symbol`, `size_decimals`,
`max_leverage`, `mid`, `oracle`, `tradable`. Prices and mids are decimal
strings. A missing mid or oracle is `null`. A delisted instrument stays in
the list with `tradable` false.

The data is public exchange info. The route uses the Hyperliquid info
endpoint only. It never uses an exchange key and never posts to `/exchange`.
The current route is testnet only.

One snapshot is kept in the API process and refreshed at most every 5
seconds. Callers that arrive during a refresh share that one fetch. If a
refresh fails and the last good snapshot is younger than 60 seconds, the
route returns that snapshot; `fetched_at_ms` still shows when it was
fetched. An older snapshot is not used. The reply is not stored by the
browser (`Cache-Control: no-store`).

## Order preview

`POST /v1/orders/preview` sizes one order for one to twenty of the
signed-in user's accounts. The size is a USD notional **per account**,
not a size shared across accounts. The preview stores nothing and sends
nothing to an exchange.

The reply lists each account with a quantity, an estimated notional, and
a list of check codes. An empty check list means that account may
proceed. `ok` is true only when every account has an empty check list.

Check codes:

- `INSTRUMENT_NOT_TRADABLE`: the symbol is missing from the snapshot or
  the market is marked not tradable.
- `PRICE_UNAVAILABLE`: the snapshot has no usable mid price.
- `ACCOUNT_NOT_FOUND`: the account id is not one of this user's
  accounts. The same code is used for another user's id, so ownership
  is not revealed.
- `ACCOUNT_NOT_ACTIVE`: the account or its credential is not active.
- `AGENT_EXPIRED`: the stored agent expiry is already past.
- `ENVIRONMENT_NOT_ALLOWED`: the account is not on testnet.
- `BELOW_MIN_SIZE`: the sized quantity rounds down to zero.
- `ABOVE_MAX_ORDER_NOTIONAL`: the requested notional is above the
  order cap.
- `BELOW_MIN_NOTIONAL`: the estimated notional is below the minimum.
  That minimum is marked VERIFY against Hyperliquid docs.
- `LIMIT_TOO_FAR`: a limit price is farther from the mid than the
  allowed distance.

The preview is not a promise. Prices move, and submit will plan again
from a fresh snapshot. A successful preview does not reserve size, lock
a price, or place an order.

## Order submit and status

`POST /v1/orders` stores one OPEN request for the signed-in user. It
does not send anything to an exchange. A later runner (T3) executes
stored actions. `GET /v1/orders/{request_id}` reads the stored status.

The rule is all-or-nothing. Submit plans again from a fresh snapshot.
If any requested account has a check code, the answer is not allowed
and nothing is stored.

The rule is idempotent. The caller supplies a `request_id`. The same
user, the same `request_id`, and the same request fields return the
already stored action. A moved market price does not change that match,
because the fingerprint is built from the request fields only. The same
`request_id` with a different body is a conflict. Two different users
may use the same `request_id`; those are independent actions.

Submit and status need a signed-in session at aal2. They do not need a
fresh login.

## Runner

A stored OPEN order is picked up by a runner. The runner is a library
only. It is not wired into the API or any process yet.

An order older than 60 seconds is expired. Expired orders are closed
without being sent. They are never sent late.

One runner process handles one action at a time. Sending twice is
prevented by the executor's write-ahead record, not by the runner.

For now, only one runner process should run. A second runner is safe
against a double send because of that write-ahead, but the work is not
yet load balanced.

## Order ticket (web)

The Terminal page can show an order ticket. It stays hidden unless
`NEXT_PUBLIC_ORDER_TICKET_ENABLED` is exactly `true`. The ticket is
testnet only. It uses the existing preview, submit, and status APIs.
A successful preview is required before Place order. The same request
id is reused if a submit is retried with the same form, so a retry
cannot place a second order. After a submit, the page watches each
leg for up to 120 seconds.
