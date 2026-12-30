"""Connect service tests. Memory store and fake key service. No network."""

from __future__ import annotations

import logging
import re
from uuid import uuid4

import pytest
from eth_account import Account
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from pluri_api.credentials.connect_service import (
    ConnectRejected,
    ConnectRequest,
    ConnectResult,
    ConnectService,
)
from pluri_api.credentials.context import context_for_record
from pluri_api.credentials.envelope import EnvelopeCipher, EnvelopeOpener
from pluri_api.credentials.fake_key_service import FakeFault, FakeKeyService, KeyServiceRole
from pluri_api.credentials.memory_store import InMemoryCredentialStore
from pluri_api.domain.enums import ExchangeEnvironment

_NOW = 1_000
_KEY_SHAPE = re.compile(r"(?:0x)?[0-9a-fA-F]{64}")
_ACCEPTED = "This key could not be accepted."
_PHRASE = "one two three four five six seven eight nine ten eleven twelve"


def _clock() -> int:
    return _NOW


def _fresh_key() -> tuple[str, str]:
    account = Account.create()
    key = "0x" + account.key.hex().removeprefix("0x")
    return key, account.address


def _payload(**overrides: object) -> dict[str, object]:
    agent_key, _agent_address = _fresh_key()
    _master_key, master_address = _fresh_key()
    values: dict[str, object] = {
        "exchange_code": "hyperliquid",
        "environment": "testnet",
        "master_address": master_address,
        "agent_private_key": agent_key,
        "label": "desk",
    }
    values.update(overrides)
    return values


def _service(
    store: InMemoryCredentialStore | None = None,
    key_service: FakeKeyService | None = None,
) -> tuple[ConnectService, InMemoryCredentialStore, EnvelopeOpener]:
    store = store if store is not None else InMemoryCredentialStore()
    if key_service is None:
        key_service = FakeKeyService()
    cipher = EnvelopeCipher(key_service.handle(KeyServiceRole.API))
    opener = EnvelopeOpener(key_service.handle(KeyServiceRole.WORKER))
    service = ConnectService(store, cipher, _clock, uuid4)
    return service, store, opener


async def _assert_nothing_stored(store: InMemoryCredentialStore, user_id: str) -> None:
    assert await store.list_metadata(user_id) == []


def _assert_key_hidden(blob: str, key: str) -> None:
    if key:
        assert key not in blob
    bare = key.removeprefix("0x")
    if len(bare) >= 16:
        assert bare not in blob


async def test_happy_path_pending_fingerprint_and_roundtrip() -> None:
    service, store, opener = _service()
    agent_key, _address = _fresh_key()
    _other, master = _fresh_key()
    request = ConnectRequest.model_validate(
        _payload(agent_private_key=agent_key, master_address=master)
    )
    result = await service.connect("user-1", request)
    assert isinstance(result, ConnectResult)
    assert result.status == "PENDING"
    assert len(result.fingerprint) == 8
    assert set(result.__dataclass_fields__) == {
        "account_id",
        "credential_id",
        "fingerprint",
        "status",
    }
    pending = await store.get_pending(result.credential_id)
    context = context_for_record(
        "user-1",
        result.account_id,
        "hyperliquid",
        ExchangeEnvironment.TESTNET,
        result.credential_id,
        pending.schema_version,
        pending.credential_version,
    )
    opened = opener.open_secret(pending.sealed, context)
    assert opened["agent_private_key"].get_secret_value() == agent_key
    assert pending.schema_name == "hyperliquid.agent.v1"
    assert pending.external_account_ref == master.lower()


@pytest.mark.parametrize(
    "overrides",
    [
        {"agent_private_key": _PHRASE},
        {"agent_private_key": "0x" + ("ab" * 16) + " " + ("cd" * 16)},
        {"agent_private_key": "ab" * 16},
        {"agent_private_key": "ab" * 40},
        {"agent_private_key": "zz" * 32},
        {"agent_private_key": ""},
        {"environment": "mainnet"},
        {"exchange_code": "binance"},
        {"master_address": "0x1234"},
        {"label": "x" * 41},
        {"label": "bad\nlabel"},
        {"label": "bad\x00label"},
    ],
)
async def test_invalid_requests_store_nothing(overrides: dict[str, object]) -> None:
    service, store, _opener = _service()
    payload = _payload(**overrides)
    with pytest.raises((ValidationError, ConnectRejected)):
        request = ConnectRequest.model_validate(payload)
        await service.connect("user-1", request)
    await _assert_nothing_stored(store, "user-1")


async def test_extra_unknown_field_stores_nothing() -> None:
    _service_obj, store, _opener = _service()
    payload = _payload()
    payload["unexpected"] = "nope"
    with pytest.raises(ValidationError):
        ConnectRequest.model_validate(payload)
    await _assert_nothing_stored(store, "user-1")


async def test_main_wallet_key_is_refused_and_stores_nothing() -> None:
    service, store, _opener = _service()
    agent_key, master = _fresh_key()
    request = ConnectRequest.model_validate(
        _payload(agent_private_key=agent_key, master_address=master)
    )
    with pytest.raises(ConnectRejected) as caught:
        await service.connect("user-1", request)
    assert caught.value.reason == "invalid_request"
    assert str(caught.value) == _ACCEPTED
    await _assert_nothing_stored(store, "user-1")


async def test_second_user_same_address_is_unavailable_with_same_sentence() -> None:
    service, _store, _opener = _service()
    agent_key, _address = _fresh_key()
    _other, master = _fresh_key()
    first = ConnectRequest.model_validate(
        _payload(agent_private_key=agent_key, master_address=master)
    )
    await service.connect("user-1", first)

    other_key, _other_address = _fresh_key()
    second = ConnectRequest.model_validate(
        _payload(agent_private_key=other_key, master_address=master)
    )
    with pytest.raises(ConnectRejected) as caught:
        await service.connect("user-2", second)
    assert caught.value.reason == "account_unavailable"
    assert str(caught.value) == _ACCEPTED

    wallet_key, wallet_address = _fresh_key()
    wallet_request = ConnectRequest.model_validate(
        _payload(agent_private_key=wallet_key, master_address=wallet_address)
    )
    with pytest.raises(ConnectRejected) as invalid:
        await service.connect("user-3", wallet_request)
    assert str(invalid.value) == str(caught.value)


@pytest.mark.parametrize("fault", [FakeFault.UNAVAILABLE, FakeFault.TIMEOUT])
async def test_key_service_fault_is_temporary_and_stores_no_pending(
    fault: FakeFault,
) -> None:
    key_service = FakeKeyService()
    service, store, _opener = _service(key_service=key_service)
    key_service.inject_fault(fault)
    request = ConnectRequest.model_validate(_payload())
    with pytest.raises(ConnectRejected) as caught:
        await service.connect("user-1", request)
    assert caught.value.reason == "temporarily_unavailable"
    rows = await store.list_metadata("user-1")
    assert all(row.credential_status != "PENDING" for row in rows)


async def test_pasted_key_never_appears_in_repr_str_errors_or_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    service, _store, _opener = _service()
    agent_key, _address = _fresh_key()
    _other, master = _fresh_key()
    request = ConnectRequest.model_validate(
        _payload(agent_private_key=agent_key, master_address=master)
    )
    result = await service.connect("user-1", request)
    blob = " ".join(
        [
            repr(request),
            str(request),
            repr(result),
            str(result),
            repr(service),
            str(service),
            caplog.text,
        ]
    )
    _assert_key_hidden(blob, agent_key)

    wallet_key, wallet_address = _fresh_key()
    wallet = ConnectRequest.model_validate(
        _payload(agent_private_key=wallet_key, master_address=wallet_address)
    )
    with pytest.raises(ConnectRejected) as caught:
        await service.connect("user-1", wallet)
    err_blob = f"{caught.value} {caught.value!r} {caplog.text}"
    _assert_key_hidden(err_blob, wallet_key)
    _assert_key_hidden(repr(wallet) + str(wallet), wallet_key)


@given(st.text(max_size=80))
def test_hypothesis_key_accepted_only_for_exact_shape(raw: str) -> None:
    _master_key, master = _fresh_key()
    payload = {
        "exchange_code": "hyperliquid",
        "environment": "testnet",
        "master_address": master,
        "agent_private_key": raw,
    }
    matches = _KEY_SHAPE.fullmatch(raw) is not None and not any(
        ch.isspace() for ch in raw
    )
    if matches:
        request = ConnectRequest.model_validate(payload)
        assert request.agent_private_key.get_secret_value() == raw
        _assert_key_hidden(repr(request) + str(request), raw)
    else:
        with pytest.raises(ValidationError):
            ConnectRequest.model_validate(payload)
