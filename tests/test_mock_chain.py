"""The mock option chain is wide and consistent enough for real strategies to reach an order."""

import datetime as dt
from decimal import Decimal
from types import SimpleNamespace

import pytest

from public_bot_migrate.compat.mock_sdk import MockPublicSdkClient


def _chain(symbol: str, days: int = 7):
    sdk = MockPublicSdkClient()
    exp = sdk.today + dt.timedelta(days=days)
    return sdk.get_option_chain(
        SimpleNamespace(instrument=SimpleNamespace(symbol=symbol), expiration_date=exp.isoformat())
    )


def _strike(q) -> Decimal:
    return q.option_details.strike_price


@pytest.mark.parametrize("symbol, spot", [("SPY", 716), ("QQQ", 610), ("SPX", 7160), ("XLE", 100)])
@pytest.mark.parametrize("days", [0, 7, 45])
def test_chain_is_centred_on_the_quote_and_moves_the_right_way(symbol, spot, days) -> None:
    chain = _chain(symbol, days)
    strikes = [_strike(p) for p in chain.puts]
    assert strikes == sorted(strikes) == [_strike(c) for c in chain.calls]
    assert strikes[0] <= spot * Decimal("0.95") and strikes[-1] >= spot * Decimal("1.05")
    puts = [p.option_details for p in chain.puts]
    calls = [c.option_details for c in chain.calls]
    assert all(a.mid_price <= b.mid_price for a, b in zip(puts, puts[1:], strict=False))
    assert all(a.mid_price >= b.mid_price for a, b in zip(calls, calls[1:], strict=False))
    assert all(a.greeks.delta >= b.greeks.delta for a, b in zip(puts, puts[1:], strict=False))
    assert all(Decimal(-1) <= p.greeks.delta <= 0 <= c.greeks.delta <= 1
               for p, c in zip(puts, calls, strict=True))
    assert all(0 < q.bid <= q.ask for q in [*chain.puts, *chain.calls])


@pytest.mark.parametrize("target", ["0.16", "0.20", "0.30"])
def test_five_dollar_spread_at_a_usual_delta_pays_a_credit(target: str) -> None:
    puts = {_strike(p): p for p in _chain("SPY").puts}
    short = min(puts, key=lambda k: abs(abs(puts[k].option_details.greeks.delta) - Decimal(target)))
    long = puts[short - 5]
    assert puts[short].bid - long.ask > Decimal("0.20")


def test_three_percent_out_of_the_money_spread_pays_a_credit() -> None:
    puts = {_strike(p): p for p in _chain("SPY").puts}
    assert puts[Decimal(695)].bid > puts[Decimal(690)].ask


def test_option_quotes_match_the_chain() -> None:
    sdk = MockPublicSdkClient()
    put = next(p for p in _chain("SPY").puts if _strike(p) == 700)
    [quote] = sdk.get_quotes([put.instrument])
    assert (quote.bid, quote.ask, quote.last) == (put.bid, put.ask, put.last)
    assert quote.instrument == put.instrument
