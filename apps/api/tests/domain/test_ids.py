import hashlib
import re
from uuid import UUID, uuid4

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from pluri_api.domain.ids import derive_client_order_id

_CLIENT_ID = re.compile(r"^[0-9a-f]{32}$")
_UUIDS = st.uuids()
_ATTEMPTS = st.integers(min_value=0, max_value=10_000)


def test_client_order_id_is_deterministic_and_matches_sha256() -> None:
    request_id = UUID("11111111-1111-1111-1111-111111111111")
    leg_id = UUID("22222222-2222-2222-2222-222222222222")
    payload = f"{request_id.hex}:{leg_id.hex}:0".encode()
    expected = hashlib.sha256(payload).hexdigest()[:32]
    assert derive_client_order_id(request_id, leg_id) == expected
    assert derive_client_order_id(request_id, leg_id, 0) == expected
    assert len(expected) == 32


def test_different_inputs_produce_different_ids() -> None:
    ids = set()
    request_ids = [uuid4() for _ in range(5)]
    leg_ids = [uuid4() for _ in range(5)]
    for request_id in request_ids:
        for leg_id in leg_ids:
            for attempt in range(3):
                ids.add(derive_client_order_id(request_id, leg_id, attempt))
    assert len(ids) == 5 * 5 * 3


def test_attempt_changes_the_id() -> None:
    request_id = uuid4()
    leg_id = uuid4()
    assert derive_client_order_id(request_id, leg_id, 0) != derive_client_order_id(
        request_id, leg_id, 1
    )


def test_attempt_must_be_a_non_negative_integer() -> None:
    request_id = uuid4()
    leg_id = uuid4()
    with pytest.raises(TypeError):
        derive_client_order_id(request_id, leg_id, True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        derive_client_order_id(request_id, leg_id, -1)


@given(request_id=_UUIDS, leg_id=_UUIDS, attempt=_ATTEMPTS)
@settings(max_examples=200, deadline=None)
def test_derived_id_is_always_32_lowercase_hex(
    request_id: UUID, leg_id: UUID, attempt: int
) -> None:
    assert _CLIENT_ID.fullmatch(derive_client_order_id(request_id, leg_id, attempt))


@given(request_id=_UUIDS, leg_id=_UUIDS, attempt=_ATTEMPTS)
@settings(max_examples=200, deadline=None)
def test_same_inputs_give_the_same_id(request_id: UUID, leg_id: UUID, attempt: int) -> None:
    first = derive_client_order_id(request_id, leg_id, attempt)
    second = derive_client_order_id(request_id, leg_id, attempt)
    assert first == second


@given(
    request_id=_UUIDS,
    leg_id=_UUIDS,
    first_attempt=_ATTEMPTS,
    second_attempt=_ATTEMPTS,
)
@settings(max_examples=200, deadline=None)
def test_different_attempts_give_different_ids(
    request_id: UUID,
    leg_id: UUID,
    first_attempt: int,
    second_attempt: int,
) -> None:
    assume(first_attempt != second_attempt)
    assert derive_client_order_id(request_id, leg_id, first_attempt) != derive_client_order_id(
        request_id, leg_id, second_attempt
    )


@given(request_id=_UUIDS, first_leg=_UUIDS, second_leg=_UUIDS, attempt=_ATTEMPTS)
@settings(max_examples=200, deadline=None)
def test_different_legs_give_different_ids(
    request_id: UUID,
    first_leg: UUID,
    second_leg: UUID,
    attempt: int,
) -> None:
    assume(first_leg != second_leg)
    assert derive_client_order_id(request_id, first_leg, attempt) != derive_client_order_id(
        request_id, second_leg, attempt
    )
