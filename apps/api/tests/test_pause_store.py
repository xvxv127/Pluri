"""Memory pause store contract. No network."""

from tests.pause.store_contract import run_pause_store_contract

from pluri_api.pause_store import MemoryPauseStore


async def test_memory_pause_store_contract() -> None:
    store = MemoryPauseStore()

    def drop_global() -> None:
        store.drop_global_for_test()

    await run_pause_store_contract(store, drop_global)
