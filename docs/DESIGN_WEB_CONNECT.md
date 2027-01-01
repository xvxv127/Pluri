# Web connect-account form

The accounts page can show a connect form for a Hyperliquid testnet
API wallet. The form is off unless the owner turns it on.

## What the form does

The user enters a master wallet address, a trade-only agent key, and
an optional label. The browser checks the shape of those fields, then
sends them straight to the Pluri API. The Next.js server never sees
the key. After every submit, success or failure, the form is cleared
and the key is not kept.

A successful reply means the key was saved and is being checked.

## Account list

When the connect form is on, the accounts page also loads the signed-in
user's accounts from `GET /v1/accounts`. The list shows the label,
exchange, network, status, agent-key expiry, and a key fingerprint when
one is present. Disconnected accounts stay hidden by the API. A Refresh
button reloads the list, and a successful connect reloads it too.

The list request uses the login token and never puts that token, the
API address, or raw reply text on the page. The form stays off until
the owner turns it on.

## Disconnect

Each listed account has a Disconnect button. A confirmation dialog
warns that Pluri will delete its copy of the agent key and stop using
the account. Pluri cannot remove the agent on Hyperliquid. The user
must also remove the agent (API wallet) on the Hyperliquid site. After
a successful disconnect, the list is reloaded and the account no
longer appears. The page never shows account ids in the disconnect
text.

## Settings

The owner edits `apps/web/.env.local` by hand. This repository does
not store those values.

| Setting | Meaning |
| --- | --- |
| `NEXT_PUBLIC_PLURI_API_URL` | API base URL. HTTPS is required, except HTTP on localhost or 127.0.0.1 |
| `NEXT_PUBLIC_CONNECT_FORM_ENABLED` | Show the form and account list only when this is exactly `true`. Default is off |

## Safety

The key goes from the browser to the API over HTTPS. It is not sent
through the Next.js server, is not written to storage, and is not put
in the page URL.

The form must stay off until the independent security review is done.
Do not set `NEXT_PUBLIC_CONNECT_FORM_ENABLED=true` before that review.
