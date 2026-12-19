# Adapter gaps found by running the contract suite against the
# Hyperliquid trading adapter.
HYPERLIQUID_TRADING_XFAIL: dict[str, str] = {
    "test_auth_failure_does_not_reveal_secrets": (
        "harness gap: no auth-failure injection; adapter maps no exchange text "
        "to AuthFailed (VERIFY the real text)"
    ),
    "test_open_orders_fills_and_positions_are_complete": (
        "adapter gap: a GTC partial fill is reported as UNKNOWN filled_partial"
    ),
    "test_accounts_stay_isolated_under_concurrent_orders": (
        "adapter gap: one adapter instance is bound to the first account_ref, "
        "so a second account is refused"
    ),
    "test_one_account_trades_while_the_other_is_delayed": (
        "adapter gap: one adapter instance is bound to the first account_ref, "
        "so account B is refused after account A has used the adapter"
    ),
    "test_a_fault_for_one_account_does_not_affect_the_other": (
        "adapter gap: one adapter instance is bound to the first account_ref, "
        "so concurrent calls for two accounts cannot both proceed, and a fault "
        "cannot be limited to one session"
    ),
    "test_insufficient_margin_creates_nothing": (
        "adapter gap: place_order does not check margin or raise InsufficientMargin"
    ),
}
