import hashlib
from uuid import UUID, uuid4

import pytest

from pluri_api.domain.ids import derive_client_order_id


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
