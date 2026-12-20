# KMS check (throwaway key)

This runbook is for the project owner. The script talks to AWS KMS only
when you pass `--send` and type the confirmation. It uses a throwaway
KMS key. It never uses a production key.

Do not paste the key ARN, AWS messages, or anything from `.env.local`.
Do not send screenshots of the terminal.

## Before you start

1. Create a throwaway KMS key in `eu-central-1`. Do not use the later
   production key.
2. Give the API role generate-only rights, the worker role decrypt-only
   rights, and the rotation role re-encrypt rights. VERIFY the exact
   IAM actions against the official AWS KMS docs.
3. Put the throwaway key ARN in the environment variable
   `KMS_CHECK_KEY_ARN`. Do not pass the ARN on the command line.
4. Install the optional AWS extra in `apps/api` if boto3 is not already
   present: `.\.venv\Scripts\python.exe -m pip install ".[aws]"`.
5. Use the project virtualenv Python.
6. Run the dry run first. The dry run makes no AWS call.

## Commands

From `apps/api`:

Dry run:

```
.\.venv\Scripts\python.exe scripts\kms_check.py --role api
```

API role, after typing `YES CHECK KMS WITH A THROWAWAY KEY`:

```
.\.venv\Scripts\python.exe scripts\kms_check.py --send --role api
```

Worker role, after the API step has written the temp check file:

```
.\.venv\Scripts\python.exe scripts\kms_check.py --send --role worker
```

Rotation role:

```
.\.venv\Scripts\python.exe scripts\kms_check.py --send --role rotation
```

## What the output means

Each line is a step name and `OK`, `PASS`, or `FAIL` with a short
reason code. The script prints no ARN, key, id, context, or AWS
message.

- API `generate` and `seal-dummy` should be `OK`.
- API `api-decrypt-denied` should be `PASS`. That means the API role
  was refused decrypt.
- Worker `unwrap` should be `OK`.
- Worker `worker-generate-denied` should be `PASS`. That means the
  worker role was refused generate.

If a line is `FAIL`, stop. Do not retry unless asked.

Placeholder only: the throwaway key looks like `<key-arn>`. Never put
a real ARN in chat or in this file.
