"""Order responses recorded from Public (ids changed), read through the real SDK models.

They pin the shapes that the guard's replace logic and the Schwab read-back depend on.
"""

import dataclasses
import datetime as dt
import uuid
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from public_api_sdk import OpenCloseIndicator, OrderSide
from public_api_sdk.exceptions import ValidationError as ApiValidationError
from public_api_sdk.models.order import OrderClass, OrderV2, StopLoss
from schwab.orders.options import (
    bull_put_vertical_open,
    option_buy_to_open_limit,
    option_sell_to_close_limit,
)

from public_bot_migrate.compat.mock_sdk import MockPublicSdkClient
from public_bot_migrate.exceptions import GuardRejectedError
from public_bot_migrate.guard.engine import ExecutionGuard, GuardConfig, _atomic_eligible, _has_terms
from public_bot_migrate.translate.orders import translate_schwab_order
from public_bot_migrate.translate.responses import order_to_schwab_order

DAY = dt.date(2026, 11, 23)
OID = "1604d5a6-0000-4000-8000-f8f45a28ecbd"


def _leg(symbol: str, side: str) -> dict[str, Any]:
    return {
        "instrument": {"symbol": symbol, "type": "OPTION"},
        "side": side, "openCloseIndicator": "OPEN", "ratioQuantity": 1,
    }


def _recorded(limit: str, replaced_at: str | None) -> OrderV2:
    """A resting SPXW put credit spread, before and after a price-only replace."""
    return OrderV2(**{
        "orderId": OID, "bracketId": None,
        "instrument": {"symbol": "SPX-INDEX", "type": "MULTI_LEG_INSTRUMENT"},
        "createdAt": "2026-11-23T20:40:31.125449010Z", "type": "LIMIT", "side": "BUY",
        "status": "NEW", "quantity": "1", "notionalValue": None,
        "expiration": {"timeInForce": "DAY", "expirationTime": None}, "limitPrice": limit,
        "stopPrice": None, "closedAt": None, "openCloseIndicator": None, "filledQuantity": "0",
        "averagePrice": "0.00",
        "legs": [_leg("SPXW270917P06530000", "SELL"), _leg("SPXW270917P06480000", "BUY")],
        "equityMarketSession": "REGULAR", "filledAt": None, "replacedAt": replaced_at,
        "lastModified": None, "trades": [], "rejectReason": None,
    })


def _credit(price: str, qty: int = 1) -> Any:
    return translate_schwab_order(bull_put_vertical_open(
        "SPXW  270917P06480000", "SPXW  270917P06530000", qty, price
    ))


def test_recorded_spread_is_replaced_atomically_and_its_terms_are_recognised() -> None:
    before = _recorded("-20.00", None)
    after = _recorded("-19.00", "2026-11-23T20:40:34.120Z")
    new = _credit("19.00")
    assert _atomic_eligible(before, new)
    assert not _has_terms(before, new, DAY) and _has_terms(after, new, DAY)
    assert not _has_terms(after, _credit("19.00", qty=2), DAY)


def test_recorded_spread_reads_back_as_a_credit() -> None:
    back = order_to_schwab_order(_recorded("-20.00", None))
    assert (back["orderType"], back["price"], back["status"]) == ("NET_CREDIT", 20.0, "WORKING")
    assert [leg["instruction"] for leg in back["orderLegCollection"]] == [
        "SELL_TO_OPEN", "BUY_TO_OPEN"
    ]


@pytest.mark.parametrize("credit", [True, False])
def test_mock_reports_a_spread_the_way_public_does(credit: bool) -> None:
    real, sdk = _recorded("-20.00", None), MockPublicSdkClient()
    request = _credit("20.00").order_request
    if not credit:
        request = request.model_copy(update={"limit_price": Decimal("20.00")})
    sdk.place_multileg_order(request)
    mock = sdk.get_order(request.order_id)
    assert (mock.instrument.symbol, mock.side.value) == (real.instrument.symbol, real.side.value)
    assert mock.open_close_indicator is None and mock.quantity == real.quantity
    assert mock.equity_market_session == real.equity_market_session.value


# --- Options that expire today: Public reports a DAY order as GTD ---

EXPIRY = dt.date(2026, 12, 7)


def _same_day(limit: str = "1.00", **changes: Any) -> OrderV2:
    return OrderV2(**{
        "orderId": OID, "bracketId": None,
        "instrument": {"symbol": "SPY261207C00700000", "type": "OPTION"},
        "createdAt": "2026-12-07T19:50:00Z", "type": "LIMIT", "side": "BUY", "status": "NEW",
        "quantity": "1", "limitPrice": limit, "openCloseIndicator": "OPEN", "legs": None,
        "expiration": {"timeInForce": "GTD", "expirationTime": "2026-12-07T21:01:00Z"},
        "equityMarketSession": "REGULAR", "trades": [], **changes,
    })


def _day_buy(symbol: str = "SPY   261207C00700000") -> Any:
    return translate_schwab_order(option_buy_to_open_limit(symbol, 1, "1.00"))


def test_day_order_in_an_expiring_option_is_recognised_as_gtd() -> None:
    new = _day_buy()
    assert _has_terms(_same_day(), new, EXPIRY)
    assert not _has_terms(_same_day("0.95"), new, EXPIRY)
    assert not _has_terms(_same_day(), new, EXPIRY - dt.timedelta(days=1))
    later = {"timeInForce": "GTD", "expirationTime": "2026-12-08T21:01:00Z"}
    assert not _has_terms(_same_day(expiration=later), new, EXPIRY)


def test_day_order_in_an_expiring_option_reads_back_as_day() -> None:
    back = order_to_schwab_order(_same_day())
    assert back["duration"] == "DAY" and "cancelTime" not in back
    earlier = order_to_schwab_order(_same_day(createdAt="2026-12-04T19:50:00Z"))
    assert earlier["duration"] == "GOOD_TILL_CANCEL"


def _today_order(price: str, today: dt.date) -> Any:
    symbol = f"SPY   {today:%y%m%d}C00700000"
    return translate_schwab_order(option_buy_to_open_limit(symbol, 1, price))


@pytest.mark.parametrize("live", [True, False])
def test_same_day_price_walk_is_confirmed_without_warnings(live: bool) -> None:
    today = dt.datetime.now(ZoneInfo("America/New_York")).date()
    sdk = MockPublicSdkClient()
    guard = ExecutionGuard(sdk, GuardConfig(live=live, zero_dte_cutoff_et=None))
    oid = guard.submit_translated(_today_order("1.00", today)).order_id
    for price in ("1.05", "1.10"):
        res = guard.replace_translated(oid, _today_order(price, today))
        assert (res.order_id, res.replace_mode, res.warnings) == (oid, "atomic", ())
        order = guard.get_order(oid)
        assert order.limit_price == Decimal(price)
        assert order.expiration.time_in_force.value == "GTD"  # as Public reports it


@pytest.mark.parametrize("live", [True, False])
def test_same_day_bracket_exit_can_be_moved_with_a_day_order(live: bool) -> None:
    today = dt.datetime.now(ZoneInfo("America/New_York")).date()
    sdk = MockPublicSdkClient()
    entry = _today_order("1.00", today).order_request
    sdk.place_order(entry)
    exit_ = SimpleNamespace(**{
        **vars(sdk.get_order(entry.order_id)), "order_id": str(uuid.uuid4()),
        "bracket_id": str(uuid.uuid4()), "side": OrderSide.SELL, "limit_price": Decimal("2.00"),
        "open_close_indicator": OpenCloseIndicator.CLOSE,
    })
    sdk._orders_by_id[exit_.order_id] = exit_
    symbol = f"SPY   {today:%y%m%d}C00700000"
    guard = ExecutionGuard(sdk, GuardConfig(live=live, zero_dte_cutoff_et=None))
    res = guard.replace_translated(
        exit_.order_id, translate_schwab_order(option_sell_to_close_limit(symbol, 1, "2.10"))
    )
    assert (res.order_id, res.replace_mode, res.warnings) == (exit_.order_id, "atomic", ())


def test_same_day_order_with_an_earlier_end_keeps_it() -> None:
    early = {"timeInForce": "GTD", "expirationTime": "2026-12-07T16:00:00Z"}  # 11:00 in New York
    order = _same_day(expiration=early)
    assert not _has_terms(order, _day_buy(), EXPIRY)
    back = order_to_schwab_order(order)
    assert back["duration"] == "GOOD_TILL_CANCEL" and back["cancelTime"].startswith("2026-12-07T16:00")


@pytest.mark.parametrize("end", ["20:31", "21:01", "21:16"])
def test_every_recorded_same_day_end_counts_as_day(end: str) -> None:
    order = _same_day(expiration={"timeInForce": "GTD", "expirationTime": f"2026-12-07T{end}:00Z"})
    assert _has_terms(order, _day_buy(), EXPIRY)


def _with_stop(plain: Any, **changes: Any) -> Any:
    entry = plain.order_request.model_copy(update={
        "order_class": OrderClass.OTO, "stop_loss": StopLoss(stop_price=Decimal("0.50")), **changes,
    })
    return dataclasses.replace(plain, order_request=entry)


@pytest.mark.parametrize("placed_by", ["submit", "replace"])
def test_new_bracket_entry_is_never_replaced_even_before_its_bracket_id_shows(placed_by: str) -> None:
    sdk = MockPublicSdkClient()
    guard = ExecutionGuard(sdk, GuardConfig(live=True, zero_dte_cutoff_et=None))
    symbol = "SPY   270115C00700000"
    if placed_by == "submit":
        oid = guard.submit_translated(_with_stop(_day_buy(symbol))).order_id
    else:
        first = guard.submit_translated(_day_buy(symbol)).order_id
        oid = guard.replace_translated(first, _with_stop(_day_buy(symbol))).order_id
    cancelled = list(sdk.cancelled_order_ids)
    sdk._orders_by_id[oid].bracket_id = None
    with pytest.raises(GuardRejectedError, match="entry of a bracket"):
        guard.replace_translated(oid, _day_buy(symbol))
    assert sdk.cancelled_order_ids == cancelled and sdk.replace_requests == []


def test_plain_order_under_the_id_of_a_refused_bracket_can_be_replaced() -> None:
    sdk = MockPublicSdkClient()
    guard = ExecutionGuard(sdk, GuardConfig(live=True, zero_dte_cutoff_et=None))
    plain, place = _day_buy("SPY   270115C00700000"), sdk.place_order

    def refuse(*_: Any, **__: Any) -> Any:
        raise ApiValidationError("no brackets", 400, {})

    sdk.place_order = refuse  # type: ignore[method-assign]
    with pytest.raises(ApiValidationError):
        guard.submit_translated(_with_stop(plain))
    sdk.place_order = place  # type: ignore[method-assign]
    oid = guard.submit_translated(plain).order_id
    assert guard.replace_translated(oid, _day_buy("SPY   270115C00700000")).submitted
