from collections.abc import Callable

from pluri_api.exchanges.base import ExchangeAdapter

AdapterFactory = Callable[[], ExchangeAdapter]

_factories: dict[str, AdapterFactory] = {}


def register_adapter(exchange_code: str, factory: AdapterFactory) -> None:
    """Register the factory for one venue code. The same code cannot be registered twice."""
    if exchange_code in _factories:
        raise ValueError(f"exchange already registered: {exchange_code}")
    _factories[exchange_code] = factory


def get_adapter(exchange_code: str) -> ExchangeAdapter:
    """Build a new adapter for a registered venue code."""
    try:
        factory = _factories[exchange_code]
    except KeyError:
        raise ValueError(f"unknown exchange: {exchange_code}") from None
    return factory()


def list_exchanges() -> list[str]:
    """Venue codes that have a registered factory, in sorted order. Starts empty."""
    return sorted(_factories)
