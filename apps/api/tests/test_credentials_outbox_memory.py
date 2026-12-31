"""In-memory outbox store contract. Always runs."""

import pytest
from tests.credentials.outbox_contract import SHARED_CHECKS

from pluri_api.credentials.memory_outbox import InMemoryOutboxStore


@pytest.mark.parametrize("check", SHARED_CHECKS, ids=lambda item: item.__name__)
async def test_memory_outbox_contract(check) -> None:
    await check(InMemoryOutboxStore())
