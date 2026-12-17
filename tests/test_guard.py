"""Tests for ExecutionGuard deterministic safety rules."""

import datetime as dt
import json
from decimal import Decimal
from pathlib import Path

import pytest
from schwab.orders.options import bull_put_vertical_open

from public_bot_migrate.compat.mock_sdk import MockPublicSdkClient
from public_bot_migrate.exceptions import DryRunBlockedError, GuardRejectedError
from public_bot_migrate.guard.config import GuardConfig
from public_bot_migrate.guard.engine import ExecutionGuard
from public_bot_migrate.translate.orders import translate_schwab_order


def _sample_spread(qty: int = 1):
    return translate_schwab_order(
        bull_put_vertical_open(
            long_put_symbol="SPY   261217P00710000",
            short_put_symbol="SPY   261217P00713000",
            quantity=qty,
            net_credit="0.25",
        )
    )


def test_dry_run_default_preflights_without_placing(tmp_path: Path) -> None:
    sdk = MockPublicSdkClient()
    audit = tmp_path / "audit.jsonl"
    guard = ExecutionGuard(
        sdk,
        config=GuardConfig(live=False, audit_log_path=audit),
        clock=lambda: dt.datetime(2026, 12, 17, 15, 0, tzinfo=dt.timezone.utc),
    )
    res = guard.submit_translated(_sample_spread(1))
    assert res.submitted is False
    assert res.dry_run is True
    assert len(sdk.preflight_calls) == 1
    assert len(sdk.placed_orders) == 0

    lines = [json.loads(x) for x in audit.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 1
    assert lines[0]["action"] == "dry_run_preflight_passed"

    with pytest.raises(DryRunBlockedError):
        guard.submit_translated(_sample_spread(1), raise_on_dry_run=True)


def test_live_mode_preflights_then_places() -> None:
    sdk = MockPublicSdkClient()
    guard = ExecutionGuard(
        sdk,
        config=GuardConfig(live=True, max_contracts_per_order=10),
        clock=lambda: dt.datetime(2026, 12, 17, 15, 0, tzinfo=dt.timezone.utc),
    )
    res = guard.submit_translated(_sample_spread(2))
    assert res.submitted is True
    assert res.dry_run is False
    assert len(sdk.preflight_calls) == 1
    assert len(sdk.placed_orders) == 1


def test_guard_blocks_oversize_allowlist_bpr_and_0dte_cutoff() -> None:
    sdk = MockPublicSdkClient()
    # Oversize (5 spreads = 10 option contracts > max 4)
    g_size = ExecutionGuard(
        sdk,
        config=GuardConfig(live=True, max_contracts_per_order=4),
        clock=lambda: dt.datetime(2026, 12, 17, 15, 0, tzinfo=dt.timezone.utc),
    )
    with pytest.raises(GuardRejectedError, match="max_contracts_per_order"):
        g_size.submit_translated(_sample_spread(5))

    # Allowlist
    g_allow = ExecutionGuard(
        sdk,
        config=GuardConfig(live=True, symbol_allowlist=("XSP",)),
        clock=lambda: dt.datetime(2026, 12, 17, 15, 0, tzinfo=dt.timezone.utc),
    )
    with pytest.raises(GuardRejectedError, match="symbol_allowlist"):
        g_allow.submit_translated(_sample_spread(1))

    # BPR limit (mock returns 300.00 per spread)
    g_bpr = ExecutionGuard(
        sdk,
        config=GuardConfig(live=True, max_buying_power_requirement=Decimal("200.00")),
        clock=lambda: dt.datetime(2026, 12, 17, 15, 0, tzinfo=dt.timezone.utc),
    )
    with pytest.raises(GuardRejectedError, match="buying_power_requirement"):
        g_bpr.submit_translated(_sample_spread(1))

    # 0DTE cutoff: 15:50 ET (20:50 UTC) > 15:45 ET cutoff
    g_cutoff = ExecutionGuard(
        sdk,
        config=GuardConfig(live=True, zero_dte_cutoff_et=dt.time(15, 45)),
        clock=lambda: dt.datetime(2026, 12, 17, 20, 50, tzinfo=dt.timezone.utc),
    )
    with pytest.raises(GuardRejectedError, match="0DTE entry blocked"):
        g_cutoff.submit_translated(_sample_spread(1))
