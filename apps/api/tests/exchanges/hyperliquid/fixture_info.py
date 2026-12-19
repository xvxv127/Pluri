"""Fake Hyperliquid info client. It serves committed fixtures and never uses the network."""

import json
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2] / "fixtures" / "hyperliquid"


def load_json(relative: str) -> object:
    return json.loads((_ROOT / relative).read_text(encoding="utf-8"))


class FixtureInfo:
    """Info double. Pages and failures are test controls, not venue behavior."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.meta = load_json("testnet/meta.json")
        self.abstraction: object = load_json("testnet_account/userAbstraction.json")
        self.spot = load_json("testnet_account/spotClearinghouseState.json")
        self.clearinghouse = load_json("testnet_account/clearinghouseState.json")
        self.open_orders = load_json("testnet_account/frontendOpenOrders.json")
        self.fills = load_json("testnet_account/userFillsByTime.json")
        self.funding = load_json("testnet_account/userFunding.json")
        self.mids = load_json("testnet/all_mids.json")
        self.order_status = {
            "67322170136": load_json("testnet_account/orderStatus_open_oid.json"),
            "67322215478": load_json("testnet_account/orderStatus_filled_1.json"),
            "67322194505": load_json("testnet_account/orderStatus_filled_2.json"),
            "67322159675": load_json("testnet_account/orderStatus_canceled_oid.json"),
            "67322206846": load_json("testnet_account/orderStatus_rejected_oid.json"),
        }
        self.unknown_order = load_json("testnet_account/orderStatus_unknown_oid.json")
        self.extra_agents = load_json("testnet_account/extraAgents.json")
        self.fill_pages: list[object] | None = None
        self.funding_pages: list[object] | None = None
        self.fail_after: dict[str, int] = {}
        self.fail_error: Exception | None = None
        self._fill_page = 0
        self._funding_page = 0

    async def post_info(self, request_type: str, **params: object) -> object:
        self.calls.append((request_type, params))
        seen = sum(1 for name, _values in self.calls if name == request_type)
        limit = self.fail_after.get(request_type)
        if limit is not None and seen > limit:
            if self.fail_error is not None:
                raise self.fail_error
            raise RuntimeError("fixture info page failed")
        if request_type == "meta":
            return self.meta
        if request_type == "allMids":
            return self.mids
        if request_type == "userAbstraction":
            return self.abstraction
        if request_type == "spotClearinghouseState":
            return self.spot
        if request_type == "clearinghouseState":
            return self.clearinghouse
        if request_type == "frontendOpenOrders":
            return self.open_orders
        if request_type == "orderStatus":
            return self.order_status.get(str(params.get("oid")), self.unknown_order)
        if request_type == "extraAgents":
            return self.extra_agents
        if request_type == "userFillsByTime":
            return self._page(self.fill_pages, self.fills, "_fill_page")
        if request_type == "userFunding":
            return self._page(self.funding_pages, self.funding, "_funding_page")
        raise AssertionError(request_type)

    def _page(self, pages: list[object] | None, default: object, counter: str) -> object:
        if pages is None:
            return default
        index = getattr(self, counter)
        setattr(self, counter, index + 1)
        if index >= len(pages):
            return pages[-1]
        return pages[index]
