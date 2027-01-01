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
