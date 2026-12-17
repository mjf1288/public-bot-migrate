"""Tests for translating real schwab-py OrderBuilder specs into Public SDK requests."""

from decimal import Decimal

import pytest
from public_api_sdk import (
    InstrumentType,
    LegInstrumentType,
    MultilegOrderRequest,
    OpenCloseIndicator,
    OrderRequest,
    OrderSide,
    OrderType,
    TimeInForce,
)
from schwab.orders.common import (
    ComplexOrderStrategyType,
    Duration,
    OptionInstruction,
    OrderStrategyType,
    Session,
    one_cancels_other,
)
from schwab.orders.common import OrderType as SchwabOrderType
from schwab.orders.equities import equity_buy_limit, equity_sell_short_limit
from schwab.orders.generic import OrderBuilder
from schwab.orders.options import (
    bull_call_vertical_open,
    bull_put_vertical_open,
    option_sell_to_open_limit,
)

from public_bot_migrate.exceptions import UnsupportedOrderError
from public_bot_migrate.translate.orders import translate_schwab_order


def test_bull_put_credit_spread_signs_negative_limit_price() -> None:
    spec = bull_put_vertical_open(
        long_put_symbol="SPY   261217P00710000",
        short_put_symbol="SPY   261217P00713000",
        quantity=2,
        net_credit="0.25",
    )
    translated = translate_schwab_order(spec)
    assert translated.is_multileg is True
    assert isinstance(translated.order_request, MultilegOrderRequest)
    assert translated.order_request.limit_price == Decimal("-0.25")
    assert translated.order_request.quantity == 2
    assert translated.total_contracts == 4
    assert translated.underlying_symbols == ("SPY",)
    syms = {leg.instrument.symbol for leg in translated.order_request.legs}
    assert syms == {"SPY261217P00710000", "SPY261217P00713000"}


def test_bull_call_debit_spread_keeps_positive_limit_price() -> None:
    spec = bull_call_vertical_open(
        long_call_symbol="SPY   261217C00715000",
        short_call_symbol="SPY   261217C00720000",
        quantity=1,
        net_debit="2.10",
    )
    translated = translate_schwab_order(spec)
    assert isinstance(translated.order_request, MultilegOrderRequest)
    assert translated.order_request.limit_price == Decimal("2.10")


def test_four_leg_iron_condor_order_builder() -> None:
    builder = (
        OrderBuilder()
        .set_order_type(SchwabOrderType.NET_CREDIT)
        .set_price("0.55")
        .set_session(Session.NORMAL)
        .set_duration(Duration.DAY)
        .set_order_strategy_type(OrderStrategyType.SINGLE)
        .set_complex_order_strategy_type(ComplexOrderStrategyType.IRON_CONDOR)
        .add_option_leg(OptionInstruction.SELL_TO_OPEN, "SPY   261217P00713000", 3)
        .add_option_leg(OptionInstruction.BUY_TO_OPEN, "SPY   261217P00710000", 3)
        .add_option_leg(OptionInstruction.SELL_TO_OPEN, "SPY   261217C00719000", 3)
        .add_option_leg(OptionInstruction.BUY_TO_OPEN, "SPY   261217C00722000", 3)
    )
    translated = translate_schwab_order(builder)
    assert translated.is_multileg is True
    assert isinstance(translated.order_request, MultilegOrderRequest)
    assert translated.order_request.quantity == 3
    assert len(translated.order_request.legs) == 4
    assert all(leg.ratio_quantity == 1 for leg in translated.order_request.legs)
    assert translated.order_request.limit_price == Decimal("-0.55")
    assert translated.total_contracts == 12


def test_single_leg_option_and_gtc_maps_to_gtd_with_warning() -> None:
    spec = option_sell_to_open_limit("SPY   261217C00720000", 2, "0.30").set_duration(
        Duration.GOOD_TILL_CANCEL
    )
    with pytest.warns(UserWarning, match="mapped to Public GTD"):
        translated = translate_schwab_order(spec)
    assert translated.is_multileg is False
    assert isinstance(translated.order_request, OrderRequest)
    assert translated.order_request.instrument.type == InstrumentType.OPTION
    assert translated.order_request.order_side == OrderSide.SELL
    assert translated.order_request.open_close_indicator == OpenCloseIndicator.OPEN
    assert translated.order_request.expiration.time_in_force == TimeInForce.GTD
    assert translated.order_request.expiration.expiration_time is not None


def test_equity_orders_and_short_sell() -> None:
    buy_spec = equity_buy_limit("AAPL", 10, "240.00").set_session(Session.SEAMLESS)
    t_buy = translate_schwab_order(buy_spec)
    assert isinstance(t_buy.order_request, OrderRequest)
    assert t_buy.order_request.instrument.type == InstrumentType.EQUITY
    assert t_buy.order_request.order_type == OrderType.LIMIT

    short_spec = equity_sell_short_limit("AAPL", 10, "250.00")
    t_short = translate_schwab_order(short_spec)
    assert isinstance(t_short.order_request, OrderRequest)
    assert t_short.order_request.order_side == OrderSide.SELL
    assert t_short.order_request.open_close_indicator == OpenCloseIndicator.OPEN


def test_covered_call_buy_write_one_equity_leg_allowed() -> None:
    spec = {
        "orderStrategyType": "SINGLE",
        "orderType": "NET_DEBIT",
        "price": "715.50",
        "duration": "DAY",
        "orderLegCollection": [
            {
                "instruction": "BUY",
                "quantity": 100,
                "instrument": {"symbol": "SPY", "assetType": "EQUITY"},
            },
            {
                "instruction": "SELL_TO_OPEN",
                "quantity": 1,
                "instrument": {"symbol": "SPY   261217C00720000", "assetType": "OPTION"},
            },
        ],
    }
    translated = translate_schwab_order(spec)
    assert translated.is_multileg is True
    assert isinstance(translated.order_request, MultilegOrderRequest)
    types = [leg.instrument.type for leg in translated.order_request.legs]
    assert types == [LegInstrumentType.EQUITY, LegInstrumentType.OPTION]
    assert translated.order_request.legs[0].ratio_quantity == 100
    assert translated.order_request.legs[1].ratio_quantity == 1


def test_oco_and_multileg_market_raise_unsupported() -> None:
    o1 = option_sell_to_open_limit("SPY   261217C00720000", 1, "0.30")
    o2 = option_sell_to_open_limit("SPY   261217C00721000", 1, "0.20")
    with pytest.raises(UnsupportedOrderError, match="OCO"):
        translate_schwab_order(one_cancels_other(o1, o2))

    bad_multi = {
        "orderStrategyType": "SINGLE",
        "orderType": "MARKET",
        "duration": "DAY",
        "orderLegCollection": [
            {
                "instruction": "SELL_TO_OPEN",
                "quantity": 1,
                "instrument": {"symbol": "SPY261217P00713000", "assetType": "OPTION"},
            },
            {
                "instruction": "BUY_TO_OPEN",
                "quantity": 1,
                "instrument": {"symbol": "SPY261217P00710000", "assetType": "OPTION"},
            },
        ],
    }
    with pytest.raises(UnsupportedOrderError, match="MARKET"):
        translate_schwab_order(bad_multi)
