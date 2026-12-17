"""Deterministic execution guard: preflight-before-place, dry-run default, risk limits, audit.

Every call that changes state at the broker (place, cancel, replace) goes through this
guard. In dry-run mode none of them reach the broker. Placements and replacements are
preflighted and recorded in a simulated order book, and cancels of real orders are
blocked. The book is shared by every dry-run guard built on the same SDK client, so a bot
that creates several clients sees one consistent set of dry-run orders. Live guards never
read it: they act only on real orders.

Dry-run follows the same plan as live: the same status and bracket checks, the same
choice between atomic replace and cancel-then-place, the same order ids and the same
rate limit, so a bot that passes `verify` behaves the same way live.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import threading
import time
import uuid
import warnings as pywarnings
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace
from typing import Any, NoReturn
from zoneinfo import ZoneInfo

from public_api_sdk import (
    CancelAndReplaceRequest,
    MultilegOrderRequest,
    OrderRequest,
    OrderStatus,
    PreflightMultiLegRequest,
    PreflightRequest,
)
from public_api_sdk.exceptions import APIError, NotFoundError
from public_api_sdk.models.order import OrderMarketSession, OrderV2

from public_bot_migrate.exceptions import (
    DryRunBlockedError,
    GuardRejectedError,
    PlacementUncertainError,
    ReplaceIncompleteError,
)
from public_bot_migrate.guard.config import GuardConfig
from public_bot_migrate.translate.public import TranslatedOrder
from public_bot_migrate.translate.symbols import parse_option_symbol

_LOG = logging.getLogger(__name__)
_NY_TZ = ZoneInfo("America/New_York")
_UTC = dt.timezone.utc

# Only an unfilled working order may be replaced. Everything else (PARTIALLY_FILLED,
# PENDING_CANCEL, QUEUED_CANCELLED, PENDING_REPLACE, UNKNOWN, terminal states) is refused
# before any write, because replacing it could revive a cancelled order or over-fill.
_REPLACEABLE_STATUS = "NEW"
_DEAD_STATUSES = frozenset({"CANCELLED", "EXPIRED", "REJECTED"})
_TERMINAL_STATUSES = frozenset({"CANCELLED", "EXPIRED", "REJECTED", "FILLED", "REPLACED"})

_BOOK_ATTR = "_public_bot_migrate_simulated_orders"
_TICKS_ATTR = "_public_bot_migrate_rate_ticks"
_RATE_LOCK_ATTR = "_public_bot_migrate_rate_lock"
_PLACED_ATTR = "_public_bot_migrate_recent_live_ids"

# Public indexes a new order asynchronously; get_order can 404 for a moment after placement.
_READ_AFTER_PLACE_RETRY_S = 3.0
_POLL_S = 0.25

# Public stamps created_at with its own clock. When the guard compares it with this
# machine's clock (to tell a new order from an older one under the same order_id), it
# allows this much difference between the two clocks.
_CLOCK_SKEW = dt.timedelta(minutes=5)

_ID_ALREADY_USED = (
    "order_id {order_id} was already used; Public treats it as the same order, so no new order "
    "was placed (Public reports it as {status})."
)

REPLACE_ATOMIC = "atomic"
REPLACE_CANCEL_THEN_PLACE = "cancel_then_place"


@dataclass(frozen=True)
class GuardResult:
    """Outcome of running an order action through ExecutionGuard."""

    submitted: bool
    dry_run: bool
    order_id: str
    preflight: Any
    order_response: Any = None
    warnings: tuple[str, ...] = ()
    action: str = "place"
    replace_mode: str | None = None


@dataclass
class SimulatedOrder:
    """A dry-run view of an order.

    Either ``translated`` is set (an order the bot placed or replaced in dry-run), or
    ``shadow_of`` is (a real order the bot cancelled or replaced in dry-run: the real
    order is untouched, and this records what the bot would now see). ``at_broker`` is
    True when the id is a real order at the broker. Live guards never read these views.
    """

    order_id: str
    status: str  # Public vocabulary: NEW | CANCELLED
    created_at: dt.datetime
    translated: TranslatedOrder | None = None
    shadow_of: Any = None
    replaced_by: str | None = None
    account_id: str | None = None
    at_broker: bool = False
    bracket_id: str | None = None
    closed_at: dt.datetime | None = None

    def __post_init__(self) -> None:
        # Stored times are aware UTC (a naive one is taken as UTC), so views from an injected
        # naive clock and real orders' aware times can be compared and sorted together.
        self.created_at = _as_utc(self.created_at)
        self.closed_at = _as_utc(self.closed_at)


def _as_utc(value: Any) -> Any:
    """An aware UTC datetime for a datetime (naive means UTC); anything else unchanged."""
    if not isinstance(value, dt.datetime):
        return value
    return value.astimezone(_UTC) if value.tzinfo else value.replace(tzinfo=_UTC)


def _utc_or_none(value: Any) -> dt.datetime | None:
    return _as_utc(value) if isinstance(value, dt.datetime) else None


def _sort_time(value: Any) -> dt.datetime:
    """Sort key for a created_at: aware UTC, with undated entries last when newest first."""
    return _utc_or_none(value) or dt.datetime.min.replace(tzinfo=_UTC)


def _wall_now() -> dt.datetime:
    """This machine's real UTC time. Public's created_at is compared with this, not with the
    guard's injectable clock, because Public stamps orders with real time."""
    return dt.datetime.now(_UTC)


def _safe_warn(message: str, stacklevel: int = 3) -> None:
    """Log and emit a RuntimeWarning that can never raise, even under ``-W error``: it is
    used right after a broker write, which an exception here would hide."""
    try:
        _LOG.warning(message)
    except Exception:  # noqa: BLE001 - reporting must not fail the caller
        pass
    try:
        pywarnings.warn(message, RuntimeWarning, stacklevel=stacklevel)
    except Exception:  # noqa: BLE001 - warnings turned into errors
        pass


def _status_str(status: Any) -> str:
    return str(getattr(status, "value", status) or "").upper()


def _filled(order: Any) -> Decimal:
    raw = getattr(order, "filled_quantity", None)
    try:
        return Decimal(str(raw)) if raw is not None else Decimal(0)
    except Exception:  # noqa: BLE001 - an unreadable fill is treated as "unknown, assume filled"
        return Decimal(1)


_SHARED_LOCK = threading.Lock()


def _shared(sdk_client: Any, attr: str, factory: Callable[[], Any]) -> Any:
    with _SHARED_LOCK:  # two guards built at once on one client must share one object
        value = getattr(sdk_client, attr, None)
        if value is not None:
            return value
        value = factory()
        try:
            setattr(sdk_client, attr, value)
        except (AttributeError, TypeError):
            pass  # an object that refuses attributes just gets per-guard state
        return value


BookKey = tuple[str, str]  # (account_id or "", order_id)


def shared_simulated_book(sdk_client: Any) -> dict[BookKey, SimulatedOrder]:
    """The simulated order book for this SDK client, created on first use.

    Keyed by (account_id or "", order_id): the same order_id in two accounts is two orders.
    """
    book: dict[BookKey, SimulatedOrder] = _shared(sdk_client, _BOOK_ATTR, dict)
    return book


def _book_key(order_id: str, account_id: str | None) -> BookKey:
    return (account_id or "", order_id)


class ExecutionGuard:
    """Wraps any PublicApiClient (or mock) with deterministic pre-trade safety checks."""

    def __init__(
        self,
        sdk_client: Any,
        config: GuardConfig | None = None,
        *,
        clock: Any | None = None,
        sleeper: Callable[[float], None] | None = None,
    ) -> None:
        self.sdk = sdk_client
        self.config = config or GuardConfig.from_env()
        self._clock = clock or (lambda: dt.datetime.now(dt.timezone.utc))
        self._sleep = sleeper or time.sleep
        if self.config.audit_log_path:
            # Fail here, before any live write, if the audit log cannot be written.
            self.config.audit_log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.config.audit_log_path.open("a", encoding="utf-8"):
                pass
        self.simulated_orders: dict[BookKey, SimulatedOrder] = shared_simulated_book(sdk_client)
        self._recent_timestamps: deque[float] = _shared(sdk_client, _TICKS_ATTR, deque)
        # Guards on one client share the rate limit, so they share the lock that makes its
        # check-and-count one step for threads placing at the same time.
        self._rate_lock: threading.Lock = _shared(sdk_client, _RATE_LOCK_ATTR, threading.Lock)
        self._recent_live_ids: dict[str, float] = _shared(sdk_client, _PLACED_ATTR, dict)

    @property
    def _live(self) -> bool:
        """Live only when ``config.live`` is exactly True; anything else is dry-run."""
        return self.config.live is True

    # --- Reads ---

    def get_order(self, order_id: str, *, account_id: str | None = None) -> Any:
        """Return the dry-run view of an order if there is one, else the broker's order.

        Path B (native SDK) bots should poll through this, because a dry-run order does not
        exist at Public, and because right after a live placement Public can briefly answer
        404 (the guard retries that for up to 3 seconds).
        """
        sim = self._lookup(order_id, account_id)
        if sim is not None:
            return _sim_view(sim)
        kwargs = {"account_id": account_id} if account_id else {}
        return self._broker_get_order(order_id, kwargs)

    def now(self) -> dt.datetime:
        """The guard's clock, as aware UTC (a naive clock value is taken as UTC). Dry-run
        orders are stamped with it."""
        value: dt.datetime = _as_utc(self._clock())
        return value

    def simulated_order_ids(self, account_id: str | None = None) -> list[str]:
        """Ids of the dry-run views this guard would serve for ``account_id``, newest first
        by the created_at each view reports (a real order's own creation time for a real
        order cancelled or replaced in dry-run)."""
        visible = [
            sim
            for (_, oid), sim in self.simulated_orders.items()
            if self._lookup(oid, account_id) is sim
        ]
        visible.sort(key=lambda s: _sort_time(s.created_at), reverse=True)
        return list(dict.fromkeys(s.order_id for s in visible))

    def _lookup(self, order_id: str, account_id: str | None) -> SimulatedOrder | None:
        if self._live:
            return None  # a live guard acts only on real orders, whatever dry-run recorded
        return self._find(order_id, account_id)

    def _find(self, order_id: str, account_id: str | None) -> SimulatedOrder | None:
        book = self.simulated_orders
        if account_id:
            return book.get((account_id, order_id)) or book.get(("", order_id))
        matches = [sim for (_, oid), sim in book.items() if oid == order_id]
        return max(matches, key=lambda s: _sort_time(s.created_at)) if matches else None

    def _broker_get_order(self, order_id: str, kwargs: dict[str, Any]) -> Any:
        """sdk.get_order, retrying the brief 404 Public gives right after a live placement."""
        placed_at = self._recent_live_ids.get(order_id)
        deadline = (placed_at or 0.0) + _READ_AFTER_PLACE_RETRY_S
        while True:
            try:
                return self.sdk.get_order(order_id=order_id, **kwargs)
            except NotFoundError:
                if placed_at is None or time.monotonic() >= deadline:
                    raise
                self._sleep(_POLL_S)

    # --- Preflight & placement ---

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
        return self.sdk.perform_preflight_calculation(translated.preflight_request, **kwargs)

    def submit_translated(
        self,
        translated: TranslatedOrder,
        *,
        account_id: str | None = None,
        raise_on_dry_run: bool = False,
    ) -> GuardResult:
        """Validate limits, run preflight, and submit only if PUBLIC_LIVE=1.

        Public treats a reused order_id as the same order. Dry-run therefore simulates a new
        order only when the id is unused: in the simulated book, among this session's live
        orders, and at Public (a read-only get_order). Live, an id already placed this session
        is read back after the place, and a warning says when no new order resulted.

        When a live placement raises, the guard looks for the order under its order_id. If
        Public has it, it is returned as placed, with a warning. If not, a definite refusal
        (a 4xx other than 408 and 429) is re-raised as is. Any other error is ambiguous: the
        guard re-sends once under the same order_id (Public treats that as the same order,
        so it cannot create a second one), and if that fails too it raises
        PlacementUncertainError, which carries the order_id.
        """
        kwargs = {"account_id": account_id} if account_id else {}
        preflight_resp = self._validate(translated, account_id=account_id)

        if not self._live:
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
            warnings = translated.warnings
            if self._lookup(translated.order_id, account_id) is not None:
                # Public treats a reused order_id as the same order (idempotent): no new order.
                warnings += (
                    f"order_id {translated.order_id} was already used; Public treats this as the "
                    "same order, so no new order was simulated.",
                )
            else:
                at_public, note = self._dry_run_id_at_public(translated.order_id, kwargs)
                if note:
                    warnings += (note,)
                if not at_public:
                    self._simulate(translated.order_id, translated, account_id=account_id)
            return GuardResult(
                submitted=False,
                dry_run=True,
                order_id=translated.order_id,
                preflight=preflight_resp,
                warnings=warnings,
            )

        used_before = translated.order_id in self._recent_live_ids
        submit_started = _wall_now()
        try:
            resp = self._place(translated, account_id=account_id)
        except Exception as exc:
            self._audit_failure(
                "live_order_failed", translated.order_id, translated, preflight_resp, exc
            )
            return self._recover_failed_place(translated, preflight_resp, account_id, kwargs, exc)
        new_id = getattr(resp, "order_id", None) or translated.order_id
        self._recent_live_ids[new_id] = time.monotonic()
        reuse_warnings = (
            self._reused_id_warnings(new_id, submit_started, kwargs) if used_before else ()
        )
        audit_warnings = self._audit_after_write(
            action="live_order_submitted",
            order_id=new_id,
            underlyings=translated.underlying_symbols,
            contracts=translated.total_contracts,
            preflight=preflight_resp,
            submitted=True,
        )
        return GuardResult(
            submitted=True,
            dry_run=False,
            order_id=new_id,
            preflight=preflight_resp,
            order_response=resp,
            warnings=translated.warnings + reuse_warnings + audit_warnings,
        )

    def _dry_run_id_at_public(
        self, order_id: str, kwargs: dict[str, Any]
    ) -> tuple[bool, str | None]:
        """Whether Public already has ``order_id`` (so live would return that order rather
        than place a new one), and a warning for the dry-run result, if any."""
        if order_id in self._recent_live_ids:
            return True, (
                f"order_id {order_id} was already used by a live order this session; Public "
                "treats it as the same order, so no new order was simulated. get_order returns "
                "Public's order."
            )
        try:
            real = self.sdk.get_order(order_id=order_id, **kwargs)
        except NotFoundError:
            return False, None
        except Exception as exc:  # noqa: BLE001 - cannot tell: simulate, and say so
            return False, (
                f"Could not check whether order_id {order_id} is already used at Public "
                f"({type(exc).__name__}: {exc}), so it was simulated as a new order. Public "
                "treats a reused order_id as the same order."
            )
        status = _status_str(getattr(real, "status", "")) or "UNKNOWN"
        return True, (
            f"order_id {order_id} was already used; Public treats it as the same order, so no "
            f"new order was simulated. get_order returns Public's order (status {status})."
        )

    def _reused_id_warnings(
        self, order_id: str, submitted_at: dt.datetime, kwargs: dict[str, Any]
    ) -> tuple[str, ...]:
        """After a live place under an order_id already used this session: a warning when
        Public answered with the earlier order (terminal, or created before this submit)."""
        try:
            order = self._broker_get_order(order_id, kwargs)
        except Exception as exc:  # noqa: BLE001 - cannot check: say so
            return (
                f"order_id {order_id} was already used this session, and reading it back to check "
                f"whether Public placed a new order failed ({type(exc).__name__}: {exc}). Public "
                "treats a reused order_id as the same order.",
            )
        status = _status_str(getattr(order, "status", ""))
        created = _utc_or_none(getattr(order, "created_at", None))
        if status in _TERMINAL_STATUSES or (
            created is not None and created < submitted_at - _CLOCK_SKEW
        ):
            return (_ID_ALREADY_USED.format(order_id=order_id, status=status or "UNKNOWN"),)
        return ()

    def _probe(
        self, order_id: str, kwargs: dict[str, Any]
    ) -> tuple[Any, BaseException | None]:
        """Look for an order after a write whose outcome is unknown. Returns (order, None)
        when Public has it, (None, None) when Public answers 404, and (None, error) when it
        could not be read. The brief 404 after a placement is retried for ids in
        ``_recent_live_ids``."""
        try:
            return self._broker_get_order(order_id, kwargs), None
        except NotFoundError:
            return None, None
        except Exception as exc:  # noqa: BLE001 - unknown
            return None, exc

    def _recover_failed_place(
        self,
        translated: TranslatedOrder,
        preflight_resp: Any,
        account_id: str | None,
        kwargs: dict[str, Any],
        exc: Exception,
    ) -> GuardResult:
        """A live placement raised. Find out whether the order exists before reporting."""
        order_id = translated.order_id
        definite = _definitely_refused(exc)
        if not definite:
            # It may have reached Public: retry the brief 404 while looking for it, and
            # remember the id so a replace never reuses it.
            self._recent_live_ids[order_id] = time.monotonic()
        found, read_error = self._probe(order_id, kwargs)
        status = _status_str(getattr(found, "status", ""))
        audit = {
            "order_id": order_id,
            "underlyings": translated.underlying_symbols,
            "contracts": translated.total_contracts,
            "preflight": preflight_resp,
        }
        outcome = (
            f"get_order found it (status {status or 'UNKNOWN'})"
            if found is not None
            else f"get_order failed ({type(read_error).__name__}: {read_error})"
            if read_error is not None
            else "get_order: not found"
        )
        self._audit_after_write(action="live_order_probe", submitted=False, reason=outcome, **audit)
        if found is not None and status not in _DEAD_STATUSES:
            self._recent_live_ids[order_id] = time.monotonic()
            note = (
                f"Placing order {order_id} raised {type(exc).__name__}: {exc}, but Public has the "
                f"order (status {status or 'UNKNOWN'}), so it is reported as placed."
            )
            return self._placed_despite_error(translated, preflight_resp, found, note, audit)
        if found is not None or (definite and read_error is None):
            why = (
                f"Public has order {order_id} with status {status}"
                if found is not None
                else f"Public refused it and has no order {order_id}"
            )
            self._audit_after_write(action="live_order_refused", submitted=False, reason=why, **audit)
            raise exc
        if definite:
            self._audit_after_write(
                action="live_order_uncertain", submitted=False, reason=outcome, **audit
            )
            raise PlacementUncertainError(
                order_id, exc, detail=f"Looking for it afterwards failed: {outcome}."
            ) from exc
        # Ambiguous and not found: re-send once under the same order_id. Public treats a
        # reused order_id as the same order, so this cannot create a second order.
        self._audit_after_write(
            action="live_order_resent", submitted=False, reason=f"after {type(exc).__name__}", **audit
        )
        try:
            resp = self._place(translated, account_id=account_id)
        except Exception as again:
            self._audit_after_write(
                action="live_order_uncertain",
                submitted=False,
                reason=f"re-send raised {type(again).__name__}: {again}",
                **audit,
            )
            raise PlacementUncertainError(
                order_id,
                again,
                detail=(
                    f"The first attempt raised {type(exc).__name__}: {exc}; Public had no order "
                    "under that order_id afterwards, and re-sending it once failed as well."
                ),
            ) from again
        note = (
            f"Placing order {order_id} raised {type(exc).__name__}: {exc}, and Public had no "
            "order under that order_id afterwards. The guard re-sent it once under the same "
            "order_id (Public treats that as the same order) and Public accepted it."
        )
        return self._placed_despite_error(translated, preflight_resp, resp, note, audit)

    def _placed_despite_error(
        self,
        translated: TranslatedOrder,
        preflight_resp: Any,
        response: Any,
        note: str,
        audit: dict[str, Any],
    ) -> GuardResult:
        new_id = getattr(response, "order_id", None) or translated.order_id
        self._recent_live_ids[new_id] = time.monotonic()
        _safe_warn(note)  # Path A bots see no GuardResult: tell them through warnings
        audit_warnings = self._audit_after_write(
            action="live_order_submitted",
            submitted=True,
            reason=note,
            **{**audit, "order_id": new_id},
        )
        return GuardResult(
            submitted=True,
            dry_run=False,
            order_id=new_id,
            preflight=preflight_resp,
            order_response=response,
            warnings=translated.warnings + (note,) + audit_warnings,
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
        return self.submit_translated(
            self._native_translated(order_request, preflight_request),
            account_id=account_id,
            raise_on_dry_run=raise_on_dry_run,
        )

    def replace_native_order(
        self,
        existing_order_id: str,
        order_request: OrderRequest | MultilegOrderRequest,
        preflight_request: PreflightRequest | PreflightMultiLegRequest,
        *,
        account_id: str | None = None,
        raise_on_dry_run: bool = False,
    ) -> GuardResult:
        """Guarded replace for native publicdotcom-py scripts (Path B).

        Give ``order_request`` a new order_id: Public treats a reused order_id as the same
        order, so a cancel-then-place replace with the old id would leave nothing working.
        """
        return self.replace_translated(
            existing_order_id,
            self._native_translated(order_request, preflight_request),
            account_id=account_id,
            raise_on_dry_run=raise_on_dry_run,
        )

    # --- Cancel ---

    def cancel_order(self, order_id: str, *, account_id: str | None = None) -> GuardResult:
        """Cancel an order. Dry-run never cancels a real order at the broker."""
        kwargs = {"account_id": account_id} if account_id else {}
        sim = self._lookup(order_id, account_id)
        if not self._live:
            warnings: tuple[str, ...] = ()
            if sim is not None:
                if sim.status not in _TERMINAL_STATUSES:
                    sim.status = "CANCELLED"
                    sim.closed_at = self.now()
                action = "dry_run_cancel_simulated"
            else:
                action = "dry_run_cancel_blocked"
                # Record what the bot would see, so a "cancel, then poll until CANCELED" loop
                # finishes in dry-run. The real order is left alone.
                try:
                    real = self.sdk.get_order(order_id=order_id, **kwargs)
                except NotFoundError:
                    real = None
                    warnings = (
                        f"Public returned no order {order_id} from the last 30 days; a live "
                        "cancel of an unknown id may raise NotFoundError.",
                    )
                except Exception:  # noqa: BLE001 - unreadable: just block
                    real = None
                real_status = _status_str(getattr(real, "status", ""))
                if real is not None and real_status not in _TERMINAL_STATUSES:
                    now = self.now()
                    self.simulated_orders[_book_key(order_id, account_id)] = SimulatedOrder(
                        order_id=order_id,
                        status="CANCELLED",
                        created_at=_utc_or_none(getattr(real, "created_at", None)) or now,
                        shadow_of=real,
                        account_id=account_id,
                        at_broker=True,
                        bracket_id=getattr(real, "bracket_id", None),
                        closed_at=now,
                    )
            self._write_audit(
                action=action,
                order_id=order_id,
                underlyings=sim.translated.underlying_symbols if sim and sim.translated else (),
                contracts=sim.translated.total_contracts if sim and sim.translated else 0,
                preflight=None,
                submitted=False,
            )
            return GuardResult(
                submitted=False,
                dry_run=True,
                order_id=order_id,
                preflight=None,
                action="cancel",
                warnings=warnings,
            )

        try:
            self.sdk.cancel_order(order_id=order_id, **kwargs)
        except Exception as exc:
            self._audit_failure("live_cancel_failed", order_id, None, None, exc)
            raise
        audit_warnings = self._audit_after_write(
            action="live_cancel_submitted",
            order_id=order_id,
            underlyings=(),
            contracts=0,
            preflight=None,
            submitted=True,
        )
        return GuardResult(
            submitted=True,
            dry_run=False,
            order_id=order_id,
            preflight=None,
            action="cancel",
            warnings=audit_warnings,
        )

    # --- Replace ---

    def replace_translated(
        self,
        existing_order_id: str,
        translated: TranslatedOrder,
        *,
        account_id: str | None = None,
        raise_on_dry_run: bool = False,
    ) -> GuardResult:
        """Replace an open order with ``translated``, with the same checks as a new order.

        The existing order must be working and unfilled (status NEW, nothing filled), or the
        replace is refused before anything is sent. Then:

        * an option order whose legs, sides and open/close are unchanged (only price,
          quantity, order type or expiration differ, and nothing the atomic request cannot
          carry, such as a bracket or margin flag, is set) uses Public's atomic
          cancel-and-replace, which keeps the order id;
        * a bracket's exit leg may only change its limit/stop price, atomically; a bracket
          entry cannot be replaced;
        * anything else (different legs, or any equity order, whose session and short-sale
          flag the atomic request cannot carry) cancels, waits until Public confirms the
          original is cancelled with nothing filled, and only then places the new order,
          which must have a new order_id.

        Once the cancel has been sent, any stop raises ReplaceIncompleteError, never
        GuardRejectedError (which always means nothing was sent).

        Dry-run takes the same decisions and records the outcome in the simulated book
        without touching the broker.
        """
        preflight_resp = self._validate(translated, account_id=account_id)
        kwargs = {"account_id": account_id} if account_id else {}

        sim = self._lookup(existing_order_id, account_id)
        existing = _sim_view(sim) if sim is not None else self._read_existing(
            existing_order_id, translated, kwargs
        )
        existing_bracket = getattr(existing, "bracket_id", None)
        status = _status_str(getattr(existing, "status", ""))
        if status != _REPLACEABLE_STATUS:
            self._reject(
                f"Cannot replace order {existing_order_id}: its status is {status or 'UNKNOWN'} "
                f"(only an unfilled {_REPLACEABLE_STATUS} order can be replaced). Nothing was sent.",
                order_id=existing_order_id,
                translated=translated,
            )
        if _filled(existing) > 0:
            self._reject(
                f"Cannot replace order {existing_order_id}: {_filled(existing)} already filled, and "
                "replacing it at the full new quantity could over-fill. Nothing was sent.",
                order_id=existing_order_id,
                translated=translated,
            )
        mode = self._replace_mode(existing_order_id, existing, translated)
        if mode == REPLACE_CANCEL_THEN_PLACE:
            self._check_new_order_id(existing_order_id, translated, account_id, kwargs)
        new_id = existing_order_id if mode == REPLACE_ATOMIC else translated.order_id

        if not self._live:
            if raise_on_dry_run:
                self._write_audit(
                    action="dry_run_replace_preflight_passed",
                    order_id=new_id,
                    underlyings=translated.underlying_symbols,
                    contracts=translated.total_contracts,
                    preflight=preflight_resp,
                    submitted=False,
                    replaces=existing_order_id,
                    mode=mode,
                )
                raise DryRunBlockedError(self._summarize_preflight(preflight_resp))
            self._simulate_replace(
                existing_order_id, existing, sim, translated, mode, account_id, existing_bracket
            )
            self._write_audit(
                action="dry_run_replace_simulated" if sim is not None else "dry_run_replace_blocked",
                order_id=new_id,
                underlyings=translated.underlying_symbols,
                contracts=translated.total_contracts,
                preflight=preflight_resp,
                submitted=False,
                replaces=existing_order_id,
                mode=mode,
            )
            return GuardResult(
                submitted=False,
                dry_run=True,
                order_id=new_id,
                preflight=preflight_resp,
                warnings=translated.warnings,
                action="replace",
                replace_mode=mode,
            )

        if mode == REPLACE_ATOMIC:
            replace_req = _replace_request(existing_order_id, translated)
            try:
                resp = self.sdk.cancel_and_replace_order(replace_req, **kwargs)
            except Exception as exc:
                self._audit_failure(
                    "live_replace_failed", existing_order_id, translated, preflight_resp, exc,
                    mode=mode,
                )
                raise
            new_id = getattr(resp, "order_id", None) or existing_order_id
        else:
            cancel_sent_at = _wall_now()
            try:
                self.sdk.cancel_order(order_id=existing_order_id, **kwargs)
            except Exception as exc:
                self._audit_failure(
                    "live_cancel_failed", existing_order_id, translated, None, exc, mode=mode
                )
                raise ReplaceIncompleteError(
                    existing_order_id,
                    f"the cancel request failed ({type(exc).__name__}: {exc}), so the original may "
                    "or may not be cancelled. The replacement was not placed. Check the order "
                    "before acting.",
                    exc,
                ) from exc
            # From here on the cancel has been sent: every stop is a ReplaceIncompleteError.
            try:
                resp, new_id, extra = self._place_after_cancel(
                    existing_order_id, translated, preflight_resp, mode, account_id, kwargs,
                    cancel_sent_at,
                )
            except ReplaceIncompleteError:
                raise
            except Exception as exc:  # noqa: BLE001 - surfaced as ReplaceIncompleteError
                raise ReplaceIncompleteError(
                    existing_order_id,
                    f"the replace stopped unexpectedly after the cancel was sent "
                    f"({type(exc).__name__}: {exc}). The replacement may not have been placed. "
                    f"Read orders {existing_order_id} and {translated.order_id} before acting.",
                    exc,
                    replacement_order_id=translated.order_id,
                ) from exc
            audit_warnings = self._audit_after_write(
                action="live_replace_submitted",
                order_id=new_id,
                underlyings=translated.underlying_symbols,
                contracts=translated.total_contracts,
                preflight=preflight_resp,
                submitted=True,
                replaces=existing_order_id,
                mode=mode,
            )
            return GuardResult(
                submitted=True,
                dry_run=False,
                order_id=new_id,
                preflight=preflight_resp,
                order_response=resp,
                warnings=translated.warnings + extra + audit_warnings,
                action="replace",
                replace_mode=mode,
            )

        audit_warnings = self._audit_after_write(
            action="live_replace_submitted",
            order_id=new_id,
            underlyings=translated.underlying_symbols,
            contracts=translated.total_contracts,
            preflight=preflight_resp,
            submitted=True,
            replaces=existing_order_id,
            mode=mode,
        )
        return GuardResult(
            submitted=True,
            dry_run=False,
            order_id=new_id,
            preflight=preflight_resp,
            order_response=resp,
            warnings=translated.warnings + audit_warnings,
            action="replace",
            replace_mode=mode,
        )

    def _place_after_cancel(
        self,
        existing_order_id: str,
        translated: TranslatedOrder,
        preflight_resp: Any,
        mode: str,
        account_id: str | None,
        kwargs: dict[str, Any],
        cancel_sent_at: dt.datetime,
    ) -> tuple[Any, str, tuple[str, ...]]:
        """The second half of a cancel-then-place replace, once the cancel has been sent.

        Whatever the placement returns, the replacement is read back under its order_id: a
        replace is reported as done only when Public shows a new order working (or filled)
        under that id. Public treats a reused order_id as the same order, and get_order only
        sees the last 30 days, so an old id can pass the check made before the cancel.
        """
        self._audit_after_write(
            action="live_cancel_submitted",
            order_id=existing_order_id,
            underlyings=translated.underlying_symbols,
            contracts=0,
            preflight=None,
            submitted=True,
            mode=mode,
            replaced_by=translated.order_id,
        )
        self._await_cancel(existing_order_id, translated, kwargs)
        new_id = translated.order_id
        try:
            resp = self._place(translated, account_id=account_id)
        except Exception as exc:
            self._audit_failure(
                "live_replace_place_failed", new_id, translated, preflight_resp,
                exc, mode=mode, replaces=existing_order_id,
            )
            definite = _definitely_refused(exc)
            if not definite:
                # It may have reached Public, perhaps on an attempt before the SDK's retries:
                # retry the brief 404 while looking for it.
                self._recent_live_ids[new_id] = time.monotonic()
            placed, read_error = self._probe(new_id, kwargs)
            placed_status = _status_str(getattr(placed, "status", ""))
            if placed is not None and placed_status not in _DEAD_STATUSES:
                self._recent_live_ids[new_id] = time.monotonic()
                stale = _stale_replacement(placed, new_id, cancel_sent_at)
                if stale:
                    self._incomplete(existing_order_id, translated, stale)
                note = (
                    f"Placing the replacement raised {type(exc).__name__}: {exc}, but Public has "
                    f"order {new_id} (status {placed_status or 'UNKNOWN'})."
                )
                _safe_warn(note)  # Path A bots see no GuardResult: tell them through warnings
                return placed, new_id, (note,)
            if placed is not None:
                reason = (
                    f"the replacement reached Public but is {placed_status} "
                    f"({type(exc).__name__}: {exc}). The original is cancelled. No order is "
                    "working in its place."
                )
            elif definite and read_error is None:
                reason = (
                    f"Public refused the replacement ({type(exc).__name__}: {exc}) and has no "
                    f"order {new_id}. The original is cancelled. No order is working in its place."
                )
            else:
                looked = (
                    f" Reading it back failed too ({type(read_error).__name__}: {read_error})."
                    if read_error is not None
                    else f" Public showed no order {new_id} within {_READ_AFTER_PLACE_RETRY_S:g}s."
                )
                reason = (
                    f"placing the replacement failed ({type(exc).__name__}: {exc}) and it may or "
                    "may not have reached Public: an earlier attempt may have been accepted before "
                    f"this error (the SDK retries 5xx and 429 answers).{looked} The original is "
                    f"cancelled. Read order {new_id} before acting; re-sending the same request "
                    "(same order_id) is safe, because Public treats it as the same order."
                )
            raise ReplaceIncompleteError(
                existing_order_id, reason, exc, replacement_order_id=new_id
            ) from exc
        new_id = getattr(resp, "order_id", None) or new_id
        self._recent_live_ids[new_id] = time.monotonic()
        try:
            placed = self._broker_get_order(new_id, kwargs)
        except NotFoundError:
            self._incomplete(
                existing_order_id,
                translated,
                f"Public accepted the replacement but showed no order {new_id} within "
                f"{_READ_AFTER_PLACE_RETRY_S:g}s. It may be new and not indexed yet, or Public may "
                f"have treated order_id {new_id} as an older order (get_order only returns orders "
                "from the last 30 days), in which case nothing new is working. This is uncertain, "
                f"not definite. The original is cancelled. Read order {new_id} before acting.",
            )
        except Exception as exc:  # noqa: BLE001 - the place succeeded; say the check could not run
            return resp, new_id, (
                f"Could not read back replacement {new_id} to confirm it is a new order "
                f"({type(exc).__name__}: {exc}).",
            )
        stale = _stale_replacement(placed, new_id, cancel_sent_at)
        if stale:
            self._incomplete(existing_order_id, translated, stale)
        return resp, new_id, ()

    def _check_new_order_id(
        self,
        existing_order_id: str,
        translated: TranslatedOrder,
        account_id: str | None,
        kwargs: dict[str, Any],
    ) -> None:
        """A cancel-then-place replacement must not reuse an order_id: Public would treat it
        as that order, so after the cancel nothing new would be placed."""
        new_id = translated.order_id
        reused = (
            new_id == existing_order_id
            or self._lookup(new_id, account_id) is not None
            or new_id in self._recent_live_ids
        )
        if not reused:
            try:
                self.sdk.get_order(order_id=new_id, **kwargs)
                reused = True
            except NotFoundError:
                pass
            except Exception as exc:  # noqa: BLE001 - cannot tell: refuse before any write
                self._reject(
                    f"Could not check that order_id {new_id} for the replacement of order "
                    f"{existing_order_id} is unused ({type(exc).__name__}: {exc}). Nothing was "
                    "sent.",
                    order_id=existing_order_id,
                    translated=translated,
                )
        if reused:
            self._reject(
                f"The replacement for order {existing_order_id} reuses order_id {new_id}. Public "
                "treats a reused order_id as the same order, so after the cancel nothing new "
                "would be placed. Give the replacement a new order_id. Nothing was sent.",
                order_id=existing_order_id,
                translated=translated,
            )

    def _replace_mode(self, existing_id: str, existing: Any, translated: TranslatedOrder) -> str:
        bracket_id = getattr(existing, "bracket_id", None)
        if bracket_id:
            if str(bracket_id) == str(existing_id):
                self._reject(
                    f"Order {existing_id} is the entry of a bracket; Public does not allow "
                    "replacing a bracket entry. Cancel it and place a new bracket instead. "
                    "Nothing was sent.",
                    order_id=existing_id,
                    translated=translated,
                )
            difference = _bracket_leg_difference(existing, translated)
            if difference:
                self._reject(
                    f"Order {existing_id} is an exit leg of bracket {bracket_id}. Public only "
                    f"allows changing its limit or stop price, but the replacement changes "
                    f"{difference}; cancelling it and placing a standalone order would break the "
                    "bracket link. Nothing was sent.",
                    order_id=existing_id,
                    translated=translated,
                )
            return REPLACE_ATOMIC
        if _atomic_eligible(existing, translated):
            return REPLACE_ATOMIC
        return REPLACE_CANCEL_THEN_PLACE

    def _read_existing(
        self, order_id: str, translated: TranslatedOrder, kwargs: dict[str, Any]
    ) -> Any:
        try:
            return self._broker_get_order(order_id, kwargs)
        except Exception as exc:  # noqa: BLE001 - any read failure means "state unknown"
            why = (
                "Public had not indexed the new order yet; try again in a moment."
                if order_id in self._recent_live_ids
                else "Public's get_order only returns orders created in the last 30 days."
            )
            self._reject(
                f"Cannot read order {order_id} before replacing it ({type(exc).__name__}: {exc}). "
                f"{why} Nothing was sent.",
                order_id=order_id,
                translated=translated,
            )
            raise  # unreachable: _reject raises

    def _simulate_replace(
        self,
        existing_id: str,
        existing: Any,
        sim: SimulatedOrder | None,
        translated: TranslatedOrder,
        mode: str,
        account_id: str | None,
        existing_bracket: str | None,
    ) -> None:
        at_broker = sim.at_broker if sim is not None else True
        if mode == REPLACE_ATOMIC:
            # Same id, new terms, as Public's atomic replace does; a bracket link is kept.
            self._simulate(
                existing_id,
                translated,
                created_at=sim.created_at if sim else getattr(existing, "created_at", None),
                account_id=sim.account_id if sim else account_id,
                at_broker=at_broker,
                bracket_id=existing_bracket,
            )
            return
        now = self.now()
        if sim is not None:
            sim.status = "CANCELLED"
            sim.replaced_by = translated.order_id
            sim.closed_at = now
        else:
            self.simulated_orders[_book_key(existing_id, account_id)] = SimulatedOrder(
                order_id=existing_id,
                status="CANCELLED",
                created_at=_utc_or_none(getattr(existing, "created_at", None)) or now,
                shadow_of=existing,
                replaced_by=translated.order_id,
                account_id=account_id,
                at_broker=True,
                bracket_id=existing_bracket,
                closed_at=now,
            )
        self._simulate(translated.order_id, translated, account_id=account_id)

    def _await_cancel(
        self, order_id: str, translated: TranslatedOrder, kwargs: dict[str, Any]
    ) -> None:
        """Wait until the cancelled original is dead with nothing filled, or refuse to place."""
        deadline = time.monotonic() + self.config.replace_cancel_timeout_s
        last = ""
        while True:
            order: Any = None
            try:
                order = self.sdk.get_order(order_id=order_id, **kwargs)
                last = _status_str(getattr(order, "status", ""))
            except Exception:  # noqa: BLE001 - a transient read error just means "not confirmed yet"
                last = last or "UNKNOWN"
            if order is not None and _filled(order) > 0:
                self._incomplete(
                    order_id,
                    translated,
                    f"{_filled(order)} filled (status {last}) after the cancel was sent. The "
                    "replacement was not placed, because placing the full new quantity would "
                    "over-fill. Check the position before acting.",
                )
            if last in _DEAD_STATUSES:
                return
            if last in {"FILLED", "REPLACED"}:
                self._incomplete(
                    order_id, translated, f"the original is {last}. The replacement was not placed."
                )
            if time.monotonic() >= deadline:
                self._incomplete(
                    order_id,
                    translated,
                    f"the cancel was not confirmed within {self.config.replace_cancel_timeout_s}s "
                    f"(last status {last or 'UNKNOWN'}). The replacement was not placed; the "
                    "original may still be working or be cancelled shortly.",
                )
            self._sleep(_POLL_S)

    def _incomplete(self, order_id: str, translated: TranslatedOrder, reason: str) -> NoReturn:
        self._audit_after_write(
            action="live_replace_incomplete",
            order_id=order_id,
            underlyings=translated.underlying_symbols,
            contracts=translated.total_contracts,
            preflight=None,
            submitted=False,
            reason=reason,
        )
        raise ReplaceIncompleteError(order_id, reason, replacement_order_id=translated.order_id)

    # --- Shared checks ---

    def _validate(self, translated: TranslatedOrder, *, account_id: str | None) -> Any:
        self._check_pre_preflight_rules(translated)
        preflight_resp = None
        if self.config.require_preflight:
            preflight_resp = self.preflight_translated(translated, account_id=account_id)
            self._check_post_preflight_rules(preflight_resp, translated)
        return preflight_resp

    def _place(self, translated: TranslatedOrder, *, account_id: str | None) -> Any:
        kwargs = {"account_id": account_id} if account_id else {}
        if translated.is_multileg:
            return self.sdk.place_multileg_order(translated.order_request, **kwargs)
        return self.sdk.place_order(translated.order_request, **kwargs)

    def _simulate(
        self,
        order_id: str,
        translated: TranslatedOrder,
        *,
        created_at: dt.datetime | None = None,
        account_id: str | None = None,
        at_broker: bool = False,
        bracket_id: str | None = None,
    ) -> None:
        if bracket_id is None and _is_bracket_entry(translated):
            bracket_id = order_id  # Public sets a bracket entry's bracket_id to its own id
        self.simulated_orders[_book_key(order_id, account_id)] = SimulatedOrder(
            order_id=order_id,
            status=_REPLACEABLE_STATUS,
            created_at=_utc_or_none(created_at) or self.now(),
            translated=translated,
            account_id=account_id,
            at_broker=at_broker,
            bracket_id=bracket_id,
        )

    def _native_translated(
        self,
        order_request: OrderRequest | MultilegOrderRequest,
        preflight_request: PreflightRequest | PreflightMultiLegRequest,
    ) -> TranslatedOrder:
        translated = _native_translated(order_request, preflight_request)
        mismatch = _preflight_mismatch(order_request, preflight_request)
        if mismatch:
            self._reject(
                f"preflight_request does not match order_request ({mismatch}). The buying-power "
                "check must run on the order that is sent. Nothing was sent.",
                translated=translated,
            )
        return translated

    def _check_pre_preflight_rules(self, translated: TranslatedOrder) -> None:
        if translated.total_contracts > self.config.max_contracts_per_order:
            self._reject(
                f"Order has {translated.total_contracts} option contracts, exceeding "
                f"max_contracts_per_order={self.config.max_contracts_per_order}.",
                translated=translated,
            )

        if self.config.symbol_allowlist is not None:
            allowed = set(self.config.symbol_allowlist)
            disallowed = [u for u in translated.underlying_symbols if u not in allowed]
            if disallowed:
                self._reject(
                    f"Underlying(s) {disallowed} not in symbol_allowlist={sorted(allowed)}.",
                    translated=translated,
                )

        if self.config.zero_dte_cutoff_et is not None:
            now_ny = self._clock().astimezone(_NY_TZ)
            if now_ny.time() >= self.config.zero_dte_cutoff_et and _opens_option_expiring(
                translated, now_ny.date()
            ):
                self._reject(
                    f"0DTE entry blocked after cutoff {self.config.zero_dte_cutoff_et:%H:%M} ET "
                    f"(current time {now_ny:%H:%M} ET). Closing orders are not blocked.",
                    translated=translated,
                )

        self._take_rate_limit_slot(translated)

    def _take_rate_limit_slot(self, translated: TranslatedOrder) -> None:
        """Count this order against max_orders_per_minute, or refuse it.

        Pruning, checking and counting happen in one step under a lock shared by every guard
        on the SDK client, so threads placing at the same time cannot all pass the check
        while their preflights run. The order is counted before its preflight; it stays
        counted if a later check refuses it, which only makes the limit stricter.
        """
        with self._rate_lock:
            now_mono = time.monotonic()
            while self._recent_timestamps and (now_mono - self._recent_timestamps[0]) > 60.0:
                self._recent_timestamps.popleft()
            count = len(self._recent_timestamps)
            if count < self.config.max_orders_per_minute:
                self._recent_timestamps.append(now_mono)
                return
        self._reject(
            f"Rate limit exceeded: {count} orders in last 60s "
            f"(max_orders_per_minute={self.config.max_orders_per_minute}).",
            translated=translated,
        )

    def _check_post_preflight_rules(self, preflight_resp: Any, translated: TranslatedOrder) -> None:
        """Apply max_buying_power_requirement to the preflight. When Public leaves out
        buying_power_requirement, the larger of |estimated_cost| and |order_value| is used
        instead, and with none of the three the order is refused: the cap never fails open."""
        cap = self.config.max_buying_power_requirement
        if cap is None or preflight_resp is None:
            return
        values: dict[str, Decimal] = {}
        for name in ("buying_power_requirement", "estimated_cost", "order_value"):
            raw = getattr(preflight_resp, name, None)
            if raw is None:
                continue
            try:
                value = Decimal(str(raw))
            except (InvalidOperation, ValueError):
                value = Decimal("NaN")
            if not value.is_finite():
                self._reject(
                    f"Preflight {name}={raw!r} is not a number, so max_buying_power_requirement="
                    f"{cap} cannot be checked. Nothing was sent.",
                    translated=translated,
                )
            values[name] = value
        if "buying_power_requirement" in values:
            name, amount = "buying_power_requirement", values["buying_power_requirement"]
        elif values:
            name, amount = max(((n, abs(v)) for n, v in values.items()), key=lambda nv: nv[1])
            name = f"|{name}| (the preflight has no buying_power_requirement)"
        else:
            self._reject(
                "Preflight returned no buying_power_requirement, estimated_cost or order_value, "
                f"so max_buying_power_requirement={cap} cannot be checked. Nothing was sent.",
                translated=translated,
            )
            return  # unreachable: _reject raises
        if amount > cap:
            self._reject(
                f"Preflight {name}={amount} exceeds max_buying_power_requirement={cap}.",
                translated=translated,
            )

    def _reject(
        self,
        reason: str,
        *,
        translated: TranslatedOrder | None = None,
        order_id: str | None = None,
    ) -> None:
        self._write_audit(
            action="guard_rejected",
            order_id=order_id or (translated.order_id if translated else ""),
            underlyings=translated.underlying_symbols if translated else (),
            contracts=translated.total_contracts if translated else 0,
            preflight=None,
            submitted=False,
            reason=reason,
        )
        raise GuardRejectedError(reason)

    def _audit_failure(
        self,
        action: str,
        order_id: str,
        translated: TranslatedOrder | None,
        preflight: Any,
        exc: BaseException,
        **extra: object,
    ) -> None:
        """Record a live write that raised. It may still have reached the broker."""
        self._audit_after_write(
            action=action,
            order_id=order_id,
            underlyings=translated.underlying_symbols if translated else (),
            contracts=translated.total_contracts if translated else 0,
            preflight=preflight,
            submitted=False,
            reason=f"{type(exc).__name__}: {exc} (the request may have reached the broker)",
            **extra,
        )

    def _audit_after_write(self, **record: Any) -> tuple[str, ...]:
        """Audit something that already happened at the broker. A failing audit log must not
        hide that write, so the error is logged and emitted as a RuntimeWarning that cannot
        raise (not even under ``-W error``), and returned for GuardResult.warnings."""
        try:
            self._write_audit(**record)
        except Exception as exc:  # noqa: BLE001 - never raise after a broker write
            message = (
                f"Could not write the audit record for {record.get('action')} of order "
                f"{record.get('order_id')} ({type(exc).__name__}: {exc}); the broker write "
                "itself went through."
            )
            _safe_warn(message, stacklevel=4)
            return (message,)
        return ()

    @staticmethod
    def _summarize_preflight(preflight: Any) -> dict[str, object]:
        if preflight is None:
            return {}
        return {
            "strategy_name": getattr(preflight, "strategy_name", None),
            "order_value": str(getattr(preflight, "order_value", "")),
            "estimated_cost": str(getattr(preflight, "estimated_cost", "")),
            "buying_power_requirement": str(getattr(preflight, "buying_power_requirement", "")),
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
        **extra: object,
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
        record.update({k: v for k, v in extra.items() if v is not None})
        self.config.audit_log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.config.audit_log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")


# --- Helpers ---


def _native_translated(
    order_request: OrderRequest | MultilegOrderRequest,
    preflight_request: PreflightRequest | PreflightMultiLegRequest,
) -> TranslatedOrder:
    underlyings: set[str] = set()
    expirations: list[dt.date] = []
    contracts = 0
    if isinstance(order_request, MultilegOrderRequest):
        for leg in order_request.legs:
            sym = leg.instrument.symbol
            if _status_str(leg.instrument.type).endswith("OPTION"):
                parsed = parse_option_symbol(sym)
                underlyings.add(parsed.base_underlying)
                expirations.append(parsed.expiration)
                contracts += int(order_request.quantity) * int(leg.ratio_quantity or 1)
            else:
                underlyings.add(sym.upper())
    else:
        sym = order_request.instrument.symbol
        if _status_str(order_request.instrument.type).endswith("OPTION"):
            parsed = parse_option_symbol(sym)
            underlyings.add(parsed.base_underlying)
            expirations.append(parsed.expiration)
            qty = Decimal(str(order_request.quantity or 0))
            contracts = int(qty.to_integral_value(rounding="ROUND_CEILING"))
        else:
            underlyings.add(sym.upper())
    return TranslatedOrder(
        is_multileg=isinstance(order_request, MultilegOrderRequest),
        order_id=order_request.order_id,
        order_request=order_request,
        preflight_request=preflight_request,
        total_contracts=contracts,
        underlying_symbols=tuple(sorted(underlyings)),
        earliest_expiration=min(expirations) if expirations else None,
    )


# Fields that decide what is bought or sold, and so the buying-power requirement.
# (order field name, preflight field name)
_PREFLIGHT_BOUND_FIELDS = (
    ("instrument", "instrument"),
    ("order_side", "order_side"),
    ("order_type", "order_type"),
    ("type", "order_type"),
    ("quantity", "quantity"),
    ("amount", "amount"),
    ("limit_price", "limit_price"),
    ("stop_price", "stop_price"),
    ("open_close_indicator", "open_close_indicator"),
    ("legs", "legs"),
    ("expiration", "expiration"),
    ("equity_market_session", "equity_market_session"),
)
# A GTD expiration computed twice (once per request) differs by microseconds; that is the
# same order. Anything further apart is a different expiration.
_EXPIRATION_TOLERANCE = dt.timedelta(seconds=60)


def _norm(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json", exclude_none=True)
    if isinstance(value, list):
        return [_norm(v) for v in value]
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, Decimal)):
        return Decimal(value).normalize()
    return getattr(value, "value", value)


def _same_expiration(a: Any, b: Any) -> bool:
    if (a is None) != (b is None):
        return False
    if a is None:
        return True
    if _status_str(getattr(a, "time_in_force", "")) != _status_str(getattr(b, "time_in_force", "")):
        return False
    ta, tb = getattr(a, "expiration_time", None), getattr(b, "expiration_time", None)
    if ta is None or tb is None:
        return ta is tb
    try:
        return abs(ta - tb) <= _EXPIRATION_TOLERANCE
    except TypeError:  # naive vs aware
        return bool(ta == tb)


def _preflight_mismatch(order_request: Any, preflight_request: Any) -> str | None:
    order_fields = set(type(order_request).model_fields)
    pre_fields = set(type(preflight_request).model_fields)
    for order_name, pre_name in _PREFLIGHT_BOUND_FIELDS:
        if order_name not in order_fields or pre_name not in pre_fields:
            continue
        raw_a, raw_b = getattr(order_request, order_name), getattr(preflight_request, pre_name)
        if order_name == "expiration":
            if not _same_expiration(raw_a, raw_b):
                return f"expiration: order {_norm(raw_a)!r} vs preflight {_norm(raw_b)!r}"
            continue
        a, b = _norm(raw_a), _norm(raw_b)
        if order_name == "legs" and isinstance(a, list) and isinstance(b, list):
            # The same legs in another order describe the same spread.
            a = sorted(a, key=lambda leg: json.dumps(leg, sort_keys=True, default=str))
            b = sorted(b, key=lambda leg: json.dumps(leg, sort_keys=True, default=str))
        if a != b:
            return f"{order_name}: order {a!r} vs preflight {b!r}"
    return None


def _definitely_refused(exc: BaseException) -> bool:
    """True when Public answered the request with a 4xx other than 408 and 429, which
    refuses it. Anything else leaves it unknown whether the order reached Public: a
    timeout, a connection error, a 5xx, a 408 or 429 (the SDK retries 5xx and 429, so
    an earlier attempt may have been accepted), or an error parsing a 2xx answer (a
    pydantic ValidationError from place_* comes from reading the response, not the request).
    """
    status = getattr(exc, "status_code", None) if isinstance(exc, APIError) else None
    return isinstance(status, int) and 400 <= status < 500 and status not in (408, 429)


def _stale_replacement(order: Any, order_id: str, cancel_sent_at: dt.datetime) -> str | None:
    """Why the order Public shows under a cancel-then-place replacement's order_id is not a
    new order working in the original's place, or None when it is.

    It is not when it is dead (cancelled, expired or rejected), when Public created it
    before the cancel was sent (Public treated the id as an existing order), or when it is
    filled or replaced and Public gives no creation time to tell it from an older order. A
    fresh replacement that is already filled is a new order and passes.
    """
    status = _status_str(getattr(order, "status", "")) or "UNKNOWN"
    created = _utc_or_none(getattr(order, "created_at", None))
    if status in _DEAD_STATUSES:
        return (
            f"Public reports order {order_id} as {status}: either it treated order_id {order_id} "
            "as an existing order or it rejected the replacement. The original is cancelled. No "
            "order is working in its place."
        )
    if created is not None and created < cancel_sent_at - _CLOCK_SKEW:
        return (
            f"Public's order {order_id} (status {status}) was created at {created.isoformat()}, "
            f"before the cancel was sent at {cancel_sent_at.isoformat()}: Public treated order_id "
            f"{order_id} as an existing order, so the replacement was not placed. The original is "
            f"cancelled. Read order {order_id} before acting."
        )
    if created is None and status in _TERMINAL_STATUSES:
        return (
            f"Public reports order {order_id} as {status} and gives no creation time, so the "
            "guard cannot tell the replacement from an older order with the same order_id. The "
            f"original is cancelled. Read order {order_id} before acting."
        )
    return None


def _is_bracket_entry(translated: TranslatedOrder) -> bool:
    req = translated.order_request
    if isinstance(req, MultilegOrderRequest):
        return False
    return _status_str(getattr(req, "order_class", None)) == "BRACKET" or bool(
        getattr(req, "take_profit", None) or getattr(req, "stop_loss", None)
    )


def _opens_option_expiring(translated: TranslatedOrder, day: dt.date) -> bool:
    """True when the order opens (or may open) an option position expiring on ``day``."""
    req = translated.order_request
    legs = (
        [(leg.instrument, leg.open_close_indicator) for leg in req.legs]
        if isinstance(req, MultilegOrderRequest)
        else [(req.instrument, req.open_close_indicator)]
    )
    for instrument, open_close in legs:
        if not _status_str(instrument.type).endswith("OPTION"):
            continue
        try:
            expiration = parse_option_symbol(instrument.symbol).expiration
        except Exception:  # noqa: BLE001 - unparseable: assume it may be 0DTE
            expiration = day
        if expiration == day and _status_str(open_close) != "CLOSE":
            return True
    return False


def _sim_view(sim: SimulatedOrder) -> Any:
    """Present a SimulatedOrder with every attribute of the OrderV2 that get_order returns,
    plus ``dry_run`` and ``replaced_by``."""
    try:
        status: Any = OrderStatus(sim.status)
    except ValueError:
        status = sim.status
    view: dict[str, Any] = dict.fromkeys(OrderV2.model_fields)
    if sim.translated is None:
        src = sim.shadow_of
        view.update({k: getattr(src, k, None) for k in OrderV2.model_fields})
        view["created_at"] = sim.created_at  # the real order's, as aware UTC
        view["filled_quantity"] = _filled(src)
    else:
        req = sim.translated.order_request
        if isinstance(req, MultilegOrderRequest):
            view.update(
                # Shaped like the mock SDK's multi-leg orders (the instrument is the first leg).
                instrument=SimpleNamespace(
                    symbol=req.legs[0].instrument.symbol, type="MULTI_LEG_INSTRUMENT"
                ),
                type=req.type,
                side="MULTI",
                quantity=Decimal(req.quantity),
                limit_price=req.limit_price,
                legs=req.legs,
                expiration=req.expiration,
            )
        else:
            view.update(
                instrument=req.instrument,
                type=req.order_type,
                side=req.order_side,
                quantity=req.quantity,
                notional_value=req.amount,
                limit_price=req.limit_price,
                stop_price=req.stop_price,
                open_close_indicator=req.open_close_indicator,
                expiration=req.expiration,
                equity_market_session=_view_session(req),
            )
        view.update(created_at=sim.created_at, filled_quantity=Decimal(0), trades=[])
    view.update(
        order_id=sim.order_id,
        status=status,
        bracket_id=sim.bracket_id,
        closed_at=sim.closed_at,
        last_modified=sim.closed_at or view.get("last_modified") or sim.created_at,
        dry_run=True,
        replaced_by=sim.replaced_by,
    )
    return SimpleNamespace(**view)


# OrderV2 reports the session in its own vocabulary (OrderMarketSession), while requests
# use EquityMarketSession. Dry-run views report it the way Public does.
_VIEW_SESSIONS = {
    "CORE": OrderMarketSession.REGULAR,
    "EXTENDED": OrderMarketSession.REST_OF_DAY,
    "TWENTY_FOUR_HOURS": OrderMarketSession.TWENTY_FOUR_HOURS,
}


def _view_session(req: OrderRequest) -> Any:
    """The OrderMarketSession Public reports for a single-leg request: an equity order sent
    without a session trades the regular session; an option order reports none."""
    sent = _status_str(req.equity_market_session)
    if sent:
        return _VIEW_SESSIONS.get(sent, req.equity_market_session)
    if _status_str(req.instrument.type) == "EQUITY":
        return OrderMarketSession.REGULAR
    return None


def _open_close(instrument_type: Any, side: Any, open_close: Any) -> str:
    """The open/close of a leg, with an equity leg that states none read the way Public
    reports it: a BUY opens and a SELL closes. Only a short sale (SELL + OPEN) or a
    buy-to-cover (BUY + CLOSE) differs from that default."""
    stated = _status_str(open_close)
    if stated or _status_str(instrument_type) != "EQUITY":
        return stated
    return {"BUY": "OPEN", "SELL": "CLOSE"}.get(_status_str(side), "")


def _leg_key(
    symbol: Any,
    side: Any,
    open_close: Any = None,
    ratio: Any = None,
    instrument_type: Any = None,
) -> tuple[str, ...]:
    return (
        str(symbol or "").upper().replace(" ", ""),
        _status_str(side),
        _open_close(instrument_type, side, open_close),
        str(int(ratio)) if ratio is not None else "1",
    )


def _carries_more_than_atomic(req: Any) -> bool:
    """True when the request sets something CancelAndReplaceRequest cannot carry."""
    if isinstance(req, MultilegOrderRequest):
        return req.use_margin is not None
    order_class = _status_str(getattr(req, "order_class", None))
    return bool(
        order_class not in ("", "SIMPLE")
        or req.take_profit is not None
        or req.stop_loss is not None
        or req.use_margin is not None
        or req.tax_lot_matching_instructions
        or req.amount is not None
        or req.equity_market_session is not None
    )


def _same_single_leg(existing: Any, req: OrderRequest) -> bool:
    if getattr(existing, "legs", None):
        return False
    inst = getattr(existing, "instrument", None)
    return _leg_key(
        getattr(inst, "symbol", ""), getattr(existing, "side", ""),
        getattr(existing, "open_close_indicator", None),
        instrument_type=getattr(inst, "type", None),
    ) == _leg_key(
        req.instrument.symbol, req.order_side, req.open_close_indicator,
        instrument_type=req.instrument.type,
    )


def _atomic_eligible(existing: Any, translated: TranslatedOrder) -> bool:
    """True when Public's atomic replace can express the change: an option order with the
    same legs, sides and open/close, so only price, quantity, type or expiration differ, and
    nothing the atomic request cannot carry (bracket, margin flag, ...) is set.

    Equity orders always use cancel-then-place: CancelAndReplaceRequest cannot carry the
    market session or the short-sale flag, and Public's Order does not report the session.
    """
    req = translated.order_request
    if _carries_more_than_atomic(req):
        return False
    existing_legs = getattr(existing, "legs", None) or []
    if isinstance(req, MultilegOrderRequest):
        if not existing_legs or len(existing_legs) != len(req.legs):
            return False
        want = sorted(
            _leg_key(
                leg.instrument.symbol, leg.side, leg.open_close_indicator, leg.ratio_quantity,
                leg.instrument.type,
            )
            for leg in req.legs
        )
        have = sorted(
            _leg_key(
                getattr(getattr(leg, "instrument", None), "symbol", ""),
                getattr(leg, "side", ""),
                getattr(leg, "open_close_indicator", None),
                getattr(leg, "ratio_quantity", None),
                getattr(getattr(leg, "instrument", None), "type", None),
            )
            for leg in existing_legs
        )
        return want == have
    if not _status_str(req.instrument.type).endswith("OPTION"):
        return False
    inst = getattr(existing, "instrument", None)
    if not _status_str(getattr(inst, "type", "")).endswith("OPTION"):
        return False
    return _same_single_leg(existing, req)


# Public reports the session in its response vocabulary (REGULAR / REST_OF_DAY /
# TWENTY_FOUR_HOURS); requests use CORE / EXTENDED / TWENTY_FOUR_HOURS.
_SESSION_FAMILY = {
    "CORE": "CORE",
    "REGULAR": "CORE",
    "EXTENDED": "EXTENDED",
    "REST_OF_DAY": "EXTENDED",
    "TWENTY_FOUR_HOURS": "TWENTY_FOUR_HOURS",
}


def _bracket_leg_difference(existing: Any, translated: TranslatedOrder) -> str | None:
    """What ``translated`` changes on a bracket exit leg other than its limit/stop price,
    or None when it changes only those (which Public's atomic replace allows)."""
    req = translated.order_request
    if isinstance(req, MultilegOrderRequest):
        return "it into a multi-leg order"
    for name in ("take_profit", "stop_loss", "use_margin", "amount"):
        if getattr(req, name, None) is not None:
            return name
    if _status_str(getattr(req, "order_class", None)) not in ("", "SIMPLE"):
        return "order_class"
    if req.tax_lot_matching_instructions:
        return "tax_lot_matching_instructions"
    if not _same_single_leg(existing, req):
        return "the symbol, side or open/close"
    if _status_str(getattr(existing, "type", "")) != _status_str(req.order_type):
        return "the order type"
    if _norm(getattr(existing, "quantity", None)) != _norm(req.quantity):
        return "the quantity"
    old_exp = getattr(existing, "expiration", None)
    old_tif = _status_str(getattr(old_exp, "time_in_force", ""))
    if old_tif != _status_str(req.expiration.time_in_force):
        return "the time in force"
    old_time = getattr(old_exp, "expiration_time", None)
    new_time = req.expiration.expiration_time
    if old_time is not None and new_time is not None and old_time != new_time:
        return "the expiration time"
    wanted = _status_str(req.equity_market_session)
    have = _status_str(getattr(existing, "equity_market_session", None))
    if wanted and have and have != "UNKNOWN":
        if _SESSION_FAMILY.get(wanted, wanted) != _SESSION_FAMILY.get(have, have):
            return "the market session"
    return None


def _replace_request(existing_order_id: str, translated: TranslatedOrder) -> CancelAndReplaceRequest:
    req = translated.order_request
    if isinstance(req, MultilegOrderRequest):
        return CancelAndReplaceRequest(
            order_id=existing_order_id,
            request_id=str(uuid.uuid4()),
            order_type=req.type,
            expiration=req.expiration,
            quantity=Decimal(req.quantity),
            limit_price=req.limit_price,
        )
    return CancelAndReplaceRequest(
        order_id=existing_order_id,
        request_id=str(uuid.uuid4()),
        order_type=req.order_type,
        expiration=req.expiration,
        quantity=req.quantity,
        limit_price=req.limit_price,
        stop_price=req.stop_price,
    )
