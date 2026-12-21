"""ExecutionGuard rules for Path B requests, brackets, ids, limits, audit and dry-run parity."""

import datetime as dt
import json
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from public_api_sdk import (
    InstrumentType,
    LegInstrument,
    LegInstrumentType,
    MultilegOrderRequest,
    OpenCloseIndicator,
    OrderExpirationRequest,
    OrderInstrument,
    OrderLegRequest,
    OrderRequest,
    OrderSide,
    OrderStatus,
    OrderType,
    PreflightMultiLegRequest,
    PreflightRequest,
    TimeInForce,
)
from public_api_sdk.models.order import OrderClass, StopLoss, TakeProfit
from schwab.orders.options import (
    bull_put_vertical_close,
    bull_put_vertical_open,
    option_buy_to_open_limit,
    option_sell_to_close_limit,
)

from public_bot_migrate.compat.client import SchwabCompatClient, Utils
from public_bot_migrate.compat.mock_sdk import MockPublicSdkClient
from public_bot_migrate.exceptions import GuardRejectedError
from public_bot_migrate.guard.config import GuardConfig
from public_bot_migrate.guard.engine import ExecutionGuard

ACCT = "ACC123456"
DAY = OrderExpirationRequest(time_in_force=TimeInForce.DAY)
CALL_0DTE = "SPY   261217C00720000"


def _guard(sdk: Any, *, live: bool, tmp_path: Path | None = None, **cfg: Any) -> ExecutionGuard:
    cfg.setdefault("zero_dte_cutoff_et", None)
    cfg.setdefault("replace_cancel_timeout_s", 0.0)
    audit = tmp_path / "audit.jsonl" if tmp_path else None
    return ExecutionGuard(sdk, GuardConfig(live=live, audit_log_path=audit, **cfg))


def _audit(tmp_path: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in (tmp_path / "audit.jsonl").read_text().splitlines()]


def _single(
    symbol: str = "SPY261217C00720000",
    *,
    kind: InstrumentType = InstrumentType.OPTION,
    side: OrderSide = OrderSide.BUY,
    order_type: OrderType = OrderType.LIMIT,
    qty: str = "1",
    limit: str | None = "1.00",
    stop: str | None = None,
    order_id: str | None = None,
    **extra: Any,
) -> tuple[OrderRequest, PreflightRequest]:
    common: dict[str, Any] = {
        "instrument": OrderInstrument(symbol=symbol, type=kind),
        "order_side": side,
        "order_type": order_type,
        "expiration": DAY,
        "quantity": Decimal(qty),
        "limit_price": Decimal(limit) if limit else None,
        "stop_price": Decimal(stop) if stop else None,
        "open_close_indicator": OpenCloseIndicator.OPEN if kind is InstrumentType.OPTION else None,
    }
    order = OrderRequest(order_id=order_id or str(uuid.uuid4()), **common, **extra)
    return order, PreflightRequest(**common)


def _spread(qty: int = 1, limit: str = "-0.25", **extra: Any) -> tuple[MultilegOrderRequest, Any]:
    legs = [
        OrderLegRequest(
            instrument=LegInstrument(symbol="SPY261217P00713000", type=LegInstrumentType.OPTION),
            side=OrderSide.SELL, open_close_indicator=OpenCloseIndicator.OPEN, ratio_quantity=1,
        ),
        OrderLegRequest(
            instrument=LegInstrument(symbol="SPY261217P00710000", type=LegInstrumentType.OPTION),
            side=OrderSide.BUY, open_close_indicator=OpenCloseIndicator.OPEN, ratio_quantity=1,
        ),
    ]
    order = MultilegOrderRequest(
        order_id=str(uuid.uuid4()), quantity=qty, type=OrderType.LIMIT,
        limit_price=Decimal(limit), expiration=DAY, legs=legs, **extra,
    )
    pre = PreflightMultiLegRequest(
        order_type=OrderType.LIMIT, expiration=DAY, quantity=qty, limit_price=Decimal(limit), legs=legs
    )
    return order, pre


# --- Atomic replace must not drop what it cannot carry ---


def test_replace_adding_a_bracket_is_not_sent_as_a_plain_price_change() -> None:
    sdk = MockPublicSdkClient()
    g = _guard(sdk, live=True)
    oid = g.submit_native_order(*_single()).order_id
    new = _single(
        limit="1.05",
        order_class=OrderClass.BRACKET,
        take_profit=TakeProfit(limit_price=Decimal("2.00")),
        stop_loss=StopLoss(stop_price=Decimal("0.50")),
    )
    res = g.replace_native_order(oid, *new)
    assert res.replace_mode == "cancel_then_place"
    assert sdk.replace_requests == []
    assert sdk.placed_orders[-1].order_class == OrderClass.BRACKET


@pytest.mark.parametrize("live", [False, True])
def test_spread_replace_with_margin_flag_is_not_atomic(live: bool) -> None:
    sdk = MockPublicSdkClient()
    g = _guard(sdk, live=True)
    oid = g.submit_native_order(*_spread()).order_id
    g.config = GuardConfig(live=live, zero_dte_cutoff_et=None, replace_cancel_timeout_s=0.0)
    res = g.replace_native_order(oid, *_spread(limit="-0.20", use_margin=False))
    assert res.replace_mode == "cancel_then_place"


# --- A replacement needs a new order_id ---


@pytest.mark.parametrize("live", [False, True])
def test_cancel_then_place_replace_reusing_the_order_id_is_refused(live: bool) -> None:
    sdk = MockPublicSdkClient()
    oid = ExecutionGuard(sdk, GuardConfig(live=True, zero_dte_cutoff_et=None)).submit_native_order(
        *_single("AAPL", kind=InstrumentType.EQUITY, limit="240.00")
    ).order_id
    g = _guard(sdk, live=live)
    same_id = _single("AAPL", kind=InstrumentType.EQUITY, limit="241.00", order_id=oid)
    with pytest.raises(GuardRejectedError, match="reuses order_id"):
        g.replace_native_order(oid, *same_id)
    assert sdk.cancelled_order_ids == [] and len(sdk.placed_orders) == 1
    assert g.get_order(oid).limit_price == Decimal("240.00")


def test_dry_run_place_with_a_reused_order_id_is_idempotent_like_public() -> None:
    sdk = MockPublicSdkClient()
    g = _guard(sdk, live=False)
    order, pre = _single(limit="1.00")
    g.submit_native_order(order, pre)
    res = g.submit_native_order(order.model_copy(update={"limit_price": Decimal("1.10")}), pre.model_copy(
        update={"limit_price": Decimal("1.10")}
    ))
    assert any("already used" in w for w in res.warnings)
    assert g.get_order(order.order_id).limit_price == Decimal("1.00")


# --- Brackets ---


def _bracket_order(sdk: MockPublicSdkClient, *, entry: bool) -> str:
    g = _guard(sdk, live=True)
    oid = g.submit_native_order(
        *_single("AAPL", kind=InstrumentType.EQUITY, side=OrderSide.SELL, order_type=OrderType.STOP,
                 qty="10", limit=None, stop="230.00")
    ).order_id
    sdk.get_order(oid).bracket_id = oid if entry else "22222222-2222-4222-8222-222222222222"
    return oid


@pytest.mark.parametrize("live", [False, True])
def test_bracket_exit_leg_price_change_is_atomic_even_for_equity(live: bool) -> None:
    sdk = MockPublicSdkClient()
    oid = _bracket_order(sdk, entry=False)
    g = _guard(sdk, live=live)
    new_order, new_pre = _single(
        "AAPL", kind=InstrumentType.EQUITY, side=OrderSide.SELL, order_type=OrderType.STOP,
        qty="10", limit=None, stop="232.00",
    )
    res = g.replace_native_order(oid, new_order, new_pre)
    # Atomic, but Public's replacement is a new order under the new order_id (requestId).
    assert res.replace_mode == "atomic"
    assert res.order_id == new_order.order_id and res.order_id != oid
    assert sdk.cancelled_order_ids == []
    assert len(sdk.replace_requests) == (1 if live else 0)
    if live:
        assert sdk.replace_requests[-1].request_id == new_order.order_id
    assert g.get_order(oid).status == OrderStatus.REPLACED
    replacement = g.get_order(res.order_id)
    assert replacement.stop_price == Decimal("232.00")
    assert replacement.bracket_id == "22222222-2222-4222-8222-222222222222"


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize(
    "change", [{"qty": "20"}, {"order_type": OrderType.STOP_LIMIT, "limit": "229.00"}]
)
def test_bracket_exit_leg_other_changes_are_refused(live: bool, change: dict[str, Any]) -> None:
    sdk = MockPublicSdkClient()
    oid = _bracket_order(sdk, entry=False)
    args: dict[str, Any] = {
        "kind": InstrumentType.EQUITY, "side": OrderSide.SELL, "order_type": OrderType.STOP,
        "qty": "10", "limit": None, "stop": "232.00", **change,
    }
    with pytest.raises(GuardRejectedError, match="exit leg of bracket"):
        _guard(sdk, live=live).replace_native_order(oid, *_single("AAPL", **args))
    assert sdk.cancelled_order_ids == [] and sdk.replace_requests == []


def test_bracket_entry_cannot_be_replaced() -> None:
    sdk = MockPublicSdkClient()
    oid = _bracket_order(sdk, entry=True)
    with pytest.raises(GuardRejectedError, match="entry of a bracket"):
        _guard(sdk, live=True).replace_native_order(oid, *_single(
            "AAPL", kind=InstrumentType.EQUITY, side=OrderSide.SELL, order_type=OrderType.STOP,
            qty="10", limit=None, stop="232.00",
        ))
    assert sdk.broker_write_count == 1  # only the original placement


# --- Path B preflight must describe the order that is sent ---


def test_native_order_with_a_preflight_for_a_different_order_is_refused() -> None:
    sdk = MockPublicSdkClient()
    g = _guard(sdk, live=True, max_buying_power_requirement=Decimal("500"))
    order, _ = _spread(qty=10)
    _, stale_preflight = _spread(qty=1)
    with pytest.raises(GuardRejectedError, match="does not match order_request"):
        g.submit_native_order(order, stale_preflight)
    assert sdk.broker_write_count == 0 and sdk.preflight_calls == []


# --- 0DTE cutoff blocks entries only ---


def _late_clock() -> dt.datetime:
    return dt.datetime(2026, 12, 17, 20, 50, tzinfo=dt.timezone.utc)  # 15:50 ET, expiry day


@pytest.mark.parametrize(
    ("spec", "blocked"),
    [
        (option_buy_to_open_limit(CALL_0DTE, 1, "1.00"), True),
        (option_sell_to_close_limit(CALL_0DTE, 1, "1.00"), False),
        (bull_put_vertical_open("SPY   261217P00710000", "SPY   261217P00713000", 1, "0.25"), True),
        (bull_put_vertical_close("SPY   261217P00710000", "SPY   261217P00713000", 1, "0.30"), False),
    ],
)
def test_zero_dte_cutoff_blocks_entries_not_exits(spec: Any, blocked: bool) -> None:
    c = SchwabCompatClient(
        MockPublicSdkClient(),
        default_account_id=ACCT,
        guard_config=GuardConfig(live=False, zero_dte_cutoff_et=dt.time(15, 45)),
        clock=_late_clock,
    )
    if blocked:
        with pytest.raises(GuardRejectedError, match="0DTE entry blocked"):
            c.place_order(ACCT, spec)
    else:
        assert c.place_order(ACCT, spec).status_code == 201


# --- Rate limit applies in dry-run as it does live, shared per SDK client ---


@pytest.mark.parametrize("live", [False, True])
def test_rate_limit_fires_in_dry_run_like_live_and_is_shared(live: bool) -> None:
    sdk = MockPublicSdkClient()
    a, b = _guard(sdk, live=live, max_orders_per_minute=3), _guard(sdk, live=live, max_orders_per_minute=3)
    a.submit_native_order(*_single())
    b.submit_native_order(*_single())
    a.submit_native_order(*_single())
    with pytest.raises(GuardRejectedError, match="Rate limit exceeded"):
        b.submit_native_order(*_single())


# --- A dry-run guard's views never stop a live guard ---


def test_live_guard_ignores_dry_run_views_of_real_orders() -> None:
    sdk = MockPublicSdkClient()
    real_id = _guard(sdk, live=True).submit_native_order(*_spread()).order_id
    _guard(sdk, live=False).cancel_order(real_id)  # dry-run: view says CANCELLED

    live = _guard(sdk, live=True)
    assert live.get_order(real_id).status == OrderStatus.NEW
    assert live.cancel_order(real_id).submitted is True
    assert sdk.cancelled_order_ids == [real_id]


# --- Dry-run cancel of a partly filled real order reads back like live ---


def test_dry_run_cancel_of_partly_filled_order_reads_back_cancelled_with_its_fill() -> None:
    sdk = MockPublicSdkClient()
    real_id = _guard(sdk, live=True).submit_native_order(*_spread(qty=4)).order_id
    sdk.get_order(real_id).status = OrderStatus.PARTIALLY_FILLED
    sdk.get_order(real_id).filled_quantity = Decimal("1")

    g = _guard(sdk, live=False)
    g.cancel_order(real_id)
    view = g.get_order(real_id)
    assert view.status == OrderStatus.CANCELLED and view.filled_quantity == Decimal("1")
    assert sdk.get_order(real_id).status == OrderStatus.PARTIALLY_FILLED


def test_dry_run_view_has_order_fields_and_enum_status() -> None:
    g = _guard(MockPublicSdkClient(), live=False)
    oid = g.submit_native_order(*_spread()).order_id
    view = g.get_order(oid)
    assert view.status is OrderStatus.NEW and view.status.value == "NEW"
    assert view.created_at is not None and view.bracket_id is None and view.trades == []


# --- Live writes that raise are audited ---


class _FlakySdk(MockPublicSdkClient):
    """The write reaches the broker, then the response times out."""

    def cancel_order(self, order_id: str, account_id: str | None = None) -> None:
        super().cancel_order(order_id, account_id)
        raise TimeoutError("read timed out")

    def place_multileg_order(self, request: Any, account_id: str | None = None) -> Any:
        super().place_multileg_order(request, account_id)
        raise TimeoutError("read timed out")


def test_live_writes_that_raise_are_audited(tmp_path: Path) -> None:
    sdk = _FlakySdk()
    g = _guard(sdk, live=True, tmp_path=tmp_path)
    order, pre = _spread()
    # The placement reached Public before the timeout: the guard finds it and reports it placed.
    with pytest.warns(RuntimeWarning, match="Public has the order"):
        placed = g.submit_native_order(order, pre)
    assert placed.submitted and placed.order_id == order.order_id
    with pytest.raises(TimeoutError):
        g.cancel_order(order.order_id)
    actions = [(r["action"], r["order_id"]) for r in _audit(tmp_path)]
    assert ("live_order_failed", order.order_id) in actions
    assert ("live_order_probe", order.order_id) in actions
    assert ("live_cancel_failed", order.order_id) in actions
    failures = [r for r in _audit(tmp_path) if r["action"].endswith("_failed")]
    assert failures and all("may have reached the broker" in r["reason"] for r in failures)


# --- Third review: live guards never act on dry-run views ---


def test_live_guard_acts_on_the_real_order_even_when_a_dry_run_view_has_its_id() -> None:
    sdk = MockPublicSdkClient()
    order, pre = _spread()
    paper = _guard(sdk, live=False)
    paper.submit_native_order(order, pre)
    paper.cancel_order(order.order_id)  # the paper view of this id is CANCELLED

    live = _guard(sdk, live=True)
    live.submit_native_order(order, pre)  # the same deterministic id, for real
    assert live.get_order(order.order_id).status == OrderStatus.NEW
    assert live.cancel_order(order.order_id).submitted is True
    assert sdk.cancelled_order_ids == [order.order_id]
    assert paper.get_order(order.order_id).status == OrderStatus.CANCELLED  # paper keeps its view


class _HidingSdk(MockPublicSdkClient):
    """get_order answers 404 for the ids in ``hidden``, as Public does for orders older than
    30 days or not indexed yet."""

    def __init__(self) -> None:
        super().__init__()
        self.hidden: set[str] = set()

    def get_order(self, order_id: str, account_id: str | None = None) -> Any:
        from public_api_sdk.exceptions import NotFoundError

        if order_id in self.hidden:
            raise NotFoundError(f"Order {order_id} not found", status_code=404)
        return super().get_order(order_id, account_id)


def test_live_replace_with_an_order_id_used_earlier_this_session_is_refused() -> None:
    sdk = _HidingSdk()
    g = _guard(sdk, live=True)
    first, pre = _single("AAPL", kind=InstrumentType.EQUITY, limit="240.00")
    g.submit_native_order(first, pre)
    g.cancel_order(first.order_id)
    second = g.submit_native_order(*_single("AAPL", kind=InstrumentType.EQUITY, limit="239.00"))
    # Public's get_order no longer finds the first order, so only the guard's memory of the
    # ids placed this session can catch the reuse.
    sdk.hidden.add(first.order_id)

    stale = _single("AAPL", kind=InstrumentType.EQUITY, limit="241.00", order_id=first.order_id)
    with pytest.raises(GuardRejectedError, match="reuses order_id"):
        g.replace_native_order(second.order_id, *stale)
    assert sdk.cancelled_order_ids == [first.order_id]  # the second order was not cancelled


@pytest.mark.parametrize("live", [False, True])
def test_replace_with_an_order_id_that_exists_at_public_is_refused(live: bool) -> None:
    sdk = MockPublicSdkClient()
    # Placed straight at the (mock) broker, as by an earlier session or another process: no
    # guard on this SDK client has seen the id, so only the get_order lookup can refuse it.
    old, _ = _single("AAPL", kind=InstrumentType.EQUITY, limit="240.00")
    sdk.place_order(old)
    target, _ = _single("AAPL", kind=InstrumentType.EQUITY, limit="239.00")
    sdk.place_order(target)

    g = _guard(sdk, live=live)
    assert old.order_id not in g._recent_live_ids
    stale = _single("AAPL", kind=InstrumentType.EQUITY, limit="241.00", order_id=old.order_id)
    with pytest.raises(GuardRejectedError, match="reuses order_id"):
        g.replace_native_order(target.order_id, *stale)
    assert sdk.cancelled_order_ids == []
    assert sdk.get_order(target.order_id).status == OrderStatus.NEW


# --- Third review: dry-run brackets behave like live ---


def _bracket_entry(order_id: str | None = None) -> tuple[OrderRequest, PreflightRequest]:
    return _single(
        "AAPL", kind=InstrumentType.EQUITY, limit="240.00", qty="10", order_id=order_id,
        order_class=OrderClass.BRACKET,
        take_profit=TakeProfit(limit_price=Decimal("250.00")),
        stop_loss=StopLoss(stop_price=Decimal("230.00")),
    )


@pytest.mark.parametrize("live", [False, True])
def test_bracket_entry_placed_in_either_mode_cannot_be_replaced(live: bool) -> None:
    sdk = MockPublicSdkClient()
    g = _guard(sdk, live=live)
    entry = g.submit_native_order(*_bracket_entry())
    assert g.get_order(entry.order_id).bracket_id == entry.order_id
    with pytest.raises(GuardRejectedError, match="entry of a bracket"):
        g.replace_native_order(entry.order_id, *_single("AAPL", kind=InstrumentType.EQUITY,
                                                         limit="241.00", qty="10"))


@pytest.mark.parametrize("live", [False, True])
def test_bracket_exit_leg_stays_a_bracket_leg_after_a_price_replace(live: bool) -> None:
    sdk = MockPublicSdkClient()
    oid = _bracket_order(sdk, entry=False)
    g = _guard(sdk, live=live)
    stop = {"kind": InstrumentType.EQUITY, "side": OrderSide.SELL, "order_type": OrderType.STOP,
            "limit": None}
    new_id = g.replace_native_order(oid, *_single("AAPL", qty="10", stop="232.00", **stop)).order_id
    assert new_id != oid
    # The replacement (new id) is still an exit leg of the bracket, so a quantity change on it
    # is refused just as it was on the original.
    with pytest.raises(GuardRejectedError, match="changes the quantity"):
        g.replace_native_order(new_id, *_single("AAPL", qty="20", stop="232.00", **stop))
    assert sdk.cancelled_order_ids == [] and len(sdk.replace_requests) == (1 if live else 0)


@pytest.mark.parametrize("live", [False, True])
def test_path_a_bracket_exit_leg_price_change_is_atomic(live: bool) -> None:
    from schwab.orders.common import OrderType as SchwabOrderType
    from schwab.orders.equities import equity_sell_market

    sdk = MockPublicSdkClient()
    oid = _bracket_order(sdk, entry=False)
    c = SchwabCompatClient(
        sdk, default_account_id=ACCT,
        guard_config=GuardConfig(live=live, zero_dte_cutoff_et=None, replace_cancel_timeout_s=0.0),
    )
    spec = equity_sell_market("AAPL", 10).set_order_type(SchwabOrderType.STOP).set_stop_price("232.00")
    assert spec.build()["session"] == "NORMAL"  # schwab-py always sets one
    new_id = Utils.extract_order_id(c.replace_order(ACCT, oid, spec))
    assert c._last_guard_result.replace_mode == "atomic"
    # The replacement is a new order (as at Schwab and Public); the original reads REPLACED.
    assert new_id and new_id != oid
    assert c.get_order(oid, ACCT).json()["status"] == "REPLACED"
    back = c.get_order(new_id, ACCT).json()
    assert back["stopPrice"] == 232.0 and back["orderId"] == new_id
    assert back["status"] == "WORKING"
    if live:
        assert sdk.replace_requests[-1].stop_price == Decimal("232.00")
        assert sdk.replace_requests[-1].request_id == new_id

    spec_ext = equity_sell_market("AAPL", 10).set_order_type(SchwabOrderType.STOP).set_stop_price(
        "233.00").set_session(__import__("schwab").orders.common.Session.SEAMLESS)
    with pytest.raises(GuardRejectedError, match="changes the market session"):
        c.replace_order(ACCT, new_id, spec_ext)


# --- Third review: replace right after a live placement ---


class _LaggySdk(MockPublicSdkClient):
    """Public indexes new orders asynchronously: the first read after placement 404s."""

    def place_order(self, request: Any, account_id: str | None = None) -> Any:
        self.lag = 1
        return super().place_order(request, account_id)

    def get_order(self, order_id: str, account_id: str | None = None) -> Any:
        from public_api_sdk.exceptions import NotFoundError

        if getattr(self, "lag", 0) and order_id in self._orders_by_id:
            self.lag -= 1
            raise NotFoundError("not indexed yet", status_code=404)
        return super().get_order(order_id, account_id)


def test_live_replace_right_after_placement_retries_the_brief_404() -> None:
    sdk = _LaggySdk()
    g = _guard(sdk, live=True)
    oid = g.submit_native_order(*_single()).order_id
    assert g.replace_native_order(oid, *_single(limit="1.05")).replace_mode == "atomic"


# --- Third review: preflight binding ---


def test_preflight_with_the_same_legs_in_another_order_is_accepted() -> None:
    sdk = MockPublicSdkClient()
    order, pre = _spread()
    reversed_pre = pre.model_copy(update={"legs": list(reversed(pre.legs))})
    _guard(sdk, live=False).submit_native_order(order, reversed_pre)

    other_strike = pre.model_copy(update={"legs": [
        pre.legs[0].model_copy(update={"instrument": LegInstrument(
            symbol="SPY261217P00714000", type=LegInstrumentType.OPTION)}),
        pre.legs[1],
    ]})
    with pytest.raises(GuardRejectedError, match="legs"):
        _guard(sdk, live=False).submit_native_order(order, other_strike)


def test_preflight_expiration_and_session_must_match_the_order() -> None:
    import datetime as _dt

    from public_api_sdk import EquityMarketSession

    sdk = MockPublicSdkClient()
    g = _guard(sdk, live=False)
    when = _dt.datetime(2027, 1, 15, 21, 0, tzinfo=_dt.timezone.utc)
    gtd = OrderExpirationRequest(time_in_force=TimeInForce.GTD, expiration_time=when)
    order, pre = _single("AAPL", kind=InstrumentType.EQUITY, limit="240.00")
    with pytest.raises(GuardRejectedError, match="expiration"):
        g.submit_native_order(order.model_copy(update={"expiration": gtd}), pre)
    with pytest.raises(GuardRejectedError, match="equity_market_session"):
        g.submit_native_order(
            order.model_copy(update={"equity_market_session": EquityMarketSession.EXTENDED}), pre
        )
    # A GTD time computed separately for each request (microseconds apart) is the same order.
    later = gtd.model_copy(update={"expiration_time": when + _dt.timedelta(microseconds=750)})
    g.submit_native_order(
        order.model_copy(update={"expiration": gtd}), pre.model_copy(update={"expiration": later})
    )


# --- Third review: views look like the OrderV2 that live get_order returns ---


@pytest.mark.parametrize("which", ["spread", "single", "shadow"])
def test_dry_run_views_have_every_order_v2_field(which: str) -> None:
    from public_api_sdk.models.order import OrderV2

    sdk = MockPublicSdkClient()
    g = _guard(sdk, live=False)
    if which == "shadow":
        oid = _guard(sdk, live=True).submit_native_order(*_single()).order_id
        g.cancel_order(oid)
    else:
        oid = g.submit_native_order(*(_spread() if which == "spread" else _single())).order_id
    view = g.get_order(oid)
    assert set(OrderV2.model_fields) <= set(vars(view))
    for name in ("order_id", "instrument", "type", "side", "status"):
        assert getattr(view, name) is not None, name
    assert view.instrument.symbol


def test_dry_run_cancel_of_a_real_order_copies_every_field_of_it() -> None:
    from types import SimpleNamespace

    from public_api_sdk.models.order import OrderV2

    sdk = MockPublicSdkClient()
    oid = _guard(sdk, live=True).submit_native_order(*_spread(qty=4)).order_id
    real = sdk.get_order(oid)
    real.status = OrderStatus.PARTIALLY_FILLED
    real.filled_quantity = Decimal("1")
    real.average_price = Decimal("-0.24")
    real.trades = [SimpleNamespace(quantity=Decimal("1"), price=Decimal("-0.24"))]
    real.filled_at = dt.datetime(2026, 12, 17, 15, 1, tzinfo=dt.timezone.utc)
    real.last_modified = dt.datetime(2026, 12, 17, 15, 2, tzinfo=dt.timezone.utc)
    real.reject_reason = "partly rejected by the exchange"

    g = _guard(sdk, live=False)
    g.cancel_order(oid)
    view = g.get_order(oid)

    differ = {
        name for name in OrderV2.model_fields if getattr(view, name) != getattr(real, name, None)
    }
    assert differ == {"status", "closed_at", "last_modified"}
    assert view.status == OrderStatus.CANCELLED and view.closed_at is not None
    assert view.trades == real.trades and view.filled_at == real.filled_at
    assert view.reject_reason == real.reject_reason and view.dry_run is True
    assert sdk.get_order(oid).status == OrderStatus.PARTIALLY_FILLED  # the real order is untouched


# --- Third review: the same order_id in two accounts is two dry-run orders ---


def test_same_order_id_in_two_accounts_keeps_both_dry_run_orders() -> None:
    sdk = MockPublicSdkClient()
    g = _guard(sdk, live=False)
    order, pre = _single()
    g.submit_native_order(order, pre, account_id="ACCT_A")
    g.submit_native_order(order, pre, account_id="ACCT_B")
    g.cancel_order(order.order_id, account_id="ACCT_B")
    assert g.get_order(order.order_id, account_id="ACCT_A").status == OrderStatus.NEW
    assert g.get_order(order.order_id, account_id="ACCT_B").status == OrderStatus.CANCELLED
    assert g.simulated_order_ids("ACCT_A") == [order.order_id]


# --- Third review: audit problems never hide a broker write ---


def test_audit_path_that_cannot_be_written_fails_when_the_guard_is_built(tmp_path: Path) -> None:
    (tmp_path / "audit.jsonl").mkdir()
    with pytest.raises(OSError):
        _guard(MockPublicSdkClient(), live=True, tmp_path=tmp_path)


def test_audit_that_breaks_mid_session_warns_instead_of_hiding_a_placed_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk = MockPublicSdkClient()
    g = _guard(sdk, live=True, tmp_path=tmp_path)

    def broken(**record: Any) -> None:
        raise PermissionError("audit log is read-only now")

    monkeypatch.setattr(g, "_write_audit", broken)
    with pytest.warns(RuntimeWarning, match="audit"):
        res = g.submit_native_order(*_single())
    assert res.submitted and any("audit" in w for w in res.warnings)
    assert sdk.get_order(res.order_id).status == OrderStatus.NEW

    equity = g.submit_native_order(*_single("AAPL", kind=InstrumentType.EQUITY, limit="240.00"))
    with pytest.warns(RuntimeWarning):
        rep = g.replace_native_order(
            equity.order_id, *_single("AAPL", kind=InstrumentType.EQUITY, limit="241.00")
        )
    assert rep.submitted and rep.replace_mode == "cancel_then_place"


def test_dry_run_replace_blocked_by_raise_on_dry_run_is_audited(tmp_path: Path) -> None:
    from public_bot_migrate.exceptions import DryRunBlockedError

    sdk = MockPublicSdkClient()
    g = _guard(sdk, live=False, tmp_path=tmp_path)
    oid = g.submit_native_order(*_single()).order_id
    with pytest.raises(DryRunBlockedError):
        g.replace_native_order(oid, *_single(limit="1.05"), raise_on_dry_run=True)
    last = _audit(tmp_path)[-1]
    assert (last["action"], last["replaces"]) == ("dry_run_replace_preflight_passed", oid)
