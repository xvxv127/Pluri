# Local API session check

This page is a temporary developer check. Delete `/api-check` and this
runbook before launch.

These steps are for the project owner. Use Windows PowerShell. Do not paste
tokens, keys, emails, user ids, or anything from `.env` or `.env.local` into
chat.

`uvicorn` is already a dependency of `apps/api`. Start the API with the
project virtual environment. Do not install a new package.

Replace `<project-ref>` with your Supabase project ref.

## 1. Start the API

Open a terminal, go to the API folder, set the two variables for **this
terminal only**, then start the API on port 8000:

```
cd apps\api
$env:PLURI_SUPABASE_ISSUER = "https://<project-ref>.supabase.co/auth/v1"
$env:PLURI_SUPABASE_JWKS_URL = "https://<project-ref>.supabase.co/auth/v1/.well-known/jwks.json"
.\.venv\Scripts\python.exe -m uvicorn --app-dir src pluri_api.main:app --port 8000
```

The --app-dir src part makes Python load the code from the src folder; without it an older installed copy can be loaded and /v1/session answers 404.

Leave this window open.

## 2. Point the web app at the local API

By hand, add this line to `apps/web/.env.local` (do not commit that file):

```
PLURI_API_URL=http://localhost:8000
```

Then restart the web app from `apps/web`:

```
npm.cmd run dev
```

## 3. Happy path

1. Log in with both authenticators.
2. Open `/api-check`.
3. Expect: **API accepted your login (aal2).**
4. The page should also say **Temporary developer check, will be removed**.
5. The page must not show a token, URL, user id, or email.

## 4. Negative test

1. Sign out.
2. Log in with the password only. Do not enter an authenticator code.
3. Try to open `/api-check`.
4. Expect to be sent to the code page first. You should not see the API
   check result until both authenticators are done.

## 5. Before launch

Delete the temporary `/api-check` page. It must not ship.
