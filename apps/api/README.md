# Pluri API

This is the backend for Pluri. Right now it only answers a health check. It does not connect to a database, log anyone in, or place trades.

## Create the Python environment

Do this once, from the `apps/api` folder.

1. Open a terminal in `apps/api`.
2. Create a private Python folder called `.venv` using Python 3.13:

```
py -3.13 -m venv .venv
```

3. Install the libraries this project is allowed to use:

```
.venv\Scripts\python.exe -m pip install fastapi uvicorn pydantic-settings httpx eth-account pytest pytest-asyncio ruff hypothesis
```

On macOS or Linux, use `.venv/bin/python` instead of `.venv\Scripts\python.exe`.

## Run the server

From `apps/api`:

```
.venv\Scripts\python.exe -m uvicorn pluri_api.main:app --app-dir src --host 127.0.0.1 --port 8000
```

Then open http://127.0.0.1:8000/health

You should see `{"status":"ok","version":"0.1.0"}`.

Stop the server with Ctrl+C.

## Run the tests

From `apps/api`:

```
.venv\Scripts\python.exe -m pytest
```

Every test should pass.

## Run the linter

From `apps/api`:

```
.venv\Scripts\python.exe -m ruff check src tests
```

No errors means the code follows the project style.

## Record Hyperliquid public responses

From `apps/api`, using this project's virtual environment:

```
.venv\Scripts\python.exe scripts\capture_hyperliquid_public.py
```

This asks the public Hyperliquid testnet and mainnet info endpoints for market data and saves the answers as test files. It does not send keys or account data. CI never runs it.

## Hyperliquid testnet secrets

These three values are for the Hyperliquid testnet only. The real values go in `apps/api/.env.local`. They never go in `.env.example` and they are never committed.

From `apps/api`, copy the example file:

```
copy .env.example .env.local
```

Then open `.env.local` and fill in:

- `HL_TESTNET_MASTER_ADDRESS`: the testnet master account address.
- `HL_TESTNET_AGENT_ADDRESS`: the testnet API wallet address that the master account approved.
- `HL_TESTNET_AGENT_PRIVATE_KEY`: the private key for that testnet API wallet.

Check that the key belongs to the approved address. From `apps/api`:

```
.venv\Scripts\python.exe scripts\verify_hyperliquid_agent.py
```

Run that from `apps/api` in PowerShell. You do not need to set PYTHONPATH. The script does not place orders. It prints the derived address, the approved address, and whether they match, then asks the public testnet info endpoint which API wallets the master account has approved. If the addresses do not match, the command ends with an error. CI never runs this script, and CI never has the private key.

## Record Hyperliquid testnet account responses

This reads only `HL_TESTNET_MASTER_ADDRESS` from the environment or from `.env.local`. It does not read the API wallet private key, it does not place orders, and it talks only to the testnet.

From `apps/api`:

```
.venv\Scripts\python.exe scripts\capture_hyperliquid_account.py
```

Unsanitized responses are written to `apps/api/captures_raw`. That folder is not committed and Cursor does not read it. Sanitized copies, with addresses and transaction hashes replaced, are written to `apps/api/tests/fixtures/hyperliquid/testnet_account`. CI never runs this script.

Show a short testnet account summary. This also reads only `HL_TESTNET_MASTER_ADDRESS`. It does not read the private key, it does not place orders, and it prints no address and no raw response.

From `apps/api`:

```
.venv\Scripts\python.exe scripts\show_testnet_account.py
```

You do not need to set PYTHONPATH. CI never runs this script.

You do not need `.env.local` to run the health check or the tests. The health check allows the browser at `http://localhost:3000`.
