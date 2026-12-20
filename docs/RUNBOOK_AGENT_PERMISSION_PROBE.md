# Agent permission probe (testnet)

This runbook is for the project owner. The script talks only to Hyperliquid
testnet. It never uses mainnet. It uses the existing testnet agent key
already stored for the live checks. It does not use a production key.

The probe asks one question: which actions will Hyperliquid accept when they
are signed by the testnet agent key.

Do not paste keys, addresses, amounts, nonces, signatures, or anything from
`apps/api/.env.local`. Do not send screenshots of the terminal.

## What this can and cannot prove

A result of `SIGNER_NOT_AUTHORIZED` means the exchange refused that signed
request with the same kind of error used for a wrong signer. That is
evidence the agent key was not accepted for that action.

A result of `ACCEPTED` means the exchange accepted the signed request. For a
transfer, that can move a tiny amount of testnet money to a random address
that nobody controls.

A result of `OTHER_REFUSAL` means the exchange refused for some other
reason, for example not enough testnet balance. That is not proof that the
agent is allowed, and it is not proof that the agent is forbidden.

A result of `UNCLEAR` means the reply could not be read. Stop and do not
retry unless asked.

This probe cannot prove mainnet behaviour. It cannot prove every future
Hyperliquid action. It cannot prove that a stolen agent key is harmless.

The script first checks its signing against official test vectors. If that
check fails, it sends nothing.

## Before you start

1. `apps/api/.env.local` must already hold the testnet master address, agent
   address, and agent key. Do not put those values in chat.
2. Use the project virtualenv Python.
3. Run the dry run first. The dry run builds and signs every probe and
   sends no exchange action.
4. Sending needs both `--send` and the typed phrase below.
5. Paste text only. Do not send screenshots of the terminal.
6. Never attach `.env.local`.

## Open the terminal

In Cursor, press **Ctrl+`** to open the terminal. Then go to the API folder
from the project root `C:\Users\VGm\Projects\Pluri\Pluri`:

```
cd apps\api
```

## Commands

Dry run. Nothing is sent to the exchange action URL:

```
.\.venv\Scripts\python.exe scripts\agent_permission_probe.py
```

Send the probes on testnet. After the command, the script asks you to type
a confirmation. Nothing is sent until you type that line exactly:

```
.\.venv\Scripts\python.exe scripts\agent_permission_probe.py --send
```

Optional: if you have a public testnet vault address, you can add it so the
vault probe can run. Do not paste that address into chat:

```
.\.venv\Scripts\python.exe scripts\agent_permission_probe.py --send --vault-address PASTE_THE_PUBLIC_TESTNET_VAULT_HERE
```

Without `--vault-address`, the vault line is `SKIPPED_NO_VAULT`.

## What the confirmation looks like

The script prints:

```
type YES PROBE AGENT PERMISSIONS ON TESTNET to continue
```

Type exactly:

```
YES PROBE AGENT PERMISSIONS ON TESTNET
```

and press Enter. If you type anything else, the script refuses and sends
nothing.

## What the output lines mean

Each probe prints one line: the probe name, then a result code.

- `ACCEPTED` — the exchange accepted the signed request.
- `SIGNER_NOT_AUTHORIZED` — the exchange refused the signer.
- `OTHER_REFUSAL` — the exchange refused for another reason.
- `UNCLEAR` — timeout, connection error, or a reply that was not JSON.
- `NOT_SENT` — a safety guard stopped that probe before sending.
- `SKIPPED_NO_VAULT` — the vault probe was not run because no vault
  address was given.

For `OTHER_REFUSAL` and `SIGNER_NOT_AUTHORIZED`, the same line also has
`reason=` followed by a short, cleaned-up error text. Addresses, long
hex values, and numbers are replaced with placeholders such as `<HEX>`,
`<TOKEN>`, and `<N>`. If the exchange gave no text, the line says
`reason=NO_TEXT`. `ACCEPTED`, `UNCLEAR`, `NOT_SENT`, and
`SKIPPED_NO_VAULT` lines have no reason. The summary line still counts
result codes only.

The table below is the architect's guess for reading common reasons.
Confirm it with the first run that prints reasons.

| Cleaned-up reason | What it probably means |
| --- | --- |
| `Must deposit before performing actions` | The exchange treated the agent as its own empty account. |
| `User or API Wallet <HEX> does not exist` | The signer was not recognised. |
| Text about insufficient balance or a minimum amount | The probe was inconclusive for that action. |
| Text about deserialising, schema, unknown action, or an invalid field | Our request format is probably wrong and the probe must be fixed. |

Some lines also say `signing not vector-verified`. That means the official
SDK has no published test signature for that action. The script still
checked the signing schemes that do have official vectors.

The last lines are a count of each result code, then
`SIGNING VERIFIED AGAINST OFFICIAL VECTORS` if the official vectors passed.

The dry run prints each probe name and `would send`, or `SKIPPED_NO_VAULT`.

## If the script prints CONTROL FAILED

Stop. Do not run the send command again unless asked.

`CONTROL FAILED` means the first probe, a no-op that only uses a nonce, was
not accepted. The script then sends nothing else. It prints no exchange
text.

Paste only the line `CONTROL FAILED`.

## What to paste back

Paste only the output lines: each `NAME: CLASS` line, including any
`reason=` field, the summary line, and the signing-verified sentence if
it appears.

Never paste:

- anything from `apps/api/.env.local`
- keys, addresses, amounts, nonces, or signatures
- screenshots of the terminal

The owner pastes those output lines to the architect. The architect records
the result in `docs/DESIGN_CREDENTIALS.md`.

## Results so far

These results are from the owner's testnet agent on 2026-12-20. They
are testnet only. They are not mainnet proof.

| action | scheme | vector-verified | result class | redacted exchange reason | what we conclude |
| --- | --- | --- | --- | --- | --- |
| noop | L1 | vector scheme verified | ACCEPTED | (control) | The control send was accepted. |
| withdraw3 | user-signed | yes | OTHER_REFUSAL | Must deposit before performing actions. User: <HEX> | The exchange treated the agent as its own empty account. The agent cannot withdraw the master account's funds on testnet. |
| usdSend | user-signed | yes | OTHER_REFUSAL | Must deposit before performing actions. User: <HEX> | Same as withdraw3. |
| spotSend | user-signed | no | OTHER_REFUSAL | Must deposit before performing actions. User: <HEX> | Consistent with the above, but weaker, because a wrong signature layout can give the same message. |
| sendAsset | user-signed | no | OTHER_REFUSAL | Must deposit before performing actions. User: <HEX> | Same weaker reading. |
| usdClassTransfer | user-signed | no | OTHER_REFUSAL | Must deposit before performing actions. User: <HEX> | Same weaker reading. |
| approveAgent | user-signed | no | OTHER_REFUSAL | Must deposit before performing actions. User: <HEX> | Same weaker reading. |
| cDeposit | user-signed | no | OTHER_REFUSAL | Must deposit before performing actions. User: <HEX> | Same weaker reading. |
| agentSendAsset | L1 | no | OTHER_REFUSAL | Unified account only supports sending assets through spot | The agent was accepted as signer. The exchange refused on a business rule. Moving assets between the account's own balances is not yet tested. |
| cDeposit2 | L1 | no | OTHER_REFUSAL | Insufficient funds available to deposit | The agent was accepted. Only the balance stopped it. |
| vaultTransfer | L1 | no | OTHER_REFUSAL | Vault deposits must be at least <N> | The vault was recognised. Only the amount stopped it. This is likely, not proven, that the agent may deposit into a vault. |

Not yet tested: agentSendAsset with the account-type settings the
exchange asks for; cDeposit2 with funds; vaultTransfer at or above the
minimum with balance.

Vault lesson: the Leader column on the vault list is the leader's
address, not the vault address. Copy the vault address from the vault
page's copy icon, or from the address bar after `/vaults/`. Do not
paste that address into chat.

## If a send stops half way

Do not retry unless asked. A transfer that was accepted may already have
moved a tiny amount of testnet money to a random address. Check the
testnet account by hand on the Hyperliquid testnet website if you need to
see balances. Do not paste those balances into chat.
