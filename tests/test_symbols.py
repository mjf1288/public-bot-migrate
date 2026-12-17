"""Tests for Schwab, legacy TDA, and Public.com symbol translation."""

from decimal import Decimal

import pytest
from public_api_sdk import InstrumentType

from public_bot_migrate.exceptions import MigrationError
from public_bot_migrate.translate.symbols import (
    is_option_symbol,
    normalize_underlying,
    parse_option_symbol,
    to_public_option_symbol,
    to_schwab_option_symbol,
)


def test_schwab_space_padded_osi_to_public() -> None:
    assert to_public_option_symbol("SPY   261217P00713000") == "SPY261217P00713000"
    assert to_public_option_symbol("XSP   261217P00714000") == "XSP261217P00714000"


def test_spx_am_root_remaps_to_pm_settled_spxw() -> None:
    assert to_public_option_symbol("SPX   261218P07150000") == "SPXW261218P07150000"
    assert to_public_option_symbol("SPXW  261218P07150000") == "SPXW261218P07150000"
    assert (
        to_public_option_symbol("SPX   261218P07150000", remap_pm_settled=False)
        == "SPX261218P07150000"
    )


def test_legacy_tda_option_symbol_conversion() -> None:
    assert to_public_option_symbol("SPY_121726P713") == "SPY261217P00713000"
    assert to_public_option_symbol("SPY_121726C713.5") == "SPY261217C00713500"
    assert to_public_option_symbol("SPX_121826P7150") == "SPXW261218P07150000"


def test_round_trip_to_schwab_osi() -> None:
    assert to_schwab_option_symbol("SPY261217P00713000") == "SPY   261217P00713000"
    parsed = parse_option_symbol("SPXW261218P07150000")
    assert parsed.base_underlying == "SPX"
    assert parsed.strike == Decimal("7150.000")


def test_normalize_underlying() -> None:
    assert normalize_underlying("$SPX") == ("SPX", InstrumentType.INDEX)
    assert normalize_underlying("$SPX.X") == ("SPX", InstrumentType.INDEX)
    assert normalize_underlying("$XSP") == ("XSP", InstrumentType.INDEX)
    assert normalize_underlying("XSP") == ("XSP", InstrumentType.INDEX)
    assert normalize_underlying("SPY") == ("SPY", InstrumentType.EQUITY)
    assert normalize_underlying("SPY   261217P00713000") == (
        "SPY261217P00713000",
        InstrumentType.OPTION,
    )


def test_invalid_option_symbol() -> None:
    assert not is_option_symbol("AAPL")
    with pytest.raises(MigrationError):
        parse_option_symbol("NOT_AN_OPTION")
