# Connect-flow testnet check

This runbook is for the project owner. Run every command from `apps/api`.
The script talks only to Hyperliquid testnet. It never uses mainnet. It uses
a temporary in-memory store, not the database.

The script never prints keys, addresses, fingerprints, or raw exchange
replies. Do not paste `apps/api/.env.local` anywhere. Do not paste keys or
addresses into chat.

## Before you start

1. `apps/api/.env.local` must already hold the testnet master address, agent
   address, and agent key. Do not put those values in chat.
2. Use the project virtualenv Python.
3. The testnet agent must already be approved for the master account, and
   the account must use unified account mode.
4. Stop if the last line is not `all stages as expected: yes`.
5. Cropped screenshots of the printed output lines are fine, but never
   screenshot or paste the `.env.local` file.

## Open the terminal

In Cursor, choose **Terminal > New Terminal** from the menu. If the terminal
still has the API server running from an earlier test, open a new terminal
tab for this check. Then go to the API folder:

```
cd C:\Users\VGm\Projects\Pluri\Pluri\apps\api
```

## Commands

Dry run first. This loads settings and sends nothing:

```
.\.venv\Scripts\python.exe scripts\check_connect_flow_testnet.py
```

Then run the live check:

```
.\.venv\Scripts\python.exe scripts\check_connect_flow_testnet.py --run
```

## Expected lines for success

Dry run:

```
connect flow testnet check
dry run, nothing sent
testnet only; mainnet is refused
nothing is sent unless --run is given
this script sends read-only info requests only
the exchange URL is refused
no orders and no trading signatures
settings loaded: yes
network: not used (dry run)
```

Live run, when every stage matches:

```
connect flow testnet check
settings loaded: yes
D not-approved: INVALIDATED AGENT_NOT_APPROVED
A connect: PENDING
A fingerprint length 8: yes
B activate: ACTIVATED
agent days left: N
agent valid until set: yes
C duplicate: account_unavailable
all stages as expected: yes
```

`N` is a whole number of days. The script runs the unapproved-key check
first, then connect, then activate, then the duplicate connect.

## What unexpected words mean

- `AGENT_EXPIRED` means the testnet agent approval expired. Approve a new
  agent on the Hyperliquid testnet site, put the new key in `.env.local`,
  and run the check again.
- `ACCOUNT_MODE` means the testnet account is not in unified account mode.
  Switch that account to unified mode on the testnet site, then retry.
- `AGENT_NOT_APPROVED` on stage B means the configured agent key is not on
  the master account's approved list.
- `AGENT_NO_EXPIRY` means the venue reply had no expiry for the agent. The
  check refuses to activate.
- `MAIN_WALLET_KEY` means the pasted key is the master wallet key, not an
  API wallet.
- `UNREADABLE` means the stored key could not be opened or used.
- `RETRY_LATER` means a network or temporary problem. Wait and try again.
- `account_unavailable` on stage A or D means that master address is already
  held in this in-memory run.
- `settings loaded: no` means the local testnet settings could not be read.
- `all stages as expected: no` means at least one stage did not match.

## What to paste back

Paste only the printed lines from the script. Cropped screenshots of those
printed lines are fine.

Never paste:

- anything from `apps/api/.env.local`
- keys, addresses, or fingerprints
- a screenshot of the `.env.local` file
