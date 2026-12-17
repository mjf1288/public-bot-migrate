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
    """Risk and execution safety guardrails shared by shim and native ports."""

    live: bool = False
    require_preflight: bool = True
    max_contracts_per_order: int = 20
    max_buying_power_requirement: Decimal | None = None
    symbol_allowlist: tuple[str, ...] | None = None
    zero_dte_cutoff_et: dt.time | None = dt.time(15, 45)
    max_orders_per_minute: int = 10
    audit_log_path: Path | None = None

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

        return cls(
            live=live,
            require_preflight=True,
            max_contracts_per_order=max_contracts,
            max_buying_power_requirement=max_bpr,
            symbol_allowlist=allowlist,
            zero_dte_cutoff_et=cutoff,
            max_orders_per_minute=max_opm,
            audit_log_path=audit_path,
        )
