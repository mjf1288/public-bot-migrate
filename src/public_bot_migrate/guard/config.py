"""Deterministic guard configuration for migrated bots."""

from __future__ import annotations

import datetime as dt
import os
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path


def _parse_time_hhmm(raw: str | None) -> dt.time | None:
    if not raw:
        return None
    parts = raw.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"Expected HH:MM for 0DTE cutoff, got {raw!r}")
    return dt.time(int(parts[0]), int(parts[1]))


@dataclass(frozen=True)
class GuardConfig:
    """Risk and execution safety guardrails shared by shim and native ports.

    The fields are type-checked when the config is built: ``live`` must be exactly True or
    False, because a string such as ``"false"`` would otherwise count as true and trade live.

    ``require_preflight=False`` skips Public's preflight before every placement and
    replacement, and with it every rule that reads the preflight: today that is
    ``max_buying_power_requirement``, so the two cannot be combined (ValueError). The rules
    that do not need a preflight (contract count, allowlist, 0DTE cutoff, rate limit) still
    apply.
    """

    live: bool = False
    # False skips the preflight and every rule based on it (see the class docstring).
    require_preflight: bool = True
    max_contracts_per_order: int = 20
    max_buying_power_requirement: Decimal | None = None
    symbol_allowlist: tuple[str, ...] | None = None
    zero_dte_cutoff_et: dt.time | None = dt.time(15, 45)
    max_orders_per_minute: int = 10
    audit_log_path: Path | None = None
    # When a replace changes legs, the original is cancelled first and the replacement is
    # placed only after Public confirms the cancel within this many seconds.
    replace_cancel_timeout_s: float = 10.0

    def __post_init__(self) -> None:
        for name in ("live", "require_preflight"):
            value = getattr(self, name)
            if type(value) is not bool:
                raise TypeError(
                    f"GuardConfig.{name} must be True or False, got {value!r} "
                    f"({type(value).__name__}). A string such as 'false' or '0' would count as "
                    "true; parse it first (GuardConfig.from_env reads PUBLIC_LIVE=1)."
                )
        for name in ("max_contracts_per_order", "max_orders_per_minute"):
            value = getattr(self, name)
            if type(value) is bool or not isinstance(value, int):
                raise TypeError(
                    f"GuardConfig.{name} must be an int, got {value!r} ({type(value).__name__})."
                )
            if value < 0:
                raise ValueError(f"GuardConfig.{name} must be 0 or more, got {value}.")
        bpr = self.max_buying_power_requirement
        if bpr is not None:
            if type(bpr) is bool or not isinstance(bpr, (int, Decimal)):
                raise TypeError(
                    "GuardConfig.max_buying_power_requirement must be a Decimal, an int or None, "
                    f"got {bpr!r} ({type(bpr).__name__})."
                )
            bpr = Decimal(bpr)
            if not bpr.is_finite() or bpr < 0:
                raise ValueError(
                    f"GuardConfig.max_buying_power_requirement must be 0 or more, got {bpr}."
                )
            object.__setattr__(self, "max_buying_power_requirement", bpr)
            if not self.require_preflight:
                raise ValueError(
                    "GuardConfig.max_buying_power_requirement needs require_preflight=True: the "
                    "cap is checked against Public's preflight, so without one it would never be "
                    "enforced. Remove the cap or keep the preflight."
                )
        timeout = self.replace_cancel_timeout_s
        if type(timeout) is bool or not isinstance(timeout, (int, float, Decimal)):
            raise TypeError(
                "GuardConfig.replace_cancel_timeout_s must be a number of seconds, got "
                f"{timeout!r} ({type(timeout).__name__})."
            )
        if not timeout >= 0:  # also refuses NaN
            raise ValueError(
                f"GuardConfig.replace_cancel_timeout_s must be 0 or more, got {timeout}."
            )
        object.__setattr__(self, "replace_cancel_timeout_s", float(timeout))

    @classmethod
    def from_env(cls) -> GuardConfig:
        """Build GuardConfig from standard environment variables."""
        live = os.environ.get("PUBLIC_LIVE", "0").strip() == "1"
        max_contracts = int(os.environ.get("PUBLIC_MAX_CONTRACTS", "20"))
        bpr_raw = os.environ.get("PUBLIC_MAX_BPR")
        max_bpr = Decimal(bpr_raw) if bpr_raw else None
        allow_raw = os.environ.get("PUBLIC_SYMBOL_ALLOWLIST", "").strip()
        allowlist = (
            tuple(s.strip().upper() for s in allow_raw.split(",") if s.strip())
            if allow_raw
            else None
        )
        cutoff_raw = os.environ.get("PUBLIC_0DTE_CUTOFF_ET", "15:45").strip()
        cutoff = _parse_time_hhmm(cutoff_raw) if cutoff_raw.lower() not in {"", "none", "off"} else None
        max_opm = int(os.environ.get("PUBLIC_MAX_ORDERS_PER_MIN", "10"))
        audit_raw = os.environ.get("PUBLIC_AUDIT_LOG", "").strip()
        audit_path = Path(audit_raw) if audit_raw else None
        replace_timeout = float(os.environ.get("PUBLIC_REPLACE_CANCEL_TIMEOUT_S", "10"))

        return cls(
            live=live,
            require_preflight=True,
            max_contracts_per_order=max_contracts,
            max_buying_power_requirement=max_bpr,
            symbol_allowlist=allowlist,
            zero_dte_cutoff_et=cutoff,
            max_orders_per_minute=max_opm,
            audit_log_path=audit_path,
            replace_cancel_timeout_s=replace_timeout,
        )
