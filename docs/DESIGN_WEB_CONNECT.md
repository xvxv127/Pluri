# Web connect-account form

The accounts page can show a connect form for a Hyperliquid testnet
API wallet. The form is off unless the owner turns it on.

## What the form does

The user enters a master wallet address, a trade-only agent key, and
an optional label. The browser checks the shape of those fields, then
sends them straight to the Pluri API. The Next.js server never sees
the key. After every submit, success or failure, the form is cleared
and the key is not kept.

A successful reply means the key was saved and is being checked. The
page does not list accounts yet. Account status will appear once
account listing exists.

## Settings

The owner edits `apps/web/.env.local` by hand. This repository does
not store those values.

| Setting | Meaning |
| --- | --- |
| `NEXT_PUBLIC_PLURI_API_URL` | API base URL. HTTPS is required, except HTTP on localhost or 127.0.0.1 |
| `NEXT_PUBLIC_CONNECT_FORM_ENABLED` | Show the form only when this is exactly `true`. Default is off |

## Safety

The key goes from the browser to the API over HTTPS. It is not sent
through the Next.js server, is not written to storage, and is not put
in the page URL.

The form must stay off until the independent security review is done.
Do not set `NEXT_PUBLIC_CONNECT_FORM_ENABLED=true` before that review.
