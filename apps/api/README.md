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
.venv\Scripts\python.exe -m pip install fastapi uvicorn pydantic-settings httpx pytest pytest-asyncio ruff hypothesis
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

## Settings

`.env.example` lists setting names only. Secrets are never committed. You do not need a `.env` file to run the health check. The browser is allowed to call this API from `http://localhost:3000` unless you change `CORS_ORIGINS`.
