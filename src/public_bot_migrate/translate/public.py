"""Build Public.com SDK requests from a broker-neutral OrderIntent.

All Public-specific order rules live here, so every source broker gets them for free:

* multi-leg orders are LIMIT only, 2-6 legs, at most one equity leg (staging-verified:
  "Only LIMIT orders are allowed for multi-leg orders");
* multi-leg ``limitPrice`` is signed: negative for a net credit, positive for a net debit;
* time in force is DAY or GTD, so GTC becomes GTD at the US equity close N days out;
* AM-settled SPX/NDX option roots are listed as PM-settled SPXW/NDXP;
* limit prices are sent in whole cents. The SDK would round half-up, which can make a
  debit dearer or turn a sub-cent spread into 0.00, so the builder rounds first, in the
  trader's favour (buys and debits down, sells and credits up), and then refuses zero;
* share quantities are sent to 5 decimal places. The SDK would round half-up, so the builder
  rounds down first (it never trades more shares than asked) and refuses zero.
"""

from __future__ import annotations

import datetime as dt
import math
import uuid
import warnings
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, ROUND_UP, Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from public_api_sdk import (
    EquityMarketSession,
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
    OrderType,
    PreflightMultiLegRequest,
    PreflightRequest,
    TimeInForce,
)
from pydantic import ValidationError as PydanticValidationError

from public_bot_migrate.exceptions import UnsupportedOrderError
from public_bot_migrate.intent import (
    Duration,
    LegIntent,
    OrderIntent,
    PositionEffect,
    PriceType,
    Session,
    Side,
)

_NY_TZ = ZoneInfo("America/New_York")
_US_CLOSE = dt.time(16, 0)

_SIDES = {Side.BUY: OrderSide.BUY, Side.SELL: OrderSide.SELL}
_EFFECTS = {PositionEffect.OPEN: OpenCloseIndicator.OPEN, PositionEffect.CLOSE: OpenCloseIndicator.CLOSE}
_SINGLE_TYPES = {
    PriceType.MARKET: OrderType.MARKET,
    PriceType.LIMIT: OrderType.LIMIT,
    PriceType.STOP: OrderType.STOP,
    PriceType.STOP_LIMIT: OrderType.STOP_LIMIT,
}
_SESSIONS = {
    Session.CORE: EquityMarketSession.CORE,
    Session.EXTENDED: EquityMarketSession.EXTENDED,
    Session.TWENTY_FOUR_HOURS: EquityMarketSession.TWENTY_FOUR_HOURS,
}
# Public refuses an order expiration more than 90 days ahead.
_MAX_EXPIRY_AHEAD = dt.timedelta(days=90)


@dataclass(frozen=True)
class TranslatedOrder:
    """Public SDK requests built from an order, plus the facts the guard checks."""

    is_multileg: bool
    order_id: str
    order_request: OrderRequest | MultilegOrderRequest
    preflight_request: PreflightRequest | PreflightMultiLegRequest
    total_contracts: int
    underlying_symbols: tuple[str, ...]
    earliest_expiration: dt.date | None
    warnings: tuple[str, ...] = field(default_factory=tuple)
    intent: OrderIntent | None = None


def gtc_to_gtd_expiration(
    *,
    horizon_days: int,
    now_utc: dt.datetime | None = None,
    option_expiry: dt.date | None = None,
) -> dt.datetime:
    """Return 4:00pm New York time ``horizon_days`` calendar days out, as UTC.

    The day is moved back to Friday when it is a weekend, and is never later than
    ``option_expiry`` (the order's earliest option expiration): a GTC order on an option
    ends with the contract, and an expiration after it may be refused.

    Anchoring to the New York close keeps the expiry at the end of a session in both EST
    and EDT; a fixed UTC hour would land at 3pm ET in winter.
    """
    base = (now_utc or dt.datetime.now(dt.timezone.utc)).astimezone(_NY_TZ)
    target_day = base.date() + dt.timedelta(days=horizon_days)
    if option_expiry is not None and option_expiry >= base.date():
        target_day = min(target_day, option_expiry)
    target_day -= dt.timedelta(days=max(target_day.weekday() - 4, 0))  # weekend -> Friday
    return dt.datetime.combine(target_day, _US_CLOSE, tzinfo=_NY_TZ).astimezone(dt.timezone.utc)


def _check_expiry(exp_time: dt.datetime, source: str) -> None:
    """Refuse an expiration that is already past or more than 90 days ahead.

    Compared with the wall clock, not a caller's clock: Public (and the SDK's own
    validator) judge the expiration against the real time when the order is sent.
    """
    now = dt.datetime.now(dt.timezone.utc)
    if exp_time <= now:
        raise UnsupportedOrderError(
            f"{source} order expiration {exp_time.isoformat()} is already past.",
            hint="Give an expiration (Schwab cancelTime) in the future, or use DAY.",
        )
    if exp_time > now + _MAX_EXPIRY_AHEAD:
        raise UnsupportedOrderError(
            f"{source} order expiration {exp_time.isoformat()} is more than 90 days ahead: "
            "Public accepts an expiration at most 90 days out.",
            hint=(
                "Give an expiration (Schwab cancelTime) within 90 days, or leave it out so "
                "GOOD_TILL_CANCEL maps to the kit's GTD horizon."
            ),
        )


def _expiration(
    intent: OrderIntent,
    *,
    gtc_horizon_days: int,
    now_utc: dt.datetime | None,
    warns: list[str],
) -> OrderExpirationRequest:
    if intent.duration is Duration.DAY:
        return OrderExpirationRequest(time_in_force=TimeInForce.DAY)
    if intent.duration is Duration.GTD:
        assert intent.good_till is not None  # enforced by OrderIntent
        _check_expiry(intent.good_till, intent.source)
        return OrderExpirationRequest(time_in_force=TimeInForce.GTD, expiration_time=intent.good_till)
    exp_time = gtc_to_gtd_expiration(
        horizon_days=gtc_horizon_days,
        now_utc=now_utc,
        option_expiry=min((leg.option.expiration for leg in intent.legs if leg.option), default=None),
    )
    _check_expiry(exp_time, intent.source)
    msg = (
        f"{intent.source} duration GTC mapped to Public GTD "
        f"(expiration_time={exp_time.isoformat()}). Public supports DAY and GTD only."
    )
    warns.append(msg)
    warnings.warn(msg, UserWarning, stacklevel=4)
    return OrderExpirationRequest(time_in_force=TimeInForce.GTD, expiration_time=exp_time)


def _option_symbol(leg: LegIntent, *, remap_pm_settled: bool, warns: list[str]) -> str:
    assert leg.option is not None
    pub = leg.option.to_public_osi(remap_pm_settled=remap_pm_settled)
    if pub != leg.option.to_public_osi(remap_pm_settled=False):
        msg = (
            f"Remapped AM-settled index root {leg.option.root} -> {pub[: -15]} "
            "(Public lists PM-settled index series only)."
        )
        if msg not in warns:
            warns.append(msg)
    return pub


_CENT = Decimal("0.01")


def _to_cents(price: Decimal, *, round_up: bool, what: str, warns: list[str]) -> Decimal:
    """Round a non-negative price to a cent, in the direction that never worsens the order."""
    try:
        rounded = price.quantize(_CENT, rounding=ROUND_UP if round_up else ROUND_DOWN)
    except InvalidOperation as exc:  # more digits than Decimal's context holds
        raise UnsupportedOrderError(f"{what} {price} is too large to be a price.") from exc
    if rounded != price:
        warns.append(
            f"{what} {price} rounded to {rounded}: Public prices are in cents, and the kit "
            "rounds in the trader's favour."
        )
    return rounded


_SHARE_STEP = Decimal("0.00001")


def _share_quantity(quantity: Decimal, warns: list[str]) -> Decimal:
    """Cut a share quantity to the 5 decimal places Public takes, never trading more than asked.

    The SDK would round half-up, which can sell more shares than held or send 0.00000.
    """
    try:
        cut = quantity.quantize(_SHARE_STEP, rounding=ROUND_DOWN)
    except InvalidOperation as exc:  # more digits than Decimal's context holds
        raise UnsupportedOrderError(f"Share quantity {quantity} is too large.") from exc
    if cut == 0:
        raise UnsupportedOrderError(
            f"Share quantity {quantity} is zero once cut to 5 decimal places.",
            hint="Use a quantity of at least 0.00001 shares.",
        )
    if cut != quantity:
        warns.append(
            f"Share quantity {quantity} rounded down to {cut}: Public takes at most 5 decimal "
            "places, and the kit rounds down so it never trades more than asked."
        )
    return cut


def _whole(value: Decimal, what: str) -> int:
    if value != value.to_integral_value():
        raise UnsupportedOrderError(f"{what} must be a whole number, got {value}.")
    return int(value)


def build_public_order(
    intent: OrderIntent,
    *,
    order_id: str | None = None,
    gtc_horizon_days: int = 60,
    remap_pm_settled: bool = True,
    now_utc: dt.datetime | None = None,
) -> TranslatedOrder:
    """Turn an OrderIntent into Public order and preflight requests.

    Terms the SDK's request models refuse raise UnsupportedOrderError, like every other
    order the kit cannot map, rather than a raw pydantic ValidationError.
    """
    oid = order_id or str(uuid.uuid4())
    warns = list(intent.warnings)
    try:
        expiration = _expiration(
            intent, gtc_horizon_days=gtc_horizon_days, now_utc=now_utc, warns=warns
        )
        if intent.is_multileg:
            return _build_multi_leg(intent, oid, expiration, remap_pm_settled, warns)
        return _build_single_leg(intent, oid, expiration, remap_pm_settled, warns)
    except PydanticValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err.get('loc', ())) or 'order'}: {err.get('msg', '')}"
            for err in exc.errors()
        )
        raise UnsupportedOrderError(
            f"Public's {exc.title} refused the order terms: {problems}"
        ) from exc


def _build_single_leg(
    intent: OrderIntent,
    order_id: str,
    expiration: OrderExpirationRequest,
    remap_pm_settled: bool,
    warns: list[str],
) -> TranslatedOrder:
    if intent.price_type not in _SINGLE_TYPES:
        raise UnsupportedOrderError(
            f"Single-leg order type {intent.price_type.value} is not supported on Public.",
            hint="Use MARKET, LIMIT, STOP, or STOP_LIMIT for single-leg orders.",
        )
    leg = intent.legs[0]
    side = _SIDES[leg.side]
    open_close = _EFFECTS.get(leg.position_effect) if leg.position_effect else None

    if leg.is_option:
        if open_close is None:
            raise UnsupportedOrderError(
                f"Option leg {leg.side.value} must say whether it opens or closes a position.",
                hint="Use BUY_TO_OPEN, SELL_TO_OPEN, BUY_TO_CLOSE, or SELL_TO_CLOSE.",
            )
        instrument = OrderInstrument(
            symbol=_option_symbol(leg, remap_pm_settled=remap_pm_settled, warns=warns),
            type=InstrumentType.OPTION,
        )
        session = None
        quantity = leg.quantity  # whole contracts (enforced by LegIntent)
    else:
        instrument = OrderInstrument(symbol=leg.underlying, type=InstrumentType.EQUITY)
        session = _SESSIONS.get(intent.session) if intent.session else None
        quantity = _share_quantity(leg.quantity, warns)

    order_type = _SINGLE_TYPES[intent.price_type]
    limit_price = intent.limit_price
    if limit_price is not None:
        limit_price = _to_cents(
            limit_price, round_up=leg.side is Side.SELL, what="Limit price", warns=warns
        )
        if limit_price == 0:
            raise UnsupportedOrderError(
                f"Limit price {intent.limit_price} is zero once rounded to cents.",
                hint="Use a limit price of at least 0.01.",
            )
    stop_price = intent.stop_price
    if stop_price is not None:
        # Round toward the side that triggers no later than asked: a sell stop up, a buy stop down.
        stop_price = _to_cents(
            stop_price, round_up=leg.side is Side.SELL, what="Stop price", warns=warns
        )
        if stop_price == 0:
            raise UnsupportedOrderError(
                f"Stop price {intent.stop_price} is zero once rounded to cents.",
                hint="Use a stop price of at least 0.01.",
            )
    order_req = OrderRequest(
        order_id=order_id,
        instrument=instrument,
        order_side=side,
        order_type=order_type,
        expiration=expiration,
        quantity=quantity,
        limit_price=limit_price,
        stop_price=stop_price,
        open_close_indicator=open_close,
        equity_market_session=session,
    )
    preflight_req = PreflightRequest(
        instrument=instrument,
        order_side=side,
        order_type=order_type,
        expiration=expiration,
        quantity=quantity,
        limit_price=limit_price,
        stop_price=stop_price,
        open_close_indicator=open_close,
        equity_market_session=session,
    )
    return TranslatedOrder(
        is_multileg=False,
        order_id=order_id,
        order_request=order_req,
        preflight_request=preflight_req,
        total_contracts=intent.option_contracts,
        underlying_symbols=intent.underlyings,
        earliest_expiration=intent.earliest_expiration,
        warnings=tuple(warns),
        intent=intent,
    )


def _build_multi_leg(
    intent: OrderIntent,
    order_id: str,
    expiration: OrderExpirationRequest,
    remap_pm_settled: bool,
    warns: list[str],
) -> TranslatedOrder:
    if not (2 <= len(intent.legs) <= 6):
        raise UnsupportedOrderError(
            f"Multi-leg order has {len(intent.legs)} legs; Public supports 2 to 6 legs.",
            hint="Split orders with more than 6 legs into separate multi-leg orders.",
        )
    if intent.price_type not in {PriceType.NET_CREDIT, PriceType.NET_DEBIT}:
        raise UnsupportedOrderError(
            f"Multi-leg {intent.price_type.value} orders are not supported on Public "
            "(multi-leg orders must be LIMIT).",
            hint="Use NET_CREDIT or NET_DEBIT with a non-zero price.",
        )
    assert intent.limit_price is not None  # enforced by OrderIntent
    is_credit = intent.price_type is PriceType.NET_CREDIT
    # Credits round up (collect at least as much), debits round down (pay no more).
    amount = _to_cents(intent.limit_price, round_up=is_credit, what="Net price", warns=warns)
    if amount == 0:
        raise UnsupportedOrderError(
            f"Multi-leg limit price must be non-zero (got {intent.limit_price}, which is 0.00 "
            "in cents).",
            hint="Use NET_CREDIT or NET_DEBIT with a non-zero price.",
        )
    limit_price = -amount if is_credit else amount

    if sum(1 for leg in intent.legs if not leg.is_option) > 1:
        raise UnsupportedOrderError(
            "Public multi-leg orders allow at most 1 equity leg.",
            hint="Submit additional equity legs as separate single-leg orders.",
        )

    qtys = [
        _whole(leg.quantity if leg.is_option else _share_quantity(leg.quantity, warns),
               "Multi-leg leg quantity")
        for leg in intent.legs
    ]
    spread_qty = math.gcd(*qtys)
    pub_legs: list[OrderLegRequest] = []
    for leg, qty in zip(intent.legs, qtys):
        open_close = _EFFECTS.get(leg.position_effect) if leg.position_effect else None
        if leg.is_option:
            if open_close is None:
                raise UnsupportedOrderError(
                    f"Option leg {leg.side.value} must say whether it opens or closes a position."
                )
            leg_inst = LegInstrument(
                symbol=_option_symbol(leg, remap_pm_settled=remap_pm_settled, warns=warns),
                type=LegInstrumentType.OPTION,
            )
        else:
            # Public's multi-leg API takes no open/close on equity legs, so a short sale or
            # buy-to-cover can't be expressed; a plain buy or sell needs no indicator.
            plain = {Side.BUY: PositionEffect.OPEN, Side.SELL: PositionEffect.CLOSE}[leg.side]
            if leg.position_effect not in (None, plain):
                kind = "short sale" if leg.side is Side.SELL else "buy-to-cover"
                raise UnsupportedOrderError(
                    f"Public multi-leg orders cannot carry an equity {kind} leg.",
                    hint="Place the equity leg as its own single-leg order.",
                )
            open_close = None
            leg_inst = LegInstrument(symbol=leg.underlying, type=LegInstrumentType.EQUITY)
        pub_legs.append(
            OrderLegRequest(
                instrument=leg_inst,
                side=_SIDES[leg.side],
                open_close_indicator=open_close,
                ratio_quantity=qty // spread_qty,
            )
        )

    return TranslatedOrder(
        is_multileg=True,
        order_id=order_id,
        order_request=MultilegOrderRequest(
            order_id=order_id,
            quantity=spread_qty,
            type=OrderType.LIMIT,
            limit_price=limit_price,
            expiration=expiration,
            legs=pub_legs,
        ),
        preflight_request=PreflightMultiLegRequest(
            order_type=OrderType.LIMIT,
            expiration=expiration,
            quantity=spread_qty,
            limit_price=limit_price,
            legs=pub_legs,
        ),
        total_contracts=intent.option_contracts,
        underlying_symbols=intent.underlyings,
        earliest_expiration=intent.earliest_expiration,
        warnings=tuple(warns),
        intent=intent,
    )
