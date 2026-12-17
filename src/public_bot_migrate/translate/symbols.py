"""Symbol translation between Schwab, legacy TD Ameritrade (tda-api), and Public.com."""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from decimal import Decimal

from public_api_sdk import InstrumentType

from public_bot_migrate.exceptions import MigrationError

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


@dataclass(frozen=True)
class ParsedOptionSymbol:
    root: str
    expiration: dt.date
    right: str  # "C" or "P"
    strike: Decimal

    @property
    def strike_osi_digits(self) -> str:
        scaled = int((self.strike * Decimal("1000")).quantize(Decimal("1")))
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
        exp = dt.datetime.strptime(yymmdd, "%y%m%d").date()
        strike = Decimal(strike_digits) / Decimal("1000")
        return ParsedOptionSymbol(root=root, expiration=exp, right=right, strike=strike)

    m_tda = _TDA_OPTION_RE.match(raw)
    if m_tda:
        root, mm, dd, yy, right, strike_str = m_tda.groups()
        exp = dt.date(2000 + int(yy), int(mm), int(dd))
        strike = Decimal(strike_str)
        return ParsedOptionSymbol(root=root, expiration=exp, right=right, strike=strike)

    raise MigrationError(f"Unrecognized option symbol format: {symbol!r}")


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
