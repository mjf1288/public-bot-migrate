"""Broker-neutral order intent: the one shape every source broker is parsed into.

Each source broker (Schwab, TastyTrade, Alpaca, Tradier, IBKR, ...) gets a parser that
turns its native order object into an :class:`OrderIntent`. A single builder
(:func:`public_bot_migrate.translate.public.build_public_order`) turns an intent into
Public.com SDK requests. Public-specific rules (leg limits, GTC->GTD, PM-settled index
roots, signed multi-leg prices) live only in that builder.

Invariant: prices in an intent are never signed. ``limit_price`` and ``stop_price`` are
non-negative amounts, and whether a multi-leg order collects or pays premium is stated
explicitly by :attr:`PriceType.NET_CREDIT` / :attr:`PriceType.NET_DEBIT`. Brokers
disagree on what a positive spread price means, so a parser must resolve the sign at
the edge and never pass a raw signed number through.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum

from public_bot_migrate.exceptions import UnsupportedOrderError
from public_bot_migrate.translate.symbols import ParsedOptionSymbol


class AssetKind(str, Enum):
    EQUITY = "EQUITY"
    OPTION = "OPTION"


class Side(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class PositionEffect(str, Enum):
    OPEN = "OPEN"
    CLOSE = "CLOSE"


class PriceType(str, Enum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"
    STOP = "STOP"
    STOP_LIMIT = "STOP_LIMIT"
    NET_CREDIT = "NET_CREDIT"
    NET_DEBIT = "NET_DEBIT"
    NET_ZERO = "NET_ZERO"


class Duration(str, Enum):
    DAY = "DAY"
    GTC = "GTC"
    GTD = "GTD"


class Session(str, Enum):
    """When an equity order may work. Option orders never carry a session.

    CORE is regular hours only. EXTENDED works through the rest of the day's sessions,
    regular hours included. TWENTY_FOUR_HOURS is Public's overnight session; no Schwab
    session maps to it, but an order read back from Public can carry it.
    """

    CORE = "CORE"
    EXTENDED = "EXTENDED"
    TWENTY_FOUR_HOURS = "TWENTY_FOUR_HOURS"


_NEEDS_LIMIT = {PriceType.LIMIT, PriceType.STOP_LIMIT, PriceType.NET_CREDIT, PriceType.NET_DEBIT}
_NEEDS_STOP = {PriceType.STOP, PriceType.STOP_LIMIT}
# Far above any real order, and small enough that the SDK can still serialize the quantity
# (it sends 5 decimal places; a 1e23 share quantity no longer fits).
MAX_QUANTITY = Decimal("1e15")


@dataclass(frozen=True)
class LegIntent:
    """One leg of an order.

    ``quantity`` is the absolute number of contracts (options) or shares (equity) for
    this leg, not a ratio. The Public builder reduces leg quantities to ratios itself.
    """

    asset: AssetKind
    side: Side
    quantity: Decimal
    position_effect: PositionEffect | None = None
    equity_symbol: str | None = None
    option: ParsedOptionSymbol | None = None

    def __post_init__(self) -> None:
        if not self.quantity.is_finite() or self.quantity <= 0:
            raise UnsupportedOrderError(f"Leg quantity must be > 0, got {self.quantity}.")
        if self.quantity >= MAX_QUANTITY:
            raise UnsupportedOrderError(
                f"Leg quantity {self.quantity} is too large (must be below {MAX_QUANTITY:,.0f})."
            )
        if self.asset is AssetKind.OPTION:
            if self.option is None or self.equity_symbol is not None:
                raise UnsupportedOrderError("Option leg needs `option` set and no `equity_symbol`.")
            if self.quantity != self.quantity.to_integral_value():
                raise UnsupportedOrderError(
                    f"Option leg quantity must be a whole number of contracts, got {self.quantity}."
                )
        elif self.asset is AssetKind.EQUITY:
            if not self.equity_symbol or self.option is not None:
                raise UnsupportedOrderError("Equity leg needs `equity_symbol` set and no `option`.")

    @property
    def is_option(self) -> bool:
        return self.asset is AssetKind.OPTION

    @property
    def underlying(self) -> str:
        if self.option is not None:
            return self.option.base_underlying
        return (self.equity_symbol or "").upper()


@dataclass(frozen=True)
class OrderIntent:
    """A complete order, independent of any broker's wire format."""

    legs: tuple[LegIntent, ...]
    price_type: PriceType
    limit_price: Decimal | None = None
    stop_price: Decimal | None = None
    duration: Duration = Duration.DAY
    good_till: dt.datetime | None = None
    session: Session | None = None
    source: str = "unknown"
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if not self.legs:
            raise UnsupportedOrderError("Order has no legs.")
        for name in ("limit_price", "stop_price"):
            value = getattr(self, name)
            if value is not None and value < 0:
                raise UnsupportedOrderError(
                    f"OrderIntent.{name} must be non-negative (got {value}).",
                    hint="Parsers resolve the sign: use PriceType.NET_CREDIT or NET_DEBIT instead.",
                )
        if self.price_type in _NEEDS_LIMIT and self.limit_price is None:
            raise UnsupportedOrderError(f"{self.price_type.value} order is missing a limit price.")
        if self.price_type in _NEEDS_STOP and self.stop_price is None:
            raise UnsupportedOrderError(f"{self.price_type.value} order is missing a stop price.")
        if self.duration is Duration.GTD and self.good_till is None:
            raise UnsupportedOrderError("GTD order is missing `good_till`.")
        if self.good_till is not None and self.good_till.tzinfo is None:
            raise UnsupportedOrderError("`good_till` must be timezone-aware.")

    @property
    def is_multileg(self) -> bool:
        return len(self.legs) > 1

    @property
    def option_contracts(self) -> int:
        # Option leg quantities are whole numbers (enforced by LegIntent), so this is exact.
        return int(sum((leg.quantity for leg in self.legs if leg.is_option), Decimal(0)))

    @property
    def underlyings(self) -> tuple[str, ...]:
        return tuple(sorted({leg.underlying for leg in self.legs}))

    @property
    def earliest_expiration(self) -> dt.date | None:
        exps = [leg.option.expiration for leg in self.legs if leg.option is not None]
        return min(exps) if exps else None
