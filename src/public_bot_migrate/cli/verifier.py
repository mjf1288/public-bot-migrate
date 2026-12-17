"""Offline mock + live preflight-only verifier for migrated bots."""

from __future__ import annotations

import datetime as dt
import runpy
import sys
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

from public_bot_migrate.compat.client import (
    Client,
    SchwabCompatClient,
    Utils,
)
from public_bot_migrate.compat.client import easy_client as real_easy_client
from public_bot_migrate.compat.mock_sdk import MockPublicSdkClient
from public_bot_migrate.guard.config import GuardConfig


@dataclass(frozen=True)
class VerifyResult:
    script: str
    mode: str  # "mock" or "live-preflight"
    passed: bool
    preflight_count: int
    placed_order_count: int
    error: str | None = None


def verify_script(
    script_path: Path,
    *,
    live_preflight: bool = False,
) -> VerifyResult:
    """Execute a bot script with placement hard-disabled (dry-run only).

    In mock mode (default), injects MockPublicSdkClient so no network or API key
    is needed. In live-preflight mode, runs against Public's real API with
    GuardConfig(live=False) enforced so only preflight endpoints are called.
    """
    mode = "live-preflight" if live_preflight else "mock"
    mock_sdk = MockPublicSdkClient()
    guard_cfg = GuardConfig(
        live=False,
        require_preflight=True,
        zero_dte_cutoff_et=None,  # Allow verification any time of day
    )
    def fixed_clock():
        return dt.datetime(2026, 12, 17, 15, 0, tzinfo=dt.timezone.utc)

    def _patched_easy_client(*args: Any, **kwargs: Any) -> SchwabCompatClient:
        kwargs["guard_config"] = guard_cfg
        if not live_preflight:
            kwargs["sdk_client"] = mock_sdk
            kwargs["account_id"] = mock_sdk.account_id
            return SchwabCompatClient(
                mock_sdk,
                default_account_id=mock_sdk.account_id,
                guard_config=guard_cfg,
                clock=fixed_clock,
            )
        return real_easy_client(*args, **kwargs)

    # Patch both public_bot_migrate and schwab.auth (if imported) for the duration of the run.
    import public_bot_migrate
    import public_bot_migrate.compat.client as compat_mod

    orig_top = public_bot_migrate.easy_client
    orig_compat = compat_mod.easy_client
    orig_schwab_auth = sys.modules.get("schwab.auth")

    fake_auth = ModuleType("schwab.auth")
    fake_auth.easy_client = _patched_easy_client  # type: ignore[attr-defined]
    fake_auth.client_from_token_file = _patched_easy_client  # type: ignore[attr-defined]
    fake_auth.client_from_login_flow = _patched_easy_client  # type: ignore[attr-defined]
    fake_auth.client_from_manual_flow = _patched_easy_client  # type: ignore[attr-defined]

    public_bot_migrate.easy_client = _patched_easy_client
    compat_mod.easy_client = _patched_easy_client
    if "schwab" in sys.modules or orig_schwab_auth is not None:
        sys.modules["schwab.auth"] = fake_auth

    try:
        runpy.run_path(str(script_path), run_name="__main__")
        return VerifyResult(
            script=str(script_path),
            mode=mode,
            passed=True,
            preflight_count=len(mock_sdk.preflight_calls),
            placed_order_count=len(mock_sdk.placed_orders),
        )
    except Exception as exc:
        return VerifyResult(
            script=str(script_path),
            mode=mode,
            passed=False,
            preflight_count=len(mock_sdk.preflight_calls),
            placed_order_count=len(mock_sdk.placed_orders),
            error=f"{type(exc).__name__}: {exc}",
        )
    finally:
        public_bot_migrate.easy_client = orig_top
        compat_mod.easy_client = orig_compat
        if orig_schwab_auth is not None:
            sys.modules["schwab.auth"] = orig_schwab_auth
        elif "schwab.auth" in sys.modules and sys.modules["schwab.auth"] is fake_auth:
            del sys.modules["schwab.auth"]


__all__ = ["Client", "Utils", "VerifyResult", "verify_script"]
