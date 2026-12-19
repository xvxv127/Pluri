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
one trading session for one account. The website, the public API, support
tools, logs, and Sentry never receive the secret. After the user pastes a
key, the form is write-only: the screen can show a short fingerprint, never
the key again.

If the key service is down, Pluri refuses to open a trading session. It
does not fall back to a weaker store. Read-only market data keeps working.

This design does not stop a stolen trade-capable key from trading until
the user removes the API wallet on the exchange or it expires. Pluri-side
revoke destroys only Pluri's copy. The design also does not stop a fully
compromised trading worker, or a deploy of hostile code to that worker.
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
   migration. `docs/RUNBOOK_APPLY_MIGRATION.md` still mentions only the
   first two files. That runbook is stale; this design does not edit it.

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
- Let only trading workers decrypt, and only to open a session.
- Validate a new key against the exchange before storing it.
- Let the user revoke Pluri's copy at any time by destroying the wrapped
  data key, and tell the user that the exchange API wallet must also be
  removed on the venue.
- Fail closed when the key service is unavailable.
- Keep the existing rule: secrets never logged, never returned by an API,
  never sent to the frontend, never committed.

### Non-goals (not defended yet)

- A fully compromised trading worker that is allowed to decrypt. That
  process can trade while it holds a live session. Isolation limits the
  blast radius; it does not make a stolen worker harmless.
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

**Stops:** The public API process has no decrypt permission. Logs and
Sentry must never contain secrets. Existing engine logs already record
leg ids and error class names, not secrets.

**Residual:** A compromised trading worker can decrypt. A log pipeline
that is later changed to dump request bodies could leak a paste on the
write-only endpoint. That endpoint must be excluded from body logging.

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
version. Opening an old blob against the current row fails. Revoked rows
have no wrapped data key, so old backups cannot be used after a shred
unless the attacker also has an older wrapped key and the key service.

**Residual:** A backup taken before revoke still holds the old wrapped
key. Restore procedures must re-apply revocations, or backups must be
unable to resurrect shredded keys. See section 10.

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

**Stops:** The form asks for an API wallet or API key. The backend
validates before encrypting. Error messages never echo the paste. If
`withdrawal_permission_detected` is true, the key is refused. If the
paste is a recovery phrase, it is refused. On Hyperliquid, Pluri derives
the address from the pasted private key and REFUSES if it equals the
declared master address. The derived address must appear in the master's
approved agents. A main-wallet key fails that gate.

**Residual:** Hyperliquid still cannot report withdrawal permission.
An approved agent can still trade and possibly move funds between the
account's own balances. See the agent-signable subsection below. The UI
must say: create an API wallet on the exchange; never paste the main
wallet key or the recovery phrase. "API wallet" does not mean "cannot
lose money."

### Stolen trade-capable key bleeds the account by trading

**Attack path:** An attacker who holds the agent key, or who controls a
trading worker, places off-market limit orders that an accomplice fills,
runs wash trades, or forces bad fills. The key cannot withdraw to
another address (VERIFY), but it can trade. If the unverified SDK
reading is right, it may also move funds between the account's own
balances or deposit into a vault. See "What a Hyperliquid agent key can
sign (state of knowledge)".

**Stops:** Envelope encryption stops a database dump from yielding the
key. Session checks stop one user from using another user's key.
Guardrails before any send (maximum notional per order and per account,
maximum distance of a limit price from a reference price, and the
slippage caps that already exist) limit how bad one order can be.
Anomaly alerts flag unusual order patterns. An account-ledger watch
reads non-trading ledger history with the master address only and
alerts on any movement Pluri did not initiate. Users are told to fund
the connected account with only what they will trade.

**Residual:** This is the real worst case. A stolen trade-capable key
can lose up to the whole account balance. Guardrails and the ledger
watch are required before real money. They are not in the engine yet.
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
  done by the master account with vaultAddress set. (The architect read
  the first 100,000 of about 123,889 characters; the rest is unread.)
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
  address" stays VERIFY; the gate before any real money is a HANDS-ON
  TESTNET TEST by the owner with a throwaway agent wallet: attempt
  withdraw, usdSend, spotSend, usdClassTransfer, vaultTransfer (deposit
  into a vault) and a staking deposit with the agent key and record
  which are refused. This is a hand-run script like the live check,
  with a throwaway key, never mainnet, never the production key.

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
| `status` | Yes | `ACTIVE`, `ROTATING`, `REVOKED`, `INVALID`. |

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

- Hyperliquid: master address plus agent private key. The adapter session
  already expects secret name `hl_testnet_agent_private_key` for testnet
  live checks. Production naming is a later decision; the store stays
  generic.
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

Decision: the public API may wrap only (encrypt / GenerateDataKey-style
permission; VERIFY the exact IAM actions). The public API can never
unwrap. Workers can unwrap only.

### Create

1. Authenticate the user. Check account ownership.
2. Validate the exchange-specific schema. Reject unknown fields.
3. Call the adapter `validate_credentials`. Refuse if not ok. Refuse if
   withdrawal permission is true. If the result is unknown, apply the
   venue rule in section 8.
4. Ask the key service to generate or accept a new data key. Prefer the
   key service generating the data key if the chosen vendor supports
   that. VERIFY.
5. Encrypt the validated secret with the data key and the associated
   data.
6. Store ciphertext, nonce, wrapped data key, key id, version, and
   fingerprint. Status `ACTIVE`.
7. Write an audit row: create, user, account, time. No secret.
8. Return only metadata and the fingerprint.

If any step fails, store nothing.

### Read for a trading session

1. Trading worker receives a leg with `user_id`, `account_ref`,
   `exchange_code`.
2. Load the `ACTIVE` credential for that user and account.
3. Ask the key service to unwrap the data key.
4. Decrypt with the same associated data. Any mismatch fails closed.
5. Build `AdapterSession` and yield it to the executor.
6. When `open()` exits, drop the session. Update `last_used_at`. Audit
   "session open" without the secret.

The executor already treats a provider failure as `PROVIDER_UNAVAILABLE`
and does not send. A session that does not match the leg is also
`PROVIDER_UNAVAILABLE`.

### Rotate the data key

1. Decrypt with the current data key.
2. Create a new data key, encrypt again, store a new version.
3. Keep the old version only until in-flight sessions end, then shred
   the old wrapped key.
4. Audit rotate.

### Rotate the master key

1. For each active record, ask the key service to re-wrap the data key
   under the new master key version. The secret itself need not be
   decrypted if the vendor supports re-wrap. VERIFY.
2. Update `master_key_id` and `master_key_version`.
3. Keep the old master key enabled until every row is re-wrapped.
4. Audit master-key rotation.

### Revoke / delete a key

1. Set status `REVOKED`, set `revoked_at`, destroy `wrapped_dek` (crypto
   shredding). Ciphertext may remain as a tombstone or be deleted.
2. Drop any cached session for that account.
3. Audit revoke.
4. Pluri-side revoke destroys only Pluri's copy. An attacker who already
   holds the key can keep trading until the user removes the API wallet
   on the exchange or it expires.
5. Open positions stay on the exchange. Pluri can no longer sign. The
   user must manage those positions on the venue or reconnect a new key.

### User deletes the Pluri account

1. Revoke every credential (shred wrapped keys).
2. Delete or anonymise account metadata as the lawyer directs.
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

Only trading workers. Never the public API process. Never the browser.
Never a support tool.

Preferred: separate Fly apps, one public API and one trading worker.
The worker authenticates to AWS with Fly OIDC, not with a long-lived
Fly secret. Minimum: separate process groups. VERIFY Fly process-group
OIDC tokens.

Decision: the API can call **wrap only**. Workers can call **unwrap
only**. VERIFY the exact AWS KMS IAM actions for encrypt-only versus
decrypt-only.

Least privilege: the specific action on the specific master key. No
create-key, disable-key, or schedule-deletion rights on the worker.

### One trading process per account

The planned scheduler should run at most one trading worker session per
exchange account at a time. That matches Hyperliquid nonce rules: one
agent wallet, one nonce set (`docs/EXCHANGE_MATRIX.md`). Two workers
signing with the same agent key will collide.

### Database roles

| Process | Database role | May read ciphertext | May decrypt |
|---|---|---|---|
| Public API | Backend role, VERIFY which Supabase role bypasses RLS | Metadata and, for connect, insert of new ciphertext | No |
| Trading worker | Backend role, same VERIFY | Yes, for session open | Yes |
| Browser / anon / authenticated Supabase roles | No access | No | No |
| Support human | No standing access | No | No |

Engine tables already enable RLS with no policies. Credential tables do
the same. The backend role that bypasses RLS is VERIFY against official
Supabase docs. `docs/RUNBOOK_APPLY_MIGRATION.md` already records that
open item.

### Why the browser never receives a secret after submission

The connect endpoint is write-only. The request body is accepted once,
validated, encrypted, and discarded. The response contains status and
fingerprint only. There is no GET that returns a key. The frontend never
talks to exchanges and never holds secrets (`docs/ARCHITECTURE.md`).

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

## 8. Onboarding and revoke

### User perspective

1. On the exchange, create an API wallet or API key. Do not paste a
   main wallet key or a recovery phrase.
2. In Pluri, open the connect form and paste the key once.
3. Pluri checks the key, stores it locked, and shows a fingerprint and
   the API-wallet expiry.
4. The user can revoke Pluri's copy at any time. The first line of the
   revoke UI says: this removes Pluri's copy only. An attacker who
   already holds the key can keep trading until you remove the API
   wallet on the exchange or it expires.

### System

1. Rate-limit the endpoint per user and per IP to slow stuffing and
   brute force.
2. Validate schema. Reject a recovery phrase. Reject empty fields.
3. Build a temporary `AdapterSession` and call `validate_credentials`.
4. If `ok` is false, return a fixed error. Never echo the paste.
5. If `withdrawal_permission_detected` is true, refuse.
6. Hyperliquid gate, not a user checkbox:
   - Derive the address from the pasted private key.
   - REFUSE if that address equals the declared master address. That
     paste is a main wallet key.
   - Require the derived address to appear in the master account's
     approved agents. The info request is `extraAgents`, which returns
     name, address and validUntil. VERIFY against the official
     Hyperliquid info docs.
   - Record `validUntil`. Show the expiry in the UI. Warn before it
     expires.
   - If `validUntil` is absent: fail closed and refuse to store until
     the official meaning of a missing value is confirmed. VERIFY.
   - On a later check, "no longer listed or expired" becomes `INVALID`
     / `AUTH_FAILED`.
   - Keep the honest statement that Hyperliquid cannot report
     withdrawal permission. What the agent key can sign is recorded in
     "What a Hyperliquid agent key can sign (state of knowledge)".
7. Check `external_account_ref` matches the declared account.
8. A given `(exchange, external account)` can be connected by only ONE
   Pluri user at a time. A user may connect several accounts. The limit
   per subscription tier is an open question.
   `docs/ARCHITECTURE.md` says: "A given exchange account can be
   connected to only one platform user at a time." That sentence is
   about one venue account and one Pluri user. It does not say a user
   may connect only one account. The product connects many accounts per
   user.
9. Encrypt and store. Return fingerprint and expiry.

### What the UI says

- Pluri asks only for an API wallet or API key.
- Pluri never asks for a recovery phrase.
- Pluri will refuse a key that the exchange reports as able to withdraw.
- On Hyperliquid, Pluri cannot currently see withdrawal rights.
- "API wallet" does not mean "cannot lose money." A stolen key can
  still trade the account and possibly move funds between the account's
  own balances and, if the unverified reading is right, into a vault.
- Precise Hyperliquid wording is in "What a Hyperliquid agent key can
  sign (state of knowledge)". The sentence "cannot withdraw to another
  address" stays VERIFY.
- Show the API-wallet expiry. Warn before it expires.
- Fund the connected account with only what you will trade.

### Error messages

Fixed sentences only, for example: "This key could not be accepted."
Never include the pasted value, the agent address, or a raw venue reply.
The Hyperliquid adapter already promises that validate messages never
include the agent address, the key, or a raw reply.

### Revoke

The first UI line: Pluri-side revoke destroys only Pluri's copy. An
attacker who already holds the key can keep trading until you remove
the API wallet on the exchange or it expires.

Then: open the exchange, remove that API wallet, confirm it is gone.
Pluri shreds the wrapped data key. Status becomes `REVOKED`. The
fingerprint may remain so the user can see that a key was removed.
Remind the user to close positions after revoke.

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
- validate failure (class only)
- session open
- rotate
- revoke
- master-key re-wrap

Never the secret, never the master address, never a raw venue reply.

The table is append-only: no update, no delete, no cascade. Same idea as
`engine_events`.

### Alerts

- Unusual decrypt volume for one worker or one account.
- Decrypt from a process that is not a trading worker.
- Repeated `AuthFailed` on one account.
- Key-service permission denied or key disabled.
- Spike in credential-endpoint failures.
- Unusual order pattern: off-market limits, wash-like fills, or a
  sudden drain of account equity.
- Account-ledger watch: any non-trading movement Pluri did not
  initiate (vault deposits, staking, transfers, withdrawals, agent
  approvals or removals), and the agent disappearing from extraAgents.
  The watch uses the master address only. It must not need the agent
  key. The Hyperliquid info request for non-funding ledger updates,
  and its rate cost, are VERIFY.
- CloudTrail alert on KMS key policy changes. VERIFY.

### Key-service audit logs

Review wrap, unwrap, and permission-change events. VERIFY the vendor's
audit product and retention.

### Incident response outline

**Suspected database leak**

1. Owner, within hours: disable public access, rotate the database
   password / service key, snapshot evidence.
2. Ciphertext alone is not enough to trade. Still treat metadata as
   leaked personal data.
3. If OIDC trust or fallback call credentials may also have leaked,
   rotate those and consider re-wrapping.
4. Tell users if personal data left the system. Lawyer decides the
   notice.

**Suspected key-service credential leak**

1. Owner, immediately: if OIDC is in use, tighten or disable the IAM
   trust policy. If fallback call credentials leaked, disable those.
   Pause trading workers.
2. Rotate master key version and re-wrap if unwrap may have happened.
3. If unwrap is confirmed, treat every active key as stolen: revoke all
   Pluri copies, and tell each user to remove the API wallet on the
   exchange. Pluri-side revoke alone does not stop an attacker who
   already holds the key.
4. Users must reconnect after the venue wallet is removed.

**User reports unauthorized trades**

1. Owner, immediately: tell the user to remove the API wallet on the
   exchange first. Then revoke that user's Pluri credential. Pluri-side
   revoke destroys only Pluri's copy.
2. Read engine legs and venue history. Do not decrypt "to investigate"
   unless a written break-glass step is approved.
3. Check audit log for session opens.

**Dependency compromise**

1. Owner: pause deploys, identify the package, rebuild from a known
   lockfile.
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
- Restore must not resurrect revoked keys. This is a requirement of C2
  and C6: after any restore, re-apply revocations from a record kept
  outside the restored database, for example the append-only audit
  shipped to a second store. A restore drill and a test are required.
- If the master key is lost or the key-service account is locked, every
  credential is crypto-shredded in practice. Users must reconnect. There
  is no back door.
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

- `put`: validate ownership, store a new encrypted record.
- `get_for_session`: return ciphertext material for one user and account.
  Never used by the public API for a read-back to the browser.
- `revoke`: shred the wrapped data key.
- `list_metadata`: fingerprints and status only.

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
- `credential_audit`: append-only who/what/when.

Constraints:

- RLS on, no policies, same default-deny as engine tables.
- No `ON DELETE CASCADE`.
- Ciphertext rows are immutable except status, timestamps, and shredding
  the wrapped key.
- Status transitions: `ACTIVE` -> `ROTATING` -> `ACTIVE`; `ACTIVE` ->
  `REVOKED`; `ACTIVE` -> `INVALID`. No path back from `REVOKED`.
- One `ACTIVE` credential per account.
- Unique `(exchange_code, external_account_ref)` among connected
  accounts, so one venue account belongs to only one Pluri user at a
  time. A user may have several account rows.
- Audit rows cannot be updated or deleted.

Sketch:

| Table | Key | Notes |
|---|---|---|
| exchange_accounts | account_id | Unique `(user_id, account_ref)`; unique `(exchange_code, external_account_ref)` |
| exchange_credentials | id | Unique active row per account_id |
| credential_audit | id | Append-only |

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
- Hands-on testnet agent-permission test, run by the owner like the
  live check: throwaway agent wallet, never mainnet, never the
  production key. Attempt withdraw, usdSend, spotSend, usdClassTransfer,
  vaultTransfer (deposit into a vault) and a staking deposit with the
  agent key, and record which are refused.

---

## 13. Build plan

Each item is security-critical. Trading-critical where it can open a
session. Review before merge. No real money until the last gate.

Decision: `cryptography`, pinned and hash-locked, is approved for C1.
The KMS SDK choice (boto3 versus a smaller client) is decided in C3
with the smallest dependency footprint. VERIFY.

| Task | What it proves | Review |
|---|---|---|
| C0.5 Independent review of this document | The brief is reviewed before C1 starts | Security-critical gate |
| C1 Pure crypto, fake key service, tests | AEAD, AAD binding, tamper, fake wrap/unwrap | Security-critical |
| C2 Migration and store | Tables, RLS, shred, append-only audit, restore re-applies revocations | Security-critical |
| C3 Real key-service adapter behind a flag, hand-run check | Wrap/unwrap against AWS KMS with a throwaway key; OIDC trust policy | Security-critical |
| C4 Session provider | Legs open a session without the executor seeing a secret; mismatch refused | Trading-critical and security-critical |
| M1 Account-ledger watch | Alert on non-trading ledger movement Pluri did not initiate, and on the agent leaving extraAgents; master address only, no agent key | Security-critical |
| G1 Order guardrails | Max notional and price band inside the OPEN PreflightChecker, before any send | Trading-critical |
| C5 Write-only API endpoint with validation | Paste once, fingerprint only, rate limit, no echo; G1 must already exist before this endpoint goes live | Security-critical |
| C6 Audit log and alerts | Who/what/when, no secrets, anomaly signals, restore drill | Security-critical |

G1 belongs with the real PreflightChecker for OPEN orders. It is
required before real money. M1 is required before real money, after C4.

Before real money:

- C0.5 review of this document, before C1.
- Independent security review using this document as the brief.
- Penetration test of the credentials endpoint.
- Key-compromise drill: leak simulation, venue wallet removal, user
  notice.
- Lawyer review of GDPR, deletion, and subprocessors.
- Hands-on testnet agent-permission test with a throwaway agent
  wallet: attempt withdraw, usdSend, spotSend, usdClassTransfer,
  vaultTransfer and a staking deposit, and record which are refused.
  Never mainnet. Never the production key.
- M1 ledger watch running.
- Confirm from official Hyperliquid docs the remaining unread
  exchange-endpoint text. See "What a Hyperliquid agent key can sign
  (state of knowledge)".

---

## 14. Open questions and VERIFY list

### User decisions recorded

1. AWS KMS in Frankfurt first. VERIFY region, IAM, and CloudTrail.
2. The public API may wrap only. Workers may unwrap only.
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

### Open questions for the lawyer

1. Are encrypted exchange keys and master addresses personal data under
   GDPR in this product? (Expected yes; confirm.)
2. What must be deleted when a user deletes an account, including
   backups and audit rows?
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
   re-encrypt / re-wrap, cost, latency, and the exact IAM actions for
   encrypt-only versus decrypt-only.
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
22. KMS SDK choice in C3: boto3 versus a smaller client.
23. The unread remainder of the Hyperliquid exchange-endpoint page
    (about 24 percent; the architect read the first 100,000 of about
    123,889 characters).
    https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/exchange-endpoint
24. The exact Hyperliquid info request name and rate cost for
    non-funding ledger updates, used by the account-ledger watch.
    https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint
25. The hands-on testnet agent-permission test: which of withdraw,
    usdSend, spotSend, usdClassTransfer, vaultTransfer and staking
    deposit the agent key is refused.
