"""Deterministic execution guard: preflight-before-place, dry-run default, risk limits, audit."""

from __future__ import annotations

import datetime as dt
import json
import time
from collections import deque
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from public_api_sdk import (
    MultilegOrderRequest,
    OrderRequest,
    PreflightMultiLegRequest,
    PreflightRequest,
)

from public_bot_migrate.exceptions import DryRunBlockedError, GuardRejectedError
from public_bot_migrate.guard.config import GuardConfig
from public_bot_migrate.translate.orders import TranslatedOrder
from public_bot_migrate.translate.symbols import parse_option_symbol

_NY_TZ = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class GuardResult:
    """Outcome of running an order through ExecutionGuard."""

    submitted: bool
    dry_run: bool
    order_id: str
    preflight: Any
    order_response: Any = None
    warnings: tuple[str, ...] = ()


class ExecutionGuard:
    """Wraps any PublicApiClient (or mock) with deterministic pre-trade safety checks."""

    def __init__(
        self,
        sdk_client: Any,
        config: GuardConfig | None = None,
        *,
        clock: Any | None = None,
    ) -> None:
        self.sdk = sdk_client
        self.config = config or GuardConfig.from_env()
        self._clock = clock or (lambda: dt.datetime.now(dt.timezone.utc))
        self._recent_timestamps: deque[float] = deque()

    def preflight_translated(
        self,
        translated: TranslatedOrder,
        *,
        account_id: str | None = None,
    ) -> Any:
        """Run non-mutating Public preflight for a TranslatedOrder."""
        kwargs = {"account_id": account_id} if account_id else {}
        if translated.is_multileg:
            return self.sdk.perform_multi_leg_preflight_calculation(
                translated.preflight_request, **kwargs
            )
        return self.sdk.perform_preflight_calculation(
            translated.preflight_request, **kwargs
        )

    def submit_translated(
        self,
        translated: TranslatedOrder,
        *,
        account_id: str | None = None,
        raise_on_dry_run: bool = False,
    ) -> GuardResult:
        """Validate limits, run preflight, and submit only if PUBLIC_LIVE=1."""
        self._check_pre_preflight_rules(
            total_contracts=translated.total_contracts,
            underlyings=translated.underlying_symbols,
            earliest_expiration=translated.earliest_expiration,
        )

        preflight_resp = None
        if self.config.require_preflight:
            preflight_resp = self.preflight_translated(translated, account_id=account_id)
            self._check_post_preflight_rules(preflight_resp)

        if not self.config.live:
            self._write_audit(
                action="dry_run_preflight_passed",
                order_id=translated.order_id,
                underlyings=translated.underlying_symbols,
                contracts=translated.total_contracts,
                preflight=preflight_resp,
                submitted=False,
            )
            if raise_on_dry_run:
                raise DryRunBlockedError(self._summarize_preflight(preflight_resp))
            return GuardResult(
                submitted=False,
                dry_run=True,
                order_id=translated.order_id,
                preflight=preflight_resp,
                order_response=None,
                warnings=translated.warnings,
            )

        self._record_rate_limit_tick()
        kwargs = {"account_id": account_id} if account_id else {}
        if translated.is_multileg:
            resp = self.sdk.place_multileg_order(translated.order_request, **kwargs)
        else:
            resp = self.sdk.place_order(translated.order_request, **kwargs)

        self._write_audit(
            action="live_order_submitted",
            order_id=translated.order_id,
            underlyings=translated.underlying_symbols,
            contracts=translated.total_contracts,
            preflight=preflight_resp,
            submitted=True,
        )
        return GuardResult(
            submitted=True,
            dry_run=False,
            order_id=getattr(resp, "order_id", translated.order_id),
            preflight=preflight_resp,
            order_response=resp,
            warnings=translated.warnings,
        )

    def submit_native_order(
        self,
        order_request: OrderRequest | MultilegOrderRequest,
        preflight_request: PreflightRequest | PreflightMultiLegRequest,
        *,
        account_id: str | None = None,
        raise_on_dry_run: bool = False,
    ) -> GuardResult:
        """Guard helper for native publicdotcom-py scripts (Path B)."""
        is_multi = isinstance(order_request, MultilegOrderRequest)
        underlyings: set[str] = set()
        expirations: list[dt.date] = []
        contracts = 0

        if isinstance(order_request, MultilegOrderRequest):
            for leg in order_request.legs:
                sym = leg.instrument.symbol
                if str(leg.instrument.type).upper().endswith("OPTION"):
                    parsed = parse_option_symbol(sym)
                    underlyings.add(parsed.base_underlying)
                    expirations.append(parsed.expiration)
                    contracts += int(order_request.quantity) * int(leg.ratio_quantity or 1)
                else:
                    underlyings.add(sym.upper())
        else:
            sym = order_request.instrument.symbol
            if str(order_request.instrument.type).upper().endswith("OPTION"):
                parsed = parse_option_symbol(sym)
                underlyings.add(parsed.base_underlying)
                expirations.append(parsed.expiration)
                contracts = int(order_request.quantity or 0)
            else:
                underlyings.add(sym.upper())

        translated = TranslatedOrder(
            is_multileg=is_multi,
            order_id=order_request.order_id,
            order_request=order_request,
            preflight_request=preflight_request,
            total_contracts=contracts,
            underlying_symbols=tuple(sorted(underlyings)),
            earliest_expiration=min(expirations) if expirations else None,
        )
        return self.submit_translated(
            translated, account_id=account_id, raise_on_dry_run=raise_on_dry_run
        )

    def _check_pre_preflight_rules(
        self,
        *,
        total_contracts: int,
        underlyings: tuple[str, ...],
        earliest_expiration: dt.date | None,
    ) -> None:
        if total_contracts > self.config.max_contracts_per_order:
            self._reject(
                f"Order has {total_contracts} option contracts, exceeding "
                f"max_contracts_per_order={self.config.max_contracts_per_order}."
            )

        if self.config.symbol_allowlist is not None:
            allowed = set(self.config.symbol_allowlist)
            disallowed = [u for u in underlyings if u not in allowed]
            if disallowed:
                self._reject(
                    f"Underlying(s) {disallowed} not in symbol_allowlist={sorted(allowed)}."
                )

        if earliest_expiration is not None and self.config.zero_dte_cutoff_et is not None:
            now_ny = self._clock().astimezone(_NY_TZ)
            if earliest_expiration == now_ny.date() and now_ny.time() >= self.config.zero_dte_cutoff_et:
                self._reject(
                    f"0DTE entry blocked after cutoff {self.config.zero_dte_cutoff_et:%H:%M} ET "
                    f"(current time {now_ny:%H:%M} ET)."
                )

        now_mono = time.monotonic()
        while self._recent_timestamps and (now_mono - self._recent_timestamps[0]) > 60.0:
            self._recent_timestamps.popleft()
        if len(self._recent_timestamps) >= self.config.max_orders_per_minute:
            self._reject(
                f"Rate limit exceeded: {len(self._recent_timestamps)} orders in last 60s "
                f"(max_orders_per_minute={self.config.max_orders_per_minute})."
            )

    def _check_post_preflight_rules(self, preflight_resp: Any) -> None:
        if self.config.max_buying_power_requirement is None or preflight_resp is None:
            return
        bpr = getattr(preflight_resp, "buying_power_requirement", None)
        if bpr is None:
            return
        bpr_dec = Decimal(str(bpr))
        if bpr_dec > self.config.max_buying_power_requirement:
            self._reject(
                f"Preflight buying_power_requirement={bpr_dec} exceeds "
                f"max_buying_power_requirement={self.config.max_buying_power_requirement}."
            )

    def _record_rate_limit_tick(self) -> None:
        self._recent_timestamps.append(time.monotonic())

    def _reject(self, reason: str) -> None:
        self._write_audit(
            action="guard_rejected",
            order_id="",
            underlyings=(),
            contracts=0,
            preflight=None,
            submitted=False,
            reason=reason,
        )
        raise GuardRejectedError(reason)

    @staticmethod
    def _summarize_preflight(preflight: Any) -> dict[str, object]:
        if preflight is None:
            return {}
        return {
            "strategy_name": getattr(preflight, "strategy_name", None),
            "order_value": str(getattr(preflight, "order_value", "")),
            "estimated_cost": str(getattr(preflight, "estimated_cost", "")),
            "buying_power_requirement": str(
                getattr(preflight, "buying_power_requirement", "")
            ),
            "estimated_commission": str(getattr(preflight, "estimated_commission", "")),
        }

    def _write_audit(
        self,
        *,
        action: str,
        order_id: str,
        underlyings: tuple[str, ...],
        contracts: int,
        preflight: Any,
        submitted: bool,
        reason: str | None = None,
    ) -> None:
        if not self.config.audit_log_path:
            return
        record: dict[str, object] = {
            "ts": self._clock().isoformat(),
            "action": action,
            "order_id": order_id,
            "underlyings": list(underlyings),
            "contracts": contracts,
            "submitted": submitted,
            "live_mode": self.config.live,
            "preflight": self._summarize_preflight(preflight),
        }
        if reason:
            record["reason"] = reason
        self.config.audit_log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.config.audit_log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
