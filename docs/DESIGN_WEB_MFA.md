# Web MFA (A1-b1 / A1-b2 / A1-b3 / A1-b4)

Required authenticator-app second factor for signed-in access to the
terminal. Two verified TOTP factors are required before the (app) shell
renders. Recovery codes and phone factors are out of scope.

## Assurance levels

`supabase.auth.mfa.getAuthenticatorAssuranceLevel()` returns
`{ currentLevel, nextLevel }` (Supabase official):

| current / next | Meaning |
| --- | --- |
| aal1 / aal1 | No second factor enrolled |
| aal1 / aal2 | A factor exists; this session has not used it |
| aal2 / aal2 | Session has completed MFA |
| aal2 / aal1 | Stale token |

## Proxy gate (A1-b1)

| Context | Decision |
| --- | --- |
| Not signed in on a protected path or any `/mfa` path | Redirect to `/login` |
| Protected path, `currentLevel` aal2 | Allow |
| Protected path, aal1 / aal2 | Redirect to `/mfa/verify` |
| Protected path, aal1 / aal1 | Redirect to `/mfa/enroll` |
| Protected path, null / unknown / unexpected | Redirect to `/mfa/verify` (fail closed) |
| `/mfa/verify`, aal1 / aal1 | Redirect to `/mfa/enroll` |
| `/mfa/enroll`, aal1 / aal2 | Redirect to `/mfa/verify` |
| Other `/mfa` pages (e.g. `/mfa/backup`), aal2 | Allow |
| Other `/mfa` pages, aal1 | Same enroll / verify rules as above |
| `/mfa` paths, null / unknown levels | Redirect to `/mfa/verify`, or allow if already there |

Protected paths match the existing list in the session proxy
(`/dashboard`, `/terminal`, `/positions`, `/orders`, `/analytics`,
`/accounts`, `/settings`, `/reset-password`). `/mfa` is signed-in-only
but uses the MFA-page rules, not the protected-path aal2 allow rule.

## Pages (A1-b2)

MFA routes live outside the `(app)` group so the layout second lock
cannot redirect into itself.

| Path | Role |
| --- | --- |
| `/mfa/enroll` | First authenticator (`friendlyName` `authenticator`) |
| `/mfa/verify` | Login second step; user can switch between verified authenticators (that is how the backup is used) |
| `/mfa/backup` | Required second authenticator (`friendlyName` `backup`) |

Flow:

1. Password login (aal1).
2. Enroll first TOTP if none exists; otherwise verify an existing factor.
3. After verify, the session should be aal2; the (app) layout then
   requires a second verified TOTP and sends the user to `/mfa/backup`
   until two exist.
4. All three pages offer Log out. Codes are validated with
   `validateTotpCode`. UI errors come from `lib/auth/messages.ts` only
   (never server error text). Factor ids, QR data, secrets, and codes
   are never logged or put in URLs.

Enroll / backup on load: `listFactors`, unenroll this user's unverified
TOTP leftovers, then `enroll`. If enroll fails (for example a friendly-name
conflict from a double or concurrent render), list again, unenroll every
unverified TOTP only, and retry enroll once. Show the QR with
`<img src={qr_code}>` (never `dangerouslySetInnerHTML`) and the secret as
plain text. Above the QR the setup form tells the user to scan, then type
the 6-digit code, and not to reload or leave the page, because a reload
creates a new code and the scanned one stops working. A smaller line asks
them to name the entry so the two authenticators can be told apart (for
example Pluri main and Pluri backup). The backup page still shows the
different-device note as well. Submit runs `challenge` then `verify`. A
wrong code stays on the page with the generic MFA message and clears the
field. On success the browser does a full navigation
(`window.location.assign`) to the safe next path so the proxy and server
layouts see the new aal2 cookies.

## Connection failures (A1-b4)

Installed `@supabase/supabase-js` 2.120.0 re-exports `@supabase/auth-js`
2.120.0. Auth errors carry `name`, `status`, and `code`. A fetch that
fails before a reply (offline, refused, CORS, and similar) is returned as
`AuthRetryableFetchError` with `status` `0` and no `code`. The same class
is also used for HTTP 5xx replies, with that HTTP status.

Login, sign-up, reset, and the MFA challenge / verify steps now show
"We could not reach the sign-in service. Check your connection and try
again." when `status === 0` or `name === "AuthRetryableFetchError"`.
A 429, invalid credentials, or unconfirmed email is not a connection
failure. Messages never include server text, a host name, or the project
address.

VERIFY: that a paused Supabase project always yields `status` `0` on
these client calls. The installed fetch helper uses `0` when there is no
HTTP reply; this was not observed against a live paused project.

Once a user already has a verified factor, further enroll / unenroll
calls need an aal2 session (Supabase official).

## Hand-test notes (2026-12-21)

- After verify the page could hang on "Checking..." until reload; fixed
  with full-page navigation instead of `router.refresh` / `router.push`.
- The backup page could show "Something went wrong" from a setup-page
  race that enrolled the same friendly name twice; fixed by cleaning
  unverified leftovers and retrying enroll once.
- The owner confirmed by hand that a backup authenticator logs in when
  the first authenticator is unavailable.

## Second lock ((app) layout)

Before the signed-in shell renders:

1. `getAuthenticatorAssuranceLevel()` — if `currentLevel` is not `aal2`,
   redirect to `/mfa/verify`, or `/mfa/enroll` when `nextLevel` is
   `aal1`. On call error, redirect to `/mfa/verify` (fail closed).
2. `listFactors` — if fewer than two verified TOTP factors, redirect to
   `/mfa/backup`.

Decision logic is pure: `decideAppLayoutGate` in `lib/auth/mfa-gate.ts`.
The Suspense fallback is empty so the shell does not flash.

## Why fail closed

A missing or unexpected assurance level must never open the terminal.
Redirecting to verify (or staying on verify when levels are unknown)
keeps the session away from trading UI until MFA state is clear.

## Not built yet

- A security settings page to remove a lost authenticator and add a
  replacement.
- A way to deal with a user who has lost both authenticators. Before
  real customers, write an operator procedure: a manual identity check,
  then an admin unenroll / reset path. Do not invent a self-serve
  bypass in the product.

## VERIFY

- The Supabase dashboard must have authenticator-app MFA enabled (owner
  must confirm).
- After a successful verify, confirm the session is `aal2` on the next
  full request (navigation uses `window.location.assign`).
- Any project cap on how many TOTP factors one user may enroll.
- Installed `@supabase/auth-js` types say `totp.qr_code` may need a
  `data:image/svg+xml;utf-8,` prefix for `<img src>`, while this task
  treats `qr_code` as an SVG data URL already. Confirm which shape the
  live API returns before shipping.
- `listFactors().totp` is typed as verified TOTP factors only; confirm
  that matches the live reply used for the second-factor count.
- The enroll / backup setup page still creates a fresh factor on every
  render; a double render can still invalidate the first QR even with
  the one enroll retry.
