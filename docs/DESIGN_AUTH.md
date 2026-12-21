# API login verification (A1-a)

This library verifies Supabase access tokens on the API. It is offline code
only. It is not wired into the application.

## What the library checks

- The token is a three-part JWT of bounded length, with strict JSON in the
  header and payload.
- The header algorithm is exactly `ES256` or `RS256`, and it matches the
  key named by `kid`. Algorithms such as `none` and `HS256` are refused.
  Headers that try to point at another key (`crit`, `jku`, `x5u`, `jwk`,
  `x5c`) are refused. This blocks algorithm-confusion attacks, including
  using a public key as an HMAC secret.
- The signature is checked before any claim is trusted.
- Required claims: `sub`, `exp`, `iat`, `iss`, `aud`, and `role` equal to
  `authenticated`. Anonymous and service-role tokens are refused.
- `aal` must be `aal1` or `aal2`. A missing `aal` is treated as `aal1`.
- Sensitive API actions can require `aal2` and a recent login. Supabase
  row-level rules do not protect this API, because the API uses its own
  database connection. Assurance has to be enforced here.

## Freshness

VERIFY: the official Supabase JWT claims reference documents `amr` as an
optional list of objects with `method` and `timestamp`. The library takes
the largest integer `timestamp` as `last_auth_s`. Malformed items are
ignored. If none is found, recent-login checks fail closed.

## VERIFY

- Which signing method the Supabase project uses. ES256 or RS256
  asymmetric keys must be enabled in the Supabase dashboard. HS256
  shared-secret signing is deliberately not supported.
- The exact issuer and audience strings for the project.
- The `amr` shape on real tokens.
- Where the API will later load its JWKS. This task does not fetch keys.

## Not done

- No wiring into the real app
- No JWKS fetching or caching
- No revocation check
- No web changes
- No dashboard settings
