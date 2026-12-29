"""Test process defaults. Values are set here; no .env file is read."""

from __future__ import annotations

import os

os.environ.setdefault(
    "PLURI_SUPABASE_ISSUER",
    "https://example.supabase.co/auth/v1",
)
os.environ.setdefault(
    "PLURI_SUPABASE_JWKS_URL",
    "https://example.supabase.co/auth/v1/.well-known/jwks.json",
)
