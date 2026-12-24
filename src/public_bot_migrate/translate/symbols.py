"""Symbol translation between Schwab, legacy TD Ameritrade (tda-api), and Public.com."""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

from public_api_sdk import InstrumentType, OrderExpirationRequest, TimeInForce

from public_bot_migrate.exceptions import MigrationError, UnsupportedOrderError

# Index underlyings supported on Public.com options / market data.
PUBLIC_INDEX_SYMBOLS: frozenset[str] = frozenset({"SPX", "XSP", "NDX", "VIX", "RUT"})

# Public lists PM-settled index series only; third-Friday SPX/NDX return under SPXW/NDXP.
PM_SETTLED_ROOT_REMAP: dict[str, str] = {
    "SPX": "SPXW",
    "NDX": "NDXP",
}

# Schwab/Public OSI: root (1-6 letters, optional spaces) + YYMMDD + C/P + 8-digit strike (x1000)
_OSI_RE = re.compile(r"^([A-Z0-9]{1,6})\s*(\d{6})([CP])(\d{8})$")

# Legacy tda-api: ROOT_MMDDYYCSTRIKE (e.g. SPY_121726P713 or SPY_121726P713.5)
_TDA_OPTION_RE = re.compile(r"^([A-Z0-9]{1,6})_(\d{2})(\d{2})(\d{2})([CP])(\d+(?:\.\d+)?)$")

# How far a strike may sit from the 0.001 OSI grid and still count as on it (float noise).
_STRIKE_NOISE = Decimal("1e-6")


@dataclass(frozen=True)
class ParsedOptionSymbol:
    root: str
    expiration: dt.date
    right: str  # "C" or "P"
    strike: Decimal

    @property
    def strike_osi_digits(self) -> str:
        """The strike as OSI's 8 digits (strike x 1000).

        OSI strikes are on a 0.001 grid. Rounding absorbs float noise (a strike written as
        0.30000000000000004 is 0.300), but a strike that is really off the grid, such as
        713.0005, is refused: rounding it would pick a neighbouring contract.
        """
        try:
            scaled = int((self.strike * Decimal("1000")).quantize(Decimal("1")))
        except InvalidOperation:
            scaled = -1
        if not 0 < scaled < 10**8:
            raise UnsupportedOrderError(
                f"Option strike {self.strike} does not fit an OSI symbol (0 < strike < 100000)."
            )
        if abs(self.strike - Decimal(scaled) / Decimal("1000")) > _STRIKE_NOISE:
            raise UnsupportedOrderError(
                f"Option strike {self.strike} is not on OSI's 0.001 strike grid.",
                hint="Give the strike with at most 3 decimal places.",
            )
        return f"{scaled:08d}"

    def to_public_osi(self, *, remap_pm_settled: bool = True) -> str:
        root = PM_SETTLED_ROOT_REMAP.get(self.root, self.root) if remap_pm_settled else self.root
        return f"{root}{self.expiration:%y%m%d}{self.right}{self.strike_osi_digits}"

    def to_schwab_osi(self) -> str:
        return f"{self.root:<6}{self.expiration:%y%m%d}{self.right}{self.strike_osi_digits}"

    @property
    def base_underlying(self) -> str:
        if self.root == "SPXW":
            return "SPX"
        if self.root == "NDXP":
            return "NDX"
        return self.root


def parse_option_symbol(symbol: str) -> ParsedOptionSymbol:
    """Parse Schwab space-padded OSI, Public compact OSI, or legacy TDA option symbols."""
    raw = symbol.strip().upper()
    if raw.startswith("."):
        raw = raw[1:]

    m_osi = _OSI_RE.match(raw)
    if m_osi:
        root, yymmdd, right, strike_digits = m_osi.groups()
        try:
            exp = dt.datetime.strptime(yymmdd, "%y%m%d").date()
        except ValueError as exc:
            raise UnsupportedOrderError(f"Option symbol {symbol!r} has an invalid date.") from exc
        strike = Decimal(strike_digits) / Decimal("1000")
        return ParsedOptionSymbol(root=root, expiration=exp, right=right, strike=strike)

    m_tda = _TDA_OPTION_RE.match(raw)
    if m_tda:
        root, mm, dd, yy, right, strike_str = m_tda.groups()
        try:
            exp = dt.date(2000 + int(yy), int(mm), int(dd))
        except ValueError as exc:
            raise UnsupportedOrderError(f"Option symbol {symbol!r} has an invalid date.") from exc
        strike = Decimal(strike_str)
        return ParsedOptionSymbol(root=root, expiration=exp, right=right, strike=strike)

    raise UnsupportedOrderError(f"Unrecognized option symbol format: {symbol!r}")


def is_option_symbol(symbol: str) -> bool:
    """Return True if symbol matches Schwab OSI, Public OSI, or legacy TDA option format."""
    try:
        parse_option_symbol(symbol)
        return True
    except MigrationError:
        return False


def to_public_option_symbol(symbol: str, *, remap_pm_settled: bool = True) -> str:
    """Convert a Schwab, TDA, or Public option symbol to Public compact OSI format.

    Remaps AM-settled SPX/NDX roots to PM-settled SPXW/NDXP by default because
    Public lists PM-settled index option series only.
    """
    return parse_option_symbol(symbol).to_public_osi(remap_pm_settled=remap_pm_settled)


def to_schwab_option_symbol(symbol: str) -> str:
    """Convert a Public or TDA option symbol into Schwab's 21-char space-padded OSI."""
    return parse_option_symbol(symbol).to_schwab_osi()


_NEW_YORK = ZoneInfo("America/New_York")


def expires_on(symbols: Iterable[Any], day: dt.date) -> bool:
    """True when one of ``symbols`` is an option that expires on ``day``."""
    names = [str(s) for s in symbols]
    return any(parse_option_symbol(s).expiration == day for s in names if is_option_symbol(s))


def is_day_order(expiration: Any, symbols: Iterable[Any], day: dt.date) -> bool:
    """True when an order that is sent or replaced on ``day`` ends with that day. Public reports
    a DAY order in an option that expires the same day as GTD, ending that afternoon (15:31, 16:01
    or 16:16 in New York, by symbol). An earlier time was asked for, so it is not a DAY order."""
    tif = getattr(expiration, "time_in_force", None)
    tif = str(getattr(tif, "value", tif))
    until = getattr(expiration, "expiration_time", None)
    if tif != "GTD" or until is None:
        return tif == "DAY"
    until = until if until.tzinfo else until.replace(tzinfo=dt.timezone.utc)
    local = until.astimezone(_NEW_YORK)
    return local.date() == day and local.time() >= dt.time(15, 30) and expires_on(symbols, day)


def reported_expiration(expiration: Any, symbols: Iterable[Any], at: dt.datetime) -> Any:
    """The expiration that Public reports for an order sent or replaced at ``at`` (aware)."""
    symbols, day = list(symbols), at.astimezone(_NEW_YORK).date()
    tif = getattr(expiration, "time_in_force", None)
    if str(getattr(tif, "value", tif)) != "DAY" or not expires_on(symbols, day):
        return expiration
    close = dt.datetime.combine(day, dt.time(16, 1), _NEW_YORK).astimezone(dt.timezone.utc)
    return OrderExpirationRequest(time_in_force=TimeInForce.GTD, expiration_time=close)


def order_symbols(order: Any) -> list[str]:
    """The traded symbols of an order or an order request: its legs', or its own."""
    parts = getattr(order, "legs", None) or [order]
    return [str(getattr(getattr(part, "instrument", None), "symbol", "")) for part in parts]


def multileg_instrument(legs: Sequence[Any]) -> SimpleNamespace:
    """The instrument Public reports on a multi-leg order: its underlying, with "-INDEX" added
    for an index (SPXW legs read back as "SPX-INDEX")."""
    symbols = [str(leg.instrument.symbol) for leg in legs]
    parsed = next((parse_option_symbol(s) for s in symbols if is_option_symbol(s)), None)
    if parsed is None:
        name = symbols[0]
    else:
        name = parsed.base_underlying
        if name in PUBLIC_INDEX_SYMBOLS:
            name += "-INDEX"
    return SimpleNamespace(symbol=name, type="MULTI_LEG_INSTRUMENT")


def normalize_underlying(symbol: str) -> tuple[str, InstrumentType]:
    """Map Schwab/TDA underlying tickers (including $SPX, $XSP, $NDX, $VIX) to Public.

    Returns:
        Tuple of (clean_symbol, InstrumentType).
    """
    raw = symbol.strip().upper()
    if raw.startswith("$"):
        clean = raw[1:]
        if clean.endswith(".X"):
            clean = clean[:-2]
        return clean, InstrumentType.INDEX
    if raw in PUBLIC_INDEX_SYMBOLS:
        return raw, InstrumentType.INDEX
    if is_option_symbol(raw):
        return to_public_option_symbol(raw), InstrumentType.OPTION
    return raw, InstrumentType.EQUITY
