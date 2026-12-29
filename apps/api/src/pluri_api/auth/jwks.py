"""Download and cache JWKS public keys. Fail closed. Never log keys or URLs."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable

import httpx

from pluri_api.auth.keys import JwkSet

Clock = Callable[[], int]
Transport = httpx.BaseTransport | None

_CACHE_TTL_S = 600
_STALE_TTL_S = 3600
_UNKNOWN_KID_REFRESH_S = 60
_FAILURE_BACKOFF_S = 30
_TIMEOUT_S = 2.0
_UNAVAILABLE = "jwks unavailable"


class JwksSource:
    """In-memory JWKS cache with a short timeout and fail-closed refresh."""

    def __init__(
        self,
        jwks_url: str,
        *,
        clock: Clock,
        transport: Transport = None,
    ) -> None:
        self._jwks_url = jwks_url
        self._clock = clock
        self._transport = transport
        self._lock = threading.Lock()
        self._keys: JwkSet | None = None
        self._fetched_at_s: int | None = None
        self._last_unknown_refresh_s: int | None = None
        self._last_failed_download_s: int | None = None

    def keys_for(self, kid: str | None = None) -> JwkSet:
        with self._lock:
            now_s = self._clock()
            self._refresh_if_needed(now_s, kid)
            if self._keys is None or self._fetched_at_s is None:
                raise RuntimeError(_UNAVAILABLE)
            if now_s - self._fetched_at_s >= _STALE_TTL_S:
                raise RuntimeError(_UNAVAILABLE)
            return self._keys

    def _refresh_if_needed(self, now_s: int, kid: str | None) -> None:
        if self._in_failure_backoff(now_s):
            return
        cache_age = None if self._fetched_at_s is None else now_s - self._fetched_at_s
        stale_ttl = cache_age is None or cache_age >= _CACHE_TTL_S
        unknown_kid = (
            kid is not None
            and self._keys is not None
            and self._keys.get(kid) is None
        )
        if stale_ttl:
            self._try_download(now_s)
            return
        if unknown_kid and self._unknown_refresh_allowed(now_s):
            self._last_unknown_refresh_s = now_s
            self._try_download(now_s)

    def _in_failure_backoff(self, now_s: int) -> bool:
        last = self._last_failed_download_s
        return last is not None and now_s - last < _FAILURE_BACKOFF_S

    def _unknown_refresh_allowed(self, now_s: int) -> bool:
        last = self._last_unknown_refresh_s
        return last is None or now_s - last >= _UNKNOWN_KID_REFRESH_S

    def _try_download(self, now_s: int) -> None:
        try:
            downloaded = self._download()
        except Exception:
            self._last_failed_download_s = now_s
            if self._can_use_stale(now_s):
                return
            self._keys = None
            self._fetched_at_s = None
            return
        self._keys = downloaded
        self._fetched_at_s = now_s
        self._last_failed_download_s = None

    def _can_use_stale(self, now_s: int) -> bool:
        if self._keys is None or self._fetched_at_s is None:
            return False
        return now_s - self._fetched_at_s < _STALE_TTL_S

    def _download(self) -> JwkSet:
        timeout = httpx.Timeout(_TIMEOUT_S)
        with httpx.Client(timeout=timeout, transport=self._transport) as client:
            response = client.get(self._jwks_url)
        if response.status_code != 200:
            raise RuntimeError(_UNAVAILABLE)
        try:
            payload = json.loads(response.content.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            raise RuntimeError(_UNAVAILABLE) from None
        try:
            parsed = JwkSet.from_json_for_cache(payload)
        except ValueError:
            raise RuntimeError(_UNAVAILABLE) from None
        if parsed.is_empty():
            raise RuntimeError(_UNAVAILABLE)
        return parsed
