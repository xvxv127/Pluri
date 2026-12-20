"""Open one AdapterSession from stored credentials. Decrypt only inside open().

The public API never uses this module. Nothing here is wired into the app.
C5, the connect endpoint, must seal hyperliquid.agent.v1 with exactly one
field named agent_private_key. The master address stays account metadata.
C5 must also seal through context_for_record so UUID string forms match.

open() order after the store load, match checks, and expiry check:
build or reuse the runtime, build the context, unwrap and decrypt, map
the secrets, build the AdapterSession, then yield.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from typing import Protocol
from uuid import UUID

import httpx
from pydantic import SecretStr

from pluri_api.credentials.context import context_for_record
from pluri_api.credentials.envelope import EnvelopeOpener
from pluri_api.credentials.errors import (
    CredentialError,
    InvalidSecretShape,
    SessionUnavailable,
)
from pluri_api.credentials.store import CredentialWorkerStore, StoredCredentialForSession
from pluri_api.credentials.store_errors import (
    AmbiguousActiveCredential,
    CredentialUnavailable,
)
from pluri_api.domain.enums import ExchangeEnvironment
from pluri_api.exchanges.hyperliquid.adapter import AGENT_SECRET_NAME, HyperliquidAdapter
from pluri_api.exchanges.hyperliquid.clock import ClockSkewGuard, probe_exchange_clock
from pluri_api.exchanges.hyperliquid.exchange_client import HyperliquidExchangeClient
from pluri_api.exchanges.hyperliquid.info_client import (
    HyperliquidInfoClient,
    HyperliquidNetwork,
)
from pluri_api.exchanges.hyperliquid.nonce import NonceManager
from pluri_api.exchanges.session import AdapterSession

logger = logging.getLogger(__name__)

SchemaMapper = Callable[[dict[str, SecretStr]], dict[str, SecretStr]]
HYPERLIQUID_AGENT_SCHEMA = "hyperliquid.agent.v1"
_TESTNET_ONLY = frozenset({ExchangeEnvironment.TESTNET})


def map_hyperliquid_agent_v1(opened: dict[str, SecretStr]) -> dict[str, SecretStr]:
    """Map the sealed Hyperliquid blob to the adapter secret name.

    C5 must seal this schema with exactly one field, agent_private_key.
    """
    if set(opened) != {"agent_private_key"}:
        raise InvalidSecretShape()
    secret = opened["agent_private_key"]
    if not isinstance(secret, SecretStr):
        raise InvalidSecretShape()
    return {AGENT_SECRET_NAME: secret}


DEFAULT_SCHEMA_MAPPINGS: dict[str, SchemaMapper] = {
    HYPERLIQUID_AGENT_SCHEMA: map_hyperliquid_agent_v1,
}


class AdapterRuntime(Protocol):
    """One trading runtime for one account. Holds no secret."""

    adapter: object

    async def aclose(self) -> None: ...


class RuntimeFactory(Protocol):
    async def build(
        self,
        exchange_code: str,
        environment: ExchangeEnvironment,
        external_account_ref: str,
    ) -> AdapterRuntime: ...


class HyperliquidRuntime:
    """TESTNET Hyperliquid runtime. The adapter, exchange client, and HTTP client."""

    def __init__(
        self,
        adapter: HyperliquidAdapter,
        exchange_client: HyperliquidExchangeClient,
        http: httpx.AsyncClient,
    ) -> None:
        self.adapter = adapter
        self._exchange_client = exchange_client
        self._http = http
        self._closed = False

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self.adapter.aclose()
        await self._exchange_client.aclose()
        await self._http.aclose()

    def __repr__(self) -> str:
        return "HyperliquidRuntime()"

    def __str__(self) -> str:
        return "HyperliquidRuntime()"


class HyperliquidRuntimeFactory:
    """Build a TESTNET Hyperliquid runtime. Construction sends no request."""

    def __init__(
        self,
        *,
        info_transport: httpx.AsyncBaseTransport | None = None,
        exchange_transport: httpx.AsyncBaseTransport | None = None,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        self._info_transport = info_transport
        self._exchange_transport = exchange_transport
        self._clock_ms = clock_ms if clock_ms is not None else _now_ms

    async def build(
        self,
        exchange_code: str,
        environment: ExchangeEnvironment,
        external_account_ref: str,
    ) -> HyperliquidRuntime:
        if exchange_code != "hyperliquid" or environment is not ExchangeEnvironment.TESTNET:
            raise CredentialUnavailable()
        clock = self._clock_ms
        http = httpx.AsyncClient(
            timeout=10.0,
            follow_redirects=False,
            transport=self._info_transport,
        )
        info = HyperliquidInfoClient(HyperliquidNetwork.TESTNET, http)
        exchange = HyperliquidExchangeClient(
            HyperliquidNetwork.TESTNET, transport=self._exchange_transport
        )
        try:

            async def probe() -> object:
                return await probe_exchange_clock(http, clock, HyperliquidNetwork.TESTNET)

            guard = ClockSkewGuard(probe, clock)
            adapter = HyperliquidAdapter(
                HyperliquidNetwork.TESTNET,
                external_account_ref,
                info,
                exchange_client=exchange,
                nonce_manager=NonceManager(clock=clock),
                skew_guard=guard,
                ms_clock=clock,
            )
            return HyperliquidRuntime(adapter, exchange, http)
        except BaseException:
            await exchange.aclose()
            await http.aclose()
            raise

    def __repr__(self) -> str:
        return "HyperliquidRuntimeFactory()"

    def __str__(self) -> str:
        return "HyperliquidRuntimeFactory()"


def _now_ms() -> int:
    return int(time.time() * 1000)


class CredentialSessionProvider:
    """LegSessionProvider and LookupSessionProvider. Decrypts only inside open()."""

    def __init__(
        self,
        store: CredentialWorkerStore,
        opener: EnvelopeOpener,
        runtime_factory: RuntimeFactory,
        clock_ms: Callable[[], int],
        allowed_environments: frozenset[ExchangeEnvironment] = _TESTNET_ONLY,
        schema_mappings: Mapping[str, SchemaMapper] | None = None,
    ) -> None:
        self._store = store
        self._opener = opener
        self._runtime_factory = runtime_factory
        self._clock_ms = clock_ms
        self._allowed_environments = allowed_environments
        if schema_mappings is None:
            self._schema_mappings = dict(DEFAULT_SCHEMA_MAPPINGS)
        else:
            self._schema_mappings = dict(schema_mappings)
        self._runtimes: dict[UUID, AdapterRuntime] = {}
        self._build_locks: dict[UUID, asyncio.Lock] = {}
        self._locks_guard = asyncio.Lock()
        self._closed = False

    @asynccontextmanager
    async def open(
        self, user_id: str, account_ref: str, exchange_code: str
    ) -> AsyncIterator[tuple[object, AdapterSession]]:
        if self._closed:
            raise SessionUnavailable()
        # K1 will check the global and per-user pause flags here, before step 1.
        session: AdapterSession | None = None
        opened: dict[str, SecretStr] | None = None
        mapped: dict[str, SecretStr] | None = None
        yielded = False
        try:
            now = self._clock_ms()
            stored = await self._store.open_for_session(
                user_id,
                account_ref,
                exchange_code,
                now,
                self._allowed_environments,
            )
            self._assert_stored_matches(stored, user_id, account_ref, exchange_code)
            expires = stored.agent_valid_until_ms
            if expires is not None and expires <= now:
                raise CredentialUnavailable()
            runtime = await self._runtime_for(stored)
            context = context_for_record(
                stored.user_id,
                stored.account_id,
                stored.exchange_code,
                stored.environment,
                stored.record_id,
                stored.schema_version,
                stored.credential_version,
            )
            opened = self._opener.open_secret(stored.sealed, context)
            mapped = self._map_secrets(stored.schema_name, opened)
            session = AdapterSession(
                account_ref=account_ref,
                exchange_code=exchange_code,
                environment=stored.environment,
                secrets=mapped,
            )
            yielded = True
            yield runtime.adapter, session
        except asyncio.CancelledError:
            raise
        except AmbiguousActiveCredential:
            logger.warning("%s", AmbiguousActiveCredential.__name__)
            raise
        except CredentialError:
            raise
        except Exception:
            if yielded:
                raise
            raise SessionUnavailable() from None
        finally:
            session = None
            opened = None
            mapped = None
            del session
            del opened
            del mapped

    async def aclose(self) -> None:
        self._closed = True
        runtimes = list(self._runtimes.values())
        self._runtimes.clear()
        self._build_locks.clear()
        for runtime in runtimes:
            await runtime.aclose()

    def __repr__(self) -> str:
        return "CredentialSessionProvider()"

    def __str__(self) -> str:
        return "CredentialSessionProvider()"

    def _assert_stored_matches(
        self,
        stored: StoredCredentialForSession,
        user_id: str,
        account_ref: str,
        exchange_code: str,
    ) -> None:
        if (
            stored.user_id != user_id
            or stored.account_ref != account_ref
            or stored.exchange_code != exchange_code
        ):
            raise CredentialUnavailable()

    def _map_secrets(
        self, schema_name: str, opened: dict[str, SecretStr]
    ) -> dict[str, SecretStr]:
        mapper = self._schema_mappings.get(schema_name)
        if mapper is None:
            raise InvalidSecretShape()
        return mapper(opened)

    async def _runtime_for(self, stored: StoredCredentialForSession) -> AdapterRuntime:
        async with self._locks_guard:
            lock = self._build_locks.get(stored.account_id)
            if lock is None:
                lock = asyncio.Lock()
                self._build_locks[stored.account_id] = lock
        async with lock:
            runtime = self._runtimes.get(stored.account_id)
            if runtime is None:
                runtime = await self._runtime_factory.build(
                    stored.exchange_code,
                    stored.environment,
                    stored.external_account_ref,
                )
                self._runtimes[stored.account_id] = runtime
            return runtime
