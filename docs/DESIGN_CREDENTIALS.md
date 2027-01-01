# Credential storage design

This document is the design for storing exchange trading keys. It is not
implemented. No code, table, or endpoint described here exists yet, except
the pieces named as already in the repository.

## Plain-language summary

Pluri will hold a trade-capable key for each exchange account a user
connects. On Hyperliquid that key is an API wallet. "API wallet" does
not mean "cannot lose money." A stolen key can still trade the account
and possibly move funds between the account's own balances and, if the
unverified SDK reading is right, into a vault. The claim "cannot
withdraw to another address" stays VERIFY. See "What a Hyperliquid
agent key can sign (state of knowledge)" under the threat model. Pluri
never asks for a main wallet key or a recovery phrase.

Each secret is locked with its own one-time data key. That data key is
itself locked by a master key that lives in a managed key service, not in
the app and not in Fly.io secrets. The database stores only locked blobs
and labels. A stolen database dump is not enough to trade.

Only the trading workers may unlock a key, and only long enough to open
one trading session for one account. The website, support tools, logs,
and Sentry never receive the secret. The public API sees the pasted key
only for the instant of shape-check and encryption, then discards it.
The API never calls the exchange with the user's key. After the paste,
the form is write-only: the screen can show a short fingerprint, never
the key again. While the API holds that plaintext, a fully compromised
API process could harvest keys pasted during the compromise.

A stolen Pluri login can trade every connected account. Encryption does
not help, because the system acts for the user. Mandatory 2FA, step-up
for sensitive actions, and pause switches are required before real
money. See "User authentication and step-up".

If the key service is down, Pluri refuses to open a trading session. It
does not fall back to a weaker store. Read-only market data keeps working.

This design does not stop a stolen trade-capable key from trading until
the user removes the API wallet on the exchange or it expires. Pluri-side
revoke destroys only Pluri's live copy. The design also does not stop a
fully compromised trading worker, a deploy of hostile code to that
worker, or a stolen Pluri login that has already passed 2FA.
Hyperliquid is the first exchange. Its adapter today cannot report
withdrawal permission: it reports that fact as unknown. Pluri still
refuses a main-wallet key by deriving the address and checking the
approved-agent list. That gate is in section 8.

---

## Conflicts with the repository

These points in the existing code or docs disagree with a product decision
or with a sentence in the task. The design follows the safer reading and
does not silently adapt.

1. **Withdrawal detection on Hyperliquid.** The product rule is: refuse or
   warn if withdrawal permission is detected. The adapter contract allows
   `validate_credentials` to report `withdrawal_permission_detected` as
   true, false, or unknown (`None`). The Hyperliquid adapter always reports
   `None`, and its capabilities set `withdrawal_permission_detectable` to
   false. The comment in the adapter says an agent key cannot withdraw.
   `docs/EXCHANGE_MATRIX.md` still marks "Agent cannot withdraw" as VERIFY.
   So today Pluri cannot flag a Hyperliquid key by a permission bit.
   The design therefore uses a real gate, not a user checkbox: derive the
   address from the pasted private key; REFUSE if it equals the declared
   master address (that is a main wallet key); require the derived address
   to appear in the master's approved agents (`extraAgents`, VERIFY).
   Keep the rule that `withdrawal_permission_detected == true` is refused.
   Keep the honest statement that Hyperliquid cannot report withdrawal
   permission. Do not pretend the adapter already detects withdrawal.

2. **Master address is public on-chain metadata, and still personal data.**
   Hyperliquid reads must use the master account address, not the agent
   address (`docs/EXCHANGE_MATRIX.md`). The live-check scripts load that
   address from `apps/api/.env.local`. Customer storage must not reuse that
   file. Decision: store the master address as plaintext account metadata
   so dashboard reads do not depend on the key service. Never log it.
   Mask it in the UI. The lawyer confirms the display rule.

3. **Current secrets path is operator-only.** `HyperliquidTestnetSecrets`
   reads `.env.local` for the owner's testnet agent key. That path is for
   hand-run checks. It is not the customer credential store.

4. **Roadmap order.** `docs/ARCHITECTURE.md` lists credential encryption as
   roadmap step 4, before the engine. The engine already exists. This
   design is the start of that missing credentials work.

5. **Stale architecture sentence.** Section 6 of `docs/ARCHITECTURE.md`
   still says "The engine does not exist yet." That sentence is out of
   date. This document does not rewrite it.

6. **Account-stream versus "only trading workers decrypt".** Architecture
   plans an account-stream process for private account data. Hyperliquid
   account reads today use the master address and do not need the agent
   key. Private streams are still `NotSupported` on the trading adapter.
   The design therefore: decrypt only in a process that must sign. If a
   later venue needs a secret to read private data, that process gets its
   own decrypt permission and is named in a later revision. It is not
   granted by default.

7. **No AEAD library is in the API dependencies yet.** `apps/api/pyproject.toml`
   has no `cryptography` package. Decision: `cryptography`, pinned and
   hash-locked, is approved for C1. This document does not add it.

8. **Fourth migration.** Three engine migrations already exist under
   `supabase/migrations/`. Credential tables are the planned fourth
   migration. `docs/RUNBOOK_APPLY_MIGRATION.md` now lists all five
   migrations as a draft.

---

## 1. Goals and non-goals

### What we protect, in order

1. **User funds.** A stolen Pluri database, log, or backup must not let
   anyone withdraw to another address, and must not let anyone trade
   unless they also break the key service and a trading worker. A stolen
   trade-capable key can still trade and can still move funds between the
   account's own balances. That is the real worst case.
2. **Keys.** Agent keys, API secrets, and passphrases stay encrypted at
   rest and hidden in memory, logs, errors, and the UI.
3. **Trading history.** Orders, fills, and positions stay scoped to the
   owning user. History is sensitive, but a history leak is less severe
   than a key leak.

### Goals

- Store one credential record per connected exchange account.
- Encrypt each secret with its own data key (envelope encryption).
- Keep the master key in a managed key service.
- Bind each ciphertext to user, account, exchange, record id, and version
  so a blob cannot be moved to another account.
- Let trading workers decrypt only to open a session or to finish
  PENDING validation. Let the rotation job decrypt only to rotate a
  data key.
- Validate the paste shape in the API, store a PENDING ciphertext, then
  let the trading worker validate the key against the exchange.
- Let the user revoke Pluri's live copy at any time by destroying the
  wrapped data key on the live row, and tell the user that the exchange
  API wallet must also be removed on the venue. Backup copies remain
  until backups expire.
- Fail closed when the key service is unavailable.
- Keep the existing rule: secrets never logged, never returned by an API,
  never sent to the frontend, never committed.

### Non-goals (not defended yet)

- A fully compromised trading worker that is allowed to decrypt. That
  process can trade while it holds a live session. Isolation limits the
  blast radius; it does not make a stolen worker harmless.
- A stolen Pluri login that has already passed 2FA, until the session
  is revoked or a pause switch is pressed. Encryption does not help.
- A fully compromised API process during the instant it holds a pasted
  key for encryption.
- A stolen trade-capable key used to bleed the account by trading
  (off-market limits filled by an accomplice, wash trades, forced bad
  fills). Guardrails reduce this; they do not remove it. The loss can
  equal the whole account balance.
- A user who is tricked into approving a malicious API wallet on the
  exchange website. Pluri can warn; it cannot stop the user on the venue.
- Withdrawal-permission detection on a venue that cannot report
  permissions. Hyperliquid is in this class today. The approved-agent
  gate is not a withdrawal-permission read.
- An attacker who already holds the agent key, after Pluri-side revoke.
  Only removing the API wallet on the exchange, or expiry, stops that
  attacker.
- Nation-state attack on the cloud KMS operator.
- Malware on the user's own computer that reads the key as they paste it.
- Perfect memory wiping in Python. See section 7.
- Mainnet trading. Hyperliquid placement in this repo is still testnet
  only until a later decision.
- Legal conclusions. Lawyer consultation is pending.

---

## 2. Threat model

For each attacker: what the design stops, and what remains.

### Database dump or leaked backup

**Stops:** The dump contains ciphertext, wrapped data keys, and metadata.
Without the key service, the blobs cannot be opened. Associated data
prevents moving a blob onto another account even if an attacker can write
to a restored copy.

**Residual:** Metadata leaks: which users connected which exchange, key
status, timestamps, fingerprints, and the master address stored as
plaintext account metadata. That is personal data. An attacker who also
has the key-service decrypt permission can open every blob.

### Stolen Supabase service key

**Stops:** The service key can read ciphertext if the backend role can
read those tables. It still cannot decrypt without the key service.

**Residual:** The service key is as powerful as the database role. If that
role can also write, an attacker can revoke keys (denial of trading) or
replace ciphertext (tamper; AEAD should then fail closed). Which Supabase
role bypasses RLS is VERIFY. Browser roles must never hold this key.

### Compromised dependency

**Stops:** CI has no customer keys and no key-service credentials. A
malicious package in CI cannot decrypt production blobs.

**Residual:** A malicious package that lands in a production trading
worker can wait for the next decrypt and copy the secret. Pinning,
review, and a small dependency set reduce this; they do not remove it.
The AEAD library itself becomes trusted code.

### Compromised app server or log pipeline

**Stops:** The public API process has wrap-only permission and never
unwraps. It never calls the exchange with the user's key. Logs and
Sentry must never contain secrets. Existing engine logs already record
leg ids and error class names, not secrets.

**Residual:** A compromised trading worker can decrypt. While the API
holds the plaintext for the instant of encryption, a fully compromised
API process could harvest keys pasted during the compromise. A log
pipeline that dumps request bodies could leak a paste. That endpoint
must be excluded from body logging. A future option is browser-side
encryption to a public key whose private half only the worker can use.
VERIFY KMS asymmetric support and the browser crypto API.

### Takeover of a user's Pluri login (phished password, stolen session)

**Attack path:** The attacker signs in as the user, or steals a live
session. They can trade, close, and change leverage on every connected
account through the engine. Encryption does not help, because the
system acts for the user.

**Stops:** Mandatory 2FA before any account can be connected. Passkeys
preferred. Fresh re-authentication to connect a key, revoke a key,
disconnect an account, and to send any order above a per-user notional
threshold. Short session lifetime and server-side session revocation.
Alert and email on a new device or location. A per-user pause switch
and a global pause switch. See "User authentication and step-up".

**Residual:** An attacker who also defeats 2FA, or who holds a session
that has just completed step-up, can still trade until the session is
revoked or trading is paused. Supabase Auth capabilities for passkeys,
TOTP and step-up are VERIFY.

### Malicious or curious operator / support person

**Stops:** No admin screen, SQL view, or support tool returns a secret.
Support can see status, fingerprint, exchange, and timestamps. Database
access by a human is an incident, not a support workflow.

**Residual:** A person with both database access and key-service decrypt
rights can steal keys. Those two rights must not sit on one everyday
login. Break-glass access is logged and rare.

### Malicious user reading or using another user's credentials

**Stops:** Every store call is scoped by the authenticated user id.
Associated data includes that user id, so a swapped blob fails to open.
Engine legs already carry `account_ref`; the session provider must check
that the account belongs to the caller. The executor already refuses a
session whose `account_ref` or `exchange_code` does not match the leg
(`PROVIDER_UNAVAILABLE`).

**Residual:** A bug that skips the ownership check. Cross-tenant tests
are required before real money.

### Replay of old ciphertext

**Stops:** Each record has a version. Associated data includes the
version. Opening an old blob against the current row fails. The live
row has no wrapped data key after revoke.

**Residual:** Destroying the wrapped data key in the live database does
not remove copies in backups or point-in-time recovery. The master key
stays alive, so a restored backup could decrypt a revoked credential
unless revocations are re-applied from the external record. See
section 10.

### SSRF or injection reaching the key service

**Stops:** The key-service client uses a fixed official endpoint, not a
user-supplied URL. Credential fields are never interpolated into that
URL. The public API cannot call decrypt.

**Residual:** A server-side request bug in the trading worker could still
reach the key service with the worker's own credentials. Least-privilege
IAM limits that to encrypt/decrypt on one key.

### Leaked Sentry event or log line

**Stops:** Secrets are not put in exceptions, event payloads, notes,
metrics, or logs. `AdapterSession` already hides secrets in `repr` and
`str`. Existing redaction tests for live-check scripts scan output for
keys and addresses.

**Residual:** A future traceback that includes a local variable. Sentry
scrubbing must drop request bodies on the credential endpoint and any
field named like a secret. VERIFY Sentry's scrubbing options in its
official docs.

### Developer laptop

**Stops:** Customer keys are not stored on laptops. `.env.local` holds
only the owner's testnet agent key for hand checks. The secret scan
flags `0x` plus 64 hex in git.

**Residual:** A laptop that is later given production key-service
credentials becomes a production decryptor. Production credentials stay
off developer machines.

### Cursor / AI tooling

**Stops:** This design forbids pasting keys into chat. Live-check
runbooks already say never to attach `.env.local` or `captures_raw`.
The secret scan still runs on git.

**Residual:** An assistant that is shown a secret can repeat it. The
rule is operational: never paste a key, address, or raw capture into a
chat or a ticket. Tooling is not a vault.

### User mistakes

**Stops:** The form asks for an API wallet or API key. The API checks
the paste shape, then stores a PENDING ciphertext. The trading worker
then validates against the exchange. Error messages never echo the
paste. If `withdrawal_permission_detected` is true, the key is refused.
If the paste is a recovery phrase, it is refused. On Hyperliquid, the
worker derives the address from the decrypted private key and REFUSES
if it equals the declared master address. The derived address must
appear in the master's approved agents. A main-wallet key fails that
gate.

**Residual:** Hyperliquid still cannot report withdrawal permission.
An approved agent can still trade and possibly move funds between the
account's own balances. See the agent-signable subsection below. The UI
must say: create an API wallet on the exchange; never paste the main
wallet key or the recovery phrase. "API wallet" does not mean "cannot
lose money."

### Stolen trade-capable key bleeds the account by trading

**Attack path:** An attacker who holds the agent key, or who controls a
trading worker, places off-market limit orders that an accomplice fills,
runs wash trades, or forces bad fills. On testnet, withdraw3 and usdSend
were refused in a way that treated the agent as its own empty account,
so "cannot withdraw to another address" is SUPPORTED by that
observation and stays VERIFY for mainnet. The key can still trade.
The testnet probe also supports treating vault deposit and staking
deposit as agent-signable, and leaves asset moves between the
account's own balances untested. Those three paths are invisible to
Pluri's own order guardrails (G1). See "What a Hyperliquid agent key
can sign (state of knowledge)".

**Stops:** Envelope encryption stops a database dump from yielding the
key. Session checks stop one user from using another user's key.
Guardrails before any send (maximum notional per order and per account,
maximum distance of a limit price from a reference price, and the
slippage caps that already exist) limit how bad one order can be.
Anomaly alerts flag unusual order patterns. An account-ledger watch
reads non-trading ledger history with the master address only and
alerts on any movement Pluri did not initiate. Users are told to fund
the connected account with only what they will trade. The price-band
reference must come from a source the exchange account holder cannot
move cheaply, for example a mark or oracle price from the exchange
info API cross-checked against a second independent source. VERIFY
what Hyperliquid offers. If the reference is stale or the two sources
disagree, refuse to send. A band is only as strong as its reference.
The G1 sources are recorded in section 13.

**Residual:** This is the real worst case. A stolen trade-capable key
can lose up to the whole account balance. Guardrails and the ledger
watch are required before real money. They are not in the engine yet.
M1 must alert on vault deposits, staking deposits, and unexpected
internal asset moves, not only on withdrawals. Removing the API
wallet on the exchange is the only way to stop a stolen key.
Whether an agent can be limited to one sub-account is VERIFY.

### What a Hyperliquid agent key can sign (state of knowledge)

- OFFICIAL, read by the architect on the exchange-endpoint page
  (https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/exchange-endpoint):
  only two actions are explicitly marked agent-signable: agentSendAsset
  (destination must equal the source address) and cDeposit2 (staking
  deposit, "signed by an agent"); usdSend is explicitly user-signed.
  The page does NOT classify the rest (orders, cancel, modify,
  updateLeverage, updateIsolatedMargin, sendAsset, spotSend, withdraw3,
  usdClassTransfer, staking deposit/delegate, vaultTransfer,
  approveAgent, approveBuilderFee, TWAP, send-to-EVM). For vaults and
  sub-accounts the page says there are no private keys and signing is
  done by the master account with vaultAddress set. The remaining unread
  part of the exchange-endpoint page has now been read by the architect:
  it lists only agentSetAbstraction and agentEnableDexAbstraction as
  further agent-named actions, and gives no signer notes for the rest.
- UNVERIFIED, the architect's reading of how the official SDKs are
  structured, NOT official documentation: trading-type actions (orders,
  cancels, modifications, updateLeverage, updateIsolatedMargin,
  vaultTransfer, TWAP) are "L1 actions" that an agent can sign, while
  withdraw3, usdSend, spotSend, usdClassTransfer and approveAgent are
  "user-signed actions" that need the master wallet. If vaultTransfer
  is agent-signable, a stolen agent key could deposit the account's
  funds into a vault controlled by the attacker. Treat this as a
  possible fund-diversion path until a hands-on test proves otherwise.
- Consequence for the design: the sentence "cannot withdraw to another
  address" is SUPPORTED by observation on testnet for withdraw3 and
  usdSend, and stays VERIFY for mainnet. The owner runbook is
  docs/RUNBOOK_AGENT_PERMISSION_PROBE.md. The probe uses the existing
  testnet agent and a random throwaway destination.

#### Observed on TESTNET, 2026-12-20 (hand-run probe, owner's testnet agent)

| action | scheme | vector-verified | result class | redacted exchange reason | what we conclude |
| --- | --- | --- | --- | --- | --- |
| noop | L1 | vector scheme verified | ACCEPTED | (control; no reason printed) | The control send was accepted. Signing for the L1 scheme matched the official vectors. |
| withdraw3 | user-signed | yes | OTHER_REFUSAL | Must deposit before performing actions. User: <HEX> | The exchange treated the agent as its own empty account. The agent cannot withdraw the master account's funds (testnet). |
| usdSend | user-signed | yes | OTHER_REFUSAL | Must deposit before performing actions. User: <HEX> | Same as withdraw3: the agent cannot send the master account's usd to another address (testnet). |
| spotSend | user-signed | no | OTHER_REFUSAL | Must deposit before performing actions. User: <HEX> | Consistent with withdraw3 and usdSend, but weaker: a wrongly laid-out signature would recover a random address and give the same message. |
| sendAsset | user-signed | no | OTHER_REFUSAL | Must deposit before performing actions. User: <HEX> | Same weaker reading as spotSend. |
| usdClassTransfer | user-signed | no | OTHER_REFUSAL | Must deposit before performing actions. User: <HEX> | Same weaker reading as spotSend. |
| approveAgent | user-signed | no | OTHER_REFUSAL | Must deposit before performing actions. User: <HEX> | Same weaker reading as spotSend. |
| cDeposit | user-signed | no | OTHER_REFUSAL | Must deposit before performing actions. User: <HEX> | Same weaker reading as spotSend. |
| agentSendAsset | L1 | no | OTHER_REFUSAL | Unified account only supports sending assets through spot | The agent was accepted as signer for the master account. The exchange refused on a business rule because of our request settings. Whether the agent can move assets between the account's own balances is not yet tested. |
| cDeposit2 | L1 | no | OTHER_REFUSAL | Insufficient funds available to deposit | The agent was accepted as signer. The request stopped on balance only. A staking deposit by a stolen key is therefore assumed possible. That locks the account's HYPE. It is a lock-up, not theft of ownership. |
| vaultTransfer | L1 | no | OTHER_REFUSAL | Vault deposits must be at least <N> | Run against a real HLP vault on testnet. The vault was recognised and only the amount stopped the request. A minimum-amount check could in principle run before the permission check, so agent permission for vault deposits is LIKELY but not PROVEN. The design assumes the worst: a stolen agent key can deposit the account's funds into a vault. An earlier run with a non-vault address gave "Vault not registered <HEX>". |

What was not tested:

- agentSendAsset with the account-type settings the exchange asks for.
- cDeposit2 with funds on the account.
- vaultTransfer at or above the minimum, with enough balance.

All of this is testnet-only evidence. Mainnet behaviour must be
re-verified from official docs before real money. For the actions that
are not vector-verified, the probe cannot distinguish "agent not
authorised" from "wrong layout".

Design consequences:

- (a) "cannot withdraw to another address" is now SUPPORTED by
  observation on testnet for withdraw3 and usdSend. It stays VERIFY
  for mainnet.
- (b) The worst case is unchanged: the whole account balance. There
  are now three agent-signable paths that Pluri's own order
  guardrails (G1) cannot see: vault deposit, staking deposit, and
  asset moves between the account's own balances.
- (c) M1 (ledger watch) is REQUIRED before real money. It must alert
  on vault deposits, staking deposits, and unexpected internal asset
  moves, not only on withdrawals.
- (d) The user-facing text must say that removing the API wallet on
  the exchange is the only way to stop a stolen key.
- (e) As the architect understands vaults (VERIFY against official
  vault docs): a vault deposit leaves the depositor owning their
  share. The leader can trade vault funds but cannot withdraw
  depositors' shares, so a diversion behaves like a trading loss,
  not a theft of ownership. Official Hyperliquid vault documentation:
  https://hyperliquid.gitbook.io/hyperliquid-docs
  The exact vault page is VERIFY.

---

## 3. What is stored and what never is

### Credential record (planned table `exchange_credentials`)

| Field | Stored? | Notes |
|---|---|---|
| `id` | Yes | Record id. Bound into associated data. |
| `user_id` | Yes | Owner. Every query is scoped to this. |
| `account_id` | Yes | Pluri account row. Bound into associated data. |
| `exchange_code` | Yes | For example `hyperliquid`. Bound into associated data. |
| `schema_name` | Yes | Exchange-specific schema, for example `hyperliquid.agent.v1`. |
| `schema_version` | Yes | Integer. Bound into associated data. |
| `ciphertext` | Yes | AEAD output. Never plaintext. |
| `nonce` | Yes | Unique per encryption with that data key. |
| `wrapped_dek` | Yes, until revoke | Data key wrapped by the master key. Destroyed on revoke. |
| `master_key_id` | Yes | Which master key wrapped the data key. |
| `master_key_version` | Yes | Version of that master key. |
| `created_at` | Yes | |
| `rotated_at` | Yes, optional | Last DEK or master-key rotation. |
| `last_used_at` | Yes, optional | Last successful session open. |
| `revoked_at` | Yes, optional | Set when the wrapped DEK is destroyed. |
| `fingerprint` | Yes | Non-reversible display value. Not the secret. |
| `status` | Yes | `PENDING`, `ACTIVE`, `ROTATING`, `REVOKED`, `INVALID`. |

Related account metadata, not inside the secret blob:

| Field | Stored? | Notes |
|---|---|---|
| `account_ref` | Yes | The value engine legs already carry. |
| `external_account_ref` | Yes | Venue account id. On Hyperliquid this is the master address, stored as plaintext metadata because it is public on-chain and dashboard reads need it without the key service. Personal data. Never logged. Masked in the UI. |
| `environment` | Yes | `TESTNET` or later `LIVE`. |
| `label` | Yes, optional | User nickname. Not a secret. |

### Exchange-specific plaintext, validated before encryption

The blob is opaque after encryption. Before encryption the backend
validates a schema:

- Hyperliquid: the sealed secret is the agent private key only, in the
  field `agent_private_key` for schema `hyperliquid.agent.v1`. The master
  address is plaintext account metadata (`external_account_ref`), not
  sealed. The adapter session already expects secret name
  `hl_testnet_agent_private_key` for testnet live checks. Production
  naming is a later decision; the store stays generic.
- Later API-key venues: API key, API secret, and passphrase where the
  venue requires one.

The master address is needed for reads. It lives in plaintext account
metadata so a read path does not depend on the key service. It is public
on-chain and still personal data. Never log it. Mask it in the UI.

### Never stored in plaintext, logs, events, engine tables, errors, or Sentry

- Agent private key, API secret, passphrase, recovery phrase, main wallet
  key.
- Raw venue replies that contain those values.
- The unwrapped data key.
- Key-service credentials.

Engine tables (`engine_actions`, `engine_legs`, `engine_events`) already
store legs without secrets. A leg carries `account_ref` and
`exchange_code` only. The executor never receives a secret. It asks
`LegSessionProvider.open(user_id, account_ref, exchange_code)` for an
adapter and an `AdapterSession`. The provider is the only place that
decrypts, and only inside `open()`, as the protocol docstring already
requires.

`AdapterSession.secrets` is a dict of `SecretStr`. Dumps mask the values.
That type is the in-memory hand-off, not a database row.

Every credential state change (create, activate, rotate, revoke,
invalidate) writes its audit row in the SAME database transaction as
the change. A session open writes its audit row BEFORE the key is
unwrapped. If the audit write fails, the session does not open.

---

## 4. Envelope encryption flow

### Algorithm (VERIFY before C1)

Use authenticated encryption with associated data (AEAD). Preferred
choice: AES-256-GCM from a well-known library such as `cryptography`.
VERIFY the exact class, nonce size, and tag handling against the official
library docs:

- https://cryptography.io/en/latest/hazmat/primitives/aead/

Do not invent a cipher, a MAC, or a padding scheme. Do not use a
home-made construction.

Associated data, as bytes, binds:

- user id
- account id
- exchange code
- environment (`TESTNET` or `LIVE`)
- credential record id
- schema version
- credential version

A ciphertext copied onto another account, user, environment, or version
fails to open.

Each data key encrypts exactly one message: one DEK per record version.
A nonce therefore cannot repeat under a key. Store the nonce beside the
ciphertext. VERIFY the library's required nonce length in the same docs.

Decision: three narrow key-service roles, one master key.

- Public API: wrap and generate-data-key only. Never unwrap.
- Trading worker: unwrap only. Never wrap.
- Rotation job: unwrap, wrap, and generate a data key. Used only by
  that job. Never by the API. Never on the trading path.

VERIFY the exact AWS KMS IAM actions for each role.

### Create (two phases)

The public API must not hold or use the plaintext key more than needed.
The API never calls the exchange with the user's key.

Phase 1, public API:

1. Authenticate the user. Check account ownership. Require a fresh
   step-up. See "User authentication and step-up".
2. Validate the exchange-specific schema. Reject unknown fields, a
   recovery phrase, and empty fields. Do not call the exchange.
3. Ask the key service to generate or accept a new data key. Prefer the
   key service generating the data key if the chosen vendor supports
   that. VERIFY.
4. Encrypt the secret with the data key and the associated data.
5. Store ciphertext, nonce, wrapped data key, key id, version, and
   fingerprint. Status `PENDING`. Write the create audit row in the
   same database transaction.
6. Discard the plaintext. Return only metadata, the fingerprint, and
   status `PENDING`.

If any phase-1 step fails, store nothing.

Phase 2, trading worker (not the API):

1. Load the `PENDING` record. Write a session-open audit row, then
   unwrap and decrypt.
2. Run `validate_credentials` and the Hyperliquid gate in section 8.
3. If the check passes, flip the record to `ACTIVE` in the same
   transaction as the activate audit row. If it fails, flip to
   `INVALID` in the same transaction as the invalidate audit row.
4. Discard the plaintext.

While the API holds the plaintext for the instant of encryption, a
fully compromised API process could harvest keys pasted during the
compromise.

Stronger future option: the browser encrypts to a public key whose
private half only the worker's KMS role can use, so the API never
sees plaintext. VERIFY KMS asymmetric key support and the browser
crypto API.

### Read for a trading session

1. Trading worker receives a leg with `user_id`, `account_ref`,
   `exchange_code`.
2. Call `open_for_session` for that user and account. If the account
   is `ACTIVE` and there is zero or more than one `ACTIVE` record,
   refuse with `AmbiguousActiveCredential`. The provider logs that
   class name. The executor reports `PROVIDER_UNAVAILABLE`. C6 raises
   the alert. A LIVE account, when LIVE is not allowed, is refused
   before the session-open audit row.
3. Write the session-open audit row BEFORE the key is unwrapped, and
   update `last_used_ms` in the same load. If that write fails, the
   session does not open.
4. After the match checks and the expiry check, get or build the
   account runtime. If that fails, the key is not unwrapped.
5. Build the credential context with `context_for_record`, then ask
   the key service to unwrap the data key.
6. Decrypt with the same associated data. Any mismatch fails closed.
7. Map the secrets, build `AdapterSession`, and yield it to the executor.
8. When `open()` exits, drop the session. `last_used_ms` is already
   updated when the session material is loaded, not when `open()` exits.

The executor already treats a provider failure as `PROVIDER_UNAVAILABLE`
and does not send. A session that does not match the leg is also
`PROVIDER_UNAVAILABLE`.

### Rotate the data key

Rotation is a separate narrow job. It is not the API and not the
trading path. The job uses the rotation role: unwrap plus a new wrap
plus generate a data key, on the one master key.

1. The rotation job unwraps the current data key and decrypts.
2. Create a new data key, encrypt again, store a new version.
3. Keep the old version only until in-flight sessions end, then
   destroy the old wrapped key on the live row.
4. Write the rotate audit row in the same database transaction as the
   change.

### Rotate the master key

1. For each active record, ask the key service to re-wrap the data key
   under the new master key version. The secret itself need not be
   decrypted if the vendor supports re-wrap. VERIFY.
2. Update `master_key_id` and `master_key_version`.
3. Keep the old master key enabled until every row is re-wrapped.
4. Audit master-key rotation.

### Revoke / delete a key

1. Set status `REVOKED`, set `revoked_at`, destroy `wrapped_dek` on the
   live row. In that narrow live-row sense the wrapped key is gone.
   Ciphertext may remain as a tombstone or be deleted. Write the
   revoke audit row in the same database transaction.
2. Drop any cached session for that account.
3. Destroying the wrapped data key in the live database does not
   remove copies in backups or point-in-time recovery. The master key
   stays alive, so a restored backup could decrypt a revoked
   credential. Revocation after restore is enforced by re-applying
   revocations from the external record. See section 10.
4. The real protection after a revoke is removing the wallet on the
   exchange. Pluri-side revoke destroys only Pluri's live copy. An
   attacker who already holds the key can keep trading until the user
   removes the API wallet on the exchange or it expires.
5. Open positions stay on the exchange. Pluri can no longer sign. The
   user must manage those positions on the venue or reconnect a new key.

### User deletes the Pluri account

1. Revoke every credential (destroy wrapped keys on the live rows).
2. Delete or anonymise account metadata as the lawyer directs.
   Erasure completes only when backups expire. See section 14.
3. Engine history retention is a separate legal question. See section 14.

### Key service down

Fail closed.

- No trading session opens.
- The executor reports `PROVIDER_UNAVAILABLE` for legs that need a
  session. Nothing is written as sent.
- Recovery and fill tracking also need a session for lookups. Those jobs
  report their own lookup-failed / provider-failed results and do not
  invent order state.
- Public market data does not need user keys and keeps working.
- Hyperliquid account reads that need only the master address can
  continue if that address is stored as metadata. They must not decrypt
  the agent key "just in case".

There is no local master key fallback.

---

## 5. Key service options

Every vendor-specific cell is VERIFY against the official page named in
section 14. Do not treat this table as confirmed vendor fact.

| Option | Who holds the master key | EU region / residency | Audit log | IAM model | Cost order | Latency | Lock-in | Burden for one non-programmer operator | Failure modes |
|---|---|---|---|---|---|---|---|---|---|
| AWS KMS | AWS, in the customer's KMS key | VERIFY EU regions, including Frankfurt | VERIFY CloudTrail | VERIFY key policy + IAM, encrypt/decrypt vs admin | VERIFY, usually per key plus per request | VERIFY | Medium: wrapped blobs are portable only with a re-wrap plan | Medium: console plus IAM | Key disabled, permission denied, regional outage |
| Google Cloud KMS | Google, in the customer's key ring | VERIFY EU regions | VERIFY Cloud Audit Logs | VERIFY IAM roles | VERIFY | VERIFY | Medium | Medium | Same class as AWS |
| Other EU managed KMS (for example a EU cloud KMS) | VERIFY | VERIFY | VERIFY | VERIFY | VERIFY | VERIFY | VERIFY | VERIFY | VERIFY |
| HashiCorp Vault Transit | Operator, if self-hosted; vendor if using HCP | VERIFY | VERIFY | VERIFY policies | VERIFY | VERIFY | Lower if self-hosted | High for a one-person team | Seal, unseal keys, disk loss |
| Supabase Vault | VERIFY what Vault actually stores and who can read it | VERIFY, same project region | VERIFY | VERIFY | VERIFY | VERIFY | High to Supabase | Low if it worked; **not accepted as the master key until VERIFY proves it is a real KMS** | Project key leak equals vault leak? VERIFY |
| Fly.io secrets | Fly holds app secrets | VERIFY | VERIFY | App-level secrets | Low | Local to the VM | High | Low | Secret leak from the app environment |

### Recommendation

Use AWS KMS in Frankfurt, with one customer-managed master key used only
to wrap data keys. VERIFY region, IAM, and CloudTrail against the
official AWS KMS docs before C3. Google Cloud KMS remains the documented
alternative if AWS fails that VERIFY.

### Fallback

HashiCorp Vault Transit, only if a managed KMS is unavailable in the
required region. Self-hosting Vault is a poor fit for a one-person
non-programmer-operated team.

### What we would not do

- Store the master key in the app environment or in Fly.io secrets.
- Use Fly.io secrets as the master key.
- Use Supabase Vault as the master key without a VERIFY that it is a
  true KMS with audit and IAM, not just encrypted columns.
- Keep one global data key for all users.
- Build a home-made KMS.

### Fly.io secrets, explained

The master key never lives in Fly.io secrets.

Preferred worker authentication: Fly.io OIDC federation. Fly issues OIDC
tokens to Machines. AWS trusts the Fly OIDC provider through an IAM role
whose trust policy is restricted to one org and app. Official docs the
architect has seen:

- https://fly.io/docs/security/openid-connect/
- https://fly.io/docs/reference/openid-connect/

The exact trust-policy conditions for the later hand-run check stay
VERIFY. With OIDC, no long-lived key-service credential is stored as a
Fly secret.

Google Cloud equivalent: workload identity federation. VERIFY against
official Google docs.

Long-lived call credentials remain only a fallback, with rotation. If
that fallback is used, Fly.io secrets may hold only those call
credentials, never the master key. Those credentials are still powerful.
Then:

- only the trading worker app or process group receives unwrap rights;
- the public API app receives wrap-only rights, never unwrap;
- IAM allows the specific action on that one key, not key admin;
- rotation of the call credentials is part of incident response.

VERIFY Fly.io secret scoping per process group in the official Fly docs.

---

## 6. Access control and process isolation

### Who may decrypt

Trading workers, to open a session or to finish PENDING validation.
The rotation job, only to rotate a data key. Never the public API
process. Never the browser. Never a support tool.

Preferred: separate Fly apps, one public API and one trading worker.
The worker authenticates to AWS with Fly OIDC, not with a long-lived
Fly secret. The API and the worker must be two separate Fly apps,
because the Fly OIDC `sub` claim is `org:app:machine`. A shared app
would give both processes the same app name in that claim.

Decision: three roles on the one master key.

- Public API: wrap and generate-data-key only.
- Trading worker: unwrap only.
- Rotation job: unwrap, wrap, and generate a data key. Used only by
  that job, never by the API or the trading path.

VERIFY the exact AWS KMS IAM actions for each role.

Least privilege: the specific action on the specific master key. No
create-key, disable-key, or schedule-deletion rights on the worker or
the rotation job.

### One trading process per account

The planned scheduler should run at most one trading worker session per
exchange account at a time. That matches Hyperliquid nonce rules: one
agent wallet, one nonce set (`docs/EXCHANGE_MATRIX.md`). Two workers
signing with the same agent key will collide.

### Database roles

| Process | Database role | May read ciphertext | May decrypt |
|---|---|---|---|
| Public API | Backend role, VERIFY which Supabase role bypasses RLS | Metadata and, for connect, insert of new ciphertext | No. Wrap only. |
| Trading worker | Backend role, same VERIFY | Yes, for session open and PENDING validation | Yes. Unwrap only. |
| Rotation job | Backend role, same VERIFY | Yes, for rotation | Yes. Unwrap and wrap. |
| Browser / anon / authenticated Supabase roles | No access | No | No |
| Support human | No standing access | No | No |

Engine tables already enable RLS with no policies. Credential tables do
the same. The backend role that bypasses RLS is VERIFY against official
Supabase docs. `docs/RUNBOOK_APPLY_MIGRATION.md` already records that
open item.

### Why the browser never receives a secret after submission

The connect endpoint is write-only. The request body is accepted once,
shape-checked, encrypted, and discarded. The response contains status
and fingerprint only. There is no GET that returns a key. The frontend
never talks to exchanges and never holds secrets
(`docs/ARCHITECTURE.md`).

### Operator and support

No query, tool, or log can reveal a secret. Support sees: connected or
not, fingerprint, status, last used, last error class. If a user lost a
key, they revoke Pluri's copy and remove the API wallet on the exchange.

---

## Trust boundary of the deploy pipeline and cloud accounts

Whoever can deploy code to the trading worker can decrypt. That is the
trust boundary.

- Protected `main` with required reviews and required checks already
  exist. Keep them.
- Hardware-key 2FA on GitHub, Fly.io, AWS, Supabase, and the domain
  registrar.
- No standing production credentials on developer laptops.
- Deploy tokens with minimum scope and rotation.
- The KMS key lives in a SEPARATE AWS account from the application
  account, or at minimum a separate IAM boundary.
- No shared administrator login.
- CloudTrail alerts on key policy changes. VERIFY CloudTrail.
- A written list of who holds which account, and the break-glass path.

Decision: for the closed beta the owner alone holds break-glass with a
hardware-key-protected recovery account. A second named person is
required before real customers.

---

## 7. In-memory handling and lifetime

- A decrypted secret lives only for the duration of `open()` plus the
  adapter call that needs it. No disk cache. No Redis cache of plaintext.
- Decision: no decrypt cache. Decrypt on every session open.
- `AdapterSession` already refuses to print secrets. New types must do
  the same: no `repr` or `str` that includes the secret, including in
  tracebacks.
- Python cannot reliably wipe memory. Copies may remain in interpreter
  buffers, swap, or crash dumps. The honest control is: keep the lifetime
  short, never log, never dump locals, disable core dumps on the worker
  if the host allows it (VERIFY Fly).
- Crash dumps and Sentry: scrub request bodies on the credential
  endpoint; drop known secret field names; do not attach session objects.
- Secrets never go into exceptions, event payloads, notes, metrics, or
  logs. Existing engine log lines already use leg id and error class
  name. Live-check tests already scan output for keys, addresses, and
  long digit runs. Credential tests will follow that pattern.

---

## User authentication and step-up

Required before real money. Build task A1. Security-critical. Must
exist before C5 goes live.

Encryption does not stop a stolen Pluri login. The system acts for the
user, so the attacker can trade every connected account.

Required controls:

- Mandatory 2FA for every user before they can connect an account.
  Passkeys preferred. TOTP is the fallback if passkeys are not
  available.
- Fresh re-authentication (step-up) to connect a key, revoke a key,
  disconnect an account, and to send any order above a per-user
  notional threshold.
- Short session lifetime and server-side session revocation.
- Alert and email on a new device or location.
- A per-user pause switch the user can press, and a global pause
  switch. See "Kill switch".

Supabase Auth capabilities for passkeys, TOTP and step-up are VERIFY
against official Supabase docs.

An expired step-up is refused. A missing step-up is refused.

---

## Kill switch

A global pause flag and a per-user pause flag live in the database.
Pausing does not require a redeploy.

The executor checks both flags before EVERY send, including resend
and close. If a flag cannot be read, fail closed: do not send.

Pausing does not cancel anything by itself. Open orders and positions
stay. The UI says so.

Interface only. This document does not change engine code. The later
executor change is task K1.

---

## 8. Onboarding and revoke

### User perspective

1. On the exchange, create an API wallet or API key. Do not paste a
   main wallet key or a recovery phrase.
2. In Pluri, complete step-up, open the connect form and paste the
   key once.
3. Pluri stores the key locked as `PENDING`. The trading worker then
   checks the key. The screen shows a fingerprint. After the worker
   accepts the key, it shows the API-wallet expiry.
4. The user can revoke Pluri's live copy at any time. The first line
   of the revoke UI says: this removes Pluri's copy only. An attacker
   who already holds the key can keep trading until you remove the API
   wallet on the exchange or it expires.

### System

The public API must not hold or use the plaintext key more than
needed. The API never calls the exchange with the user's key.

Phase 1, public API:

1. Rate-limit the endpoint per user and per IP to slow stuffing and
   brute force. Authenticate the user. Require a fresh step-up.
2. Validate schema. Reject a recovery phrase. Reject empty fields.
   Reject unknown fields. Do not call the exchange.
3. Check `external_account_ref` matches the declared account.
4. A given `(exchange, external account)` can be connected by only ONE
   Pluri user at a time. A user may connect several accounts. The limit
   per subscription tier is an open question.
   `docs/ARCHITECTURE.md` says: "A given exchange account can be
   connected to only one platform user at a time." That sentence is
   about one venue account and one Pluri user. It does not say a user
   may connect only one account. The product connects many accounts per
   user.
5. Encrypt with wrap-only permission and store a record with status
   `PENDING`. Write the create audit row in the same transaction.
   Discard the plaintext. Return fingerprint and status `PENDING`.

Phase 2, trading worker:

1. Decrypt the `PENDING` record. Build a temporary `AdapterSession`
   and call `validate_credentials`. The API never does this call.
2. If `ok` is false, flip the record to `INVALID`. Never echo the
   paste.
3. If `withdrawal_permission_detected` is true, flip to `INVALID`.
4. Hyperliquid gate, not a user checkbox:
   - Derive the address from the decrypted private key.
   - REFUSE if that address equals the declared master address. That
     paste is a main wallet key. Flip to `INVALID`.
   - Require the derived address to appear in the master account's
     approved agents. The info request is `extraAgents`, which returns
     name, address and validUntil. VERIFY against the official
     Hyperliquid info docs.
   - Record `validUntil`. Show the expiry in the UI. Warn before it
     expires.
   - If `validUntil` is absent: fail closed and refuse to activate
     until the official meaning of a missing value is confirmed.
     VERIFY. Flip to `INVALID`.
   - On a later check, "no longer listed or expired" becomes `INVALID`
     / `AUTH_FAILED`. That flip, and the user warning before expiry,
     are done by the C7 credential-check job. Session `open()` stays
     read-only: an expired `agent_valid_until_ms` is refused and no
     state is changed.
   - Keep the honest statement that Hyperliquid cannot report
     withdrawal permission. What the agent key can sign is recorded in
     "What a Hyperliquid agent key can sign (state of knowledge)".
5. If every check passes, flip the record to `ACTIVE` in the same
   transaction as the activate audit row.

### What the UI says

- Pluri asks only for an API wallet or API key.
- Pluri never asks for a recovery phrase.
- Pluri will refuse a key that the exchange reports as able to withdraw.
- On Hyperliquid, Pluri cannot currently see withdrawal rights.
- "API wallet" does not mean "cannot lose money." A stolen key can
  still trade the account. The design assumes it can also deposit
  into a vault and make a staking deposit. Asset moves between the
  account's own balances are not yet tested.
- Removing the API wallet on the exchange is the only way to stop a
  stolen key.
- Precise Hyperliquid wording is in "What a Hyperliquid agent key can
  sign (state of knowledge)". The sentence "cannot withdraw to another
  address" is SUPPORTED by the 2026-12-20 testnet probe for withdraw3
  and usdSend, and stays VERIFY for mainnet.
- Show the API-wallet expiry. Warn before it expires.
- Fund the connected account with only what you will trade.

### Error messages

Fixed sentences only, for example: "This key could not be accepted."
Never include the pasted value, the agent address, or a raw venue reply.
The Hyperliquid adapter already promises that validate messages never
include the agent address, the key, or a raw reply.

### Revoke

The first UI line: Pluri-side revoke destroys only Pluri's live copy.
An attacker who already holds the key can keep trading until you
remove the API wallet on the exchange or it expires. The real
protection after a revoke is removing the wallet on the exchange.

Then: open the exchange, remove that API wallet, confirm it is gone.
Pluri destroys the wrapped data key on the live row. Status becomes
`REVOKED`. The fingerprint may remain so the user can see that a key
was removed. Remind the user to close positions after revoke. Backup
copies remain until backups expire.

### Open positions and engine legs

- Open positions stay on the exchange. Pluri cannot close them without a
  valid key. The UI must say that.
- New legs for that account fail at session open:
  `PROVIDER_UNAVAILABLE` if the credential is missing or revoked.
- If the exchange rejects a still-stored key, the adapter raises
  `AuthFailed`. The executor treats `AuthFailed` as a clear refusal and
  records `REFUSED_RECORDED`. The account status should become
  `AUTH_FAILED` (that status already exists on the domain enum).
- Notify the user: reconnect a key. Do not retry the same leg with a new
  key automatically. A new close is a new action, matching the existing
  close rule.

If the exchange invalidates an agent (expired or deregistered),
`validate_credentials` already returns not ok for Hyperliquid. The same
`AUTH_FAILED` path applies.

---

## 9. Audit and monitoring

### Append-only credential audit log

Record who, what, when for:

- create
- activate
- invalidate
- validate failure (class only)
- session open
- rotate
- revoke
- master-key re-wrap

Never the secret, never the master address, never a raw venue reply.

The table is append-only: no update, no delete, no cascade. Same idea as
`engine_events`.

Every credential state change (create, activate, rotate, revoke,
invalidate) writes its audit row in the SAME database transaction as
the change. A session open writes its audit row BEFORE the key is
unwrapped. If the audit write fails, the session does not open.

### Alerts

- Unusual decrypt volume for one worker or one account.
- Decrypt from a process that is not a trading worker.
- Repeated `AuthFailed` on one account.
- Key-service permission denied or key disabled.
- Spike in credential-endpoint failures.
- Unusual order pattern: off-market limits, wash-like fills, or a
  sudden drain of account equity.
- Account-ledger watch: any non-trading movement Pluri did not
  initiate (vault deposits, staking deposits, unexpected internal
  asset moves, transfers, withdrawals, agent approvals or removals),
  and the agent disappearing from extraAgents. The watch must alert
  on vault deposits, staking deposits, and unexpected internal asset
  moves, not only on withdrawals. Those three paths are invisible to
  G1. The watch uses the master address only. It must not need the
  agent key. The Hyperliquid info request for non-funding ledger
  updates, and its rate cost, are VERIFY. M1 is REQUIRED before real
  money.
- CloudTrail alert on KMS key policy changes. VERIFY.

**Status.** Built as a library only, not scheduled: decrypt from a
process that is not a trading worker, ambiguous ACTIVE credentials,
high decrypt volume, repeated invalidation, and a connect burst. Not
built yet: key-service denied or disabled, and credential-endpoint
failure spikes, need metrics and belong with the observability and
wiring task. Unusual order patterns belong to G1 and M1. The
CloudTrail policy-change alert and the restore drill need real AWS
and a real database. When Sentry is added to the API or the worker,
include_local_variables must be set to false and a test must enforce
it.

### Security outbox

Notices and alerts that still need to be sent are stored in
`security_outbox` before anything leaves the server. Each row has a
unique `dedupe_key`, so the same notice can never be stored twice.
`user_id` is the Pluri user, or `SYSTEM` for a system alert. `kind` is
`NOTICE` or `ALERT`. Alerts carry `severity` `LOW`, `MEDIUM`, or `HIGH`.
Status is `PENDING`, `SENT`, or `FAILED`. `sent_ms` is set if and only
if status is `SENT`.

`detail` is a small JSON object. It may hold only the allowlisted keys
`days_left`, `window_s`, and `count`. It never holds keys, addresses,
ids of exchange accounts, tokens, emails, or error texts.

**Status.** The outbox store and the notice and alert sinks are built.
They are not wired into the app, the jobs, or the monitor. There is no
sender yet.

### Key-service audit logs

Review wrap, unwrap, and permission-change events. VERIFY the vendor's
audit product and retention.

### Incident response outline

Use the pause switch first. Press the global pause, or the per-user
pause if the incident is one user. Pausing does not require a
redeploy. It does not cancel open orders or positions. The UI says
so.

**Suspected database leak**

1. Owner, immediately: press the global pause switch. Then disable
   public access, rotate the database password / service key, snapshot
   evidence.
2. Ciphertext alone is not enough to trade. Still treat metadata as
   leaked personal data.
3. If OIDC trust or fallback call credentials may also have leaked,
   rotate those and consider re-wrapping.
4. Tell users if personal data left the system. Lawyer decides the
   notice.

**Suspected key-service credential leak**

1. Owner, immediately: press the global pause switch. If OIDC is in
   use, tighten or disable the IAM trust policy. If fallback call
   credentials leaked, disable those. Pause trading workers.
2. Rotate master key version and re-wrap if unwrap may have happened.
3. If unwrap is confirmed, treat every active key as stolen: revoke all
   Pluri copies, and tell each user to remove the API wallet on the
   exchange. Pluri-side revoke alone does not stop an attacker who
   already holds the key.
4. Users must reconnect after the venue wallet is removed.

**User reports unauthorized trades**

1. Owner, immediately: press that user's pause switch. Tell the user
   to remove the API wallet on the exchange. Then revoke that user's
   Pluri credential. Pluri-side revoke destroys only Pluri's live copy.
2. Read engine legs and venue history. Do not decrypt "to investigate"
   unless a written break-glass step is approved.
3. Check audit log for session opens.

**Dependency compromise**

1. Owner: press the global pause switch. Pause deploys, identify the
   package, rebuild from a known lockfile.
2. If a trading worker ran the bad package, follow the key-service leak
   path.
3. Rotate OIDC trust or fallback call credentials and re-wrap.

How fast: trading pause first, user notice after facts are known, lawyer
involved before any public statement.

---

## 10. Backups and disaster recovery

- Database backups stay encrypted by the host. VERIFY Supabase backup
  encryption and region.
- A restored backup exposes ciphertext and metadata, not usable keys,
  unless the key service is also available to the restorer.
- Destroying the wrapped data key in the live database does not
  remove copies in backups or point-in-time recovery. The master key
  stays alive, so a restored backup could decrypt a revoked
  credential.
- Restore must not resurrect revoked keys. This is a requirement of C2
  and C6: after any restore, re-apply revocations from a record kept
  outside the restored database, for example the append-only audit
  shipped to a second store. A restore drill and a test are required.
- If the master key is lost or the key-service account is locked, no
  credential can be opened. Users must reconnect. There is no back
  door.
- GDPR deletion: erasure completes only when backups expire. The
  lawyer sets the acceptable backup retention window.
- Avoid a single point of failure without weakening security: keep the
  master key in the KMS with the vendor's durability, VERIFY multi-region
  or replica options. Closed-beta break-glass is the owner alone, with a
  hardware-key-protected recovery account. A second named person is
  required before real customers. Do not export the master key into a
  file "for safety".
- EU / GDPR: credentials, master addresses, and trading history are
  personal data. Users have deletion rights. VERIFY with the lawyer what
  must be deleted, what may be kept for fraud or accounting, and where
  backups may live. Frankfurt hosting is the current plan; VERIFY that
  every subprocessors' region matches.

---

## 11. Interfaces to implement later

Names and responsibilities only. No code in this task.

### CredentialStore

- `put`: validate ownership, store a new encrypted record as `PENDING`.
  Write the create audit row in the same transaction.
- `activate` / `invalidate`: worker-only status flips after exchange
  validation. Audit row in the same transaction.
- `open_for_session`: return ciphertext material for one user and account.
  Never used by the public API for a read-back to the browser. Refuse
  if there is not exactly one `ACTIVE` record. When the account is
  `ACTIVE` and the ACTIVE count is not one, raise
  `AmbiguousActiveCredential`. Update `last_used_ms` together with the
  `SESSION_OPEN` audit row when the material is loaded.
- `revoke`: destroy the wrapped data key on the live row. Audit row in
  the same transaction.
- `list_metadata`: fingerprints and status only.

**Status.** The read-only `GET /v1/accounts` route is built. It is
mounted only when a reader is passed in. Production does not wire a
reader yet.

**Status.** The `POST /v1/accounts/{account_id}/disconnect` route is
built. It is mounted only when a disconnector is passed in. Production
does not wire a disconnector yet.

### KeyService port

- `wrap`: wrap a data key with the master key.
- `unwrap`: unwrap a data key.
- `rotate`: re-wrap or report the new master key version.

An in-memory FAKE implements the same port for tests. Tests never need a
real key service or a real exchange key. The fake is labelled as a test
double and refused outside development and test.

### SessionProvider

Resolves `user_id` + `account_ref` + `exchange_code` to a decrypted
credential and an `AdapterSession`, then closes it. Decrypt happens only
inside `open()`. This implements the existing `LegSessionProvider` and
`LookupSessionProvider` protocols. The executor, recovery job, fill
tracker, and operation recovery job already check that the session
`account_ref` and `exchange_code` match the leg.

### Planned fourth migration (words and sketch only)

Tables:

- `exchange_accounts`: owner, exchange, `account_ref`, external ref,
  environment, status.
- `exchange_credentials`: the field table in section 3.
- `credential_audit`: append-only who/what/when. No cascade.
- Pause flags: one global row, and one row per user.

Constraints:

- RLS on, no policies, same default-deny as engine tables.
- No `ON DELETE CASCADE`. The audit table is append-only with no
  cascade.
- Ciphertext rows are immutable except status, timestamps, and
  destroying the wrapped key on the live row.
- Partial unique index: at most one credential per `account_id` may
  have status `ACTIVE`.
- Status `PENDING` is the stored paste waiting for the worker.
  `ROTATING` is the old live row while a new version is written.
- One `ACTIVE` credential per account. The worker refuses to open a
  session, with `AmbiguousActiveCredential` and later a C6 alert, if
  the account is `ACTIVE` and it finds zero or more than one `ACTIVE`
  record.
- Unique `(exchange_code, external_account_ref)` among connected
  accounts, so one venue account belongs to only one Pluri user at a
  time. A user may have several account rows.
- Audit rows cannot be updated or deleted.
- Every state change writes its audit row in the same transaction.

Allowed status transitions:

| From | To | Who |
|---|---|---|
| (new) | `PENDING` | Public API, after wrap |
| `PENDING` | `ACTIVE` | Trading worker, after exchange checks pass |
| `PENDING` | `INVALID` | Trading worker, after exchange checks fail |
| `PENDING` | `REVOKED` | User revoke before activation |
| `ACTIVE` | `ROTATING` | Rotation job starts |
| (new version) | `ACTIVE` | Rotation job, after wrap of the new data key |
| `ROTATING` | `REVOKED` | Rotation job, after in-flight sessions end |
| `ACTIVE` | `REVOKED` | User revoke |
| `ACTIVE` | `INVALID` | Later exchange check fails |
| `INVALID` | `REVOKED` | User revoke of a rejected paste |

No path back from `REVOKED`. `PENDING` and `ROTATING` are not
`ACTIVE`, so the partial unique index still allows at most one live
trading credential.

Sketch:

| Table | Key | Notes |
|---|---|---|
| exchange_accounts | account_id | Unique `(user_id, account_ref)`; unique `(exchange_code, external_account_ref)` |
| exchange_credentials | id | Partial unique index: one `ACTIVE` row per account_id |
| credential_audit | id | Append-only, no cascade |
| pause_flags | id | Global flag and per-user flag |

---

## 12. Test plan

- Unit tests with the fake key service: create, open, rotate, revoke.
- Tamper: flip a ciphertext bit; change associated data; move a record
  to another account; replay an old version. Each must fail closed.
- Fail closed: key service down, timeout, permission denied. Session
  open fails. Executor result `PROVIDER_UNAVAILABLE`. No send.
- Cross-tenant: user B cannot open user A's session.
- Log and Sentry scrubbing: captured output and exception text contain
  no secret, no master address, no agent key.
- CI never has a customer key and never reaches a key service.
- The existing secret scan stays as is. Test keys are built in code, as
  `tests/test_secrets.py` already does. The scan still flags `0x` plus
  64 hex.
- A real key-service check is hand-run by the owner, like the live
  testnet check: throwaway test key, never production, never pasted into
  chat, dry run by default.
- Restore drill: restore a backup, re-apply revocations from the
  external audit copy, and prove a revoked key cannot open a session.
- Hands-on testnet agent-permission test, run once on 2026-12-20 with
  partial results. See "Observed on TESTNET, 2026-12-20" under "What a
  Hyperliquid agent key can sign (state of knowledge)". Still untested:
  agentSendAsset with the account-type settings the exchange asks for;
  cDeposit2 with funds; vaultTransfer at or above the minimum with
  balance. Mainnet re-verification stays open. Never mainnet for the
  probe. Never the production key. Follow
  docs/RUNBOOK_AGENT_PERMISSION_PROBE.md.
- Step-up required for connect, revoke, disconnect, and for an order
  above the per-user notional threshold. An expired step-up is refused.
- Audit failure blocks session open. A crash between a credential
  change and its audit write leaves neither or both.
- Zero or more than one `ACTIVE` credential for an `ACTIVE` account:
  `open_for_session` raises `AmbiguousActiveCredential`. The executor
  reports `PROVIDER_UNAVAILABLE`. C6 raises the alert.
- Kill switch: global pause and per-user pause each block send,
  including resend and close. An unreadable flag fails closed. Pause
  does not cancel open orders or positions.

---

## 13. Build plan

An architect review of this document was done on 2026-12-20 and found
the eight points recorded in this revision. Independent human review
remains a required gate, now before C3 and before any real customer
key is stored. C1 and C2 may start after this revision is merged,
because they use only fake keys and a fake key service.

Each item is security-critical. Trading-critical where it can open a
session. Review before merge. No real money until the last gate.

Decision: `cryptography`, pinned and hash-locked, is approved for C1.
C3 chooses boto3, pinned exactly as the optional extra `aws`. The
adapter is not wired into the app yet.

| Task | What it proves | Review |
|---|---|---|
| C0.5 Independent review of this document | The brief is reviewed before C3 and before any real customer key is stored | Security-critical gate |
| C1 Pure crypto, fake key service, tests | AEAD, AAD binding, tamper, fake wrap/unwrap. Built on branch `phase-6-c1-crypto`. | Security-critical |
| C2 Migration and store | Tables, RLS, live-row wrapped-key destroy, append-only audit, restore re-applies revocations. Built on branch `phase-6-c2-store`. Pause tables stay out of this migration. `schema_name` is stored. `rotated_at` waits for rotation. INVALID and REVOKED both destroy the wrapped key. A DISCONNECTED account does not hold the venue slot. At most one PENDING paste per account. A new version is a new row. Rotation transitions are deliberately not in C2. | Security-critical |
| C3 Real key-service adapter behind a flag, hand-run check | Wrap/unwrap against AWS KMS with a throwaway key; OIDC trust policy. Built on branch `phase-6-c3-kms-adapter`. Not wired into the app yet. | Security-critical |
| C4 Session provider | Legs open a session without the executor seeing a secret; mismatch refused. Built on branch `phase-6-c4-session-provider`. Deliberately does not do the pause check (K1), LIVE accounts, or rotation. | Trading-critical and security-critical |
| M1 Account-ledger watch | Alert on non-trading ledger movement Pluri did not initiate, and on the agent leaving extraAgents; master address only, no agent key | Security-critical |
| G1 Order guardrails | Max notional and price band inside the OPEN PreflightChecker, before any send. Built on branch `phase-6-g1-guardrails`. Not wired into the executor yet. | Trading-critical |
| A1 User authentication and step-up | Mandatory 2FA before connect; step-up for connect, revoke, disconnect, and large orders; short sessions; new-device alert | Security-critical |
| K1 Kill switch | Global and per-user pause flags checked before every send, including resend and close; fail closed if unreadable; no redeploy. Built on branch `phase-6-k1-pause`. Deliberately does not decide who may press pause, does not add a UI, does not add a reduce-only exception while paused, and does not wire a scheduler. | Trading-critical |
| C5 Write-only API endpoint with two-phase store | Paste once, wrap, `PENDING`, fingerprint only; worker validates; G1 and A1 must already exist before this endpoint goes live. Sealing must use the shared `context_for_record` helper. | Security-critical |
| C6 Audit log and alerts | Who/what/when, same-transaction audit, no secrets, anomaly signals, restore drill. Must alert on `AmbiguousActiveCredential`. The trading worker Sentry configuration must turn local-variable capture off, because a failure inside `open()` has the decrypted dict in its frame. VERIFY the exact Sentry option name in the official Sentry docs. | Security-critical |
| C7 Credential check job | Periodic worker check. Uses the master address and the extraAgents read. Flips an expired or missing agent to INVALID / AUTH_FAILED and warns the user before expiry. No scheduler is built in C4. Required before real money. | Security-critical |

C3 records these KMS choices. boto3 is the SDK. Master-key versions
map to full KMS key ARNs in config; Decrypt always sends the ARN for
the stored version. The KMS encryption context is visible in
CloudTrail, so it holds CredentialContext ids and names only. The
hand-run check is docs/RUNBOOK_KMS_CHECK.md.

G1 belongs with the real PreflightChecker for OPEN orders. It is
required before real money. The checker is built on branch
`phase-6-g1-guardrails` and is not wired into the executor yet.

G1 price sources and defaults: the reference price is Hyperliquid
`oraclePx` from `metaAndAssetCtxs`. The second source is the
`allMids` book mid. An OPEN order that is not reduce-only is refused
if either price is missing, older than 15 seconds, or the two differ
by more than 100 bps. Defaults: max order notional 10000 USD, max
account notional 50000 USD, max limit distance 500 bps.
`metaAndAssetCtxs` is cached for 5 seconds. Reduce-only orders skip
the price checks. A band is only as strong as its reference.

M1 is required before real money, after C4.
A1 is required before C5 goes live. K1 is required before real money.
C7 is required before real money.

C1 and C2 may start after this revision is merged. They use only fake
keys and a fake key service.

Before real money:

- C0.5 independent human review of this document, before C3 and before
  any real customer key is stored.
- A1 authentication and step-up, before C5 goes live.
- K1 kill switch.
- C7 credential check job.
- Independent security review using this document as the brief.
- Penetration test of the credentials endpoint.
- Key-compromise drill: leak simulation, venue wallet removal, user
  notice.
- Lawyer review of GDPR, deletion, and subprocessors.
- Hands-on testnet agent-permission test: run once on 2026-12-20 with
  partial results. See "Observed on TESTNET, 2026-12-20". Still
  untested: agentSendAsset with the account-type settings the exchange
  asks for; cDeposit2 with funds; vaultTransfer at or above the
  minimum with balance. Mainnet re-verification stays open. Follow
  docs/RUNBOOK_AGENT_PERMISSION_PROBE.md. Never the production key.
- M1 ledger watch running. It must alert on vault deposits, staking
  deposits, and unexpected internal asset moves, not only on
  withdrawals.

---

## 14. Open questions and VERIFY list

### User decisions recorded

1. AWS KMS in Frankfurt first. VERIFY region, IAM, and CloudTrail.
2. The public API may wrap and generate a data key only. Workers may
   unwrap only. A separate rotation job may unwrap, wrap, and generate
   a data key. VERIFY the exact AWS KMS IAM actions per role.
3. Master address is plaintext account metadata, never logged, masked
   in the UI. The lawyer confirms.
4. After revoke, remind the user to close positions on the exchange.
5. No decrypt cache.
6. Closed beta: the owner alone holds break-glass with a
   hardware-key-protected recovery account. A second named person is
   required before real customers.
7. Testnet-only customer keys until mainnet is approved.

### Open questions for the user

1. What is the maximum number of connected accounts per subscription
   tier?
2. Can a Hyperliquid agent be limited to one sub-account? VERIFY.
3. Which two price sources feed the G1 band? Recorded on 2026-12-20:
   `oraclePx` from `metaAndAssetCtxs` is the reference, and the
   `allMids` book mid is the second source. See the G1 note in
   section 13.
4. Should a paused user still be allowed to close positions
   (reduce-only)? K1 blocks every send, including close. No exception
   is implemented.

### Open questions for the lawyer

1. Are encrypted exchange keys and master addresses personal data under
   GDPR in this product? (Expected yes; confirm.)
2. What must be deleted when a user deletes an account, including
   backups and audit rows? Erasure of credential copies completes only
   when backups expire. What backup retention window is acceptable?
3. Which subprocessors and regions are allowed?
4. What notice is required after a database leak of ciphertext only?
5. May support staff see fingerprints and master-address masks?
6. Confirm that storing the public master address as plaintext account
   metadata is acceptable, with UI masking.

### VERIFY list

Confirm each item in the official docs before treating it as fact.

1. Hyperliquid: API wallets only sign; withdrawal needs the user's own
   wallet signature; an agent cannot withdraw to another address.
   Official Hyperliquid docs, exact pages VERIFY.
   https://hyperliquid.gitbook.io/hyperliquid-docs
   Hands-on testnet check: docs/RUNBOOK_AGENT_PERMISSION_PROBE.md.
   The 2026-12-20 testnet probe SUPPORTS this for withdraw3 and usdSend.
   Mainnet stays VERIFY.
2. Hyperliquid: `extraAgents` request and `validUntil` meaning, and
   what happens if `validUntil` is absent.
   Official Hyperliquid info docs. Already marked VERIFY in the matrix.
   https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint
3. Hyperliquid adapter: `withdrawal_permission_detectable` stays false
   unless the venue adds a permission read.
4. AES-256-GCM API, nonce length, and tag handling.
   https://cryptography.io/en/latest/hazmat/primitives/aead/
5. Pin and hash-lock `cryptography` in C1. The approval itself is
   recorded above.
6. AWS KMS: Frankfurt region, CloudTrail, key policy, generate-data-key,
   re-encrypt / re-wrap, cost, latency, and the exact IAM actions per
   role: API wrap and generate only; worker unwrap only; rotation job
   both.
   https://docs.aws.amazon.com/kms/
7. Google Cloud KMS: EU regions, audit logs, IAM, data-key helpers,
   cost, latency.
   https://cloud.google.com/kms/docs
8. Other EU managed KMS candidates, if considered.
9. HashiCorp Vault Transit: seal, audit, EU hosting.
   https://developer.hashicorp.com/vault/docs/secrets/transit
10. Supabase Vault: what it stores, who can read it, whether it is a
    KMS. https://supabase.com/docs/guides/database/vault
11. Supabase: which role bypasses RLS; backup encryption; region.
    https://supabase.com/docs/guides/database/postgres/row-level-security
12. Fly.io: secrets per app and per process group; core dumps.
    https://fly.io/docs/apps/secrets/
13. Sentry: request-body scrubbing and field scrubbing.
    Official Sentry docs for the Python SDK.
14. Whether a later Hyperliquid private stream needs the agent key.
15. GDPR subprocessors for Fly, Supabase, Redis host, Sentry, and the
    chosen KMS.
16. Python / host limits on disabling swap and crash dumps on Fly.
17. Hyperliquid: an agent can sign "agent send asset" only when the
    destination equals the source address.
    https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/exchange-endpoint
18. Hyperliquid: the full list of actions an agent can sign, including
    staking deposits and any balance-moving action.
    Same exchange-endpoint docs. See "What a Hyperliquid agent key can
    sign (state of knowledge)".
19. Hyperliquid: whether an agent can be limited to one sub-account.
20. Fly.io OIDC: exact IAM trust-policy conditions for one org and app.
    https://fly.io/docs/security/openid-connect/
    https://fly.io/docs/reference/openid-connect/
21. Google Cloud workload identity federation, if AWS is not used.
    Official Google Cloud docs.
22. KMS SDK choice in C3: boto3, pinned as the optional extra `aws`.
    VERIFY the pin against the current official boto3 release before
    a production install.
23. Done. The remaining unread part of the Hyperliquid exchange-endpoint
    page has now been read by the architect: it lists only
    agentSetAbstraction and agentEnableDexAbstraction as further
    agent-named actions, and gives no signer notes for the rest.
    https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/exchange-endpoint
24. The exact Hyperliquid info request name and rate cost for
    non-funding ledger updates, used by the account-ledger watch.
    https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint
25. The hands-on agent-permission test was run once on testnet on
    2026-12-20, with partial results. See "Observed on TESTNET,
    2026-12-20". Still open: mainnet re-verification, and the three
    untested items: agentSendAsset with the account-type settings the
    exchange asks for; cDeposit2 with funds; vaultTransfer at or above
    the minimum with balance. Runbook:
    docs/RUNBOOK_AGENT_PERMISSION_PROBE.md.
26. Supabase Auth: passkeys, TOTP, and step-up / re-authentication.
    Official Supabase Auth docs.
27. AWS KMS asymmetric key support, and the browser crypto API, for
    the future option where the browser encrypts and the API never
    sees plaintext.
28. Hyperliquid mark or oracle price, and a second independent
    reference, for the G1 price band. G1 uses `oraclePx` from
    `metaAndAssetCtxs` and the `allMids` book mid. VERIFY those
    field names against the official info-endpoint page.
    https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint
