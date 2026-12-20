"""In-memory credential store contract. Always runs."""

import pytest
from tests.credentials.store_contract import MEMORY_CHECKS

from pluri_api.credentials.memory_store import InMemoryCredentialStore


@pytest.mark.parametrize("check", MEMORY_CHECKS, ids=lambda item: item.__name__)
async def test_memory_store_contract(check) -> None:
    await check(InMemoryCredentialStore())
