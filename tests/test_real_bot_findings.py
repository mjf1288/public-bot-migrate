"""What porting three real open-source bots showed (December 2026)."""

from __future__ import annotations

import pickle
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from public_api_sdk import BarAggregation, BarPeriod, InstrumentType, OrderInstrument

from public_bot_migrate import (
    ExecutionGuard,
    GuardConfig,
    GuardRateLimitError,
    GuardRejectedError,
    LegIntent,
    OrderIntent,
    build_public_order,
    parse_option_symbol,
)
from public_bot_migrate.cli.main import main
from public_bot_migrate.compat.mock_sdk import MockPublicSdkClient
from public_bot_migrate.intent import AssetKind, PositionEffect, PriceType, Side

LOW, HIGH = "SPY   270115P00600000", "SPY   270115P00605000"


def _leg(side: str, effect: str | None, qty: int, symbol: str | None = None) -> LegIntent:
    return LegIntent(
        asset=AssetKind.OPTION if symbol else AssetKind.EQUITY,
        side=Side(side),
        quantity=Decimal(qty),
        position_effect=PositionEffect(effect) if effect else None,
        equity_symbol=None if symbol else "AAPL",
        option=parse_option_symbol(symbol) if symbol else None,
    )


def _build(price_type: PriceType, price: str, *legs: LegIntent) -> Any:
    return build_public_order(
        OrderIntent(legs=legs, price_type=price_type, limit_price=Decimal(price))
    )


def _option(side: str, effect: str, qty: int = 25) -> Any:
    return _build(PriceType.LIMIT, "0.80", _leg(side, effect, qty, LOW))


def _spread(first: str, second: str) -> Any:
    return _build(
        PriceType.NET_DEBIT, "0.80", _leg("BUY", first, 25, HIGH), _leg("SELL", second, 25, LOW)
    )


def _shares(side: str, effect: str | None = None) -> Any:
    return _build(PriceType.LIMIT, "245", _leg(side, effect, 10))


LIMITS = {
    "contracts": {"max_contracts_per_order": 20},
    "symbols": {"symbol_allowlist": ("QQQ",)},
    "buying power": {"max_buying_power_requirement": Decimal("1")},
}


def _guard(sdk: Any, **limits: Any) -> ExecutionGuard:
    return ExecutionGuard(sdk, GuardConfig(live=True, zero_dte_cutoff_et=None, **limits))


@pytest.mark.parametrize("limit", LIMITS)
@pytest.mark.parametrize("kind", ["sell", "buy back", "spread"])
def test_no_risk_limit_blocks_a_closing_option_order(limit: str, kind: str) -> None:
    order = {
        "sell": lambda: _option("SELL", "CLOSE"),
        "buy back": lambda: _option("BUY", "CLOSE"),
        "spread": lambda: _spread("CLOSE", "CLOSE"),
    }[kind]()
    sdk = MockPublicSdkClient()
    assert _guard(sdk, **LIMITS[limit]).submit_translated(order).submitted


@pytest.mark.parametrize("limit", LIMITS)
@pytest.mark.parametrize("kind", ["open", "sell to open", "roll"])
def test_risk_limits_still_block_anything_that_opens(limit: str, kind: str) -> None:
    order = {
        "open": lambda: _option("BUY", "OPEN"),
        "sell to open": lambda: _option("SELL", "OPEN"),
        "roll": lambda: _spread("CLOSE", "OPEN"),
    }[kind]()
    sdk = MockPublicSdkClient()
    with pytest.raises(GuardRejectedError):
        _guard(sdk, **LIMITS[limit]).submit_translated(order)
    assert sdk.placed_orders == []


def test_shares_can_be_sold_whatever_the_symbol_list_but_not_bought_or_shorted() -> None:
    guard = _guard(MockPublicSdkClient(), symbol_allowlist=("QQQ",))
    assert guard.submit_translated(_shares("SELL")).submitted
    with pytest.raises(GuardRejectedError, match="symbol_allowlist"):
        guard.submit_translated(_shares("BUY"))
    with pytest.raises(GuardRejectedError, match="symbol_allowlist"):
        guard.submit_translated(_shares("SELL", "OPEN"))


def test_close_goes_out_when_the_preflight_leaves_out_the_requirement() -> None:
    sdk = MockPublicSdkClient()
    sdk.perform_preflight_calculation = lambda *_, **__: SimpleNamespace(  # type: ignore[method-assign]
        buying_power_requirement=None, estimated_cost=Decimal("-80"), order_value=Decimal("80")
    )
    guard = _guard(sdk, max_buying_power_requirement=Decimal("500"))
    assert guard.submit_translated(_option("SELL", "CLOSE", 1)).submitted


def test_rate_limit_covers_closes_and_says_how_long_to_wait() -> None:
    guard = _guard(MockPublicSdkClient(), max_orders_per_minute=1)
    guard.submit_translated(_option("BUY", "OPEN", 1))
    with pytest.raises(GuardRateLimitError, match="Rate limit exceeded") as caught:
        guard.submit_translated(_option("SELL", "CLOSE", 1))
    assert 55 < caught.value.retry_after_s <= 60.2
    copy = pickle.loads(pickle.dumps(caught.value))
    assert copy.retry_after_s == caught.value.retry_after_s and str(copy) == str(caught.value)


@pytest.mark.parametrize(("body", "code", "label"), [
    ("print('market closed')", 3, "[NO ORDERS]"), ("raise SystemExit(2)", 1, "[FAIL]"),
])
def test_verify_does_not_pass_a_run_that_reached_no_order(
    body: str, code: int, label: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bot = tmp_path / "bot.py"
    bot.write_text(body + "\n")
    assert main(["verify", str(bot)]) == code
    assert capsys.readouterr().out.startswith(label)


@pytest.mark.parametrize(("period", "count"), [
    (BarPeriod.DAY, 78), (BarPeriod.MONTH, 21), (BarPeriod.YEAR, 252),
])
def test_mock_history_is_long_enough_for_indicators_and_ends_at_the_quote(
    period: Any, count: int
) -> None:
    sdk = MockPublicSdkClient()
    history = sdk.get_bars("AAPL", period)
    bars = history.regular_market.bars
    quote = sdk.get_quotes([OrderInstrument(symbol="AAPL", type=InstrumentType.EQUITY)])[0]
    assert len(bars) == history.total_expected_bars == count
    assert bars[-1].close == quote.last and isinstance(bars[-1].timestamp, str)
    assert len({b.close for b in bars}) > count // 2
    assert all(b.low <= min(b.open, b.close) <= max(b.open, b.close) <= b.high for b in bars)
    assert [b.timestamp for b in bars] == sorted({b.timestamp for b in bars})


@pytest.mark.parametrize("period", list(BarPeriod))
@pytest.mark.parametrize("size", [None, *BarAggregation])
def test_mock_history_answers_every_period_and_bar_size(period: Any, size: Any) -> None:
    bars = MockPublicSdkClient().get_bars("SPY", period, aggregation=size).regular_market.bars
    assert 1 <= len(bars) <= 5000


def test_mock_account_adds_up() -> None:
    folio = MockPublicSdkClient().get_portfolio()
    assert folio.total_account_value == sum(e.value for e in folio.equity)
