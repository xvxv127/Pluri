# Web MFA login gate (A1-b1)

Required authenticator-app second factor for signed-in access to the
terminal. This task is the pure gate and proxy wiring only. There are no
enroll, verify, or backup pages yet.

## Assurance levels

`supabase.auth.mfa.getAuthenticatorAssuranceLevel()` returns
`{ currentLevel, nextLevel }` (Supabase official):

| current / next | Meaning |
| --- | --- |
| aal1 / aal1 | No second factor enrolled |
| aal1 / aal2 | A factor exists; this session has not used it |
| aal2 / aal2 | Session has completed MFA |
| aal2 / aal1 | Stale token |

## Gate table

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

## Why fail closed

A missing or unexpected assurance level must never open the terminal.
Redirecting to verify (or staying on verify when levels are unknown)
keeps the session away from trading UI until MFA state is clear.

## Not done

- No `/mfa/enroll`, `/mfa/verify`, or `/mfa/backup` pages
- No factor enrollment or challenge UI
- No API changes

## VERIFY

- The Supabase dashboard must have authenticator-app MFA enabled.
- After a successful verify, confirm the session token refreshes to
  `aal2` before the gate allows protected paths.
