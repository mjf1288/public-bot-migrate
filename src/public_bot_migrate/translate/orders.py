"""Translate schwab-py / tda-api order specs into Public.com SDK request models."""

from __future__ import annotations

import datetime as dt
import math
import uuid
import warnings
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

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

from public_bot_migrate.exceptions import UnsupportedOrderError
from public_bot_migrate.translate.symbols import (
    is_option_symbol,
    parse_option_symbol,
)

_SINGLE_LEG_ORDER_TYPES: dict[str, OrderType] = {
    "MARKET": OrderType.MARKET,
    "LIMIT": OrderType.LIMIT,
    "STOP": OrderType.STOP,
    "STOP_LIMIT": OrderType.STOP_LIMIT,
}

_INSTRUCTION_MAP: dict[str, tuple[OrderSide, OpenCloseIndicator | None]] = {
    "BUY": (OrderSide.BUY, None),
    "SELL": (OrderSide.SELL, None),
    "SELL_SHORT": (OrderSide.SELL, OpenCloseIndicator.OPEN),
    "BUY_TO_COVER": (OrderSide.BUY, OpenCloseIndicator.CLOSE),
    "BUY_TO_OPEN": (OrderSide.BUY, OpenCloseIndicator.OPEN),
    "SELL_TO_OPEN": (OrderSide.SELL, OpenCloseIndicator.OPEN),
    "BUY_TO_CLOSE": (OrderSide.BUY, OpenCloseIndicator.CLOSE),
    "SELL_TO_CLOSE": (OrderSide.SELL, OpenCloseIndicator.CLOSE),
}


@dataclass(frozen=True)
class TranslatedOrder:
    """Result of translating a Schwab order spec into Public SDK request objects."""

    is_multileg: bool
    order_id: str
    order_request: OrderRequest | MultilegOrderRequest
    preflight_request: PreflightRequest | PreflightMultiLegRequest
    total_contracts: int
    underlying_symbols: tuple[str, ...]
    earliest_expiration: dt.date | None
    warnings: tuple[str, ...] = field(default_factory=tuple)


def _extract_spec(order_spec: Any) -> dict[str, Any]:
    if hasattr(order_spec, "build") and callable(order_spec.build):
        built = order_spec.build()
        if not isinstance(built, dict):
            raise UnsupportedOrderError(
                f"OrderBuilder.build() returned {type(built).__name__}, expected dict."
            )
        return built
    if isinstance(order_spec, dict):
        return order_spec
    raise UnsupportedOrderError(
        f"Unsupported order_spec type: {type(order_spec).__name__}",
        hint="Pass a schwab-py OrderBuilder or a Schwab order spec dict.",
    )


def _map_expiration(
    duration: str,
    *,
    gtc_horizon_days: int = 60,
    now_utc: dt.datetime | None = None,
) -> tuple[OrderExpirationRequest, list[str]]:
    dur = (duration or "DAY").upper()
    warns: list[str] = []
    if dur == "DAY":
        return OrderExpirationRequest(time_in_force=TimeInForce.DAY), warns
    if dur in {"GOOD_TILL_CANCEL", "GTC"}:
        base = now_utc or dt.datetime.now(dt.timezone.utc)
        exp_time = (base + dt.timedelta(days=gtc_horizon_days)).replace(
            hour=20, minute=0, second=0, microsecond=0
        )
        msg = (
            f"Schwab duration {dur} mapped to Public GTD "
            f"(expiration_time={exp_time.isoformat()}). Public supports DAY and GTD only."
        )
        warns.append(msg)
        warnings.warn(msg, UserWarning, stacklevel=3)
        return (
            OrderExpirationRequest(time_in_force=TimeInForce.GTD, expiration_time=exp_time),
            warns,
        )
    raise UnsupportedOrderError(
        f"Unsupported Schwab duration: {dur!r}.",
        hint="Use Duration.DAY or Duration.GOOD_TILL_CANCEL (mapped to GTD).",
    )


def _map_session(session: str | None) -> EquityMarketSession | None:
    if not session:
        return None
    sess = session.upper()
    if sess == "NORMAL":
        return EquityMarketSession.CORE
    if sess in {"AM", "PM", "SEAMLESS"}:
        return EquityMarketSession.EXTENDED
    return None


def _to_decimal(value: Any, field_name: str) -> Decimal:
    if value is None:
        raise UnsupportedOrderError(f"Missing required numeric field: {field_name}")
    return Decimal(str(value))


def translate_schwab_order(
    order_spec: Any,
    *,
    order_id: str | None = None,
    gtc_horizon_days: int = 60,
    remap_pm_settled: bool = True,
    now_utc: dt.datetime | None = None,
) -> TranslatedOrder:
    """Translate a Schwab OrderBuilder or dict into Public order + preflight requests."""
    spec = _extract_spec(order_spec)
    oid = order_id or str(uuid.uuid4())

    strategy_type = str(spec.get("orderStrategyType", "SINGLE")).upper()
    if strategy_type != "SINGLE":
        raise UnsupportedOrderError(
            f"Schwab orderStrategyType={strategy_type!r} (OCO/TRIGGER) is not supported in v1.",
            hint=(
                "For equity exits, use Public's native OrderClass.BRACKET / OTO. "
                "For options exits, place the entry order and manage exits via client.stream."
            ),
        )

    legs = spec.get("orderLegCollection") or []
    if not legs:
        raise UnsupportedOrderError(
            "Schwab order spec contains no legs in orderLegCollection."
        )

    expiration, warns = _map_expiration(
        str(spec.get("duration", "DAY")),
        gtc_horizon_days=gtc_horizon_days,
        now_utc=now_utc,
    )
    raw_order_type = str(spec.get("orderType", "LIMIT")).upper()
    session = _map_session(spec.get("session"))

    if len(legs) == 1:
        return _translate_single_leg(
            spec=spec,
            leg=legs[0],
            order_id=oid,
            raw_order_type=raw_order_type,
            expiration=expiration,
            session=session,
            remap_pm_settled=remap_pm_settled,
            warns=warns,
        )

    return _translate_multi_leg(
        spec=spec,
        legs=legs,
        order_id=oid,
        raw_order_type=raw_order_type,
        expiration=expiration,
        remap_pm_settled=remap_pm_settled,
        warns=warns,
    )


def _translate_single_leg(
    *,
    spec: dict[str, Any],
    leg: dict[str, Any],
    order_id: str,
    raw_order_type: str,
    expiration: OrderExpirationRequest,
    session: EquityMarketSession | None,
    remap_pm_settled: bool,
    warns: list[str],
) -> TranslatedOrder:
    if raw_order_type not in _SINGLE_LEG_ORDER_TYPES:
        raise UnsupportedOrderError(
            f"Unsupported single-leg Schwab orderType={raw_order_type!r}.",
            hint="Use MARKET, LIMIT, STOP, or STOP_LIMIT for single-leg orders.",
        )
    order_type = _SINGLE_LEG_ORDER_TYPES[raw_order_type]

    instruction = str(leg.get("instruction", "")).upper()
    if instruction not in _INSTRUCTION_MAP:
        raise UnsupportedOrderError(f"Unsupported Schwab instruction: {instruction!r}")
    side, open_close = _INSTRUCTION_MAP[instruction]

    inst = leg.get("instrument") or {}
    raw_symbol = str(inst.get("symbol", "")).strip()
    asset_type = str(inst.get("assetType", "")).upper()
    is_option = asset_type == "OPTION" or is_option_symbol(raw_symbol)

    earliest_exp: dt.date | None = None
    if is_option:
        parsed = parse_option_symbol(raw_symbol)
        pub_symbol = parsed.to_public_osi(remap_pm_settled=remap_pm_settled)
        if pub_symbol != parsed.to_public_osi(remap_pm_settled=False):
            warns.append(
                f"Remapped AM-settled index root {parsed.root} -> {pub_symbol[:4]} "
                "(Public lists PM-settled index series only)."
            )
        order_inst = OrderInstrument(symbol=pub_symbol, type=InstrumentType.OPTION)
        underlying = parsed.base_underlying
        earliest_exp = parsed.expiration
        if open_close is None:
            raise UnsupportedOrderError(
                f"Option leg instruction {instruction!r} must specify OPEN or CLOSE.",
                hint="Use BUY_TO_OPEN, SELL_TO_OPEN, BUY_TO_CLOSE, or SELL_TO_CLOSE.",
            )
        eq_session = None
    else:
        pub_symbol = raw_symbol.upper()
        order_inst = OrderInstrument(symbol=pub_symbol, type=InstrumentType.EQUITY)
        underlying = pub_symbol
        eq_session = session

    qty = _to_decimal(leg.get("quantity"), "quantity")
    limit_price = (
        _to_decimal(spec.get("price"), "price")
        if order_type in {OrderType.LIMIT, OrderType.STOP_LIMIT}
        else None
    )
    stop_price = (
        _to_decimal(spec.get("stopPrice"), "stopPrice")
        if order_type in {OrderType.STOP, OrderType.STOP_LIMIT}
        else None
    )

    order_req = OrderRequest(
        order_id=order_id,
        instrument=order_inst,
        order_side=side,
        order_type=order_type,
        expiration=expiration,
        quantity=qty,
        limit_price=limit_price,
        stop_price=stop_price,
        open_close_indicator=open_close,
        equity_market_session=eq_session,
    )
    preflight_req = PreflightRequest(
        instrument=order_inst,
        order_side=side,
        order_type=order_type,
        expiration=expiration,
        quantity=qty,
        limit_price=limit_price,
        stop_price=stop_price,
        open_close_indicator=open_close,
        equity_market_session=eq_session,
    )

    return TranslatedOrder(
        is_multileg=False,
        order_id=order_id,
        order_request=order_req,
        preflight_request=preflight_req,
        total_contracts=int(qty) if is_option else 0,
        underlying_symbols=(underlying,),
        earliest_expiration=earliest_exp,
        warnings=tuple(warns),
    )


def _translate_multi_leg(
    *,
    spec: dict[str, Any],
    legs: list[dict[str, Any]],
    order_id: str,
    raw_order_type: str,
    expiration: OrderExpirationRequest,
    remap_pm_settled: bool,
    warns: list[str],
) -> TranslatedOrder:
    if not (2 <= len(legs) <= 6):
        raise UnsupportedOrderError(
            f"Multi-leg order has {len(legs)} legs; Public supports 2 to 6 legs.",
            hint="Split orders with more than 6 legs into separate multi-leg orders.",
        )

    if raw_order_type in {"MARKET", "NET_ZERO"}:
        raise UnsupportedOrderError(
            f"Multi-leg orderType={raw_order_type!r} is not supported on Public.",
            hint="Use NET_CREDIT, NET_DEBIT, or LIMIT with a non-zero price.",
        )
    if raw_order_type not in {"LIMIT", "NET_CREDIT", "NET_DEBIT"}:
        raise UnsupportedOrderError(
            f"Unsupported multi-leg orderType={raw_order_type!r}.",
            hint="Use NET_CREDIT, NET_DEBIT, or LIMIT.",
        )

    raw_price = _to_decimal(spec.get("price"), "price")
    if raw_order_type == "NET_CREDIT":
        # Public multi-leg API uses negative limitPrice for credit orders.
        limit_price = -abs(raw_price)
    elif raw_order_type == "NET_DEBIT":
        limit_price = abs(raw_price)
    else:
        limit_price = raw_price

    raw_qtys: list[int] = []
    for leg in legs:
        q = int(_to_decimal(leg.get("quantity"), "quantity"))
        if q <= 0:
            raise UnsupportedOrderError(f"Leg quantity must be > 0, got {q}.")
        raw_qtys.append(q)

    spread_qty = math.gcd(*raw_qtys)
    equity_leg_count = 0
    pub_legs: list[OrderLegRequest] = []
    underlyings: set[str] = set()
    expirations: list[dt.date] = []
    total_option_contracts = 0

    for leg, raw_q in zip(legs, raw_qtys):
        instruction = str(leg.get("instruction", "")).upper()
        if instruction not in _INSTRUCTION_MAP:
            raise UnsupportedOrderError(f"Unsupported Schwab instruction: {instruction!r}")
        side, open_close = _INSTRUCTION_MAP[instruction]

        inst = leg.get("instrument") or {}
        raw_symbol = str(inst.get("symbol", "")).strip()
        asset_type = str(inst.get("assetType", "")).upper()
        is_option = asset_type == "OPTION" or is_option_symbol(raw_symbol)

        if is_option:
            parsed = parse_option_symbol(raw_symbol)
            pub_symbol = parsed.to_public_osi(remap_pm_settled=remap_pm_settled)
            if pub_symbol != parsed.to_public_osi(remap_pm_settled=False):
                warns.append(
                    f"Remapped AM-settled index root {parsed.root} -> {pub_symbol[:4]} "
                    "(Public lists PM-settled index series only)."
                )
            leg_inst = LegInstrument(symbol=pub_symbol, type=LegInstrumentType.OPTION)
            if open_close is None:
                raise UnsupportedOrderError(
                    f"Option leg instruction {instruction!r} must specify OPEN or CLOSE."
                )
            underlyings.add(parsed.base_underlying)
            expirations.append(parsed.expiration)
            total_option_contracts += raw_q
        else:
            equity_leg_count += 1
            if equity_leg_count > 1:
                raise UnsupportedOrderError(
                    "Public multi-leg orders allow at most 1 equity leg.",
                    hint="Submit additional equity legs as separate single-leg orders.",
                )
            pub_symbol = raw_symbol.upper()
            leg_inst = LegInstrument(symbol=pub_symbol, type=LegInstrumentType.EQUITY)
            underlyings.add(pub_symbol)

        pub_legs.append(
            OrderLegRequest(
                instrument=leg_inst,
                side=side,
                open_close_indicator=open_close,
                ratio_quantity=raw_q // spread_qty,
            )
        )

    order_req = MultilegOrderRequest(
        order_id=order_id,
        quantity=spread_qty,
        type=OrderType.LIMIT,
        limit_price=limit_price,
        expiration=expiration,
        legs=pub_legs,
    )
    preflight_req = PreflightMultiLegRequest(
        order_type=OrderType.LIMIT,
        expiration=expiration,
        quantity=spread_qty,
        limit_price=limit_price,
        legs=pub_legs,
    )

    return TranslatedOrder(
        is_multileg=True,
        order_id=order_id,
        order_request=order_req,
        preflight_request=preflight_req,
        total_contracts=total_option_contracts,
        underlying_symbols=tuple(sorted(underlyings)),
        earliest_expiration=min(expirations) if expirations else None,
        warnings=tuple(warns),
    )
