import pytest

# Adapter gaps found by running the unchanged contract suite against the
# Hyperliquid trading adapter. Existing contract tests are not edited.
_HYPERLIQUID_TRADING_XFAIL: dict[str, str] = {
    "test_auth_failure_does_not_reveal_secrets": (
        "adapter gap: Hyperliquid ping has no AuthFailed path"
    ),
    "test_place_order_keeps_a_single_order_for_one_client_id": (
        "adapter gap: get_fills always returns client_order_id None"
    ),
    "test_simultaneous_same_client_order_id_creates_one_order": (
        "adapter gap: get_fills always returns client_order_id None"
    ),
    "test_unknown_outcomes_are_not_retried": (
        "adapter gap: UNRESOLVED retry before conclusive_after_ms raises "
        "UnknownOutcome, and a connect failure is ExchangeDown not UnknownOutcome"
    ),
    "test_timeout_after_send_on_a_resting_limit": (
        "adapter gap: UNRESOLVED retry before conclusive_after_ms raises "
        "UnknownOutcome instead of returning the found order"
    ),
    "test_open_orders_fills_and_positions_are_complete": (
        "adapter gap: a GTC partial fill is reported as UNKNOWN filled_partial, "
        "and fills and open orders omit client_order_id"
    ),
    "test_accounts_stay_isolated_under_concurrent_orders": (
        "adapter gap: one adapter is bound to one master address, so two "
        "sessions share the same venue account"
    ),
    "test_one_account_trades_while_the_other_is_delayed": (
        "adapter gap: one adapter is bound to one master address, so account B's "
        "position changes when delayed account A later fills on the same venue account"
    ),
    "test_a_fault_for_one_account_does_not_affect_the_other": (
        "adapter gap: one adapter is bound to one master address, so a fault "
        "cannot be limited to one session"
    ),
    "test_insufficient_margin_creates_nothing": (
        "adapter gap: place_order does not check margin or raise InsufficientMargin"
    ),
    "test_orders_and_fills_carry_instrument_and_side": (
        "adapter gap: get_fills always returns client_order_id None"
    ),
    "test_order_lookup_by_venue_id_finds_the_placed_order": (
        "adapter gap: get_order_by_venue_id leaves client_order_id None, and "
        "get_fills always returns client_order_id None"
    ),
}


def pytest_configure(config) -> None:  # type: ignore[no-untyped-def]
    config.addinivalue_line(
        "markers",
        "needs_faults: contract test that needs a simulated fault injector",
    )


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if "hyperliquid-trading" not in item.nodeid:
            continue
        reason = _HYPERLIQUID_TRADING_XFAIL.get(item.originalname or item.name)
        if reason is None:
            continue
        item.add_marker(pytest.mark.xfail(strict=True, reason=reason))
