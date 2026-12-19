"""Simulated Hyperliquid venue for offline tests. No network and no private key.

SIMULATED = True. Every reply this module returns is a stand-in built by
editing recorded fixtures. These are not recorded exchange replies and must
never be treated as live venue data.

The venue does not store, log, or echo a private key. Signatures are accepted
and then discarded.

SIMULATED cancel-by-oid accepts {"type":"cancel","cancels":[{"a":..,"o":..}]}
and returns one status per order. Faults for that action: cancel_one_fails,
wrong_count, drop_reply, and fail_connect, including fail_connect after N sends.

SIMULATED auth and margin rejections use texts copied from the live testnet
run of 2026-12-19. They are stand-ins, not recorded exchange replies.

SIMULATED activeAssetData uses the key names observed live on testnet on
2026-12-19. Distinctive list and mark numbers exist only so tests can prove
those values are never printed. They are not live venue data. Default leverage
is cross 20, as observed live.
"""

from __future__ import annotations

import asyncio
import copy
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from pluri_api.domain.errors import (
    AuthFailed,
    ExchangeDown,
    ExchangeRejected,
    RateLimited,
    UnknownOutcome,
    ValidationFailed,
)
from pluri_api.exchanges.hyperliquid.exchange_responses import safe_exchange_text
from pluri_api.exchanges.hyperliquid.instruments import format_wire_decimal, parse_universe

SIMULATED = True

_ROOT = Path(__file__).resolve().parents[2] / "fixtures" / "hyperliquid"
_TIMEOUT_MESSAGE = "hyperliquid exchange outcome is unknown"
_CONNECT_MESSAGE = "hyperliquid exchange is unavailable"
_RATE_MESSAGE = "hyperliquid exchange rate limit was hit"
# VERIFY: no recorded IOC no-match reply exists. This text is a simulated stand-in.
_IOC_NO_MATCH = "Order could not immediately match against any resting orders. asset={asset}"
# VERIFY: no recorded reduce-only rejection text exists. This text is a simulated stand-in.
_REDUCE_ONLY = "Reduce only order would increase position. asset={asset}"
# VERIFY: no recorded nonce-rejection text exists. This text is a simulated stand-in.
_NONCE = "Invalid nonce"
# VERIFY: no recorded filled exchange-action reply exists. The filled status is
# built to the parser's required fields, not copied from a recorded action reply.
_TOP_LEVEL_REJECT = "Order was rejected"
# Texts from the live testnet run of 2026-12-19. SIMULATED stand-ins.
_AUTH_FAIL_ADDRESS = "0x" + ("11" * 20)
_AUTH_FAIL = f"User or API Wallet {_AUTH_FAIL_ADDRESS} does not exist."
_MARGIN = "Insufficient margin to place order. asset={asset}"
_MARGIN_MULT = Decimal("40")
# SIMULATED activeAssetData. Key names observed live on testnet 2026-12-19.
# Distinctive maxTradeSzs, availableToTrade and markPx values are stand-ins.
_ACTIVE_TRADE_SIZES = ["87654321", "87654322"]
_ACTIVE_AVAILABLE = ["76543210", "76543211"]
_ACTIVE_MARK = "65432109"
_SIM_LEVERAGE = {"type": "cross", "value": 20}
# VERIFY: the live updateLeverage rejection text is unknown. This is a placeholder.
_LEVERAGE_ABOVE_MAX = "SIMULATED leverage is above the coin maximum. VERIFY"
_TWO_DAYS_MS = 2 * 86_400_000
_ONE_DAY_MS = 86_400_000
_NONCE_SET = 100


def load_json(relative: str) -> object:
    return json.loads((_ROOT / relative).read_text(encoding="utf-8"))


def _clone(value: object) -> object:
    return copy.deepcopy(value)


Clock = Callable[[], int]


@dataclass
class SimOrder:
    """One simulated order. Sizes and prices are Decimal."""

    oid: int
    cloid: str | None
    coin: str
    asset: int
    side: str
    size: Decimal
    remaining: Decimal
    price: Decimal
    tif: str
    reduce_only: bool
    status: str
    timestamp: int


@dataclass
class SimFill:
    """One simulated fill."""

    coin: str
    px: Decimal
    sz: Decimal
    side: str
    time: int
    oid: int
    tid: int
    start_position: Decimal
    direction: str
    cloid: str | None = None


@dataclass
class FaultRecord:
    """What one fault did. Tests assert that the named fault fired."""

    kind: str
    processed: bool
    detail: str = ""


@dataclass
class _Fault:
    kind: str
    remaining: int = 1
    fraction: Decimal | None = None
    request_type: str | None = None
    after: int | None = None


@dataclass
class SimVenue:
    """Info and exchange stand-in. One clock, deterministic, no network.

    Client ids are not deduplicated. Sending the same cloid twice creates two
    orders. The adapter must never cause that.
    """

    clock: Clock
    agent_address: str = "0x" + "22" * 20
    equity: Decimal = Decimal("100000")
    available_size: Decimal | None = None
    faults_fired: list[FaultRecord] = field(default_factory=list)
    orders: dict[int, SimOrder] = field(default_factory=dict)
    fills: list[SimFill] = field(default_factory=list)
    action_calls: int = 0
    processed_actions: int = 0
    received_actions: list[object] = field(default_factory=list)
    info_calls: list[str] = field(default_factory=list)
    delay_started: asyncio.Event = field(default_factory=asyncio.Event)
    delay_release: asyncio.Event = field(default_factory=asyncio.Event)
    _meta: object = field(default_factory=lambda: load_json("testnet/meta.json"))
    _mids: dict[str, str] = field(default_factory=dict)
    _abstraction: object = field(
        default_factory=lambda: load_json("testnet_account/userAbstraction.json")
    )
    _agents_template: object = field(
        default_factory=lambda: load_json("testnet_account/extraAgents.json")
    )
    _spot_template: object = field(
        default_factory=lambda: load_json("testnet_account/spotClearinghouseState.json")
    )
    _perp_template: object = field(
        default_factory=lambda: load_json("testnet_account/clearinghouseState.json")
    )
    _open_template: object = field(
        default_factory=lambda: load_json("testnet_account/frontendOpenOrders.json")
    )
    _fill_template: object = field(
        default_factory=lambda: load_json("testnet_account/userFillsByTime.json")
    )
    _status_open: object = field(
        default_factory=lambda: load_json("exchange_replies/A_orderStatus_cloid.json")
    )
    _status_filled: object = field(
        default_factory=lambda: load_json("testnet_account/orderStatus_filled_1.json")
    )
    _status_canceled: object = field(
        default_factory=lambda: load_json("testnet_account/orderStatus_canceled_oid.json")
    )
    _unknown: object = field(
        default_factory=lambda: load_json("testnet_account/orderStatus_unknown_oid.json")
    )
    _place_resting: object = field(
        default_factory=lambda: load_json("exchange_replies/A_place.json")
    )
    _place_error: object = field(default_factory=lambda: load_json("exchange_replies/B_place.json"))
    _alo_error: object = field(default_factory=lambda: load_json("exchange_replies/C_place.json"))
    _cancel_ok: object = field(
        default_factory=lambda: load_json("exchange_replies/A_cancel_cloid.json")
    )
    _cancel_err: object = field(
        default_factory=lambda: load_json("exchange_replies/A_cancel_cloid_again.json")
    )
    _expired: object = field(default_factory=lambda: load_json("expiry_replies/A_stale.json"))
    _coins: dict[int, str] = field(default_factory=dict)
    _positions: dict[str, Decimal] = field(default_factory=dict)
    _entry: dict[str, Decimal] = field(default_factory=dict)
    _next_oid: int = 1
    _next_tid: int = 1
    _used_nonces: set[int] = field(default_factory=set)
    _faults: list[_Fault] = field(default_factory=list)
    _info_fail: dict[str, int] = field(default_factory=dict)
    _auth_fail_info: bool = False
    _info_seen: dict[str, int] = field(default_factory=dict)
    _stale_lookups: int = 0
    _partial_fraction: Decimal | None = None
    _delay: bool = False
    _delays_released: bool = False
    _leverage: dict[str, dict[str, object]] = field(default_factory=dict)
    _max_leverage: dict[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        recorded = load_json("testnet/all_mids.json")
        if not isinstance(recorded, dict):
            raise ValidationFailed("recorded allMids fixture is not an object")
        self._mids = {str(key): str(value) for key, value in recorded.items()}
        meta = self._meta
        if not isinstance(meta, dict):
            raise ValidationFailed("recorded meta fixture is not an object")
        for item in parse_universe(meta):
            self._coins[item.asset_index] = item.instrument.venue_symbol
            self._max_leverage[item.instrument.venue_symbol] = item.instrument.max_leverage
        self.delay_release.set()

    def coin_leverage(self, coin: str) -> dict[str, object]:
        current = self._leverage.get(coin)
        if current is None:
            return dict(_SIM_LEVERAGE)
        return dict(current)

    def set_coin_leverage(self, coin: str, kind: str, value: int) -> None:
        self._leverage[coin] = {"type": kind, "value": value}

    def now(self) -> int:
        now = self.clock()
        if isinstance(now, bool) or not isinstance(now, int) or now < 0:
            raise ValidationFailed("sim venue clock is invalid")
        return now

    def set_mid(self, coin: str, mid: Decimal) -> None:
        self._mids[coin] = format_wire_decimal(mid)

    def mid(self, coin: str) -> Decimal:
        raw = self._mids.get(coin)
        if raw is None:
            raise ValidationFailed("sim venue mid is missing")
        return Decimal(raw)

    def live_orders(self) -> list[SimOrder]:
        return [order for order in self.orders.values() if order.status == "open"]

    def orders_for_cloid(self, cloid: str) -> list[SimOrder]:
        return [order for order in self.orders.values() if order.cloid == cloid]

    def arm(
        self,
        kind: str,
        *,
        count: int = 1,
        fraction: Decimal | None = None,
        after: int = 0,
    ) -> None:
        if count < 1:
            raise ValidationFailed("fault count must be at least 1")
        if isinstance(after, bool) or not isinstance(after, int) or after < 0:
            raise ValidationFailed("fault skip count must be a non-negative whole number")
        self._faults.append(
            _Fault(kind=kind, remaining=count, fraction=fraction, after=after or None)
        )

    def seed_open_order(
        self,
        coin: str,
        *,
        cloid: str | None,
        price: Decimal,
        size: Decimal,
        is_buy: bool = True,
    ) -> SimOrder:
        """SIMULATED resting order. cloid None stands in for a website order."""
        asset = next((index for index, name in self._coins.items() if name == coin), None)
        if asset is None:
            raise ValidationFailed("sim venue coin is unknown")
        return self._store(coin, asset, is_buy, size, price, "Gtc", False, cloid)

    def info_fail(self, request_type: str, after: int = 0) -> None:
        self._info_fail[request_type] = after

    def arm_auth_fail_info(self) -> None:
        """SIMULATED one-shot auth failure for a read. Used by the contract ping check."""
        self._auth_fail_info = True

    def arm_stale_lookup(self, count: int) -> None:
        self._stale_lookups = count

    def arm_partial_fill(self, fraction: Decimal) -> None:
        self._partial_fraction = fraction

    def arm_delay(self) -> None:
        self._delay = True
        self._delays_released = False
        self.delay_release = asyncio.Event()
        self.delay_started = asyncio.Event()

    def release_delays(self) -> None:
        self._delays_released = True
        self.delay_release.set()

    async def post_info(self, request_type: str, **params: object) -> object:
        self.info_calls.append(request_type)
        if self._auth_fail_info:
            self._auth_fail_info = False
            self.faults_fired.append(FaultRecord("auth_fail", False, request_type))
            raise AuthFailed("hyperliquid signing wallet is not an approved agent")
        seen = self._info_seen.get(request_type, 0) + 1
        self._info_seen[request_type] = seen
        limit = self._info_fail.get(request_type)
        if limit is not None and seen > limit:
            self.faults_fired.append(FaultRecord("info_fail", False, request_type))
            raise ExchangeDown(_CONNECT_MESSAGE)
        if request_type == "meta":
            return _clone(self._meta)
        if request_type == "allMids":
            return dict(self._mids)
        if request_type == "userAbstraction":
            return _clone(self._abstraction)
        if request_type == "extraAgents":
            return self._extra_agents()
        if request_type == "spotClearinghouseState":
            return self._spot()
        if request_type == "clearinghouseState":
            return self._clearinghouse()
        if request_type == "frontendOpenOrders":
            return self._open_orders()
        if request_type == "userFillsByTime":
            return self._fill_rows(params.get("startTime"))
        if request_type == "userFunding":
            return []
        if request_type == "orderStatus":
            return self._order_status(params.get("oid"))
        if request_type == "activeAssetData":
            return self._active_asset_data(params)
        raise ExchangeDown(_CONNECT_MESSAGE)

    async def post_action(
        self,
        action: object,
        nonce: int,
        signature: object,
        expires_after: int | None = None,
    ) -> dict[str, object]:
        del signature
        self.action_calls += 1
        self.received_actions.append(_clone(action))
        if self._delay and not self._delays_released:
            self._delay = False
            self.delay_started.set()
            await self.delay_release.wait()
        fault = self._take_action_fault()
        if fault is not None and fault.kind == "fail_connect":
            self.faults_fired.append(FaultRecord("fail_connect", False))
            raise ExchangeDown(_CONNECT_MESSAGE)
        if fault is not None and fault.kind == "rate_limit":
            self.faults_fired.append(FaultRecord("rate_limit", False))
            raise RateLimited(_RATE_MESSAGE)
        if fault is not None and fault.kind == "top_level_err":
            self.faults_fired.append(FaultRecord("top_level_err", False))
            raise ExchangeRejected(_TOP_LEVEL_REJECT, "hyperliquid", "err")
        if fault is not None and fault.kind == "auth_fail":
            self.faults_fired.append(FaultRecord("auth_fail", False))
            raise ExchangeRejected(_AUTH_FAIL, "hyperliquid", "err")
        if expires_after is not None and self.now() > expires_after:
            self._raise_expired()
        if not isinstance(nonce, int) or isinstance(nonce, bool) or nonce < 0:
            raise ExchangeRejected("exchange nonce is invalid", "hyperliquid", "err")
        if not self._nonce_accepted(nonce):
            raise ExchangeRejected(_NONCE, "hyperliquid", "err")
        reply = self._process(action, fault)
        self._remember_nonce(nonce)
        self.processed_actions += 1
        if fault is not None and fault.kind == "drop_reply":
            self.faults_fired.append(FaultRecord("drop_reply", True))
            raise UnknownOutcome(_TIMEOUT_MESSAGE)
        if fault is not None and fault.kind == "slow_reply":
            self.faults_fired.append(FaultRecord("slow_reply", True))
            raise UnknownOutcome(_TIMEOUT_MESSAGE)
        if fault is not None and fault.kind == "bad_reply":
            self.faults_fired.append(FaultRecord("bad_reply", True))
            return {"status": "ok"}
        return reply

    def _take_action_fault(self) -> _Fault | None:
        kept: list[_Fault] = []
        chosen: _Fault | None = None
        for fault in self._faults:
            if chosen is None:
                if fault.after is not None and fault.after > 0:
                    fault.after -= 1
                    kept.append(fault)
                    continue
                chosen = fault
                fault.remaining -= 1
                if fault.remaining > 0:
                    kept.append(fault)
                continue
            kept.append(fault)
        self._faults = kept
        return chosen

    def _raise_expired(self) -> None:
        payload = self._expired
        reason = ""
        if isinstance(payload, dict):
            reason = safe_exchange_text(payload.get("response"))
        raise ExchangeRejected(
            reason or "hyperliquid exchange request was rejected",
            "hyperliquid",
            "err",
        )

    def _process(self, action: object, fault: _Fault | None) -> dict[str, object]:
        if not isinstance(action, dict):
            raise ExchangeRejected("exchange action is invalid", "hyperliquid", "err")
        kind = action.get("type")
        if kind == "order":
            return self._place(action, fault)
        if kind == "cancelByCloid":
            return self._cancel(action)
        if kind == "cancel":
            return self._cancel_by_oid(action, fault)
        if kind == "updateLeverage":
            return self._update_leverage(action)
        raise ExchangeRejected("exchange action is invalid", "hyperliquid", "err")

    def _place(self, action: dict[str, object], fault: _Fault | None) -> dict[str, object]:
        orders = action.get("orders")
        if not isinstance(orders, list) or len(orders) != 1 or not isinstance(orders[0], dict):
            raise ExchangeRejected("exchange action is invalid", "hyperliquid", "err")
        wire = orders[0]
        asset = wire.get("a")
        if isinstance(asset, bool) or not isinstance(asset, int) or asset not in self._coins:
            return self._order_error(_IOC_NO_MATCH.format(asset=0))
        coin = self._coins[asset]
        is_buy = wire.get("b") is True
        price = Decimal(str(wire.get("p")))
        size = Decimal(str(wire.get("s")))
        reduce_only = wire.get("r") is True
        tif_box = wire.get("t")
        tif = ""
        if isinstance(tif_box, dict):
            limit = tif_box.get("limit")
            if isinstance(limit, dict) and isinstance(limit.get("tif"), str):
                tif = limit["tif"]
        cloid = wire.get("c")
        cloid_text = cloid if isinstance(cloid, str) else None
        if size * price > self.equity * _MARGIN_MULT:
            return self._order_error(_MARGIN.format(asset=asset))
        if reduce_only and not self._reduces(coin, is_buy, size):
            return self._order_error(_REDUCE_ONLY.format(asset=asset))
        crosses = self._crosses(coin, is_buy, price)
        if tif == "Alo" and crosses:
            return self._alo_reject(asset)
        fill_size = self._fill_size(size, fault)
        fill_price = self._fill_price(coin, is_buy, price)
        if tif == "Ioc":
            if not crosses or fill_size <= 0:
                return self._order_error(_IOC_NO_MATCH.format(asset=asset))
            order = self._store(coin, asset, is_buy, size, price, tif, reduce_only, cloid_text)
            self._fill(order, fill_size, fill_price)
            if order.remaining > 0:
                order.status = "canceled"
                order.remaining = Decimal("0")
            return self._filled_reply(order, fill_size, fill_price)
        if crosses and fill_size > 0:
            order = self._store(coin, asset, is_buy, size, price, tif, reduce_only, cloid_text)
            self._fill(order, fill_size, fill_price)
            return self._filled_reply(order, fill_size, fill_price)
        order = self._store(coin, asset, is_buy, size, price, tif, reduce_only, cloid_text)
        return self._resting_reply(order)

    def _nonce_accepted(self, nonce: int) -> bool:
        now = self.now()
        if nonce <= now - _TWO_DAYS_MS or nonce >= now + _ONE_DAY_MS:
            return False
        if nonce in self._used_nonces:
            return False
        if len(self._used_nonces) >= _NONCE_SET and nonce <= min(self._used_nonces):
            return False
        return True

    def _remember_nonce(self, nonce: int) -> None:
        self._used_nonces.add(nonce)
        if len(self._used_nonces) > _NONCE_SET:
            self._used_nonces.remove(min(self._used_nonces))

    def _fill_price(self, coin: str, is_buy: bool, limit: Decimal) -> Decimal:
        mid = self.mid(coin)
        if is_buy:
            return mid if mid <= limit else limit
        return mid if mid >= limit else limit

    def _fill_size(self, size: Decimal, fault: _Fault | None) -> Decimal:
        fraction = self._partial_fraction
        if fault is not None and fault.kind == "partial_fill_reply" and fault.fraction is not None:
            fraction = fault.fraction
        if fraction is not None:
            self._partial_fraction = None
            self.faults_fired.append(FaultRecord("partial_fill_reply", True, str(fraction)))
            filled = size * fraction
            if filled > size:
                filled = size
            return filled
        if self.available_size is not None:
            available = self.available_size
            self.available_size = None
            if available < 0:
                return Decimal("0")
            return available if available < size else size
        return size

    def _active_asset_data(self, params: dict[str, object]) -> dict[str, object]:
        coin = params.get("coin")
        user = params.get("user")
        if not isinstance(coin, str) or coin == "":
            raise ExchangeDown(_CONNECT_MESSAGE)
        return {
            "availableToTrade": list(_ACTIVE_AVAILABLE),
            "coin": coin,
            "leverage": self.coin_leverage(coin),
            "markPx": _ACTIVE_MARK,
            "maxTradeSzs": list(_ACTIVE_TRADE_SIZES),
            "user": user if isinstance(user, str) else "",
        }

    def _update_leverage(self, action: dict[str, object]) -> dict[str, object]:
        asset = action.get("asset")
        leverage = action.get("leverage")
        is_cross = action.get("isCross")
        if (
            isinstance(asset, bool)
            or not isinstance(asset, int)
            or asset not in self._coins
            or isinstance(leverage, bool)
            or not isinstance(leverage, int)
            or not isinstance(is_cross, bool)
        ):
            raise ExchangeRejected("exchange action is invalid", "hyperliquid", "err")
        coin = self._coins[asset]
        maximum = self._max_leverage.get(coin)
        if maximum is None or leverage < 1 or leverage > maximum:
            raise ExchangeRejected(_LEVERAGE_ABOVE_MAX, "hyperliquid", "err")
        self._leverage[coin] = {
            "type": "cross" if is_cross else "isolated",
            "value": leverage,
        }
        return {"status": "ok", "response": {"type": "default"}}

    def _cancel(self, action: dict[str, object]) -> dict[str, object]:
        cancels = action.get("cancels")
        if not isinstance(cancels, list) or len(cancels) != 1 or not isinstance(cancels[0], dict):
            raise ExchangeRejected("exchange action is invalid", "hyperliquid", "err")
        item = cancels[0]
        cloid = item.get("cloid")
        asset = item.get("asset")
        if not isinstance(cloid, str):
            return self._cancel_error(asset if isinstance(asset, int) else 0)
        resting = [
            order
            for order in self.orders.values()
            if order.cloid == cloid and order.status == "open"
        ]
        if not resting:
            return self._cancel_error(asset if isinstance(asset, int) else 0)
        order = resting[-1]
        order.status = "canceled"
        return self._cancel_success()

    def _cancel_by_oid(
        self, action: dict[str, object], fault: _Fault | None
    ) -> dict[str, object]:
        cancels = action.get("cancels")
        if not isinstance(cancels, list) or len(cancels) == 0:
            raise ExchangeRejected("exchange action is invalid", "hyperliquid", "err")
        statuses: list[object] = []
        failed_one = False
        for item in cancels:
            if not isinstance(item, dict):
                raise ExchangeRejected("exchange action is invalid", "hyperliquid", "err")
            asset = item.get("a")
            oid = item.get("o")
            if (
                isinstance(asset, bool)
                or not isinstance(asset, int)
                or isinstance(oid, bool)
                or not isinstance(oid, int)
            ):
                raise ExchangeRejected("exchange action is invalid", "hyperliquid", "err")
            order = self.orders.get(oid)
            fail_this = (
                fault is not None and fault.kind == "cancel_one_fails" and not failed_one
            )
            if (
                fail_this
                or order is None
                or order.status != "open"
                or order.asset != asset
            ):
                if fail_this:
                    failed_one = True
                    self.faults_fired.append(FaultRecord("cancel_one_fails", True))
                statuses.append(
                    {"error": "Order was never placed, already canceled, or filled. asset="
                    + str(asset)}
                )
                continue
            order.status = "canceled"
            statuses.append("success")
        if fault is not None and fault.kind == "wrong_count":
            self.faults_fired.append(FaultRecord("wrong_count", True))
            if statuses:
                statuses = statuses[:-1]
        return {
            "status": "ok",
            "response": {"type": "cancel", "data": {"statuses": statuses}},
        }

    def _store(
        self,
        coin: str,
        asset: int,
        is_buy: bool,
        size: Decimal,
        price: Decimal,
        tif: str,
        reduce_only: bool,
        cloid: str | None,
    ) -> SimOrder:
        oid = self._next_oid
        self._next_oid += 1
        order = SimOrder(
            oid=oid,
            cloid=cloid,
            coin=coin,
            asset=asset,
            side="B" if is_buy else "A",
            size=size,
            remaining=size,
            price=price,
            tif=tif,
            reduce_only=reduce_only,
            status="open",
            timestamp=self.now(),
        )
        self.orders[oid] = order
        return order

    def _fill(self, order: SimOrder, size: Decimal, price: Decimal) -> None:
        if size <= 0:
            return
        if size > order.remaining:
            size = order.remaining
        start = self._positions.get(order.coin, Decimal("0"))
        signed = size if order.side == "B" else -size
        self._apply_position(order.coin, signed, price)
        order.remaining -= size
        if order.remaining == 0:
            order.status = "filled"
        fill = SimFill(
            coin=order.coin,
            px=price,
            sz=size,
            side=order.side,
            time=self.now(),
            oid=order.oid,
            tid=self._next_tid,
            start_position=start,
            direction=self._direction(start, signed),
            cloid=order.cloid,
        )
        self._next_tid += 1
        self.fills.append(fill)

    def _apply_position(self, coin: str, signed: Decimal, price: Decimal) -> None:
        current = self._positions.get(coin, Decimal("0"))
        nxt = current + signed
        if nxt == 0:
            self._positions.pop(coin, None)
            self._entry.pop(coin, None)
            return
        if current == 0 or (current > 0 > signed) or (current < 0 < signed):
            if (current > 0 and nxt > 0) or (current < 0 and nxt < 0):
                self._positions[coin] = nxt
                return
            self._entry[coin] = price
            self._positions[coin] = nxt
            return
        entry = self._entry.get(coin, price)
        total = abs(current) + abs(signed)
        self._entry[coin] = ((entry * abs(current)) + (price * abs(signed))) / total
        self._positions[coin] = nxt

    def _direction(self, start: Decimal, signed: Decimal) -> str:
        if start == 0:
            return "Open Long" if signed > 0 else "Open Short"
        if start > 0 and signed > 0:
            return "Open Long"
        if start < 0 and signed < 0:
            return "Open Short"
        if start > 0:
            return "Close Long"
        return "Close Short"

    def _reduces(self, coin: str, is_buy: bool, size: Decimal) -> bool:
        position = self._positions.get(coin, Decimal("0"))
        if position == 0:
            return False
        if position > 0 and not is_buy and size <= position:
            return True
        if position < 0 and is_buy and size <= abs(position):
            return True
        return False

    def _crosses(self, coin: str, is_buy: bool, price: Decimal) -> bool:
        mid = self.mid(coin)
        if is_buy:
            return mid <= price
        return mid >= price

    def _order_status(self, oid: object) -> object:
        if self._stale_lookups > 0:
            self._stale_lookups -= 1
            self.faults_fired.append(FaultRecord("stale_lookup", False))
            return _clone(self._unknown)
        order = self._find(oid)
        if order is None:
            return _clone(self._unknown)
        if order.status == "filled":
            template = self._status_filled
            status = "filled"
        elif order.status == "canceled":
            template = self._status_canceled
            status = "canceled"
        else:
            template = self._status_open
            status = "open"
        payload = _clone(template)
        if not isinstance(payload, dict):
            raise ValidationFailed("orderStatus template is invalid")
        body = payload["order"]
        if not isinstance(body, dict):
            raise ValidationFailed("orderStatus template is invalid")
        row = body["order"]
        if not isinstance(row, dict):
            raise ValidationFailed("orderStatus template is invalid")
        self._write_order_row(row, order)
        body["status"] = status
        body["statusTimestamp"] = order.timestamp
        return payload

    def _find(self, oid: object) -> SimOrder | None:
        if isinstance(oid, str) and oid.startswith("0x"):
            matches = [order for order in self.orders.values() if order.cloid == oid]
            return matches[-1] if matches else None
        if isinstance(oid, str) and oid.isdigit():
            return self.orders.get(int(oid))
        if isinstance(oid, int) and not isinstance(oid, bool):
            return self.orders.get(oid)
        return None

    def _write_order_row(self, row: dict[str, object], order: SimOrder) -> None:
        row["coin"] = order.coin
        row["side"] = order.side
        row["limitPx"] = format_wire_decimal(order.price)
        row["sz"] = format_wire_decimal(order.remaining)
        row["oid"] = order.oid
        row["timestamp"] = order.timestamp
        row["reduceOnly"] = order.reduce_only
        row["orderType"] = "Limit"
        row["origSz"] = format_wire_decimal(order.size)
        row["tif"] = order.tif
        row["cloid"] = order.cloid

    def _open_orders(self) -> list[object]:
        rows: list[object] = []
        template = self._open_template
        if not isinstance(template, list) or not template or not isinstance(template[0], dict):
            raise ValidationFailed("frontendOpenOrders template is invalid")
        for order in self.live_orders():
            row = _clone(template[0])
            if not isinstance(row, dict):
                raise ValidationFailed("frontendOpenOrders template is invalid")
            self._write_order_row(row, order)
            rows.append(row)
        return rows

    def _fill_rows(self, start: object) -> list[object]:
        start_ms = start if isinstance(start, int) and not isinstance(start, bool) else 0
        template = self._fill_template
        if not isinstance(template, list) or not template or not isinstance(template[0], dict):
            raise ValidationFailed("userFillsByTime template is invalid")
        rows: list[object] = []
        for fill in self.fills:
            if fill.time < start_ms:
                continue
            row = _clone(template[0])
            if not isinstance(row, dict):
                raise ValidationFailed("userFillsByTime template is invalid")
            row["coin"] = fill.coin
            row["px"] = format_wire_decimal(fill.px)
            row["sz"] = format_wire_decimal(fill.sz)
            row["side"] = fill.side
            row["time"] = fill.time
            row["startPosition"] = format_wire_decimal(fill.start_position)
            row["dir"] = fill.direction
            row["closedPnl"] = "0.0"
            row["oid"] = fill.oid
            row["tid"] = fill.tid
            row["crossed"] = True
            if fill.cloid is not None:
                row["cloid"] = fill.cloid
            rows.append(row)
        return rows

    def _extra_agents(self) -> object:
        payload = _clone(self._agents_template)
        if not isinstance(payload, list) or not payload or not isinstance(payload[0], dict):
            raise ValidationFailed("extraAgents template is invalid")
        payload[0]["address"] = self.agent_address
        return payload

    def _spot(self) -> object:
        payload = _clone(self._spot_template)
        if not isinstance(payload, dict):
            raise ValidationFailed("spot template is invalid")
        balances = payload.get("balances")
        if not isinstance(balances, list) or not balances or not isinstance(balances[0], dict):
            raise ValidationFailed("spot template is invalid")
        text = format_wire_decimal(self.equity)
        balances[0]["total"] = text
        available = payload.get("tokenToAvailableAfterMaintenance")
        if isinstance(available, list) and available and isinstance(available[0], list):
            available[0][1] = text
        return payload

    def _clearinghouse(self) -> object:
        payload = _clone(self._perp_template)
        if not isinstance(payload, dict):
            raise ValidationFailed("clearinghouse template is invalid")
        positions: list[object] = []
        template_positions = payload.get("assetPositions")
        sample = None
        if isinstance(template_positions, list) and template_positions:
            sample = template_positions[0]
        for coin, size in self._positions.items():
            if sample is None or not isinstance(sample, dict):
                raise ValidationFailed("clearinghouse template is invalid")
            row = _clone(sample)
            if not isinstance(row, dict):
                raise ValidationFailed("clearinghouse template is invalid")
            position = row.get("position")
            if not isinstance(position, dict):
                raise ValidationFailed("clearinghouse template is invalid")
            mid = self.mid(coin)
            entry = self._entry.get(coin, mid)
            position["coin"] = coin
            position["szi"] = format_wire_decimal(size)
            position["entryPx"] = format_wire_decimal(entry)
            position["positionValue"] = format_wire_decimal(abs(size) * mid)
            position["unrealizedPnl"] = format_wire_decimal((mid - entry) * size)
            position["leverage"] = self.coin_leverage(coin)
            positions.append(row)
        payload["assetPositions"] = positions
        payload["time"] = self.now()
        return payload

    def _resting_reply(self, order: SimOrder) -> dict[str, object]:
        payload = _clone(self._place_resting)
        if not isinstance(payload, dict):
            raise ValidationFailed("place template is invalid")
        status = _first_status(payload)
        resting = status.get("resting")
        if not isinstance(resting, dict):
            raise ValidationFailed("place template is invalid")
        resting["oid"] = order.oid
        resting["cloid"] = order.cloid
        return payload

    def _filled_reply(self, order: SimOrder, size: Decimal, price: Decimal) -> dict[str, object]:
        payload = _clone(self._place_resting)
        if not isinstance(payload, dict):
            raise ValidationFailed("place template is invalid")
        response = payload.get("response")
        if not isinstance(response, dict):
            raise ValidationFailed("place template is invalid")
        data = response.get("data")
        if not isinstance(data, dict):
            raise ValidationFailed("place template is invalid")
        data["statuses"] = [
            {
                "filled": {
                    "oid": order.oid,
                    "totalSz": format_wire_decimal(size),
                    "avgPx": format_wire_decimal(price),
                    "cloid": order.cloid,
                }
            }
        ]
        return payload

    def _order_error(self, message: str) -> dict[str, object]:
        payload = _clone(self._place_error)
        if not isinstance(payload, dict):
            raise ValidationFailed("place error template is invalid")
        status = _first_status(payload)
        status["error"] = message
        return payload

    def _alo_reject(self, asset: int) -> dict[str, object]:
        payload = _clone(self._alo_error)
        if not isinstance(payload, dict):
            raise ValidationFailed("ALO error template is invalid")
        status = _first_status(payload)
        text = status.get("error")
        if isinstance(text, str):
            status["error"] = text.replace("asset=3", f"asset={asset}")
        return payload

    def _cancel_success(self) -> dict[str, object]:
        payload = _clone(self._cancel_ok)
        if not isinstance(payload, dict):
            raise ValidationFailed("cancel template is invalid")
        return payload

    def _cancel_error(self, asset: int) -> dict[str, object]:
        payload = _clone(self._cancel_err)
        if not isinstance(payload, dict):
            raise ValidationFailed("cancel error template is invalid")
        status = _first_status(payload)
        text = status.get("error")
        if isinstance(text, str):
            status["error"] = text.replace("asset=3", f"asset={asset}")
        return payload


def _first_status(payload: dict[str, object]) -> dict[str, object]:
    response = payload.get("response")
    if not isinstance(response, dict):
        raise ValidationFailed("reply template is invalid")
    data = response.get("data")
    if not isinstance(data, dict):
        raise ValidationFailed("reply template is invalid")
    statuses = data.get("statuses")
    if not isinstance(statuses, list) or not statuses or not isinstance(statuses[0], dict):
        raise ValidationFailed("reply template is invalid")
    return statuses[0]
