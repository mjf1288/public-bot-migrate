"""Tests for the broker-neutral OrderIntent, the Schwab parser, and the Public builder."""

import datetime as dt
import warnings
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from public_api_sdk import MultilegOrderRequest, OrderRequest, TimeInForce
from schwab.orders.options import bull_put_vertical_open

from public_bot_migrate.exceptions import UnsupportedOrderError
from public_bot_migrate.intent import (
    AssetKind,
    Duration,
    LegIntent,
    OrderIntent,
    PositionEffect,
    PriceType,
    Session,
    Side,
)
from public_bot_migrate.translate.orders import translate_schwab_order
from public_bot_migrate.translate.public import build_public_order, gtc_to_gtd_expiration
from public_bot_migrate.translate.schwab import parse_schwab_order
from public_bot_migrate.translate.symbols import parse_option_symbol


def _opt(symbol: str, side: Side, qty: int, effect: PositionEffect = PositionEffect.OPEN) -> LegIntent:
    return LegIntent(
        asset=AssetKind.OPTION,
        side=side,
        quantity=Decimal(qty),
        position_effect=effect,
        option=parse_option_symbol(symbol),
    )


def _spread(price_type: PriceType, price: str = "0.40", qty: int = 1) -> OrderIntent:
    return OrderIntent(
        legs=(
            _opt("SPY261217P00713000", Side.SELL, qty),
            _opt("SPY261217P00710000", Side.BUY, qty),
        ),
        price_type=price_type,
        limit_price=Decimal(price),
        source="test-broker",
    )


# --- Schwab parser ---


def test_schwab_credit_spread_parses_to_unsigned_net_credit() -> None:
    intent = parse_schwab_order(
        bull_put_vertical_open("SPY   261217P00710000", "SPY   261217P00713000", 2, "0.25")
    )
    assert intent.source == "schwab"
    assert intent.price_type is PriceType.NET_CREDIT
    assert intent.limit_price == Decimal("0.25")
    assert [leg.quantity for leg in intent.legs] == [Decimal(2), Decimal(2)]
    assert intent.option_contracts == 4
    assert intent.underlyings == ("SPY",)


def test_schwab_multileg_bare_limit_is_rejected_as_ambiguous() -> None:
    spec = bull_put_vertical_open("SPY   261217P00710000", "SPY   261217P00713000", 1, "0.25").build()
    spec["orderType"] = "LIMIT"
    with pytest.raises(UnsupportedOrderError, match="credit or a debit"):
        parse_schwab_order(spec)


def test_schwab_negative_price_is_rejected() -> None:
    spec = bull_put_vertical_open("SPY   261217P00710000", "SPY   261217P00713000", 1, "0.25").build()
    spec["price"] = "-0.25"
    with pytest.raises(UnsupportedOrderError, match="non-negative"):
        parse_schwab_order(spec)


@pytest.mark.parametrize(
    ("asset_type", "expected"),
    [("EQUITY", None), ("OPTION", AssetKind.OPTION), (None, AssetKind.OPTION)],
)
def test_schwab_option_looking_symbol_is_an_option_and_equity_asset_type_is_refused(
    asset_type: str | None, expected: AssetKind | None
) -> None:
    """An equity leg is never sent for an option symbol, and never turned into an option."""
    instrument = {"symbol": "SPY   261217C00720000"}
    if asset_type:
        instrument["assetType"] = asset_type
    spec = {
        "orderType": "LIMIT",
        "price": "10",
        "duration": "DAY",
        "orderLegCollection": [{"instruction": "BUY_TO_OPEN", "quantity": 1, "instrument": instrument}],
    }
    if expected is None:
        with pytest.raises(UnsupportedOrderError, match="assetType EQUITY but its symbol"):
            parse_schwab_order(spec)
        return
    assert parse_schwab_order(spec).legs[0].asset is expected


# --- OrderIntent invariants ---


def test_intent_rejects_signed_prices() -> None:
    with pytest.raises(UnsupportedOrderError, match="non-negative"):
        _spread(PriceType.NET_CREDIT, price="-0.40")


def test_intent_requires_limit_for_net_orders_and_tz_aware_gtd() -> None:
    with pytest.raises(UnsupportedOrderError, match="missing a limit price"):
        OrderIntent(legs=_spread(PriceType.NET_DEBIT).legs, price_type=PriceType.NET_DEBIT)
    with pytest.raises(UnsupportedOrderError, match="timezone-aware"):
        OrderIntent(
            legs=_spread(PriceType.NET_DEBIT).legs,
            price_type=PriceType.NET_DEBIT,
            limit_price=Decimal("1"),
            duration=Duration.GTD,
            good_till=dt.datetime(2026, 12, 31, 16, 0),
        )


def test_leg_rejects_zero_quantity_and_mismatched_fields() -> None:
    with pytest.raises(UnsupportedOrderError):
        _opt("SPY261217P00713000", Side.SELL, 0)
    with pytest.raises(UnsupportedOrderError):
        LegIntent(asset=AssetKind.EQUITY, side=Side.BUY, quantity=Decimal(1))


# --- Public builder (works for any source broker) ---


def test_builder_signs_credit_negative_and_debit_positive() -> None:
    credit = build_public_order(_spread(PriceType.NET_CREDIT, "0.40"))
    debit = build_public_order(_spread(PriceType.NET_DEBIT, "0.40"))
    assert isinstance(credit.order_request, MultilegOrderRequest)
    assert isinstance(debit.order_request, MultilegOrderRequest)
    assert credit.order_request.limit_price == Decimal("-0.40")
    assert debit.order_request.limit_price == Decimal("0.40")
    assert credit.preflight_request.limit_price == Decimal("-0.40")
    assert credit.intent is not None and credit.intent.source == "test-broker"


@pytest.mark.parametrize("price_type", [PriceType.LIMIT, PriceType.MARKET, PriceType.NET_ZERO])
def test_builder_rejects_multileg_types_public_does_not_accept(price_type: PriceType) -> None:
    intent = OrderIntent(
        legs=_spread(PriceType.NET_CREDIT).legs,
        price_type=price_type,
        limit_price=Decimal("0.40") if price_type is PriceType.LIMIT else None,
    )
    with pytest.raises(UnsupportedOrderError, match="must be LIMIT"):
        build_public_order(intent)


def test_builder_rejects_zero_price_and_fractional_spread_quantity() -> None:
    with pytest.raises(UnsupportedOrderError, match="non-zero"):
        build_public_order(_spread(PriceType.NET_CREDIT, "0"))
    # Option legs cannot be fractional (LegIntent refuses them); an equity leg in a combo can be,
    # and the builder refuses it because Public leg ratios are whole numbers.
    legs = (
        _opt("SPY261217C00720000", Side.SELL, 1),
        LegIntent(asset=AssetKind.EQUITY, side=Side.BUY, quantity=Decimal("100.5"), equity_symbol="SPY"),
    )
    with pytest.raises(UnsupportedOrderError, match="whole number"):
        build_public_order(OrderIntent(legs=legs, price_type=PriceType.NET_DEBIT, limit_price=Decimal("1")))


def test_builder_reduces_leg_quantities_to_ratios() -> None:
    intent = OrderIntent(
        legs=(
            _opt("SPY261217C00715000", Side.BUY, 2),
            _opt("SPY261217C00720000", Side.SELL, 4),
        ),
        price_type=PriceType.NET_CREDIT,
        limit_price=Decimal("0.10"),
    )
    t = build_public_order(intent)
    assert isinstance(t.order_request, MultilegOrderRequest)
    assert t.order_request.quantity == 2
    assert [leg.ratio_quantity for leg in t.order_request.legs] == [1, 2]
    assert t.total_contracts == 6


def test_builder_option_leg_needs_open_or_close() -> None:
    leg = LegIntent(
        asset=AssetKind.OPTION,
        side=Side.SELL,
        quantity=Decimal(1),
        option=parse_option_symbol("SPY261217P00713000"),
    )
    with pytest.raises(UnsupportedOrderError, match="opens or closes"):
        build_public_order(OrderIntent(legs=(leg,), price_type=PriceType.LIMIT, limit_price=Decimal("1")))


def test_builder_remap_warning_is_listed_once_per_root() -> None:
    intent = OrderIntent(
        legs=(
            _opt("SPX261218P07150000", Side.SELL, 1),
            _opt("SPX261218P07100000", Side.BUY, 1),
        ),
        price_type=PriceType.NET_CREDIT,
        limit_price=Decimal("1.00"),
    )
    t = build_public_order(intent)
    assert isinstance(t.order_request, MultilegOrderRequest)
    assert {leg.instrument.symbol[:4] for leg in t.order_request.legs} == {"SPXW"}
    assert len([w for w in t.warnings if "Remapped" in w]) == 1
    assert "SPX -> SPXW" in t.warnings[0]


@pytest.mark.parametrize("session", list(Session))
def test_builder_single_leg_ignores_session_for_options(session: Session) -> None:
    intent = OrderIntent(
        legs=(_opt("SPY261217C00720000", Side.SELL, 1),),
        price_type=PriceType.LIMIT,
        limit_price=Decimal("0.30"),
        session=session,
    )
    t = build_public_order(intent)
    assert isinstance(t.order_request, OrderRequest)
    assert t.order_request.equity_market_session is None


# --- Schwab cancelTime ---


_EST = dt.timezone(dt.timedelta(hours=-5))
_CANCEL_TIME_FORMATS = {
    "plus0000": lambda t: t.strftime("%Y-%m-%dT%H:%M:%S+0000"),
    "zulu": lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ"),
    "minus0500": lambda t: t.astimezone(_EST).strftime("%Y-%m-%dT%H:%M:%S-05:00"),
    "datetime": lambda t: t,
}


@pytest.mark.parametrize("fmt", sorted(_CANCEL_TIME_FORMATS))
def test_gtc_with_cancel_time_keeps_that_expiry(fmt: str) -> None:
    # A week out at 21:00 UTC, whatever today is (Public refuses past or > 90 days).
    week = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=7)
    expected = week.replace(hour=21, minute=0, second=0, microsecond=0)
    spec = bull_put_vertical_open("SPY   261217P00710000", "SPY   261217P00713000", 1, "0.25")
    spec = spec.build()
    spec["duration"] = "GOOD_TILL_CANCEL"
    spec["cancelTime"] = _CANCEL_TIME_FORMATS[fmt](expected)
    intent = parse_schwab_order(spec)
    assert (intent.duration, intent.good_till) == (Duration.GTD, expected)
    with warnings.catch_warnings():
        warnings.simplefilter("error")  # no GTC -> GTD warning: the expiry is the given one
        t = build_public_order(intent)
    assert t.order_request.expiration.time_in_force is TimeInForce.GTD
    assert t.order_request.expiration.expiration_time == expected


@pytest.mark.parametrize("cancel_time", ["2026-12-24T21:00:00", "next friday", "2026-13-01T00:00Z"])
def test_cancel_time_without_offset_or_unparseable_is_unsupported(cancel_time: str) -> None:
    spec = bull_put_vertical_open("SPY   261217P00710000", "SPY   261217P00713000", 1, "0.25")
    spec = spec.build()
    spec["duration"] = "GOOD_TILL_CANCEL"
    spec["cancelTime"] = cancel_time
    with pytest.raises(UnsupportedOrderError, match="cancelTime"):
        parse_schwab_order(spec)


@pytest.mark.parametrize("days_ahead", range(7))  # every weekday, whatever day the tests run
def test_gtc_without_cancel_time_still_maps_to_60_days(days_ahead: int) -> None:
    # The builders get a fixed clock: 15:00 UTC today or up to 6 days on, a morning in New
    # York, so the New York date matches. It isn't a literal date because the builder refuses
    # an expiry that the wall clock says is past, as Public does.
    now = dt.datetime.now(dt.timezone.utc).replace(hour=15, minute=0, second=0, microsecond=0)
    now += dt.timedelta(days=days_ahead)
    day = now.date() + dt.timedelta(days=60)
    day -= dt.timedelta(days=max(day.weekday() - 4, 0))  # a weekend end date moves to Friday
    expected = dt.datetime.combine(day, dt.time(16, 0), tzinfo=ZoneInfo("America/New_York"))
    spec = bull_put_vertical_open("SPY   261217P00710000", "SPY   261217P00713000", 1, "0.25")
    built = spec.build()
    built["duration"] = "GOOD_TILL_CANCEL"
    intent = parse_schwab_order(built)
    assert (intent.duration, intent.good_till) == (Duration.GTC, None)
    with pytest.warns(UserWarning, match="GTC mapped to Public GTD"):
        from_intent = build_public_order(intent, now_utc=now)
    with pytest.warns(UserWarning, match="GTC mapped to Public GTD"):
        from_schwab = translate_schwab_order(built, now_utc=now)
    for t in (from_intent, from_schwab):
        for request in (t.order_request, t.preflight_request):
            assert request.expiration.time_in_force is TimeInForce.GTD
            assert request.expiration.expiration_time == expected


# --- GTC -> GTD ---


@pytest.mark.parametrize(
    ("now", "expected_utc_hour", "expected_day"),
    [
        (dt.datetime(2026, 12, 17, 15, 0, tzinfo=dt.timezone.utc), 21, dt.date(2027, 2, 15)),  # EST
        (dt.datetime(2026, 6, 17, 15, 0, tzinfo=dt.timezone.utc), 20, dt.date(2026, 8, 14)),  # not Sunday
    ],
)
def test_gtc_maps_to_new_york_close(
    now: dt.datetime, expected_utc_hour: int, expected_day: dt.date
) -> None:
    exp = gtc_to_gtd_expiration(horizon_days=60, now_utc=now)
    assert exp.tzinfo is not None
    assert exp.hour == expected_utc_hour
    assert exp.date() == expected_day


def test_builder_gtc_warns_and_sets_gtd() -> None:
    intent = OrderIntent(
        legs=(_opt("SPY261217C00720000", Side.SELL, 1),),
        price_type=PriceType.LIMIT,
        limit_price=Decimal("0.30"),
        duration=Duration.GTC,
        source="test-broker",
    )
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        t = build_public_order(intent, now_utc=dt.datetime.now(dt.timezone.utc))
    assert any("test-broker duration GTC mapped to Public GTD" in str(w.message) for w in caught)
    assert t.order_request.expiration.time_in_force == TimeInForce.GTD


# --- Review fixes: cents, whole contracts, equity combo legs ---


@pytest.mark.parametrize(
    ("price_type", "price", "expected"),
    [
        (PriceType.NET_CREDIT, "0.2375", Decimal("-0.24")),  # credit rounds up: collect at least this
        (PriceType.NET_DEBIT, "1.005", Decimal("1.00")),  # debit rounds down: pay no more
        (PriceType.NET_CREDIT, "0.25", Decimal("-0.25")),
    ],
)
def test_multileg_price_rounds_to_cents_in_traders_favour(
    price_type: PriceType, price: str, expected: Decimal
) -> None:
    t = build_public_order(_spread(price_type, price))
    assert t.order_request.limit_price == expected
    assert t.preflight_request.limit_price == expected
    assert any("rounded" in w for w in t.warnings) is (price not in {"0.25"})


@pytest.mark.parametrize("price_type", [PriceType.NET_CREDIT, PriceType.NET_DEBIT])
def test_sub_cent_spread_price_is_refused_not_sent_as_zero(price_type: PriceType) -> None:
    if price_type is PriceType.NET_CREDIT:
        # 0.004 credit rounds up to 0.01, which is a real price; a debit rounds down to 0.
        assert build_public_order(_spread(price_type, "0.004")).order_request.limit_price == Decimal("-0.01")
    else:
        with pytest.raises(UnsupportedOrderError, match="non-zero"):
            build_public_order(_spread(price_type, "0.004"))


def test_single_leg_limit_rounds_by_side() -> None:
    def single(side: Side) -> OrderIntent:
        return OrderIntent(
            legs=(_opt("SPY261217C00720000", side, 1),),
            price_type=PriceType.LIMIT,
            limit_price=Decimal("0.4567"),
        )

    assert build_public_order(single(Side.BUY)).order_request.limit_price == Decimal("0.45")
    assert build_public_order(single(Side.SELL)).order_request.limit_price == Decimal("0.46")


def test_fractional_option_quantity_is_refused() -> None:
    with pytest.raises(UnsupportedOrderError, match="whole number of contracts"):
        LegIntent(
            asset=AssetKind.OPTION,
            side=Side.BUY,
            quantity=Decimal("10.9"),
            position_effect=PositionEffect.OPEN,
            option=parse_option_symbol("SPY261217C00720000"),
        )


def test_equity_short_sale_leg_in_combo_gives_a_clear_error() -> None:
    spec = {
        "orderType": "NET_CREDIT",
        "price": "1.00",
        "duration": "DAY",
        "orderLegCollection": [
            {
                "instruction": "SELL_SHORT",
                "quantity": 100,
                "instrument": {"symbol": "SPY", "assetType": "EQUITY"},
            },
            {
                "instruction": "SELL_TO_OPEN",
                "quantity": 1,
                "instrument": {"symbol": "SPY   261217P00700000", "assetType": "OPTION"},
            },
        ],
    }
    with pytest.raises(UnsupportedOrderError, match="equity short sale leg"):
        build_public_order(parse_schwab_order(spec))


def _gtc_expiry(option: str, now: dt.datetime) -> dt.datetime:
    intent = OrderIntent(
        legs=(_opt(option, Side.SELL, 1),),
        price_type=PriceType.LIMIT,
        limit_price=Decimal("1.00"),
        duration=Duration.GTC,
    )
    with pytest.warns(UserWarning, match="GTC mapped"):
        order = build_public_order(intent, now_utc=now).order_request
    return order.expiration.expiration_time.astimezone(ZoneInfo("America/New_York"))


def test_gtc_on_an_option_ends_with_the_contract_and_never_on_a_weekend() -> None:
    today = dt.datetime.now(dt.timezone.utc).replace(hour=15, minute=0)
    friday = today.date() + dt.timedelta(days=(4 - today.weekday()) % 7 + 7)
    near = _gtc_expiry(f"SPY{friday:%y%m%d}P00700000", today)
    assert (near.date(), near.hour) == (friday, 16)
    far = today.date() + dt.timedelta(days=200)
    late = _gtc_expiry(f"SPY{far:%y%m%d}P00700000", today).date()
    assert late.weekday() < 5 and 57 < (late - today.date()).days <= 60
