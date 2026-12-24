"""Fifth review: Schwab order keys the kit must not drop, read-backs schwab-py can repeat,
CompatResponse.json like httpx, datetime chain bounds, and share quantities Public can take."""

import copy
import datetime as dt
import inspect
import json
import sys
import types
from decimal import Decimal
from typing import Any

import httpx
import pytest
from public_api_sdk import InstrumentType, MultilegOrderRequest, OrderRequest
from schwab.orders import common as C
from schwab.orders import equities as schwab_equities
from schwab.orders import options as schwab_options
from schwab.orders.generic import OrderBuilder

from public_bot_migrate.compat.client import SchwabCompatClient, Utils
from public_bot_migrate.compat.mock_sdk import MockPublicSdkClient
from public_bot_migrate.compat.response import CompatResponse
from public_bot_migrate.exceptions import UnsupportedOrderError
from public_bot_migrate.guard.config import GuardConfig
from public_bot_migrate.intent import AssetKind
from public_bot_migrate.translate.orders import translate_schwab_order
from public_bot_migrate.translate.public import build_public_order
from public_bot_migrate.translate.schwab import parse_schwab_order

ACCT = "ACC123456"
EXP = "270115"
P1, P2 = f"SPY   {EXP}P00710000", f"SPY   {EXP}P00713000"
C1, C2 = f"SPY   {EXP}C00715000", f"SPY   {EXP}C00720000"
C3, C4 = f"SPY   {EXP}C00725000", f"SPY   {EXP}C00730000"
FIXED_ID = "00000000-0000-4000-8000-000000000000"


def _client(sdk: MockPublicSdkClient, *, live: bool) -> SchwabCompatClient:
    return SchwabCompatClient(
        sdk,
        default_account_id=ACCT,
        guard_config=GuardConfig(live=live, zero_dte_cutoff_et=None, replace_cancel_timeout_s=0.0),
    )


def _leg(instruction: str, symbol: str, quantity: Any, asset_type: str | None = None, **extra: Any) -> dict:
    instrument: dict[str, Any] = {"symbol": symbol}
    if asset_type:
        instrument["assetType"] = asset_type
    return {"instruction": instruction, "quantity": quantity, "instrument": instrument, **extra}


def _equity(**overrides: Any) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "orderType": "LIMIT",
        "price": "240.00",
        "duration": "DAY",
        "session": "NORMAL",
        "orderStrategyType": "SINGLE",
        "orderLegCollection": [_leg("BUY", "AAPL", 10, "EQUITY")],
    }
    spec.update(overrides)
    return spec


def _spread(**overrides: Any) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "orderType": "NET_DEBIT",
        "price": "1.10",
        "duration": "DAY",
        "orderStrategyType": "SINGLE",
        "orderLegCollection": [
            _leg("BUY_TO_OPEN", C1, 2, "OPTION"),
            _leg("SELL_TO_OPEN", C2, 2, "OPTION"),
        ],
    }
    spec.update(overrides)
    return spec


def _with_leg_field(spec: dict[str, Any], **fields: Any) -> dict[str, Any]:
    spec = copy.deepcopy(spec)
    spec["orderLegCollection"][0].update(fields)
    return spec


def _refused_everywhere(spec: Any, match: str) -> None:
    """The spec raises UnsupportedOrderError in dry-run and live, and nothing reaches Public."""
    for live in (False, True):
        sdk = MockPublicSdkClient()
        with pytest.raises(UnsupportedOrderError, match=match):
            _client(sdk, live=live).place_order(ACCT, spec)
        assert sdk.broker_write_count == 0 and sdk.preflight_calls == []


def _wire(spec: Any) -> dict[str, Any]:
    """The Public order request a spec becomes (fixed id, so two specs can be compared)."""
    request = translate_schwab_order(spec, order_id=FIXED_ID).order_request
    return request.model_dump(mode="json", by_alias=True, exclude_none=True)


# --- 1: order keys the kit would drop are refused, read-back keys are ignored ---


@pytest.mark.parametrize("quantity_type", ["DOLLARS", "ALL_SHARES", "dollars"])
def test_leg_quantity_type_other_than_shares_is_refused(quantity_type: str) -> None:
    spec = _with_leg_field(_equity(orderType="MARKET"), quantityType=quantity_type, quantity=500)
    _refused_everywhere(spec, "quantityType")


@pytest.mark.parametrize("quantity_type", ["SHARES", None, ""])
def test_leg_quantity_type_shares_or_absent_is_accepted(quantity_type: Any) -> None:
    assert _wire(_with_leg_field(_equity(), quantityType=quantity_type)) == _wire(_equity())


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("releaseTime", "2026-12-18T14:35:00+0000"),
        ("taxLotMethod", "SPECIFIC_LOT"),
    ],
)
def test_release_time_and_tax_lot_method_are_refused(name: str, value: str) -> None:
    _refused_everywhere(_equity(**{name: value}), name)
    assert parse_schwab_order(_equity(**{name: None}))  # an empty value carries no term


@pytest.mark.parametrize(("name", "value"), [("divCapGains", "REINVEST"), ("toSymbol", "VTSAX")])
def test_mutual_fund_leg_terms_are_refused(name: str, value: str) -> None:
    _refused_everywhere(_with_leg_field(_equity(), **{name: value}), name)


@pytest.mark.parametrize(
    "asset_type",
    ["MUTUAL_FUND", "FIXED_INCOME", "FUTURE", "FOREX", "CURRENCY", "INDEX", "CASH_EQUIVALENT",
     "PRODUCT", "SOMETHING_NEW"],
)
def test_asset_types_the_kit_cannot_place_are_refused_not_sent_as_equity(asset_type: str) -> None:
    spec = _equity()
    spec["orderLegCollection"] = [_leg("BUY", "912797LB1", 10, asset_type)]
    _refused_everywhere(spec, f"assetType {asset_type}")
    by_leg_type = _equity()
    by_leg_type["orderLegCollection"] = [_leg("BUY", "VFIAX", 10, orderLegType=asset_type)]
    _refused_everywhere(by_leg_type, f"orderLegType {asset_type}")


def test_etf_asset_type_is_placed_as_equity() -> None:
    spec = _equity()
    spec["orderLegCollection"] = [_leg("BUY", "SPY", 10, "COLLECTIVE_INVESTMENT")]
    t = translate_schwab_order(spec)
    assert isinstance(t.order_request, OrderRequest)
    assert t.order_request.instrument.type is InstrumentType.EQUITY
    assert t.order_request.instrument.symbol == "SPY"


@pytest.mark.parametrize(
    ("leg_type", "asset_type", "ok"),
    [("EQUITY", "EQUITY", True), ("EQUITY", "COLLECTIVE_INVESTMENT", True), ("OPTION", "OPTION", True),
     ("OPTION", "EQUITY", False), ("EQUITY", "OPTION", False)],
)
def test_order_leg_type_must_agree_with_the_instrument(leg_type: str, asset_type: str, ok: bool) -> None:
    symbol = C1 if asset_type == "OPTION" else "SPY"
    instruction = "BUY_TO_OPEN" if asset_type == "OPTION" else "BUY"
    spec = _equity(price="1.00")
    spec["orderLegCollection"] = [_leg(instruction, symbol, 1, asset_type, orderLegType=leg_type)]
    if ok:
        parse_schwab_order(spec)
    else:
        _refused_everywhere(spec, "orderLegType")


@pytest.mark.parametrize(
    ("leg_type", "symbol", "asset"),
    [("EQUITY", "SPY", AssetKind.EQUITY), ("COLLECTIVE_INVESTMENT", "SPY", AssetKind.EQUITY),
     ("OPTION", C1, AssetKind.OPTION)],
)
def test_order_leg_type_alone_decides_option_or_equity(leg_type: str, symbol: str, asset: AssetKind) -> None:
    spec = _equity(price="1.00")
    instruction = "BUY_TO_OPEN" if asset is AssetKind.OPTION else "BUY"
    spec["orderLegCollection"] = [_leg(instruction, symbol, 1, orderLegType=leg_type)]
    assert parse_schwab_order(spec).legs[0].asset is asset


@pytest.mark.parametrize(
    ("asset_type", "leg_type", "symbol", "match"),
    [
        (None, "EQUITY", C1, "orderLegType EQUITY"),
        (None, "COLLECTIVE_INVESTMENT", C1, "orderLegType COLLECTIVE_INVESTMENT"),
        ("EQUITY", None, C1, "assetType EQUITY"),
        ("EQUITY", "EQUITY", C1, "assetType EQUITY"),
        ("COLLECTIVE_INVESTMENT", None, C1, "assetType COLLECTIVE_INVESTMENT"),
        ("EQUITY", None, "SPY270115C00715000", "assetType EQUITY"),  # Public's compact OSI
        ("EQUITY", None, "SPY_011527C715", "assetType EQUITY"),  # legacy tda-api symbol
    ],
)
def test_equity_leg_with_an_option_symbol_is_refused(
    asset_type: str | None, leg_type: str | None, symbol: str, match: str
) -> None:
    extra = {"orderLegType": leg_type} if leg_type else {}
    for instruction in ("BUY", "BUY_TO_OPEN"):
        spec = _equity(price="1.00")
        spec["orderLegCollection"] = [_leg(instruction, symbol, 1, asset_type, **extra)]
        with pytest.raises(UnsupportedOrderError, match=f"{match} but its symbol") as caught:
            parse_schwab_order(spec)
        assert "assetType OPTION" in (caught.value.hint or "")
        _refused_everywhere(spec, "is an option symbol")


def test_option_symbol_with_no_type_is_still_an_option() -> None:
    spec = _equity(price="1.00")
    spec["orderLegCollection"] = [_leg("BUY_TO_OPEN", C1, 1)]
    assert parse_schwab_order(spec).legs[0].asset is AssetKind.OPTION


@pytest.mark.parametrize(
    ("where", "key"),
    [("top", "trailingStopPercent"), ("top", "allOrNone"), ("leg", "ratio"), ("leg", "amount")],
)
def test_unknown_keys_are_refused_and_named(where: str, key: str) -> None:
    spec = _equity(**{key: 1}) if where == "top" else _with_leg_field(_equity(), **{key: 1})
    with pytest.raises(UnsupportedOrderError, match=key) as caught:
        parse_schwab_order(spec)
    assert "Public cannot express it" in (caught.value.hint or "")
    _refused_everywhere(spec, key)


def test_unknown_key_with_no_value_carries_no_term() -> None:
    spec = _with_leg_field(_equity(someField=None, other=""), legNote=[])
    assert _wire(spec) == _wire(_equity())


_READ_BACK = {
    "orderId": 123456789,
    "status": "WORKING",
    "statusDescription": "working",
    "filledQuantity": 0.0,
    "remainingQuantity": 10.0,
    "averagePrice": 0.0,
    "enteredTime": "2026-12-17T15:00:00+0000",
    "closeTime": "2026-12-17T21:00:00+0000",
    "cancelable": True,
    "editable": True,
    "tag": "API_TOS:bot",
    "accountNumber": "12345678",
    "orderActivityCollection": [{"activityType": "EXECUTION"}],
    "replacingOrderCollection": [{"orderId": 1}],
    "dryRun": True,
    "replacedBy": "abc",
}


def test_read_back_keys_do_not_change_the_order() -> None:
    spec = _equity(**_READ_BACK)
    spec = _with_leg_field(spec, legId=1, orderLegType="EQUITY", positionEffect="OPENING")
    assert _wire(spec) == _wire(_equity())


@pytest.mark.parametrize(
    ("instruction", "symbol", "effect"),
    [("BUY", "AAPL", "OPENING"), ("SELL", "AAPL", "CLOSING"), ("SELL_SHORT", "AAPL", "OPENING"),
     ("BUY_TO_COVER", "AAPL", "CLOSING"), ("BUY_TO_OPEN", C1, "OPENING"),
     ("SELL_TO_CLOSE", C1, "CLOSING"), ("BUY", "AAPL", "AUTOMATIC"), ("SELL_TO_OPEN", C1, "AUTOMATIC")],
)
def test_position_effect_that_agrees_with_the_instruction_is_accepted(
    instruction: str, symbol: str, effect: str
) -> None:
    plain = _equity(price="1.00")
    plain["orderLegCollection"] = [_leg(instruction, symbol, 1)]
    assert _wire(_with_leg_field(plain, positionEffect=effect)) == _wire(plain)


@pytest.mark.parametrize(
    ("instruction", "symbol", "effect"),
    [("BUY", "AAPL", "CLOSING"), ("SELL", "AAPL", "OPENING"), ("SELL_SHORT", "AAPL", "CLOSING"),
     ("BUY_TO_COVER", "AAPL", "OPENING"), ("BUY_TO_OPEN", C1, "CLOSING"),
     ("SELL_TO_CLOSE", C1, "OPENING")],
)
def test_position_effect_that_contradicts_the_instruction_is_refused(
    instruction: str, symbol: str, effect: str
) -> None:
    spec = _equity(price="1.00")
    spec["orderLegCollection"] = [_leg(instruction, symbol, 1, positionEffect=effect)]
    _refused_everywhere(spec, "contradicts")


def test_unknown_position_effect_is_refused() -> None:
    _refused_everywhere(_with_leg_field(_equity(), positionEffect="SOMETIMES"), "positionEffect")


@pytest.mark.parametrize(
    ("spec", "quantity"),
    [(_equity(), 10), (_equity(), "10.0"), (_spread(), 2), (_spread(), 1)],
    ids=["single", "single-str", "spread-units", "spread-one"],
)
def test_top_level_quantity_that_fits_the_legs_is_accepted(spec: dict, quantity: Any) -> None:
    assert _wire(dict(spec, quantity=quantity)) == _wire(spec)


@pytest.mark.parametrize(
    ("spec", "quantity"),
    [(_equity(), 5), (_equity(), 0), (_spread(), 3), (_spread(), 4), (_spread(), -2),
     (_spread(), "1e-30")],
    ids=["single-less", "single-zero", "spread-not-dividing", "spread-more", "negative", "tiny"],
)
def test_top_level_quantity_that_contradicts_the_legs_is_refused(spec: dict, quantity: Any) -> None:
    _refused_everywhere(dict(spec, quantity=quantity), "does not match the leg quantities")


def test_ratio_spread_with_units_in_quantity_and_ratios_in_legs_is_refused() -> None:
    # Read as Schwab means it, the legs are absolute: 1 and 2 contracts. A bot that meant
    # 3 units of a 1x2 ratio would get a third of its order, so the mismatch is refused.
    spec = _spread(quantity=3)
    spec["orderLegCollection"][1]["quantity"] = 2
    spec["orderLegCollection"][0]["quantity"] = 1
    _refused_everywhere(spec, "does not match")


@pytest.mark.parametrize(
    ("strategy", "legs", "ok"),
    [("NONE", 1, True), ("NONE", 2, True), ("VERTICAL", 2, True), ("CUSTOM", 2, True),
     ("CUSTOM", 4, True), ("IRON_CONDOR", 4, True), ("BUTTERFLY", 3, True), ("BUTTERFLY", 4, True),
     ("VERTICAL", 1, False), ("CUSTOM", 1, False), ("IRON_CONDOR", 2, False), ("BUTTERFLY", 2, False),
     ("MUTUAL_FUND_SWAP", 2, False), ("SOMETHING_NEW", 2, False)],
)
def test_complex_strategy_type_must_fit_the_legs(strategy: str, legs: int, ok: bool) -> None:
    options = [
        _leg("BUY_TO_OPEN", C1, 1, "OPTION"),
        _leg("SELL_TO_OPEN", C2, 1, "OPTION"),
        _leg("SELL_TO_OPEN", C3, 1, "OPTION"),
        _leg("BUY_TO_OPEN", C4, 1, "OPTION"),
    ][:legs]
    spec = _spread(orderLegCollection=options, complexOrderStrategyType=strategy)
    if legs == 1:
        spec["orderType"] = "LIMIT"
    if ok:
        assert _wire(spec) == _wire({k: v for k, v in spec.items() if k != "complexOrderStrategyType"})
    else:
        _refused_everywhere(spec, "complexOrderStrategyType")


@pytest.mark.parametrize("name", ["destinationLinkName", "requestedDestination"])
def test_routing_destination_is_refused_unless_auto(name: str) -> None:
    _refused_everywhere(_equity(**{name: "NYSE"}), name)
    assert _wire(_equity(**{name: "AUTO"})) == _wire(_equity())
    assert _wire(_equity(**{name: None})) == _wire(_equity())
    builder = schwab_equities.equity_buy_limit("AAPL", 10, "240.00").set_destination_link_name(
        C.Destination.AUTO
    )
    parse_schwab_order(builder)
    _refused_everywhere(
        schwab_equities.equity_buy_limit("AAPL", 10, "240.00").set_destination_link_name(C.Destination.CBOE),
        "destinationLinkName",
    )


def _every_builder() -> dict[str, Any]:
    """Every order builder schwab-py ships, plus OrderBuilder with each common term set."""
    cases: dict[str, Any] = {}
    for name, fn in inspect.getmembers(schwab_equities, inspect.isfunction):
        if fn.__module__ == schwab_equities.__name__:
            n = len(inspect.signature(fn).parameters)
            cases[name] = fn("AAPL", 10) if n == 2 else fn("AAPL", 10, "245.50")
    for name, fn in inspect.getmembers(schwab_options, inspect.isfunction):
        if fn.__module__ != schwab_options.__name__ or name.startswith("_"):
            continue
        if "vertical" in name:
            cases[name] = fn(*((P1, P2) if "put" in name else (C1, C2)), 3, "1.10")
        else:
            n = len(inspect.signature(fn).parameters)
            cases[name] = fn(C1, 2) if n == 2 else fn(C1, 2, "1.25")
    cases["option_symbol"] = schwab_options.option_buy_to_open_limit(
        schwab_options.OptionSymbol("SPY", dt.date(2027, 1, 15), "C", "715").build(), 1, "1.00"
    )
    cases["stop_gtc_seamless"] = (
        OrderBuilder().set_order_type(C.OrderType.STOP).set_stop_price("240.00")
        .set_session(C.Session.SEAMLESS).set_duration(C.Duration.GOOD_TILL_CANCEL)
        .set_order_strategy_type(C.OrderStrategyType.SINGLE).set_stop_type(C.StopType.STANDARD)
        .add_equity_leg(C.EquityInstruction.SELL, "AAPL", 5)
    )
    cases["stop_limit"] = (
        OrderBuilder().set_order_type(C.OrderType.STOP_LIMIT).set_price("239.50")
        .set_stop_price("240.00").set_session(C.Session.NORMAL).set_duration(C.Duration.DAY)
        .add_equity_leg(C.EquityInstruction.SELL, "AAPL", 5)
    )
    cases["iron_condor"] = (
        OrderBuilder().set_order_type(C.OrderType.NET_CREDIT).set_price("2.00")
        .set_complex_order_strategy_type(C.ComplexOrderStrategyType.IRON_CONDOR).set_quantity(1)
        .set_session(C.Session.NORMAL).set_duration(C.Duration.DAY)
        .set_order_strategy_type(C.OrderStrategyType.SINGLE)
        .add_option_leg(C.OptionInstruction.BUY_TO_OPEN, P1, 1)
        .add_option_leg(C.OptionInstruction.SELL_TO_OPEN, P2, 1)
        .add_option_leg(C.OptionInstruction.SELL_TO_OPEN, C1, 1)
        .add_option_leg(C.OptionInstruction.BUY_TO_OPEN, C2, 1)
    )
    cases["custom_ratio"] = (
        OrderBuilder().set_order_type(C.OrderType.NET_DEBIT).set_price("0.50")
        .set_complex_order_strategy_type(C.ComplexOrderStrategyType.CUSTOM).set_quantity(2)
        .add_option_leg(C.OptionInstruction.BUY_TO_OPEN, C1, 2)
        .add_option_leg(C.OptionInstruction.SELL_TO_OPEN, C2, 4)
    )
    cases["covered_call"] = (
        OrderBuilder().set_order_type(C.OrderType.NET_DEBIT).set_price("240.00")
        .set_complex_order_strategy_type(C.ComplexOrderStrategyType.COVERED).set_quantity(1)
        .add_equity_leg(C.EquityInstruction.BUY, "SPY", 100)
        .add_option_leg(C.OptionInstruction.SELL_TO_OPEN, C2, 1)
    )
    cases["strings_not_enums"] = (
        OrderBuilder(enforce_enums=False).set_order_type("LIMIT").set_price("1.00")
        .set_session("NORMAL").set_duration("DAY").add_option_leg("BUY_TO_OPEN", C1, 1)
    )
    return cases


_BUILDERS = _every_builder()


def test_every_schwab_py_builder_is_covered() -> None:
    names = set(_BUILDERS)
    assert len([n for n in names if n.startswith("equity_")]) == 8
    assert len([n for n in names if n.startswith("option_") and n.endswith(("_market", "_limit"))]) == 8
    assert len([n for n in names if "_vertical_" in n]) == 8


@pytest.mark.filterwarnings("ignore::UserWarning")
@pytest.mark.parametrize("name", sorted(_BUILDERS))
def test_every_schwab_py_builder_still_translates(name: str) -> None:
    translate_schwab_order(_BUILDERS[name])


@pytest.mark.filterwarnings("ignore::UserWarning")
@pytest.mark.parametrize("live", [False, True], ids=["dry-run", "live"])
@pytest.mark.parametrize("name", sorted(_BUILDERS))
def test_every_read_back_is_accepted_by_parse_and_replace(name: str, live: bool) -> None:
    sdk = MockPublicSdkClient()
    c = _client(sdk, live=live)
    oid = Utils.extract_order_id(c.place_order(ACCT, _BUILDERS[name]))
    assert oid
    back = c.get_order(oid, ACCT).json()
    assert _wire(back) == _wire(_BUILDERS[name])
    for listed in c.get_orders_for_account(ACCT).json():
        parse_schwab_order(listed)
    c.replace_order(ACCT, oid, back)
    replaced = c.get_order(c._last_guard_result.order_id, ACCT).json()
    parse_schwab_order(replaced)


# --- 3: a read-back schwab-py's construct_repeat_order can repeat ---


@pytest.fixture
def construct_repeat_order(monkeypatch: pytest.MonkeyPatch) -> Any:
    # schwab.contrib.orders imports autopep8 (used only to format generated code), which
    # schwab-py does not declare and the test environment does not install.
    if "autopep8" not in sys.modules:
        monkeypatch.setitem(sys.modules, "autopep8", types.ModuleType("autopep8"))
    from schwab.contrib.orders import construct_repeat_order as repeat

    return repeat


_REPEATABLE = {
    "equity_limit": lambda: schwab_equities.equity_buy_limit("AAPL", 10, "240.00"),
    "equity_short_market": lambda: schwab_equities.equity_sell_short_market("AAPL", 7),
    "option_limit": lambda: schwab_options.option_buy_to_open_limit(C1, 2, "1.25"),
    "option_close_market": lambda: schwab_options.option_sell_to_close_market(C1, 1),
    "vertical": lambda: schwab_options.bull_put_vertical_open(P1, P2, 3, "0.25"),
    "covered_call": lambda: _every_builder()["covered_call"],
    "stop_limit_seamless": lambda: _every_builder()["stop_limit"].set_session(C.Session.SEAMLESS),
}


@pytest.mark.parametrize("live", [False, True], ids=["dry-run", "live"])
@pytest.mark.parametrize("name", sorted(_REPEATABLE))
def test_read_back_goes_through_construct_repeat_order_to_the_same_order(
    name: str, live: bool, construct_repeat_order: Any
) -> None:
    spec = _REPEATABLE[name]()
    c = _client(MockPublicSdkClient(), live=live)
    oid = Utils.extract_order_id(c.place_order(ACCT, spec))
    back = c.get_order(oid, ACCT).json()
    assert back["orderStrategyType"] == "SINGLE"
    legs = back["orderLegCollection"]
    assert back["complexOrderStrategyType"] == ("CUSTOM" if len(legs) > 1 else "NONE")
    assert [leg["orderLegType"] for leg in legs] == [leg["instrument"]["assetType"] for leg in legs]
    repeated = construct_repeat_order(back).build()
    assert _wire(repeated) == _wire(spec)
    c.place_order(ACCT, construct_repeat_order(back))


def test_gtc_read_back_repeats_as_gtc_because_schwab_py_drops_cancel_time(
    construct_repeat_order: Any,
) -> None:
    c = _client(MockPublicSdkClient(), live=False)
    spec = schwab_options.option_buy_to_open_limit(C1, 1, "1.00").set_duration(C.Duration.GOOD_TILL_CANCEL)
    with pytest.warns(UserWarning, match="GTD"):
        oid = Utils.extract_order_id(c.place_order(ACCT, spec))
    back = c.get_order(oid, ACCT).json()
    assert "cancelTime" in back
    repeated = construct_repeat_order(back).build()
    assert "cancelTime" not in repeated and repeated["duration"] == "GOOD_TILL_CANCEL"


# --- 4: CompatResponse.json like httpx ---


@pytest.mark.parametrize("live", [False, True])
def test_empty_body_json_raises_json_decode_error_like_httpx(live: bool) -> None:
    r = _client(MockPublicSdkClient(), live=live).place_order(
        ACCT, schwab_options.option_buy_to_open_limit(C1, 1, "1.00")
    )
    with pytest.raises(json.JSONDecodeError):
        httpx.Response(201, content=b"").json()
    with pytest.raises(json.JSONDecodeError):
        r.json()
    with pytest.raises(ValueError):  # existing `except ValueError` handlers still catch it
        r.json()


def test_json_keyword_arguments_go_to_json_loads_like_httpx() -> None:
    c = _client(MockPublicSdkClient(), live=False)
    r = c.get_quote("SPY")
    plain = r.json()
    exact = r.json(parse_float=Decimal)
    real = httpx.Response(200, content=r.content).json(parse_float=Decimal)
    assert exact == real
    price = exact["SPY"]["quote"]["lastPrice"]
    assert isinstance(price, Decimal) and price == Decimal(str(plain["SPY"]["quote"]["lastPrice"]))
    assert r.json() is plain  # without keywords the parsed body is returned as it is


def test_string_body_is_parsed_like_httpx() -> None:
    r = CompatResponse(200, '{"a": 1.5}')
    assert r.json() == httpx.Response(200, content=r.content).json() == {"a": 1.5}
    assert r.json(parse_float=Decimal) == {"a": Decimal("1.5")}


# --- 2: option chain bounds given as datetimes ---


def test_option_chain_takes_datetime_bounds_like_schwab_py() -> None:
    sdk = MockPublicSdkClient(today=dt.date(2026, 12, 17))
    c = _client(sdk, live=False)
    day = sdk.today
    by_date = c.get_option_chain("SPY", from_date=day, to_date=day + dt.timedelta(days=7)).json()
    by_datetime = c.get_option_chain(
        "SPY",
        from_date=dt.datetime(2026, 12, 17, 23, 59),
        to_date=dt.datetime(2026, 12, 24, 0, 1, tzinfo=dt.timezone.utc),
    ).json()
    by_string = c.get_option_chain("SPY", from_date="2026-12-17", to_date="2026-12-24").json()
    assert by_datetime == by_date == by_string
    request = types.SimpleNamespace(instrument=types.SimpleNamespace(symbol="SPY"))
    listed = [dt.date.fromisoformat(e) for e in sdk.get_option_expirations(request).expirations]
    week = [e for e in listed if day <= e <= day + dt.timedelta(days=7)]
    expected = sorted(f"{e.isoformat()}:{(e - day).days}" for e in week)
    assert sorted(by_date["callExpDateMap"]) == expected and "2026-12-24:7" in expected


# --- 5: share quantities Public can take, never more than asked ---


@pytest.mark.parametrize(
    ("quantity", "sent", "warned"),
    [("0.123456", "0.12345", True), ("2.000005", "2.00000", True), ("0.12345", "0.12345", False),
     ("10", "10.00000", False), ("0.000019", "0.00001", True)],
)
def test_share_quantity_is_cut_to_5_places_never_up(quantity: str, sent: str, warned: bool) -> None:
    spec = _with_leg_field(_equity(orderType="MARKET", price=None), instruction="SELL", quantity=quantity)
    t = translate_schwab_order(spec)
    for request in (t.order_request, t.preflight_request):
        assert request.model_dump(mode="json", by_alias=True)["quantity"] == sent
    assert any("rounded down" in w for w in t.warnings) is warned


@pytest.mark.parametrize("quantity", ["0.000004", "0.0000099", 1e-9])
def test_share_quantity_that_cuts_to_zero_is_refused(quantity: Any) -> None:
    spec = _with_leg_field(_equity(orderType="MARKET", price=None), quantity=quantity)
    _refused_everywhere(spec, "zero once cut")


def test_equity_leg_in_a_combo_is_cut_down_too() -> None:
    covered = _BUILDERS["covered_call"].build()
    covered.pop("quantity")  # 1 spread would not divide 100.000004 shares
    covered["orderLegCollection"][0]["quantity"] = "100.000004"
    t = translate_schwab_order(covered)
    assert isinstance(t.order_request, MultilegOrderRequest)
    assert [leg.ratio_quantity for leg in t.order_request.legs] == [100, 1]
    assert any("100.000004 rounded down to 100.00000" in w for w in t.warnings)
    covered["orderLegCollection"][0]["quantity"] = "0.000001"
    _refused_everywhere(covered, "zero once cut")


def test_fractional_contracts_are_refused_single_and_in_a_combo() -> None:
    single = schwab_options.option_buy_to_open_limit(C1, 1, "1.00").build()
    single["orderLegCollection"][0]["quantity"] = "1.5"
    _refused_everywhere(single, "whole number of contracts")
    spread = _spread()
    spread["orderLegCollection"][1]["quantity"] = "2.000001"
    _refused_everywhere(spread, "whole number of contracts")


def test_option_quantity_is_not_touched_by_the_share_rule() -> None:
    t = build_public_order(parse_schwab_order(schwab_options.option_buy_to_open_limit(C1, 3, "1.00")))
    assert t.order_request.quantity == Decimal(3) and t.warnings == ()


# --- the instruction must fit the leg's asset ---


@pytest.mark.parametrize(
    ("instruction", "symbol", "asset"),
    [("BUY_TO_OPEN", "SPY", "EQUITY"), ("SELL_TO_CLOSE", "AAPL", "EQUITY"),
     ("BUY", "SPY   261218P00600000", "OPTION"), ("SELL", "SPY   261218P00600000", "OPTION")],
)
def test_an_instruction_that_does_not_fit_the_leg_is_refused(
    instruction: str, symbol: str, asset: str
) -> None:
    spec = {
        "orderType": "LIMIT", "session": "NORMAL", "duration": "DAY", "price": "1.00",
        "orderStrategyType": "SINGLE",
        "orderLegCollection": [
            {"instruction": instruction, "quantity": 1, "instrument": {"symbol": symbol, "assetType": asset}},
        ],
    }
    with pytest.raises(UnsupportedOrderError, match="instruction"):
        translate_schwab_order(spec)


def test_easy_client_passes_its_clock_to_the_guard() -> None:
    from public_bot_migrate import easy_client

    when = dt.datetime(2026, 12, 17, 15, 0, tzinfo=dt.timezone.utc)
    c = easy_client(sdk_client=MockPublicSdkClient(), account_id="ACC123456", clock=lambda: when)
    assert c.guard.now() == when
    with pytest.raises(TypeError, match="timezone-aware"):
        easy_client(sdk_client=MockPublicSdkClient(), account_id="ACC123456", clock=dt.datetime.now)

