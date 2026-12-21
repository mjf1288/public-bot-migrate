"""Fourth review: order terms the kit must refuse, the response contract, and mock fidelity."""

import datetime as dt
import uuid
from decimal import Decimal
from typing import Any

import httpx
import pytest
from public_api_sdk import (
    CancelAndReplaceRequest,
    EquityMarketSession,
    GreeksResponse,
    Instrument,
    InstrumentType,
    OpenCloseIndicator,
    OrderExpirationRequest,
    OrderInstrument,
    OrderRequest,
    OrderSide,
    OrderStatus,
    OrderType,
    TimeInForce,
)
from public_api_sdk.exceptions import APIError, NotFoundError
from schwab.orders.common import (
    Duration,
    PriceLinkBasis,
    PriceLinkType,
    Session,
    SpecialInstruction,
    StopPriceLinkBasis,
    StopPriceLinkType,
    StopType,
)
from schwab.orders.common import OrderType as SchwabOrderType
from schwab.orders.equities import equity_buy_limit, equity_sell_market
from schwab.orders.options import (
    bull_put_vertical_open,
    option_buy_to_open_limit,
    option_sell_to_close_limit,
)

from public_bot_migrate.compat import response as response_module
from public_bot_migrate.compat.client import SchwabCompatClient, Utils
from public_bot_migrate.compat.mock_sdk import MockPublicSdkClient
from public_bot_migrate.compat.response import CaseInsensitiveHeaders, CompatHTTPError, CompatResponse
from public_bot_migrate.exceptions import UnsupportedOrderError
from public_bot_migrate.intent import (
    AssetKind,
    LegIntent,
    OrderIntent,
    PriceType,
    Side,
)
from public_bot_migrate.intent import Duration as IntentDuration
from public_bot_migrate.intent import Session as IntentSession
from public_bot_migrate.translate.orders import translate_schwab_order
from public_bot_migrate.translate.public import build_public_order
from public_bot_migrate.translate.schwab import parse_schwab_order
from public_bot_migrate.translate.symbols import parse_option_symbol

ACCT = "ACC123456"
FAR_CALL = "SPY   270115C00720000"


def _client(sdk: MockPublicSdkClient, *, live: bool) -> SchwabCompatClient:
    from public_bot_migrate.guard.config import GuardConfig

    return SchwabCompatClient(
        sdk,
        default_account_id=ACCT,
        guard_config=GuardConfig(live=live, zero_dte_cutoff_et=None, replace_cancel_timeout_s=0.0),
    )


def _equity(**overrides: Any) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "orderType": "LIMIT",
        "price": "240.00",
        "duration": "DAY",
        "session": "NORMAL",
        "orderStrategyType": "SINGLE",
        "orderLegCollection": [
            {"instruction": "BUY", "quantity": 10, "instrument": {"symbol": "AAPL", "assetType": "EQUITY"}}
        ],
    }
    spec.update(overrides)
    return spec


def _refused_everywhere(spec: Any, match: str) -> None:
    """The spec raises UnsupportedOrderError in dry-run and live, and nothing reaches Public."""
    for live in (False, True):
        sdk = MockPublicSdkClient()
        with pytest.raises(UnsupportedOrderError, match=match):
            _client(sdk, live=live).place_order(ACCT, spec)
        assert sdk.broker_write_count == 0 and sdk.preflight_calls == []


def _utc_iso(delta: dt.timedelta) -> str:
    return (dt.datetime.now(dt.timezone.utc) + delta).strftime("%Y-%m-%dT%H:%M:%S+0000")


# --- client 1: sessions ---


@pytest.mark.parametrize("session", [Session.AM, Session.PM])
def test_schwab_am_and_pm_sessions_are_refused_not_widened(session: Session) -> None:
    spec = equity_buy_limit("AAPL", 10, "240.00").set_session(session)
    with pytest.raises(UnsupportedOrderError, match="SEAMLESS") as caught:
        parse_schwab_order(spec)
    assert session.value in str(caught.value)
    _refused_everywhere(spec, "no Public equivalent")


@pytest.mark.parametrize("raw", ["OVERNIGHT", "NORMAL ", 123, "am"])
def test_unknown_session_string_is_refused_not_dropped(raw: Any) -> None:
    with pytest.raises(UnsupportedOrderError, match="session"):
        parse_schwab_order(_equity(session=raw))


@pytest.mark.parametrize(
    ("raw", "sent"),
    [
        ("NORMAL", EquityMarketSession.CORE),
        ("SEAMLESS", EquityMarketSession.EXTENDED),
        ("TWENTY_FOUR_HOURS", EquityMarketSession.TWENTY_FOUR_HOURS),
        (None, None),
    ],
)
def test_accepted_sessions_map_to_public(raw: Any, sent: Any) -> None:
    t = translate_schwab_order(_equity(session=raw))
    assert isinstance(t.order_request, OrderRequest)
    assert t.order_request.equity_market_session == sent
    assert t.preflight_request.equity_market_session == sent


@pytest.mark.parametrize("live", [False, True])
def test_twenty_four_hour_order_reads_back_and_is_replaced_as_24_hours(live: bool) -> None:
    sdk = MockPublicSdkClient()
    seeded = sdk.place_order(
        OrderRequest(
            order_id=str(uuid.uuid4()),
            instrument=OrderInstrument(symbol="AAPL", type=InstrumentType.EQUITY),
            order_side=OrderSide.SELL,
            order_type=OrderType.LIMIT,
            expiration=OrderExpirationRequest(time_in_force=TimeInForce.DAY),
            quantity=Decimal("10"),
            limit_price=Decimal("250.00"),
            equity_market_session=EquityMarketSession.TWENTY_FOUR_HOURS,
        )
    )
    c = _client(sdk, live=live)
    back = c.get_order(seeded.order_id, ACCT).json()
    assert back["session"] == "TWENTY_FOUR_HOURS"
    assert parse_schwab_order(back).session is IntentSession.TWENTY_FOUR_HOURS

    back["price"] = 251.0
    c.replace_order(ACCT, seeded.order_id, back)
    new_id = c._last_guard_result.order_id
    if live:
        assert sdk.placed_orders[-1].equity_market_session == EquityMarketSession.TWENTY_FOUR_HOURS
    assert c.get_order(new_id, ACCT).json()["session"] == "TWENTY_FOUR_HOURS"


def test_dry_run_24_hour_order_reads_back_as_24_hours() -> None:
    c = _client(MockPublicSdkClient(), live=False)
    oid = Utils.extract_order_id(c.place_order(ACCT, _equity(session="TWENTY_FOUR_HOURS")))
    assert oid
    back = c.get_order(oid, ACCT).json()
    assert back["session"] == "TWENTY_FOUR_HOURS"
    assert parse_schwab_order(back).session is IntentSession.TWENTY_FOUR_HOURS


# --- client 2: attached orders and terms Public has no equivalent for ---


def _with_child() -> Any:
    return option_buy_to_open_limit(FAR_CALL, 1, "5.00").add_child_order_strategy(
        option_sell_to_close_limit(FAR_CALL, 1, "8.00")
    )


def test_child_order_strategies_are_refused_whatever_the_strategy_type() -> None:
    single = _with_child()
    assert single.build()["orderStrategyType"] == "SINGLE"
    _refused_everywhere(single, "childOrderStrategies")
    untyped = {k: v for k, v in single.build().items() if k != "orderStrategyType"}
    _refused_everywhere(untyped, "childOrderStrategies")


@pytest.mark.parametrize(
    ("name", "build"),
    [
        ("specialInstruction",
         lambda: equity_buy_limit("AAPL", 100, "240.00").set_special_instruction(
             SpecialInstruction.ALL_OR_NONE)),
        ("priceLinkBasis",
         lambda: equity_buy_limit("AAPL", 10, "240.00").set_price_link_basis(PriceLinkBasis.MARK)),
        ("priceLinkType",
         lambda: equity_buy_limit("AAPL", 10, "240.00").set_price_link_type(PriceLinkType.VALUE)),
        ("stopPriceLinkBasis",
         lambda: _stop().set_stop_price_link_basis(StopPriceLinkBasis.MARK)),
        ("stopPriceLinkType",
         lambda: _stop().set_stop_price_link_type(StopPriceLinkType.VALUE)),
        ("stopPriceOffset", lambda: _stop().set_stop_price_offset(1.0)),
        ("activationPrice",
         lambda: equity_buy_limit("AAPL", 10, "240.00").set_activation_price(239.0)),
        ("stopType", lambda: _stop().set_stop_type(StopType.MARK)),
    ],
)
def test_terms_public_cannot_express_are_refused(name: str, build: Any) -> None:
    spec = build()
    assert name in spec.build()
    _refused_everywhere(spec, name)


def _stop() -> Any:
    return equity_sell_market("AAPL", 10).set_order_type(SchwabOrderType.STOP).set_stop_price("230.00")


def test_standard_stop_type_and_empty_optional_fields_are_accepted() -> None:
    spec = _stop().set_stop_type(StopType.STANDARD).build()
    spec.update(childOrderStrategies=[], specialInstruction=None, activationPrice="")
    assert parse_schwab_order(spec).stop_price == Decimal("230.00")


_REFUSED_KEYS = {
    "childOrderStrategies", "specialInstruction", "priceLinkBasis", "priceLinkType",
    "stopPriceLinkBasis", "stopPriceLinkType", "stopPriceOffset", "activationPrice", "stopType",
}


@pytest.mark.parametrize("live", [False, True])
def test_read_back_never_carries_a_refused_term(live: bool) -> None:
    c = _client(MockPublicSdkClient(), live=live)
    specs = [
        bull_put_vertical_open("SPY   270115P00710000", "SPY   270115P00713000", 1, "0.25"),
        option_buy_to_open_limit(FAR_CALL, 2, "1.00").set_duration(Duration.GOOD_TILL_CANCEL),
        _stop(),
        equity_buy_limit("AAPL", 10, "240.00").set_session(Session.SEAMLESS),
    ]
    for spec in specs:
        with pytest.warns(UserWarning) if "GOOD_TILL" in str(spec.build()) else _no_warning():
            oid = Utils.extract_order_id(c.place_order(ACCT, spec))
        assert oid
        back = c.get_order(oid, ACCT).json()
        assert not _REFUSED_KEYS & set(back)
        assert back.get("session") not in ("AM", "PM")
        parse_schwab_order(back)


class _no_warning:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: object) -> None:
        return None


# --- client 3: the response contract ---


def test_place_order_response_matches_httpx_for_common_checks() -> None:
    for live in (False, True):
        r = _client(MockPublicSdkClient(), live=live).place_order(
            ACCT, option_buy_to_open_limit(FAR_CALL, 1, "1.00")
        )
        real = httpx.Response(201, headers={"Location": r.headers["Location"]})
        assert r.headers["location"] == real.headers["location"]
        assert r.headers.get("location") == real.headers.get("location")
        assert r.headers["location"].split("/")[-1] == Utils.extract_order_id(r)
        assert (r.is_error, r.is_client_error, r.is_server_error) == (
            real.is_error, real.is_client_error, real.is_server_error
        )
        assert (r.content, r.reason_phrase, r.is_success) == (
            real.content, real.reason_phrase, real.is_success
        )
        assert r.headers["x-public-dry-run"] == ("false" if live else "true")


@pytest.mark.parametrize("status", [404, 500])
def test_error_response_helpers_match_httpx(status: int) -> None:
    body = {"error": "nope"}
    r = CompatResponse(status, body, headers={"X-Thing": "1"})
    real = httpx.Response(status, json=body)
    assert (r.is_error, r.is_client_error, r.is_server_error, r.is_success) == (
        real.is_error, real.is_client_error, real.is_server_error, real.is_success
    )
    assert r.reason_phrase == real.reason_phrase
    assert r.json() == body and isinstance(r.content, bytes) and r.content == r.text.encode()
    with pytest.raises(httpx.HTTPStatusError) as caught:
        r.raise_for_status()
    assert caught.value.response.status_code == status
    assert caught.value.response.headers["x-thing"] == "1"


def test_headers_ignore_case_without_httpx(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(response_module, "_httpx", None)
    r = CompatResponse(201, None, headers={"Location": "https://x/order/abc"})
    assert isinstance(r.headers, CaseInsensitiveHeaders)
    assert r.headers["location"] == r.headers["LOCATION"] == "https://x/order/abc"
    assert r.headers.get("location") == "https://x/order/abc" and "location" in r.headers
    assert list(r.headers) == ["Location"] and r.url == "https://x/order/abc"
    with pytest.raises(CompatHTTPError):
        CompatResponse(404, {"error": "x"}).raise_for_status()


# --- client 4: invalid terms are UnsupportedOrderError, never a raw error ---


def test_cancel_time_more_than_90_days_ahead_is_refused() -> None:
    spec = _equity(duration="GOOD_TILL_CANCEL", cancelTime=_utc_iso(dt.timedelta(days=120)))
    _refused_everywhere(spec, "more than 90 days")


def test_cancel_time_already_past_is_refused() -> None:
    spec = _equity(duration="GOOD_TILL_CANCEL", cancelTime=_utc_iso(-dt.timedelta(minutes=5)))
    _refused_everywhere(spec, "already past")


def test_cancel_time_within_90_days_is_sent_as_given() -> None:
    spec = _equity(duration="GOOD_TILL_CANCEL", cancelTime=_utc_iso(dt.timedelta(days=89)))
    t = translate_schwab_order(spec)
    assert t.order_request.expiration.time_in_force is TimeInForce.GTD
    assert t.order_request.expiration.expiration_time == dt.datetime.fromisoformat(
        spec["cancelTime"].replace("+0000", "+00:00")
    )


def test_gtd_intent_from_any_broker_is_checked_against_the_wall_clock() -> None:
    def gtd(delta: dt.timedelta) -> OrderIntent:
        leg = LegIntent(asset=AssetKind.EQUITY, side=Side.BUY, quantity=Decimal(1), equity_symbol="AAPL")
        return OrderIntent(
            legs=(leg,), price_type=PriceType.LIMIT, limit_price=Decimal("1"),
            duration=IntentDuration.GTD, good_till=dt.datetime.now(dt.timezone.utc) + delta,
            source="other-broker",
        )

    with pytest.raises(UnsupportedOrderError, match="other-broker order expiration .* past"):
        build_public_order(gtd(-dt.timedelta(seconds=1)))
    with pytest.raises(UnsupportedOrderError, match="90 days"):
        build_public_order(gtd(dt.timedelta(days=91)))
    # The caller's clock does not move the window: Public judges against the real time.
    build_public_order(gtd(dt.timedelta(days=80)),
                       now_utc=dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=30))


def test_gtc_horizon_beyond_90_days_is_unsupported_not_a_pydantic_error() -> None:
    intent = parse_schwab_order(_equity(duration="GOOD_TILL_CANCEL"))
    with pytest.raises(UnsupportedOrderError, match="90 days"):
        build_public_order(intent, gtc_horizon_days=120)


@pytest.mark.parametrize(
    "spec",
    [_equity(), bull_put_vertical_open("SPY   270115P00710000", "SPY   270115P00713000", 1, "0.25")],
    ids=["single", "multileg"],
)
def test_sdk_request_validation_error_becomes_unsupported_order_error(spec: Any) -> None:
    with pytest.raises(UnsupportedOrderError, match="order_id"):
        build_public_order(parse_schwab_order(spec), order_id="not-a-uuid")


@pytest.mark.parametrize("qty", ["1e23", "1e15", 10**15, "0", "-5"])
def test_out_of_range_quantity_is_refused(qty: Any) -> None:
    spec = _equity()
    spec["orderLegCollection"][0]["quantity"] = qty
    _refused_everywhere(spec, "quantity")


def test_large_but_reasonable_quantity_is_still_accepted() -> None:
    spec = _equity()
    spec["orderLegCollection"][0]["quantity"] = "1e14"
    t = translate_schwab_order(spec)
    t.order_request.model_dump(by_alias=True, exclude_none=True)  # the SDK can still send it


@pytest.mark.parametrize(
    ("legs", "match"),
    [
        ({"instruction": "BUY", "quantity": 1, "instrument": {"symbol": "AAPL"}}, "must be a list"),
        (["BUY 1 AAPL"], "must be an object"),
        ([{"instruction": "BUY", "quantity": 1, "instrument": "AAPL"}], "instrument must be an object"),
    ],
    ids=["legs-as-dict", "leg-as-str", "instrument-as-str"],
)
def test_malformed_legs_are_unsupported_not_attribute_errors(legs: Any, match: str) -> None:
    _refused_everywhere(_equity(orderLegCollection=legs), match)


# --- client 5: a missing symbol ---


@pytest.mark.parametrize("symbol", [None, "", "   "])
def test_missing_symbol_is_refused_not_sent_as_a_ticker(symbol: Any) -> None:
    spec = _equity()
    spec["orderLegCollection"][0]["instrument"]["symbol"] = symbol
    _refused_everywhere(spec, "no instrument symbol")


def test_non_string_symbol_is_refused() -> None:
    spec = _equity()
    spec["orderLegCollection"][0]["instrument"]["symbol"] = 123
    _refused_everywhere(spec, "must be a string")


# --- client 8: strikes off the OSI grid ---


@pytest.mark.parametrize("strike", ["713.0005", "713.0015", "713.0001"])
def test_strike_off_the_osi_grid_is_refused_not_rounded(strike: str) -> None:
    spec = _equity(price="1.00")
    spec["orderLegCollection"] = [
        {"instruction": "BUY_TO_OPEN", "quantity": 1, "instrument": {"symbol": f"SPY_011527C{strike}"}}
    ]
    with pytest.raises(UnsupportedOrderError, match="0.001 strike grid"):
        translate_schwab_order(spec)


@pytest.mark.parametrize(
    ("strike", "digits"),
    [("0.30000000000000004", "00000300"), ("713.5", "00713500"), ("713.125", "00713125"),
     ("713.0000000001", "00713000")],
)
def test_strike_with_float_noise_still_maps(strike: str, digits: str) -> None:
    assert parse_option_symbol(f"SPY_011527C{strike}").strike_osi_digits == digits


# --- client 9 / client 0 (mock side): MockPublicSdkClient follows Public ---


def _seed(sdk: MockPublicSdkClient, **overrides: Any) -> str:
    fields: dict[str, Any] = {
        "order_id": str(uuid.uuid4()),
        "instrument": OrderInstrument(symbol="AAPL", type=InstrumentType.EQUITY),
        "order_side": OrderSide.BUY,
        "order_type": OrderType.LIMIT,
        "expiration": OrderExpirationRequest(time_in_force=TimeInForce.DAY),
        "quantity": Decimal("10"),
        "limit_price": Decimal("240.00"),
    }
    fields.update(overrides)
    return str(sdk.place_order(OrderRequest(**fields)).order_id)


def test_mock_reports_equity_open_close_like_public() -> None:
    sdk = MockPublicSdkClient()
    buy = _seed(sdk)
    sell = _seed(sdk, order_side=OrderSide.SELL)
    short = _seed(sdk, order_side=OrderSide.SELL, open_close_indicator=OpenCloseIndicator.OPEN)
    option = _seed(
        sdk, instrument=OrderInstrument(symbol="SPY270115C00720000", type=InstrumentType.OPTION),
        limit_price=Decimal("1.00"), quantity=Decimal("1"), open_close_indicator=OpenCloseIndicator.CLOSE,
    )
    assert sdk.get_order(buy).open_close_indicator is OpenCloseIndicator.OPEN
    assert sdk.get_order(sell).open_close_indicator is OpenCloseIndicator.CLOSE
    assert sdk.get_order(short).open_close_indicator is OpenCloseIndicator.OPEN
    assert sdk.get_order(option).open_close_indicator is OpenCloseIndicator.CLOSE
    # The shim still reads a plain equity sell back as SELL, a short sale as SELL_SHORT.
    c = _client(sdk, live=True)
    assert c.get_order(sell, ACCT).json()["orderLegCollection"][0]["instruction"] == "SELL"
    assert c.get_order(short, ACCT).json()["orderLegCollection"][0]["instruction"] == "SELL_SHORT"


def test_mock_cancel_of_unknown_id_raises_and_finished_orders_stay_finished() -> None:
    sdk = MockPublicSdkClient()
    with pytest.raises(NotFoundError):
        sdk.cancel_order("no-such-id")
    assert sdk.broker_write_count == 1  # the request was sent
    for status in (OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.REJECTED, OrderStatus.EXPIRED):
        oid = _seed(sdk)
        sdk.get_order(oid).status = status
        sdk.cancel_order(oid)
        assert sdk.get_order(oid).status is status
    working = _seed(sdk)
    sdk.cancel_order(working)
    assert sdk.get_order(working).status is OrderStatus.CANCELLED


def _replace_request(oid: str, **overrides: Any) -> CancelAndReplaceRequest:
    fields: dict[str, Any] = {
        "order_id": oid,
        "request_id": str(uuid.uuid4()),
        "order_type": OrderType.LIMIT,
        "expiration": OrderExpirationRequest(time_in_force=TimeInForce.DAY),
        "quantity": Decimal("10"),
        "limit_price": Decimal("241.00"),
    }
    fields.update(overrides)
    return CancelAndReplaceRequest(**fields)


def test_mock_replace_applies_expiration_and_stop_and_refuses_finished_orders() -> None:
    sdk = MockPublicSdkClient()
    oid = _seed(sdk, order_type=OrderType.STOP_LIMIT, stop_price=Decimal("239.00"))
    till = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=5)).replace(microsecond=0)
    gtd = OrderExpirationRequest(time_in_force=TimeInForce.GTD, expiration_time=till)
    first = _replace_request(oid, expiration=gtd)
    sdk.cancel_and_replace_order(first)
    # Public: the replacement is a new order under requestId; the original ends REPLACED.
    assert sdk.get_order(oid).status is OrderStatus.REPLACED
    assert sdk.get_order(oid).stop_price == Decimal("239.00")
    order = sdk.get_order(first.request_id)
    assert order.status is OrderStatus.NEW
    assert order.expiration.expiration_time == till and order.stop_price is None
    assert order.limit_price == Decimal("241.00") and order.type is OrderType.LIMIT
    # An order already REPLACED cannot be replaced again: replace the new id instead.
    with pytest.raises(APIError) as caught:
        sdk.cancel_and_replace_order(_replace_request(oid, limit_price=Decimal("1.00")))
    assert caught.value.status_code == 400
    # Re-sending the same request (same requestId) is idempotent; a requestId that is already
    # another order is refused.
    assert sdk.cancel_and_replace_order(first).order_id == first.request_id
    assert sdk.get_order(first.request_id).limit_price == Decimal("241.00")
    other = _seed(sdk)
    with pytest.raises(APIError) as caught:
        sdk.cancel_and_replace_order(_replace_request(first.request_id, request_id=other))
    assert caught.value.status_code == 400
    assert sdk.get_order(first.request_id).status is OrderStatus.NEW

    sdk.get_order(first.request_id).status = OrderStatus.PARTIALLY_FILLED
    second = _replace_request(first.request_id, limit_price=Decimal("242.00"))
    sdk.cancel_and_replace_order(second)
    current = second.request_id
    assert sdk.get_order(first.request_id).status is OrderStatus.REPLACED
    for status in (OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.PENDING_REPLACE):
        sdk.get_order(current).status = status
        refused = _replace_request(current, limit_price=Decimal("1.00"))
        with pytest.raises(APIError) as caught:
            sdk.cancel_and_replace_order(refused)
        assert caught.value.status_code == 400
        assert sdk.get_order(current).limit_price == Decimal("242.00")
        with pytest.raises(NotFoundError):
            sdk.get_order(refused.request_id)  # nothing was created
    assert sdk.broker_write_count == 2 + 5 + 3  # 2 placed, 5 replace requests, 3 refused in the loop


def test_live_atomic_replace_with_a_new_cancel_time_reads_back_the_new_expiry() -> None:
    sdk = MockPublicSdkClient()
    c = _client(sdk, live=True)
    oid = Utils.extract_order_id(c.place_order(ACCT, option_buy_to_open_limit(FAR_CALL, 1, "1.00")))
    assert oid
    till = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=5)).replace(microsecond=0)
    spec = option_buy_to_open_limit(FAR_CALL, 1, "1.05").set_duration(Duration.GOOD_TILL_CANCEL).build()
    spec["cancelTime"] = till.isoformat()
    new_id = Utils.extract_order_id(c.replace_order(ACCT, oid, spec))
    assert c._last_guard_result.replace_mode == "atomic"
    assert new_id and new_id != oid
    assert c.get_order(oid, ACCT).json()["status"] == "REPLACED"
    back = c.get_order(new_id, ACCT).json()
    assert (back["duration"], dt.datetime.fromisoformat(back["cancelTime"]), back["price"]) == (
        "GOOD_TILL_CANCEL", till, 1.05
    )


# --- verify-clients 6 (mock side): reads a bot may make in verify's mock mode ---


def test_mock_has_settable_api_endpoint_and_config() -> None:
    sdk = MockPublicSdkClient(account_id="ACC999")
    assert sdk.api_endpoint == "https://api.public.com"
    assert sdk.config.default_account_number == "ACC999"
    assert sdk.config.base_url == "https://api.public.com"
    sdk.api_endpoint = "https://staging.example/"
    assert sdk.api_endpoint == "https://staging.example"
    with pytest.raises(TypeError):
        sdk.api_endpoint = 42  # type: ignore[assignment]


def test_mock_option_greeks_come_from_the_mock_chain() -> None:
    sdk = MockPublicSdkClient()
    chain = sdk.get_option_chain(
        type("R", (), {"instrument": OrderInstrument(symbol="SPY", type=InstrumentType.EQUITY),
                       "expiration_date": "2027-01-15"})()
    )
    wanted = [chain.calls[0], chain.puts[-1]]
    symbols = [c.instrument.symbol for c in wanted]
    resp = sdk.get_option_greeks(symbols + ["SPY270115C00999000", "garbage"])
    assert isinstance(resp, GreeksResponse)
    assert [g.symbol for g in resp.greeks[:2]] == symbols
    for got, contract in zip(resp.greeks, wanted):
        assert got.greeks is not None
        assert got.greeks.delta == contract.option_details.greeks.delta
        assert got.greeks.implied_volatility == contract.option_details.greeks.implied_volatility
    assert resp.greeks[2].greeks is None and resp.greeks[3].greeks is None
    assert sdk.get_option_greeks(symbols) == sdk.get_option_greeks(symbols)  # deterministic
    one = sdk.get_option_greek("SPXW261218P07150000")
    assert one.symbol == "SPXW261218P07150000" and one.greeks is not None
    assert sdk.broker_write_count == 0


@pytest.mark.parametrize(
    ("kind", "trades"), [(InstrumentType.EQUITY, "BUY_AND_SELL"), (InstrumentType.INDEX, "DISABLED")]
)
def test_mock_get_instrument_returns_a_plausible_instrument(kind: InstrumentType, trades: str) -> None:
    inst = MockPublicSdkClient().get_instrument("SPY" if kind is InstrumentType.EQUITY else "SPX", kind)
    assert isinstance(inst, Instrument)
    assert inst.instrument.type is kind and inst.trading.value == trades
    assert inst.option_trading.value == "BUY_AND_SELL"

