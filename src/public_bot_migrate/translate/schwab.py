"""Parse schwab-py / tda-api order specs into a broker-neutral OrderIntent.

This module knows Schwab's vocabulary only. It applies no Public.com rules: leg limits,
GTC handling, index-root remaps and price signs are the Public builder's job.
"""

from __future__ import annotations

import datetime as dt
import re
from decimal import Decimal, InvalidOperation
from typing import Any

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
from public_bot_migrate.translate.symbols import is_option_symbol, parse_option_symbol

SOURCE = "schwab"

_INSTRUCTIONS: dict[str, tuple[Side, PositionEffect | None]] = {
    "BUY": (Side.BUY, None),
    "SELL": (Side.SELL, None),
    "SELL_SHORT": (Side.SELL, PositionEffect.OPEN),
    "BUY_TO_COVER": (Side.BUY, PositionEffect.CLOSE),
    "BUY_TO_OPEN": (Side.BUY, PositionEffect.OPEN),
    "SELL_TO_OPEN": (Side.SELL, PositionEffect.OPEN),
    "BUY_TO_CLOSE": (Side.BUY, PositionEffect.CLOSE),
    "SELL_TO_CLOSE": (Side.SELL, PositionEffect.CLOSE),
}

_SINGLE_LEG_TYPES = {
    "MARKET": PriceType.MARKET,
    "LIMIT": PriceType.LIMIT,
    "STOP": PriceType.STOP,
    "STOP_LIMIT": PriceType.STOP_LIMIT,
}

_MULTI_LEG_TYPES = {
    "MARKET": PriceType.MARKET,
    "NET_CREDIT": PriceType.NET_CREDIT,
    "NET_DEBIT": PriceType.NET_DEBIT,
    "NET_ZERO": PriceType.NET_ZERO,
}

# SEAMLESS (pre-market, regular and after-hours) is Public's EXTENDED: it works through the
# rest of the day. TWENTY_FOUR_HOURS is not a Schwab value: the kit's read-back emits it for a
# Public 24-hour order, so a read-back order is re-placed in the same session.
_SESSIONS = {
    "NORMAL": Session.CORE,
    "SEAMLESS": Session.EXTENDED,
    "TWENTY_FOUR_HOURS": Session.TWENTY_FOUR_HOURS,
}

# Schwab sessions limited to one block of extended hours. Public's EXTENDED would also work
# through regular hours, so the order could fill at a time the bot did not allow.
_SINGLE_BLOCK_SESSIONS = {"AM": "pre-market only", "PM": "after-hours only"}

# Order terms Public has no equivalent for. Dropping them would send a different order: an
# ALL_OR_NONE order could partly fill, a trailing or linked stop would become a fixed one.
_UNSUPPORTED_FIELDS = (
    "specialInstruction",
    "priceLinkBasis",
    "priceLinkType",
    "stopPriceLinkBasis",
    "stopPriceLinkType",
    "stopPriceOffset",
    "activationPrice",
)


def _enum_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    return str(getattr(value, "value", value)).upper()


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


def _decimal(value: Any, field_name: str) -> Decimal:
    if value is None:
        raise UnsupportedOrderError(f"Missing required numeric field: {field_name}")
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise UnsupportedOrderError(f"Field {field_name} is not a number: {value!r}") from exc
    if not number.is_finite():
        raise UnsupportedOrderError(f"Field {field_name} is not a finite number: {value!r}")
    return number


_UTC_OFFSET = re.compile(r"(Z|[+-]\d{2}:?\d{2})$")


def _cancel_time(value: Any) -> dt.datetime | None:
    """Parse Schwab's cancelTime: an ISO 8601 time with a UTC offset (or a datetime)."""
    if value is None or value == "":
        return None
    if isinstance(value, dt.datetime):
        parsed = value
    else:
        text = str(value).strip()
        match = _UTC_OFFSET.search(text)
        if match:  # Python 3.10's fromisoformat wants "+00:00", Schwab sends "Z" or "+0000"
            offset = match.group(1)
            offset = "+00:00" if offset == "Z" else offset[:3] + ":" + offset[-2:]
            text = text[: match.start()] + offset
        try:
            parsed = dt.datetime.fromisoformat(text)
        except ValueError as exc:
            raise UnsupportedOrderError(f"cancelTime is not an ISO 8601 time: {value!r}") from exc
    if parsed.tzinfo is None:
        raise UnsupportedOrderError(
            f"cancelTime {value!r} has no UTC offset.",
            hint="Give the time with an offset, e.g. 2026-12-24T21:00:00+00:00.",
        )
    return parsed


def _is_set(value: Any) -> bool:
    """True when a spec field carries a value (not missing, None, "" or an empty list/dict)."""
    if value is None or value == "":
        return False
    if isinstance(value, (list, tuple, dict)):
        return bool(value)
    return True


def _session(raw: Any) -> Session | None:
    if raw is None or raw == "":
        return None
    name = _enum_str(raw)
    if name in _SINGLE_BLOCK_SESSIONS:
        raise UnsupportedOrderError(
            f"Schwab session {name} ({_SINGLE_BLOCK_SESSIONS[name]}) has no Public equivalent: "
            "Public's extended session also works through regular hours.",
            hint=(
                "Use Session.SEAMLESS to accept extended hours through the day, or "
                "Session.NORMAL for regular hours only."
            ),
        )
    if name not in _SESSIONS:
        raise UnsupportedOrderError(
            f"Unsupported Schwab session: {raw!r}.",
            hint="Use Session.NORMAL or Session.SEAMLESS.",
        )
    return _SESSIONS[name]


def _check_unsupported_terms(spec: dict[str, Any]) -> None:
    if _is_set(spec.get("childOrderStrategies")):
        raise UnsupportedOrderError(
            "Schwab childOrderStrategies (orders attached to this one) are not supported: only "
            "the parent order would be placed.",
            hint=(
                "Place each order on its own. For equity exits, use Public's native "
                "OrderClass.BRACKET / OTO."
            ),
        )
    for name in _UNSUPPORTED_FIELDS:
        if _is_set(spec.get(name)):
            raise UnsupportedOrderError(
                f"Schwab {name}={spec[name]!r} has no Public equivalent.",
                hint=f"Remove {name} from the order.",
            )
    stop_type = _enum_str(spec.get("stopType"))
    if stop_type not in ("", "STANDARD"):
        raise UnsupportedOrderError(
            f"Schwab stopType={stop_type!r} has no Public equivalent (Public stops are STANDARD).",
            hint="Use StopType.STANDARD or leave stopType unset.",
        )


def _parse_leg(leg: Any) -> LegIntent:
    if not isinstance(leg, dict):
        raise UnsupportedOrderError(
            f"Each orderLegCollection entry must be an object, got {type(leg).__name__}."
        )
    instruction = _enum_str(leg.get("instruction"))
    if instruction not in _INSTRUCTIONS:
        raise UnsupportedOrderError(f"Unsupported Schwab instruction: {instruction!r}")
    side, effect = _INSTRUCTIONS[instruction]

    inst = leg.get("instrument")
    if inst is None:
        inst = {}
    if not isinstance(inst, dict):
        raise UnsupportedOrderError(
            f"Schwab order leg instrument must be an object, got {type(inst).__name__}."
        )
    symbol = inst.get("symbol")
    if symbol is None or (isinstance(symbol, str) and not symbol.strip()):
        raise UnsupportedOrderError("Schwab order leg has no instrument symbol.")
    if not isinstance(symbol, str):
        raise UnsupportedOrderError(
            f"Schwab order leg instrument symbol must be a string, got {symbol!r}."
        )
    raw_symbol = symbol.strip()
    asset_type = _enum_str(inst.get("assetType"))
    qty = _decimal(leg.get("quantity"), "quantity")

    if asset_type == "OPTION" or (asset_type in {"", "OPTION"} and is_option_symbol(raw_symbol)):
        return LegIntent(
            asset=AssetKind.OPTION,
            side=side,
            quantity=qty,
            position_effect=effect,
            option=parse_option_symbol(raw_symbol),
        )
    return LegIntent(
        asset=AssetKind.EQUITY,
        side=side,
        quantity=qty,
        position_effect=effect,
        equity_symbol=raw_symbol.upper(),
    )


def parse_schwab_order(order_spec: Any) -> OrderIntent:
    """Parse a schwab-py OrderBuilder (or its dict) into an OrderIntent.

    A term the kit cannot carry to Public raises UnsupportedOrderError instead of being
    dropped: attached childOrderStrategies, specialInstruction, price links, activationPrice,
    a non-standard stopType, the AM / PM sessions and any unknown session.
    """
    spec = _extract_spec(order_spec)

    strategy_type = _enum_str(spec.get("orderStrategyType"), "SINGLE")
    if strategy_type != "SINGLE":
        raise UnsupportedOrderError(
            f"Schwab orderStrategyType={strategy_type!r} (OCO/TRIGGER) is not supported in v1.",
            hint=(
                "For equity exits, use Public's native OrderClass.BRACKET / OTO. "
                "For options exits, place the entry order and manage exits via client.stream."
            ),
        )
    _check_unsupported_terms(spec)

    raw_legs = spec.get("orderLegCollection")
    if raw_legs is not None and not isinstance(raw_legs, (list, tuple)):
        raise UnsupportedOrderError(
            f"Schwab orderLegCollection must be a list, got {type(raw_legs).__name__}."
        )
    if not raw_legs:
        raise UnsupportedOrderError("Schwab order spec contains no legs in orderLegCollection.")
    legs = tuple(_parse_leg(leg) for leg in raw_legs)

    raw_type = _enum_str(spec.get("orderType"), "LIMIT")
    if len(legs) == 1:
        if raw_type not in _SINGLE_LEG_TYPES:
            raise UnsupportedOrderError(
                f"Unsupported single-leg Schwab orderType={raw_type!r}.",
                hint="Use MARKET, LIMIT, STOP, or STOP_LIMIT for single-leg orders.",
            )
        price_type = _SINGLE_LEG_TYPES[raw_type]
    else:
        if raw_type == "LIMIT":
            # Schwab's own spread builders always say NET_CREDIT or NET_DEBIT. A bare LIMIT
            # does not say which way premium flows, and guessing wrong turns a credit
            # spread into an order that pays to open it.
            raise UnsupportedOrderError(
                "Multi-leg Schwab orderType='LIMIT' does not say whether the price is a credit "
                "or a debit.",
                hint="Use OrderType.NET_CREDIT or OrderType.NET_DEBIT for spreads.",
            )
        if raw_type not in _MULTI_LEG_TYPES:
            raise UnsupportedOrderError(
                f"Unsupported multi-leg Schwab orderType={raw_type!r}.",
                hint="Use NET_CREDIT or NET_DEBIT.",
            )
        price_type = _MULTI_LEG_TYPES[raw_type]

    limit_price: Decimal | None = None
    if price_type in {PriceType.LIMIT, PriceType.STOP_LIMIT, PriceType.NET_CREDIT, PriceType.NET_DEBIT}:
        limit_price = _decimal(spec.get("price"), "price")
        if limit_price < 0:
            raise UnsupportedOrderError(
                f"Schwab price must be non-negative, got {limit_price}.",
                hint="Schwab expresses credits with orderType=NET_CREDIT and a positive price.",
            )
    stop_price: Decimal | None = None
    if price_type in {PriceType.STOP, PriceType.STOP_LIMIT}:
        stop_price = _decimal(spec.get("stopPrice"), "stopPrice")

    raw_duration = _enum_str(spec.get("duration"), "DAY")
    good_till: dt.datetime | None = None
    if raw_duration == "DAY":
        duration = Duration.DAY
    elif raw_duration in {"GOOD_TILL_CANCEL", "GTC"}:
        # Schwab's cancelTime is when a GTC order ends. The kit's read-back carries it, so a
        # read-back order keeps its expiry through a replace instead of getting a new one.
        good_till = _cancel_time(spec.get("cancelTime"))
        duration = Duration.GTD if good_till is not None else Duration.GTC
    else:
        raise UnsupportedOrderError(
            f"Unsupported Schwab duration: {raw_duration!r}.",
            hint="Use Duration.DAY or Duration.GOOD_TILL_CANCEL (mapped to GTD).",
        )

    session = _session(spec.get("session"))

    return OrderIntent(
        legs=legs,
        price_type=price_type,
        limit_price=limit_price,
        stop_price=stop_price,
        duration=duration,
        good_till=good_till,
        session=session,
        source=SOURCE,
    )
