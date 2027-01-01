# Local dev API for the connect form

This runbook is for the project owner. It starts a temporary API on this
computer so you can try the connect form and the account list. The API
talks only to Hyperliquid testnet. It keeps accounts in memory. Nothing is
saved to a database. When you stop the API, the accounts vanish.

Use Windows PowerShell. Do not paste tokens, keys, emails, user ids, or
anything from env files into chat.

WARNING: use a TESTNET agent key only. Never enter your main wallet key
or your recovery phrase. The key is kept only in this process memory.
After the test, turn the two web lines off.

## 1. Start the API

In Cursor, choose Terminal > New Terminal from the menu. Go to the API
folder, set the three variables for this terminal only, then start the
API:

    cd C:\Users\VGm\Projects\Pluri\Pluri\apps\api
    $env:PLURI_SUPABASE_ISSUER = "https://YOUR-PROJECT-REF.supabase.co/auth/v1"
    $env:PLURI_SUPABASE_JWKS_URL = "https://YOUR-PROJECT-REF.supabase.co/auth/v1/.well-known/jwks.json"
    $env:PLURI_DEV_COMPOSITION = "true"
    .\.venv\Scripts\python.exe scripts\run_dev_api.py

Replace YOUR-PROJECT-REF with your Supabase project ref. The script
refuses placeholder addresses. Leave this window open. You should see:

    DEV API (testnet only, in-memory, vanishes on stop)
    http://127.0.0.1:8000

## 2. Point the web app at the local API

By hand, open apps\web\.env.local with Notepad. Add these lines. The
existing PLURI_API_URL line stays as it is:

    NEXT_PUBLIC_PLURI_API_URL=http://localhost:8000
    NEXT_PUBLIC_CONNECT_FORM_ENABLED=true

Save the file. Then restart the web app. In Cursor, choose Terminal >
New Terminal from the menu, go to the web folder, and start it:

    cd C:\Users\VGm\Projects\Pluri\Pluri\apps\web
    npm.cmd run dev

## 3. Connect a testnet account

1. Open the web app in the browser.
2. Log in with both authenticators. Login must be within 5 minutes when
   you submit the form. If the page says a fresh login is needed, log in
   again with both authenticators.
3. Open Accounts.
4. Paste the TESTNET agent key and the master address. You may add a
   label. Submit.
5. The list should show Connecting. Wait a few seconds, then click
   Refresh. The list should show Active with days left.

## 4. What the messages mean

Connecting means the key was saved and is being checked.

Active means the testnet exchange accepted the agent key.

The days-left line is how long the agent key is still valid.

This key could not be accepted means the form or the API refused the
values. Check that you used a testnet agent key and a valid master
address.

A fresh login with the second authenticator is needed means you must
log in again with both authenticators. The connect step needs a login
from the last 5 minutes.

The connection could not be completed. Please try again. means the API
or the exchange was not ready. Wait and try again.

The account list could not be loaded. Please try again. means the list
request failed for a temporary reason. Click Refresh.

The account list could not be loaded. means the list reply was not in
the expected shape.

The API address is not set up. means the web app does not have a usable
API address. Check the NEXT_PUBLIC_PLURI_API_URL line.

No exchange accounts connected yet. means the list is empty.

## 5. Stop

In the API window, press Ctrl+C. The API stops. The in-memory accounts
and keys vanish. They are not written to disk.

## Testnet trading (only when told)

Do this only when you are told to. Add one extra switch in the same
API window, before you start the script:

    $env:PLURI_DEV_TRADING = "true"

You should then see one extra line:

    TESTNET TRADING ENABLED (real testnet orders, no real money)

That line means the local API will send real TESTNET orders. No real
money is used. Orders older than 60 seconds are expired and are not
sent. When you press Ctrl+C, the API stops and everything in memory
vanishes. The order ticket on the Terminal page is described in the
section below.

## Placing a testnet order from the browser (only when told)

Do this only when you are told to.

1. Start the API with PLURI_DEV_COMPOSITION and PLURI_DEV_TRADING set
   to true, plus the two Supabase lines from section 1.
2. In apps\web\.env.local set NEXT_PUBLIC_ORDER_TICKET_ENABLED=true.
   Also set the two connect lines from section 2.
3. Connect the testnet account first and wait until the list shows
   Active.
4. Open Terminal.
5. Fill the ticket, click Preview, then Place order, then confirm.
6. Watch the legs until they stop changing.
7. After the test, set NEXT_PUBLIC_ORDER_TICKET_ENABLED back to false
   and restart the web app.

## 6. After the test

Turn the two web lines off. In apps\web\.env.local, set
NEXT_PUBLIC_CONNECT_FORM_ENABLED to false, or remove the two
NEXT_PUBLIC lines. Leave PLURI_API_URL as it was. Restart the web app.

Do not leave the connect form on after the test.
