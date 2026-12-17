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

_OPTION_INSTRUCTIONS = frozenset({"BUY_TO_OPEN", "SELL_TO_OPEN", "BUY_TO_CLOSE", "SELL_TO_CLOSE"})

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
# ALL_OR_NONE order could partly fill, a trailing or linked stop would become a fixed one, a
# scheduled order (releaseTime) would go out at once, and a chosen tax lot method would be lost.
_UNSUPPORTED_FIELDS = (
    "specialInstruction",
    "priceLinkBasis",
    "priceLinkType",
    "stopPriceLinkBasis",
    "stopPriceLinkType",
    "stopPriceOffset",
    "activationPrice",
    "releaseTime",
    "taxLotMethod",
)

# Routing requests. Public routes orders itself, so only AUTO (the broker chooses) is accepted.
# schwab-py's builders never set these.
_ROUTING_FIELDS = ("destinationLinkName", "requestedDestination")

# Top-level keys that define the order: parse_schwab_order reads or checks every one of them.
_ORDER_FIELDS = frozenset(
    {
        "session",
        "duration",
        "orderType",
        "cancelTime",
        "complexOrderStrategyType",
        "quantity",
        "price",
        "stopPrice",
        "stopType",
        "orderLegCollection",
        "orderStrategyType",
        "childOrderStrategies",
        *_ROUTING_FIELDS,
        *_UNSUPPORTED_FIELDS,
    }
)

# Top-level keys that report on an order instead of defining it, from Schwab's get_order JSON
# and the kit's own read-back (averagePrice, dryRun, replacedBy). A bot that reads an order back
# and places or replaces it sends them along, so they are accepted and ignored.
_READ_BACK_FIELDS = frozenset(
    {
        "orderId",
        "status",
        "statusDescription",
        "filledQuantity",
        "remainingQuantity",
        "averagePrice",
        "enteredTime",
        "closeTime",
        "cancelable",
        "editable",
        "tag",
        "accountNumber",
        "orderActivityCollection",
        "replacingOrderCollection",
        "dryRun",
        "replacedBy",
    }
)

# Leg terms Public has no equivalent for (both are mutual fund terms).
_UNSUPPORTED_LEG_FIELDS = ("divCapGains", "toSymbol")

# Leg keys that define the leg; legId only numbers it in a read-back and is ignored.
_LEG_FIELDS = frozenset(
    {
        "instruction",
        "instrument",
        "quantity",
        "quantityType",
        "positionEffect",
        "orderLegType",
        *_UNSUPPORTED_LEG_FIELDS,
    }
)
_LEG_READ_BACK_FIELDS = frozenset({"legId"})

# Asset types the kit can place on Public. COLLECTIVE_INVESTMENT is how Schwab reports ETFs;
# Public trades them as equities.
_EQUITY_ASSET_TYPES = frozenset({"EQUITY", "COLLECTIVE_INVESTMENT"})
_ASSET_TYPES = _EQUITY_ASSET_TYPES | {"OPTION"}

# Schwab positionEffect values. AUTOMATIC leaves it to the broker, so it agrees with any
# instruction. A plain BUY opens a position and a plain SELL closes one (SELL_SHORT and
# BUY_TO_COVER are the other way round).
_POSITION_EFFECTS: dict[str, PositionEffect | None] = {
    "OPENING": PositionEffect.OPEN,
    "CLOSING": PositionEffect.CLOSE,
    "AUTOMATIC": None,
}
_PLAIN_EFFECT = {Side.BUY: PositionEffect.OPEN, Side.SELL: PositionEffect.CLOSE}

# complexOrderStrategyType is not sent to Public: the legs define the order. A label that
# disagrees with the number of legs means part of the order is missing (half an iron condor is a
# vertical), so it is refused. NONE fits any order; the other open-ended labels need 2+ legs.
_COMPLEX_LEG_COUNTS: dict[str, frozenset[int]] = {
    "COVERED": frozenset({2}),
    "VERTICAL": frozenset({2}),
    "BACK_RATIO": frozenset({2}),
    "CALENDAR": frozenset({2}),
    "DIAGONAL": frozenset({2}),
    "STRADDLE": frozenset({2}),
    "STRANGLE": frozenset({2}),
    "BUTTERFLY": frozenset({3, 4}),
    "COLLAR_WITH_STOCK": frozenset({3}),
    "CONDOR": frozenset({4}),
    "IRON_CONDOR": frozenset({4}),
    "VERTICAL_ROLL": frozenset({4}),
    "DOUBLE_DIAGONAL": frozenset({4}),
}
_COMPLEX_MULTI_LEG = frozenset(
    {
        "COLLAR_SYNTHETIC",
        "UNBALANCED_BUTTERFLY",
        "UNBALANCED_CONDOR",
        "UNBALANCED_IRON_CONDOR",
        "UNBALANCED_VERTICAL_ROLL",
        "CUSTOM",
    }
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


def _check_known_fields(
    fields: dict[Any, Any], known: frozenset[str], ignored: frozenset[str], where: str
) -> None:
    """Refuse a key that is neither parsed nor known to leave the order unchanged.

    An unknown key with no value (None, "", an empty list or dict) carries no term and passes.
    """
    for key, value in fields.items():
        if key in known or key in ignored or not _is_set(value):
            continue
        raise UnsupportedOrderError(
            f"Unknown Schwab order field {where}{key!r}: the kit cannot carry it to Public, and "
            "dropping it could change the order.",
            hint=f"Public cannot express it; remove {key} if it does not change the order.",
        )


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
    for name in _ROUTING_FIELDS:
        if _enum_str(spec.get(name)) not in ("", "AUTO"):
            raise UnsupportedOrderError(
                f"Schwab {name}={spec[name]!r} asks for a routing destination: Public routes "
                "orders itself.",
                hint=f"Remove {name} from the order (or set it to AUTO).",
            )
    _check_known_fields(spec, _ORDER_FIELDS, _READ_BACK_FIELDS, "")


def _asset_type(raw: Any, field_name: str) -> str:
    name = _enum_str(raw)
    if name and name not in _ASSET_TYPES:
        raise UnsupportedOrderError(
            f"Schwab {field_name} {name} is not supported: the kit places equities, ETFs and "
            "options only.",
            hint=(
                "Use EQUITY, COLLECTIVE_INVESTMENT (ETF) or OPTION legs. Place other assets "
                "through the Public SDK or app."
            ),
        )
    return name


def _check_position_effect(raw: Any, instruction: str, side: Side, effect: PositionEffect | None) -> None:
    """Refuse a positionEffect that contradicts the instruction. It is checked, never applied."""
    if not _is_set(raw):
        return
    name = _enum_str(raw)
    if name not in _POSITION_EFFECTS:
        raise UnsupportedOrderError(
            f"Unsupported Schwab positionEffect: {raw!r}.",
            hint="Use OPENING, CLOSING or AUTOMATIC, or leave positionEffect out.",
        )
    stated = _POSITION_EFFECTS[name]
    if stated is not None and stated is not (effect or _PLAIN_EFFECT[side]):
        raise UnsupportedOrderError(
            f"Schwab positionEffect {name} contradicts instruction {instruction}.",
            hint=(
                "Say it with the instruction (SELL_SHORT or BUY_TO_COVER for shares, "
                "*_TO_OPEN or *_TO_CLOSE for options), or leave positionEffect out."
            ),
        )


def _parse_leg(leg: Any, index: int) -> LegIntent:
    if not isinstance(leg, dict):
        raise UnsupportedOrderError(
            f"Each orderLegCollection entry must be an object, got {type(leg).__name__}."
        )
    _check_known_fields(leg, _LEG_FIELDS, _LEG_READ_BACK_FIELDS, f"orderLegCollection[{index}].")
    for name in _UNSUPPORTED_LEG_FIELDS:
        if _is_set(leg.get(name)):
            raise UnsupportedOrderError(
                f"Schwab order leg {name}={leg[name]!r} has no Public equivalent.",
                hint=f"Remove {name} from the leg.",
            )
    quantity_type = _enum_str(leg.get("quantityType"))
    if quantity_type not in ("", "SHARES"):
        raise UnsupportedOrderError(
            f"Schwab quantityType={quantity_type!r} has no Public equivalent: the kit would send "
            "the quantity as a number of shares.",
            hint="Give the quantity as a number of shares or contracts and leave quantityType out.",
        )
    instruction = _enum_str(leg.get("instruction"))
    if instruction not in _INSTRUCTIONS:
        raise UnsupportedOrderError(f"Unsupported Schwab instruction: {instruction!r}")
    side, effect = _INSTRUCTIONS[instruction]
    _check_position_effect(leg.get("positionEffect"), instruction, side, effect)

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
    instrument_type = _asset_type(inst.get("assetType"), "assetType")
    leg_type = _asset_type(leg.get("orderLegType"), "orderLegType")
    if instrument_type and leg_type and (instrument_type == "OPTION") != (leg_type == "OPTION"):
        raise UnsupportedOrderError(
            f"Schwab order leg says orderLegType {leg_type} but instrument assetType "
            f"{instrument_type}.",
            hint="Make orderLegType and the instrument's assetType agree, or leave orderLegType out.",
        )
    asset_type = instrument_type or leg_type
    # No ticker has the shape of an option symbol, so an equity leg with one is a mistake that
    # would otherwise go out as an equity order for the option symbol.
    if asset_type in _EQUITY_ASSET_TYPES and is_option_symbol(raw_symbol):
        source = "instrument assetType" if instrument_type else "orderLegType"
        raise UnsupportedOrderError(
            f"Schwab order leg says {source} {asset_type} but its symbol {raw_symbol!r} is an "
            "option symbol.",
            hint="Use assetType OPTION (and orderLegType OPTION, if set) for an option leg.",
        )
    qty = _decimal(leg.get("quantity"), "quantity")

    is_option = asset_type == "OPTION" or (not asset_type and is_option_symbol(raw_symbol))
    if is_option and instruction not in _OPTION_INSTRUCTIONS:
        raise UnsupportedOrderError(
            f"Schwab option leg {raw_symbol!r} has instruction {instruction}, which does not say "
            "whether it opens or closes.",
            hint="Use BUY_TO_OPEN, SELL_TO_OPEN, BUY_TO_CLOSE or SELL_TO_CLOSE for an option leg.",
        )
    if not is_option and instruction in _OPTION_INSTRUCTIONS:
        raise UnsupportedOrderError(
            f"Schwab equity leg {raw_symbol!r} has the option instruction {instruction}.",
            hint="Use BUY, SELL, SELL_SHORT or BUY_TO_COVER for a stock or ETF leg.",
        )
    if is_option:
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


def _check_complex_strategy(raw: Any, legs: tuple[LegIntent, ...]) -> None:
    name = _enum_str(raw)
    if name in ("", "NONE"):
        return
    if name in _COMPLEX_LEG_COUNTS:
        counts = _COMPLEX_LEG_COUNTS[name]
        if len(legs) in counts:
            return
        wanted = " or ".join(str(n) for n in sorted(counts))
    elif name in _COMPLEX_MULTI_LEG:
        if len(legs) >= 2:
            return
        wanted = "2 or more"
    else:
        raise UnsupportedOrderError(
            f"Unsupported Schwab complexOrderStrategyType: {raw!r}.",
            hint="Use a multi-leg strategy such as VERTICAL or CUSTOM, or leave it out.",
        )
    raise UnsupportedOrderError(
        f"Schwab complexOrderStrategyType {name} needs {wanted} legs, but the order has "
        f"{len(legs)}.",
        hint="Add the missing legs, or set complexOrderStrategyType to match the legs.",
    )


def _check_order_quantity(raw: Any, legs: tuple[LegIntent, ...]) -> None:
    """Refuse a top-level quantity that contradicts the legs, whose quantities are what is sent.

    A single-leg order's quantity must equal the leg's. A multi-leg order's quantity is the
    number of spreads (schwab-py's vertical builders set it to the leg quantity), so it must
    divide every leg quantity.
    """
    if raw is None or raw == "":
        return
    quantity = _decimal(raw, "quantity")
    if len(legs) == 1:
        consistent = quantity == legs[0].quantity
    else:
        try:
            consistent = quantity > 0 and all(leg.quantity % quantity == 0 for leg in legs)
        except InvalidOperation:  # the quotient has more digits than Decimal's context holds
            consistent = False
    if not consistent:
        leg_quantities = ", ".join(str(leg.quantity) for leg in legs)
        raise UnsupportedOrderError(
            f"Schwab order quantity {quantity} does not match the leg quantities "
            f"({leg_quantities}): the kit sends the leg quantities.",
            hint=(
                "Give each leg its full quantity. Set the order quantity to the leg quantity "
                "(single leg) or the number of spreads, or leave it out."
            ),
        )


def parse_schwab_order(order_spec: Any) -> OrderIntent:
    """Parse a schwab-py OrderBuilder (or its dict) into an OrderIntent.

    Every key must be one the kit parses or one known not to change the order. Read-back keys
    (orderId, status, filledQuantity, enteredTime, dryRun, legId, ...) are ignored, so an order
    read back with get_order can be placed or replaced. Anything else raises
    UnsupportedOrderError instead of being dropped: an unknown key, attached
    childOrderStrategies, specialInstruction, price links, activationPrice, releaseTime,
    taxLotMethod, a non-standard stopType, a routing destination other than AUTO, the AM / PM
    sessions and any unknown session. On a leg: divCapGains, toSymbol, a quantityType other
    than SHARES, an asset type other than EQUITY, COLLECTIVE_INVESTMENT (ETF) or OPTION, an
    orderLegType that disagrees with assetType, an equity or ETF leg whose symbol is an option
    symbol, and a positionEffect that contradicts the instruction. A top-level quantity or a
    complexOrderStrategyType that disagrees with the legs is refused too.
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
    legs = tuple(_parse_leg(leg, i) for i, leg in enumerate(raw_legs))
    _check_complex_strategy(spec.get("complexOrderStrategyType"), legs)
    _check_order_quantity(spec.get("quantity"), legs)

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
