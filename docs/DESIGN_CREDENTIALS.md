# Credential storage design

This document is the design for storing exchange trading keys. It is not
implemented. No code, table, or endpoint described here exists yet, except
the pieces named as already in the repository.

## Plain-language summary

Pluri will hold a trade-only key for each exchange account a user connects.
That key can place and cancel orders. It must never be able to withdraw
funds. Pluri never asks for a main wallet key or a recovery phrase.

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

This design does not yet stop a fully compromised trading worker, a stolen
key-service login that is allowed to decrypt, or a user who pastes a key
that can withdraw on a venue where Pluri cannot see that permission.
Hyperliquid is the first exchange. Its adapter today cannot detect a
withdrawal permission: it reports that fact as unknown. That conflict with
the product rule is stated in section 1 and section 8.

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
   So today Pluri cannot flag a Hyperliquid key that has withdrawal rights.
   The design therefore: refuse any key whose check returns true; refuse a
   pasted value that looks like a main-wallet secret when the shape can be
   checked; for Hyperliquid, require the user to confirm they created an
   API wallet, and treat "cannot withdraw" as VERIFY until official docs
   confirm it. Do not pretend the adapter already detects withdrawal.

2. **Master address is not a signing secret, but it is personal data.**
   Hyperliquid reads must use the master account address, not the agent
   address (`docs/EXCHANGE_MATRIX.md`). The live-check scripts load that
   address from `apps/api/.env.local`. Customer storage must not reuse that
   file. The master address is stored as account metadata, never logged,
   and never sent back to the browser after connect except as a fingerprint
   or a masked display the lawyer later approves.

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
   has no `cryptography` or equivalent package. Adding one needs explicit
   approval before C1.

8. **Fourth migration.** Three engine migrations already exist under
   `supabase/migrations/`. Credential tables are the planned fourth
   migration. `docs/RUNBOOK_APPLY_MIGRATION.md` still mentions only the
   first two files. That runbook is stale; this design does not edit it.

---

## 1. Goals and non-goals

### What we protect, in order

1. **User funds.** A stolen Pluri database, log, or backup must not let
   anyone withdraw, and must not let anyone trade unless they also break
   the key service and a trading worker.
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
- Let the user revoke a key at any time by destroying the wrapped data key.
- Fail closed when the key service is unavailable.
- Keep the existing rule: secrets never logged, never returned by an API,
  never sent to the frontend, never committed.

### Non-goals (not defended yet)

- A fully compromised trading worker that is allowed to decrypt. That
  process can trade while it holds a live session. Isolation limits the
  blast radius; it does not make a stolen worker harmless.
- A user who is tricked into approving a malicious API wallet on the
  exchange website. Pluri can warn; it cannot stop the user on the venue.
- Withdrawal detection on a venue that cannot report permissions.
  Hyperliquid is in this class today.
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
status, timestamps, fingerprints, and the master address if it is stored
as account metadata. That is personal data. An attacker who also has the
key-service decrypt permission can open every blob.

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

**Stops:** The form asks for a trade-only API wallet or API key. The
backend validates before encrypting. Error messages never echo the
paste. If `withdrawal_permission_detected` is true, the key is refused.
If the paste is a recovery phrase, it is refused.

**Residual:** On Hyperliquid, withdrawal cannot be detected today. A
user who pastes a main-wallet key might still pass a shape check if the
main key has the same shape as an agent key. The UI must say: create an
API wallet on the exchange; never paste the main wallet key or the
recovery phrase. Pluri cannot prove the user followed that advice.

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
| `external_account_ref` | Yes | Venue account id, such as the Hyperliquid master address. Personal data. Never logged. |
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

The master address is needed for reads. It may live in account metadata
so a read path does not have to decrypt. It is still personal data.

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
- credential record id
- schema version
- credential version

A ciphertext copied onto another account, user, or version fails to open.

Nonce: generated by a cryptographically secure random source, unique for
each encryption under one data key. Never reuse a nonce with the same
data key. Store the nonce beside the ciphertext. VERIFY the library's
required nonce length in the same docs.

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
4. Open positions stay on the exchange. Pluri can no longer sign. The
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

Use a managed cloud KMS in an EU region, with one customer-managed master
key used only to wrap data keys. First choice: the KMS of the cloud that
will host the trading workers, **after** VERIFY of EU region, audit log,
and IAM. AWS KMS and Google Cloud KMS are the two candidates to check
first.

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

Fly.io secrets are acceptable only to hold the credentials needed to
**call** the key service, for example a cloud role or access key that
can encrypt and decrypt with the one master key. Those call credentials
are not the master key. They are still powerful: anyone who steals them
can ask the key service to unwrap data keys. That is why:

- only the trading worker app or process group receives them;
- the public API app does not;
- IAM allows encrypt and decrypt on that one key, not key admin;
- rotation of the call credentials is part of incident response.

VERIFY Fly.io secret scoping per process group in the official Fly docs.

---

## 6. Access control and process isolation

### Who may decrypt

Only trading workers. Never the public API process. Never the browser.
Never a support tool.

Preferred: separate Fly apps, one public API and one trading worker,
with different key-service credentials. Minimum: separate process groups
and separate credentials. VERIFY Fly process-group secrets.

The API process may encrypt a new secret at connect time, or it may hand
the validated secret to a short-lived encryptor that the API cannot later
use to decrypt. Prefer: API can call **encrypt/wrap only**; workers can
call **decrypt/unwrap**. VERIFY whether the chosen KMS can split those
rights.

Least privilege: encrypt and decrypt on the specific master key. No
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
key, they revoke and paste a new one.

---

## 7. In-memory handling and lifetime

- A decrypted secret lives only for the duration of `open()` plus the
  adapter call that needs it. No disk cache. No Redis cache of plaintext.
- Optional in-process cache: short TTL, one account, wiped on revoke.
  Default for the first build: no cache; decrypt per session open.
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

1. On the exchange, create a trade-only API wallet or API key. Do not
   paste a main wallet key or a recovery phrase.
2. In Pluri, open the connect form and paste the key once.
3. Pluri checks the key, stores it locked, and shows a fingerprint.
4. The user can revoke the key at any time.

### System

1. Rate-limit the endpoint per user and per IP to slow stuffing and
   brute force.
2. Validate schema. Reject a recovery phrase. Reject empty fields.
3. Build a temporary `AdapterSession` and call `validate_credentials`.
4. If `ok` is false, return a fixed error. Never echo the paste.
5. If `withdrawal_permission_detected` is true, refuse.
6. If it is `None`, apply the venue rule. For Hyperliquid today, show a
   clear warning that Pluri cannot see withdrawal rights, and require
   the user to confirm they created an API wallet. Do not claim the
   adapter checked withdrawal.
7. Check `external_account_ref` matches the declared account.
8. Enforce one exchange account per platform user
   (`docs/ARCHITECTURE.md`).
9. Encrypt and store. Return fingerprint.

### What the UI says

- Pluri asks only for a trade-only key.
- Pluri never asks for a recovery phrase.
- Pluri will refuse a key that the exchange reports as able to withdraw.
- On Hyperliquid, Pluri cannot currently see withdrawal rights; the user
  must create an API wallet on the exchange. VERIFY the official
  Hyperliquid statement that API wallets cannot withdraw.

### Error messages

Fixed sentences only, for example: "This key could not be accepted."
Never include the pasted value, the agent address, or a raw venue reply.
The Hyperliquid adapter already promises that validate messages never
include the agent address, the key, or a raw reply.

### Revoke

The user deletes the key. Pluri shreds the wrapped data key. Status
becomes `REVOKED`. The fingerprint may remain so the user can see that a
key was removed.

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

Never the secret, never the master address in the clear if the lawyer
says to mask it, never a raw venue reply.

The table is append-only: no update, no delete, no cascade. Same idea as
`engine_events`.

### Alerts

- Unusual decrypt volume for one worker or one account.
- Decrypt from a process that is not a trading worker.
- Repeated `AuthFailed` on one account.
- Key-service permission denied or key disabled.
- Spike in credential-endpoint failures.

### Key-service audit logs

Review wrap, unwrap, and permission-change events. VERIFY the vendor's
audit product and retention.

### Incident response outline

**Suspected database leak**

1. Owner, within hours: disable public access, rotate the database
   password / service key, snapshot evidence.
2. Ciphertext alone is not enough to trade. Still treat metadata as
   leaked personal data.
3. If the key-service call credentials may also have leaked, rotate
   those and consider re-wrapping.
4. Tell users if personal data left the system. Lawyer decides the
   notice.

**Suspected key-service credential leak**

1. Owner, immediately: disable the leaked call credentials, revoke
   decrypt IAM, pause trading workers.
2. Rotate master key version and re-wrap if unwrap may have happened.
3. If unwrap is confirmed, treat every active key as stolen: revoke all
   credentials, tell users to revoke API wallets on the exchange.
4. Users must reconnect.

**User reports unauthorized trades**

1. Owner, immediately: revoke that user's Pluri credential, tell the
   user to revoke the API wallet on the exchange.
2. Read engine legs and venue history. Do not decrypt "to investigate"
   unless a written break-glass step is approved.
3. Check audit log for session opens.

**Dependency compromise**

1. Owner: pause deploys, identify the package, rebuild from a known
   lockfile.
2. If a trading worker ran the bad package, follow the key-service leak
   path.
3. Rotate call credentials and re-wrap.

How fast: trading pause first, user notice after facts are known, lawyer
involved before any public statement.

---

## 10. Backups and disaster recovery

- Database backups stay encrypted by the host. VERIFY Supabase backup
  encryption and region.
- A restored backup exposes ciphertext and metadata, not usable keys,
  unless the key service is also available to the restorer.
- Restore must not resurrect revoked keys. Either re-apply the audit
  log of revocations after restore, or store wrapped keys in a system
  whose restore is tied to current shreds. This needs a written restore
  drill.
- If the master key is lost or the key-service account is locked, every
  credential is crypto-shredded in practice. Users must reconnect. There
  is no back door.
- Avoid a single point of failure without weakening security: keep the
  master key in the KMS with the vendor's durability, VERIFY multi-region
  or replica options, and keep an offline break-glass process that still
  requires two people or two factors. Do not export the master key into
  a file "for safety".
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
- Audit rows cannot be updated or deleted.

Sketch:

| Table | Key | Notes |
|---|---|---|
| exchange_accounts | account_id | Unique `(user_id, account_ref)` |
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

---

## 13. Build plan

Each item is security-critical. Trading-critical where it can open a
session. Review before merge. No real money until the last gate.

| Task | What it proves | Review |
|---|---|---|
| C1 Pure crypto, fake key service, tests | AEAD, AAD binding, tamper, fake wrap/unwrap | Security-critical |
| C2 Migration and store | Tables, RLS, shred, append-only audit | Security-critical |
| C3 Real key-service adapter behind a flag, hand-run check | Wrap/unwrap against the chosen KMS with a throwaway key | Security-critical |
| C4 Session provider | Legs open a session without the executor seeing a secret; mismatch refused | Trading-critical and security-critical |
| C5 Write-only API endpoint with validation | Paste once, fingerprint only, rate limit, no echo | Security-critical |
| C6 Audit log and alerts | Who/what/when, no secrets, anomaly signals | Security-critical |

Before real money:

- Independent security review using this document as the brief.
- Penetration test of the credentials endpoint.
- Key-compromise drill: leak simulation, revoke, user notice.
- Lawyer review of GDPR, deletion, and subprocessors.
- Confirm Hyperliquid API wallets cannot withdraw, from official docs.

---

## 14. Open questions and VERIFY list

### Open questions for the user

1. Which managed KMS should be checked first: AWS or Google Cloud?
2. May the public API process wrap a new key, or must wrap also happen
   only on a worker?
3. Should the master address be stored as account metadata so reads do
   not decrypt, knowing it is personal data?
4. After revoke, should Pluri try to remind the user to close positions
   on the exchange website?
5. Is a short in-process decrypt cache acceptable, or decrypt on every
   session open?
6. Who is the second person for break-glass key-service admin, if any?
7. Testnet-only customer keys until mainnet is approved?

### Open questions for the lawyer

1. Are encrypted exchange keys and master addresses personal data under
   GDPR in this product? (Expected yes; confirm.)
2. What must be deleted when a user deletes an account, including
   backups and audit rows?
3. Which subprocessors and regions are allowed?
4. What notice is required after a database leak of ciphertext only?
5. May support staff see fingerprints and master-address masks?

### VERIFY list

Confirm each item in the official docs before treating it as fact.

1. Hyperliquid: API / agent wallets cannot withdraw.
   Official Hyperliquid documentation.
2. Hyperliquid: `extraAgents` request and `validUntil` meaning.
   Official Hyperliquid info docs. Already marked VERIFY in the matrix.
3. Hyperliquid adapter: `withdrawal_permission_detectable` stays false
   unless the venue adds a permission read.
4. AES-256-GCM API, nonce length, and tag handling.
   https://cryptography.io/en/latest/hazmat/primitives/aead/
5. Whether `cryptography` may be added as a dependency.
6. AWS KMS: EU regions, CloudTrail, key policy, generate-data-key,
   re-encrypt / re-wrap, cost, latency.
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
