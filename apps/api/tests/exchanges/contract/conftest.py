def pytest_configure(config) -> None:  # type: ignore[no-untyped-def]
    config.addinivalue_line(
        "markers",
        "needs_faults: contract test that needs a simulated fault injector",
    )
