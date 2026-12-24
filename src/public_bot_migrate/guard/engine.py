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
import warnings as pywarnings
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from types import SimpleNamespace
from typing import Any, NoReturn
from zoneinfo import ZoneInfo

from public_api_sdk import (
    CancelAndReplaceRequest,
    MultilegOrderRequest,
    OrderRequest,
    OrderSide,
    OrderStatus,
    PreflightMultiLegRequest,
    PreflightRequest,
)
from public_api_sdk.exceptions import APIError, NotFoundError
from public_api_sdk.models.order import OrderMarketSession, OrderV2

from public_bot_migrate.exceptions import (
    DryRunBlockedError,
    GuardRateLimitError,
    GuardRejectedError,
    PlacementUncertainError,
    ReplaceIncompleteError,
)
from public_bot_migrate.guard.config import GuardConfig
from public_bot_migrate.translate.public import TranslatedOrder
from public_bot_migrate.translate.symbols import (
    is_day_order,
    multileg_instrument,
    order_symbols,
    parse_option_symbol,
    reported_expiration,
)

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
_BOOK_LOCK_ATTR = "_public_bot_migrate_simulated_orders_lock"
_TICKS_ATTR = "_public_bot_migrate_rate_ticks"
_RATE_LOCK_ATTR = "_public_bot_migrate_rate_lock"
_PLACED_ATTR = "_public_bot_migrate_recent_live_ids"
_CONFIRMED_ATTR = "_public_bot_migrate_confirmed_live_ids"
_REPLACES_ATTR = "_public_bot_migrate_replaces"

_CLOCK_MESSAGE = (
    "clock must return a timezone-aware datetime, e.g. lambda: datetime.now(timezone.utc)"
)

# Public indexes a new order asynchronously; get_order can 404 for a moment after placement.
_READ_AFTER_PLACE_RETRY_S = 3.0
# After Public refuses an atomic replace, keep checking this long that nothing changed: the SDK
# retries a 5xx, so the refusal can answer a repeat of a request that already went through.
_REFUSED_RETRY_S = 1.0
_POLL_S = 0.25

# Public stamps created_at with its own clock. When the guard compares it with this
# machine's clock (to tell a new order from an older one under the same order_id), it
# allows this much difference between the two clocks.
_CLOCK_SKEW = dt.timedelta(minutes=5)

_ID_ALREADY_USED = (
    "order_id {order_id} was already used; Public treats it as the same order, so no new order "
    "was placed (Public reports it as {status})."
)
# The same conclusion drawn from Public's creation time, so it depends on this machine's clock.
_ID_CREATED_EARLIER = (
    "order_id {order_id} was already used; Public treats it as the same order, so no new order "
    "was placed (Public reports it as {status}, created at {created}, more than {skew} minutes "
    "before this submit started at {started} by this machine's clock; it could only be a new "
    "order if this machine's clock were that far ahead of Public's)."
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
    status: str  # Public vocabulary: NEW | REPLACED | CANCELLED
    created_at: dt.datetime
    translated: TranslatedOrder | None = None
    shadow_of: Any = None
    replaced_by: str | None = None
    account_id: str | None = None
    at_broker: bool = False
    bracket_id: str | None = None
    closed_at: dt.datetime | None = None
    # After an atomic replace: when, and the order before it, for what a replace cannot change.
    replaced_at: dt.datetime | None = None
    original: Any = None

    def __post_init__(self) -> None:
        # Stored times are aware UTC (a naive time read from the broker is taken as UTC), so
        # views stamped by the guard's clock and real orders' times sort together.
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


def _find_in(
    book: dict[BookKey, SimulatedOrder], order_id: str, account_id: str | None
) -> SimulatedOrder | None:
    """The view of ``order_id`` in ``book`` (a copy, or the book under its lock): the one for
    ``account_id``, or with no account the most recently created one."""
    if account_id:
        return book.get((account_id, order_id)) or book.get(("", order_id))
    matches = [sim for (_, oid), sim in book.items() if oid == order_id]
    return max(matches, key=lambda s: _sort_time(s.created_at)) if matches else None


ReplaceKey = tuple[bool, str, str]  # (live, account_id or "", original order_id)


def _same_original(a: ReplaceKey, b: ReplaceKey) -> bool:
    """True when two keys name the same original: same mode and order_id, and the same
    account, or no account on one side (the client's default account)."""
    return a[0] == b[0] and a[2] == b[2] and (a[1] == b[1] or not a[1] or not b[1])


class _ReplaceRegistry:
    """Replaces of one SDK client's orders, shared by every guard on that client.

    ``in_flight`` maps an original with a replace in progress to the replacement's order_id.
    ``consumed`` maps an original that a finished replace (atomic or cancel-then-place)
    replaced to its replacement's order_id: replacing is asynchronous at Public, so the
    original can still read NEW for a moment. ``unresolved`` maps the order_id of an atomic
    replacement with no clear answer to its original. ``applied`` maps the order_id of an
    atomic replacement to the order that took its terms, when Public kept that order's id.
    ``submitting`` holds the order_ids of new orders being placed right now, and ``entries``
    those of orders sent live with exits attached.
    Dry-run and live keep separate entries, because a dry-run replace leaves the real order
    working. All are changed only under ``lock``, which is never held across a broker call.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.in_flight: dict[ReplaceKey, str] = {}
        self.consumed: dict[ReplaceKey, str] = {}
        self.unresolved: dict[str, str] = {}
        self.applied: dict[tuple[bool, str], str] = {}
        self.submitting: list[tuple[bool, str]] = []
        self.entries: set[str] = set()

    def begin_submit(self, live: bool, order_id: str) -> tuple[str, str] | None:
        """Mark ``order_id`` as being placed as a new order, or return (why, original order_id)
        when a replace has used it or is using it. A replace that starts later sees the mark, so
        one id can never be both a new order and a replacement."""
        with self.lock:
            for other, rid in self.in_flight.items():
                if other[0] == live and rid == order_id:
                    return "in_flight", other[2]
            if live and order_id in self.unresolved:
                return "unresolved", self.unresolved[order_id]
            if (live, order_id) in self.applied:
                return "applied", self.applied[(live, order_id)]
            self.submitting.append((live, order_id))
            return None

    def end_submit(self, live: bool, order_id: str) -> None:
        with self.lock:
            self.submitting.remove((live, order_id))

    def sent(self, replacement_id: str, order_id: str) -> None:
        """An atomic replace is about to be sent. Until its outcome is known, whatever stops the
        guard, ``replacement_id`` must not be placed as a new order."""
        with self.lock:
            self.unresolved[replacement_id] = order_id

    def settle(self, replacement_id: str) -> None:
        """The outcome of an atomic replace is known."""
        with self.lock:
            self.unresolved.pop(replacement_id, None)

    def begin(self, key: ReplaceKey, replacement_id: str) -> tuple[str, str] | None:
        """Mark ``key`` as being replaced, or return (why, replacement order_id) when it is
        being replaced already, was consumed by a finished replace, or when another replace
        in progress uses the same replacement order_id or it is being placed as a new order."""
        with self.lock:
            for other, rid in self.consumed.items():
                if _same_original(key, other):
                    return "consumed", rid
            for other, rid in self.in_flight.items():
                if _same_original(key, other):
                    return "in_flight", rid
                if other[0] == key[0] and rid == replacement_id:
                    return "id_in_flight", other[2]
            if (key[0], replacement_id) in self.submitting:
                return "submitting", replacement_id
            self.in_flight[key] = replacement_id
            return None

    def consume(self, key: ReplaceKey, replacement_id: str) -> None:
        """Record that a finished replace replaced ``key`` with ``replacement_id``."""
        with self.lock:
            self.consumed[key] = replacement_id
            self.unresolved.pop(replacement_id, None)

    def apply(self, live: bool, replacement_id: str, order_id: str) -> None:
        """Record that ``order_id`` took the terms of ``replacement_id`` and kept its own id."""
        with self.lock:
            self.applied[(live, replacement_id)] = order_id
            if live:
                self.unresolved.pop(replacement_id, None)

    def end(self, key: ReplaceKey) -> None:
        """The replace of ``key`` finished, whatever its outcome."""
        with self.lock:
            self.in_flight.pop(key, None)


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
        # ``clock`` must return a timezone-aware datetime. It is called once here, so a clock
        # that returns a naive one (datetime.now() does) fails now, before any order.
        self._clock = clock or (lambda: dt.datetime.now(dt.timezone.utc))
        self.now()
        self._sleep = sleeper or time.sleep
        if self.config.audit_log_path:
            # Fail here, before any live write, if the audit log cannot be written.
            self.config.audit_log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.config.audit_log_path.open("a", encoding="utf-8"):
                pass
        self.simulated_orders: dict[BookKey, SimulatedOrder] = shared_simulated_book(sdk_client)
        # Threads of one bot share the book, so they share the lock taken for every insert,
        # update and scan of it.
        self._book_lock: threading.Lock = _shared(sdk_client, _BOOK_LOCK_ATTR, threading.Lock)
        self._recent_timestamps: deque[float] = _shared(sdk_client, _TICKS_ATTR, deque)
        # Guards on one client share the rate limit, so they share the lock that makes its
        # check-and-count one step for threads placing at the same time.
        self._rate_lock: threading.Lock = _shared(sdk_client, _RATE_LOCK_ATTR, threading.Lock)
        # order_id -> monotonic time of its last live send by this process.
        self._recent_live_ids: dict[str, float] = _shared(sdk_client, _PLACED_ATTR, dict)
        # order_id -> True once Public was seen to have an order under it (the place
        # succeeded, or a lookup found it), False while that is uncertain.
        self._confirmed_live_ids: dict[str, bool] = _shared(sdk_client, _CONFIRMED_ATTR, dict)
        self._replaces: _ReplaceRegistry = _shared(sdk_client, _REPLACES_ATTR, _ReplaceRegistry)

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
        """The guard's clock, as aware UTC. It stamps dry-run orders and audit records and
        decides the 0DTE cutoff. A clock that returns a naive datetime (or no datetime)
        raises TypeError; every rule calls this before anything is sent."""
        value = self._clock()
        if not isinstance(value, dt.datetime) or value.utcoffset() is None:
            raise TypeError(f"{_CLOCK_MESSAGE}; got {value!r}.")
        return value.astimezone(_UTC)

    def simulated_order_ids(self, account_id: str | None = None) -> list[str]:
        """Ids of the dry-run views this guard would serve for ``account_id``, newest first
        by the created_at each view reports (a real order's own creation time for a real
        order cancelled or replaced in dry-run)."""
        if self._live:
            return []  # a live guard serves no dry-run views
        book = self._book_copy()
        visible = [sim for (_, oid), sim in book.items() if _find_in(book, oid, account_id) is sim]
        visible.sort(key=lambda s: _sort_time(s.created_at), reverse=True)
        return list(dict.fromkeys(s.order_id for s in visible))

    def _lookup(self, order_id: str, account_id: str | None) -> SimulatedOrder | None:
        if self._live:
            return None  # a live guard acts only on real orders, whatever dry-run recorded
        return self._find(order_id, account_id)

    def _find(self, order_id: str, account_id: str | None) -> SimulatedOrder | None:
        with self._book_lock:
            return _find_in(self.simulated_orders, order_id, account_id)

    def _book_copy(self) -> dict[BookKey, SimulatedOrder]:
        with self._book_lock:
            return dict(self.simulated_orders)

    def _book_put(self, key: BookKey, sim: SimulatedOrder) -> None:
        with self._book_lock:
            self.simulated_orders[key] = sim

    def _remember_live_id(self, order_id: str, *, confirmed: bool) -> None:
        """Remember an order_id this process sent live. ``confirmed`` means Public was seen
        to have an order under it; once confirmed, an id stays confirmed."""
        self._recent_live_ids[order_id] = time.monotonic()
        self._confirmed_live_ids[order_id] = confirmed or self._confirmed_live_ids.get(
            order_id, False
        )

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
        order only when the id is unused: in the simulated book, among this process's live
        orders, and at Public (a read-only get_order before the simulated place). Live, the
        order is read back once after the place and after its audit record is written, and a
        warning (also emitted as a RuntimeWarning) says no new order was placed when:

        * this process already saw Public accept an order under the id; or
        * Public's order under the id was created more than 5 minutes (the allowance for the
          difference between the two clocks) before this submit started, by this machine's
          clock. This covers an id used in an earlier session (get_order sees the last 30
          days) and an id whose earlier send in this process was uncertain. The warning gives
          both times: if this machine's clock is more than 5 minutes fast, a new order looks
          older than it is.

        A missing creation time is not taken as evidence. For an id whose earlier send in this
        process was uncertain, an order that is finished and gives no creation time gets a
        warning that the guard cannot tell whether this send placed it; for any other id it
        gets none. A failed read-back never fails the placement: for an id this process saw
        Public accept, the warning still says no new order was placed; for an id whose earlier
        send was uncertain, a warning says the check could not run; for an id this process
        never sent, there is no warning. These "cannot tell" warnings are only in
        GuardResult.warnings.

        When a live placement raises, the guard looks for the order under its order_id. If
        Public has it, it is returned as placed, with a warning; that includes an order that
        is already cancelled, expired or rejected but filled in part. If not, a definite
        refusal (a 4xx other than 408 and 429) is re-raised as is, unless the lookup itself
        failed: then it raises PlacementUncertainError without re-sending. Any other error is
        ambiguous: whether the lookup answered 404 or failed, the guard re-sends once under
        the same order_id (Public treats that as the same order, so it cannot create a second
        one), and if that fails too it raises PlacementUncertainError. Both carry the order_id.
        """
        order_id, live = translated.order_id, self._live
        used = self._replaces.begin_submit(live, order_id)
        if used is not None:
            why, original = used
            if why == "applied":
                message = (
                    f"order_id {order_id} was the replacement for order {original}, which took its "
                    "terms and kept its own id. Submitting it would place a second order. Track "
                    f"order {original}, or give a new order its own order_id."
                )
            elif why == "in_flight":
                message = (
                    f"order_id {order_id} is the replacement in a replace of order {original} that "
                    "is still in progress. Submitting it as a new order could leave both working. "
                    "Wait for the replace, and give a new order its own order_id."
                )
            else:
                message = (
                    f"order_id {order_id} is the replacement for order {original} in a "
                    "cancel-and-replace that got no clear answer. Submitting it as a new order "
                    f"could leave both working. Read both orders; if {original} is still "
                    f"{_REPLACEABLE_STATUS}, replace it again with a fresh order_id."
                )
            self._reject(f"{message} Nothing was sent.", order_id=order_id, translated=translated)
        try:
            return self._submit(translated, account_id=account_id, raise_on_dry_run=raise_on_dry_run)
        finally:
            self._replaces.end_submit(live, order_id)

    def _submit(
        self, translated: TranslatedOrder, *, account_id: str | None, raise_on_dry_run: bool
    ) -> GuardResult:
        """submit_translated, once the order_id is marked as being placed."""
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
        confirmed_before = self._confirmed_live_ids.get(translated.order_id, False)
        submit_started = _wall_now()
        try:
            resp = self._place(translated, account_id=account_id)
        except Exception as exc:
            self._audit_failure(
                "live_order_failed", translated.order_id, translated, preflight_resp, exc
            )
            return self._recover_failed_place(translated, preflight_resp, account_id, kwargs, exc)
        new_id = getattr(resp, "order_id", None) or translated.order_id
        self._remember_live_id(new_id, confirmed=True)
        # Record the write before the read-back, which is a network call that can be slow or
        # interrupted.
        audit_warnings = self._audit_after_write(
            action="live_order_submitted",
            order_id=new_id,
            underlyings=translated.underlying_symbols,
            contracts=translated.total_contracts,
            preflight=preflight_resp,
            submitted=True,
        )
        reuse_warnings = self._reused_id_warnings(
            new_id, submit_started, kwargs, used_before=used_before, confirmed=confirmed_before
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
        self,
        order_id: str,
        submitted_at: dt.datetime,
        kwargs: dict[str, Any],
        *,
        used_before: bool,
        confirmed: bool,
    ) -> tuple[str, ...]:
        """After a successful live place: a warning when Public answered with an existing
        order under ``order_id`` rather than placing a new one, or when it cannot tell for an
        id whose earlier send was uncertain (see submit_translated).

        ``used_before`` says this process sent the id live before, and ``confirmed`` that it
        saw Public accept an order under it. Evidence that no new order was placed is a
        confirmed earlier use, or a creation time older than ``submitted_at`` minus the
        clock-skew allowance; a missing creation time is not. An id this process never sent
        is read once, without retrying a 404; a 404 or a failed read gives no warning."""
        try:
            if used_before:
                order = self._broker_get_order(order_id, kwargs)
            else:
                order = self.sdk.get_order(order_id=order_id, **kwargs)
        except Exception as exc:  # noqa: BLE001 - cannot check: say so when it matters
            if confirmed:
                message = (
                    f"order_id {order_id} was already used; Public treats it as the same order, so "
                    f"no new order was placed (reading it back failed: {type(exc).__name__}: {exc})."
                )
            elif used_before:
                return (
                    f"order_id {order_id} was already used this session, and reading it back to "
                    f"check whether Public placed a new order failed ({type(exc).__name__}: "
                    f"{exc}). Public treats a reused order_id as the same order.",
                )
            else:
                return ()
        else:
            status = _status_str(getattr(order, "status", "")) or "UNKNOWN"
            created = _utc_or_none(getattr(order, "created_at", None))
            if confirmed:
                message = _ID_ALREADY_USED.format(order_id=order_id, status=status)
            elif created is not None and created < submitted_at - _CLOCK_SKEW:
                message = _ID_CREATED_EARLIER.format(
                    order_id=order_id,
                    status=status,
                    created=created.isoformat(),
                    skew=int(_CLOCK_SKEW.total_seconds() // 60),
                    started=submitted_at.isoformat(),
                )
            elif used_before and created is None and status in _TERMINAL_STATUSES:
                # An order that filled at once looks like this too, so this is not evidence
                # either way.
                return (
                    f"order_id {order_id} was sent earlier in this session with an uncertain "
                    f"outcome, and Public reports its order under it as {status} with no creation "
                    "time, so the guard cannot tell whether this send placed it or Public "
                    "returned the order from the earlier send. Either way Public has one order "
                    f"under this order_id. Read order {order_id} before acting.",
                )
            else:
                return ()
        _safe_warn(message, stacklevel=4)  # seen even by a bot that never reads GuardResult
        return (message,)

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
            self._remember_live_id(order_id, confirmed=False)
        found, read_error = self._probe(order_id, kwargs)
        if found is not None:
            # Public has an order under this id, dead or not: re-sending it places nothing.
            self._remember_live_id(order_id, confirmed=True)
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
            note = (
                f"Placing order {order_id} raised {type(exc).__name__}: {exc}, but Public has the "
                f"order (status {status or 'UNKNOWN'}), so it is reported as placed."
            )
            return self._placed_despite_error(translated, preflight_resp, found, note, audit)
        if found is not None and _filled(found) > 0:
            # It ended, but only after part of it filled: the position changed, so it must not
            # look like a placement that failed (a bot would place it again).
            filled = getattr(found, "filled_quantity", None)
            note = (
                f"Placing order {order_id} raised {type(exc).__name__}: {exc}, but Public has the "
                f"order: it is {status} with {filled} filled before it ended, so it is reported "
                "as placed. Nothing more of it will fill."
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
            # Public refused this request, but an earlier attempt (before the SDK's retries)
            # may have been accepted, and the lookup that would tell could not run.
            self._audit_after_write(
                action="live_order_uncertain", submitted=False, reason=outcome, **audit
            )
            raise PlacementUncertainError(
                order_id,
                exc,
                detail=(
                    f"Public refused this request, but looking for the order afterwards failed "
                    f"({type(read_error).__name__}: {read_error}), so an earlier attempt that "
                    "Public accepted before the SDK retried cannot be ruled out."
                ),
                resent=False,
            ) from exc
        # Ambiguous and not found (a 404, or the lookup failed): re-send once under the same
        # order_id. Public treats a reused order_id as the same order, so this cannot create a
        # second order.
        looked = (
            "Public had no order under that order_id afterwards"
            if read_error is None
            else (
                "looking for the order afterwards failed "
                f"({type(read_error).__name__}: {read_error})"
            )
        )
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
                detail=f"The first attempt raised {type(exc).__name__}: {exc}, and {looked}.",
                resent=True,
            ) from again
        note = (
            f"Placing order {order_id} raised {type(exc).__name__}: {exc}, and {looked}. The "
            "guard re-sent it once under the same order_id (Public treats that as the same "
            "order) and Public accepted it."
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
        self._remember_live_id(new_id, confirmed=True)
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

        Give ``order_request`` a new order_id. Afterwards track the order by the result's
        ``order_id``, which is not always that new id (see ``replace_translated``).
        """
        return self.replace_translated(
            existing_order_id,
            self._native_translated(order_request, preflight_request),
            account_id=account_id,
            raise_on_dry_run=raise_on_dry_run,
        )

    # --- Cancel ---

    def cancel_order(self, order_id: str, *, account_id: str | None = None) -> GuardResult:
        """Cancel an order. Dry-run never cancels a real order at the broker.

        A dry-run cancel of an id that is neither a dry-run order nor an order Public returns
        (get_order only sees the last 30 days) warns, in GuardResult.warnings and as a
        RuntimeWarning, that the live cancel may raise NotFoundError."""
        kwargs = {"account_id": account_id} if account_id else {}
        sim = self._lookup(order_id, account_id)
        if not self._live:
            warnings: tuple[str, ...] = ()
            if sim is not None:
                now = self.now()
                with self._book_lock:
                    if sim.status not in _TERMINAL_STATUSES:
                        sim.status = "CANCELLED"
                        sim.closed_at = now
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
                    _safe_warn(warnings[0])  # Path A bots see no GuardResult
                except Exception:  # noqa: BLE001 - unreadable: just block
                    real = None
                real_status = _status_str(getattr(real, "status", ""))
                if real is not None and real_status not in _TERMINAL_STATUSES:
                    now = self.now()
                    self._book_put(_book_key(order_id, account_id), SimulatedOrder(
                        order_id=order_id,
                        status="CANCELLED",
                        created_at=_utc_or_none(getattr(real, "created_at", None)) or now,
                        shadow_of=real,
                        account_id=account_id,
                        at_broker=True,
                        bracket_id=getattr(real, "bracket_id", None),
                        closed_at=now,
                    ))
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
          cancel-and-replace, with ``translated.order_id`` as the request's ``requestId``.
          On Public's staging the order keeps its own id and takes the new terms. Public's
          API spec describes ``requestId`` as the id of a new order instead, so the guard
          follows whichever id Public answers with;
        * a bracket's exit leg may only change its limit/stop price, atomically; a bracket
          entry cannot be replaced;
        * anything else (different legs, or any equity order, whose session and short-sale
          flag the atomic request cannot carry) cancels, waits until Public confirms the
          original is cancelled with nothing filled, and only then places the new order,
          which must have a new order_id.

        ``translated.order_id`` must be unused either way. ``GuardResult.order_id`` is the id
        of the order that is working now: the original's id after an atomic replace that kept
        it, else ``translated.order_id``. Always track the order by it, and never assume which
        of the two it is.

        Once the cancel has been sent, any stop raises ReplaceIncompleteError, never
        GuardRejectedError (which always means nothing was sent).

        One order is replaced by one call at a time, across every guard on the SDK client:
        a replace of an order that another call is still replacing is refused with
        GuardRejectedError before anything is sent, because two cancel-then-place replaces
        running at once could both place. So is a replace of an order that a finished replace
        in this process moved to another id; replace that order instead.

        An atomic replace is read back. When Public gives no clear answer and neither the
        original on its new terms nor a new order can be found, ReplaceIncompleteError is
        raised. Do not submit the replacement as a new order then: the original is probably
        still working and both could fill (the guard refuses it). Read both orders; if the
        original is still NEW, replace it again with a fresh order_id, which changes that same
        order and cannot leave two working.

        Dry-run takes the same decisions and records the outcome in the simulated book
        without touching the broker.
        """
        key: ReplaceKey = (self._live, account_id or "", existing_order_id)
        busy = self._replaces.begin(key, translated.order_id)
        if busy is not None:
            why, replacement_id = busy
            if why == "consumed":
                self._reject(
                    f"Order {existing_order_id} was already replaced by order {replacement_id}. "
                    f"Replace order {replacement_id} instead. Nothing was sent.",
                    order_id=existing_order_id,
                    translated=translated,
                )
            if why == "submitting":
                self._reject(
                    f"order_id {translated.order_id} is being placed as a new order right now. Give "
                    f"the replacement for order {existing_order_id} its own order_id. Nothing was "
                    "sent.",
                    order_id=existing_order_id,
                    translated=translated,
                )
            if why == "id_in_flight":
                self._reject(
                    f"The replacement for order {existing_order_id} reuses order_id "
                    f"{translated.order_id}, which a replace of order {replacement_id} still in "
                    "progress is using. Give the replacement a new order_id. Nothing was sent.",
                    order_id=existing_order_id,
                    translated=translated,
                )
            self._reject(
                f"Another replace of order {existing_order_id} is still in progress (replacement "
                f"order_id {replacement_id}). Two replaces of one order at once could leave two "
                "orders working. Nothing was sent.",
                order_id=existing_order_id,
                translated=translated,
            )
        try:
            result = self._replace(
                existing_order_id, translated, account_id=account_id,
                raise_on_dry_run=raise_on_dry_run,
            )
            if result.order_id == existing_order_id:
                self._replaces.apply(self._live, translated.order_id, existing_order_id)
            else:
                self._replaces.consume(key, result.order_id)
            return result
        finally:
            self._replaces.end(key)

    def _replace(
        self,
        existing_order_id: str,
        translated: TranslatedOrder,
        *,
        account_id: str | None,
        raise_on_dry_run: bool,
    ) -> GuardResult:
        """replace_translated, once the original is marked as being replaced."""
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
        # A cancel-then-place creates an order under translated.order_id, and an atomic replace
        # sends it as requestId, so it must be unused either way.
        self._check_new_order_id(existing_order_id, translated, account_id, kwargs)
        new_id = translated.order_id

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
            if mode == REPLACE_ATOMIC:
                new_id = existing_order_id  # as on staging: the order keeps its id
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
            resp, new_id, extra = self._atomic_replace(
                existing_order_id, existing, translated, preflight_resp, kwargs
            )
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
            warnings=translated.warnings + extra + audit_warnings,
            action="replace",
            replace_mode=mode,
        )

    def _atomic_replace(
        self,
        existing_order_id: str,
        existing: Any,
        translated: TranslatedOrder,
        preflight_resp: Any,
        kwargs: dict[str, Any],
    ) -> tuple[Any, str, tuple[str, ...]]:
        """Send Public's atomic cancel-and-replace and find the order that is working now.

        Returns (response, order_id, warnings). ``order_id`` is the original's id when Public
        changed that order in place (what staging does), or the request's id when Public made a
        new order (what the API spec describes). A definite refusal is re-raised. Anything that
        cannot be told apart is a ReplaceIncompleteError.
        """
        new_id = translated.order_id
        today = self.now().astimezone(_NY_TZ).date()
        had_terms = _has_terms(existing, translated, today)  # read before the order can change
        resp: Any = None
        failure: Exception | None = None
        self._replaces.sent(new_id, existing_order_id)
        try:
            resp = self.sdk.cancel_and_replace_order(
                _replace_request(existing_order_id, translated), **kwargs
            )
        except Exception as exc:  # noqa: BLE001 - re-raised or surfaced below
            failure = exc
            self._audit_failure(
                "live_replace_failed", existing_order_id, translated, preflight_resp, exc,
                mode=REPLACE_ATOMIC,
            )

        if failure is None:
            answered = str(getattr(resp, "order_id", None) or existing_order_id)
            if answered == existing_order_id:
                kept = self._replaced_in_place(existing_order_id, translated, kwargs)
                if kept is not None:
                    return resp, existing_order_id, kept
                # The original reads REPLACED, so a new order took over: find it below.
            elif answered != new_id:
                raise ReplaceIncompleteError(
                    existing_order_id,
                    f"Public answered with order {answered}, which is neither order "
                    f"{existing_order_id} nor the requested replacement {new_id}. Read order "
                    f"{answered} before acting.",
                    replacement_order_id=answered,
                )
            self._remember_live_id(new_id, confirmed=False)
            found, read_error = self._probe(new_id, kwargs)
            if found is not None:
                self._remember_live_id(new_id, confirmed=True)
                self._require_not_dead(existing_order_id, new_id, found, None)
                extra = self._overfill_warning(existing_order_id, new_id, kwargs)
                if answered == existing_order_id:
                    extra += self._both_open_warning(existing_order_id, new_id, kwargs)
                return resp, new_id, extra
            reason = (
                f"reading it failed ({type(read_error).__name__}: {read_error})"
                if read_error is not None
                else "Public does not show it yet"
            )
            warning = (
                f"Public accepted the replace of order {existing_order_id}, but the replacement "
                f"{new_id} is not confirmed: {reason}. Poll order {new_id} before acting."
            )
            _safe_warn(warning, stacklevel=6)
            return resp, new_id, (warning,)

        # An error. The replace may have gone through all the same: a request can be answered
        # late, and the SDK retries 5xx and 429, so a 4xx can answer a repeat of a request that
        # Public already accepted. Look at the original first, then for a new order.
        # Either can take a moment to show, so keep looking for a while.
        refused = _definitely_refused(failure)
        wait = min(_REFUSED_RETRY_S, _READ_AFTER_PLACE_RETRY_S) if refused else _READ_AFTER_PLACE_RETRY_S
        deadline = time.monotonic() + wait
        while True:
            original, original_error = self._read_once(existing_order_id, kwargs)
            status = _status_str(getattr(original, "status", ""))
            changed = (
                original is not None
                and status not in ("REPLACED", "PENDING_REPLACE")
                and not had_terms
                and _has_terms(original, translated, today)
            )
            found, read_error = (None, None) if changed else self._read_once(new_id, kwargs)
            final = refused and (status == "FILLED" or status in _DEAD_STATUSES)
            if changed or found is not None or final or time.monotonic() >= deadline:
                break
            self._sleep(_POLL_S)
        if changed:
            self._require_not_dead(existing_order_id, existing_order_id, original, failure)
            warning = (
                f"The cancel-and-replace of order {existing_order_id} raised "
                f"{type(failure).__name__} ({failure}), but Public shows the order on its new "
                f"terms (status {status})."
            )
            _safe_warn(warning, stacklevel=6)
            return resp, existing_order_id, (warning,)
        if found is not None:
            self._remember_live_id(new_id, confirmed=True)
            self._require_not_dead(existing_order_id, new_id, found, failure)
            warning = (
                f"The cancel-and-replace of order {existing_order_id} raised "
                f"{type(failure).__name__} ({failure}), but Public has the replacement {new_id} "
                f"(status {_status_str(getattr(found, 'status', '')) or 'UNKNOWN'})."
            )
            _safe_warn(warning, stacklevel=6)
            return resp, new_id, (
                warning, *self._overfill_warning(existing_order_id, new_id, kwargs)
            )
        if (
            refused
            and read_error is None
            and original_error is None
            and status not in ("REPLACED", "PENDING_REPLACE")
        ):
            self._replaces.settle(new_id)
            raise failure
        self._remember_live_id(new_id, confirmed=False)
        raise ReplaceIncompleteError(
            existing_order_id,
            f"the cancel-and-replace request got no clear answer ({type(failure).__name__}: "
            f"{failure}), so order {existing_order_id} may still be on its old terms, may take the "
            f"new ones shortly, or may have been replaced by {new_id}. Read both orders. Do not "
            f"submit {new_id} as a new order: the original may still be working. If the original "
            f"is still {_REPLACEABLE_STATUS}, replace it again with a fresh order_id.",
            failure,
            replacement_order_id=new_id,
        ) from failure

    def _replaced_in_place(
        self, order_id: str, translated: TranslatedOrder, kwargs: dict[str, Any]
    ) -> tuple[str, ...] | None:
        """Wait briefly for an accepted replace to show on the order that kept its id.

        Returns the warnings to report, or None when another order took over. Raises
        ReplaceIncompleteError when the order died, or filled before the change."""
        today = self.now().astimezone(_NY_TZ).date()
        deadline = time.monotonic() + _READ_AFTER_PLACE_RETRY_S
        while True:
            order, error = self._probe(order_id, kwargs)
            status = _status_str(getattr(order, "status", ""))
            if status == "REPLACED":
                return None
            if order is not None:
                self._require_not_dead(order_id, order_id, order, None)
                if status != "PENDING_REPLACE" and _has_terms(order, translated, today):
                    return ()
            if status == "FILLED" or time.monotonic() >= deadline:
                break
            self._sleep(_POLL_S)
        if status == "FILLED":
            raise ReplaceIncompleteError(
                order_id,
                f"the order filled on its old terms ({_filled(order)} filled) before the change "
                "applied, so the replace did not happen. Check the position before acting.",
                replacement_order_id=order_id,
            )
        # Not shown in time. In case Public made a new order and answered with the old id:
        if self._read_once(translated.order_id, kwargs)[0] is not None:
            return None
        if order is None:
            why = f"it cannot be read ({type(error).__name__})" if error else "Public returns 404"
        else:
            why = f"it still shows its old terms (status {status})"
        warning = (
            f"Public accepted the replace of order {order_id}, but the change is not confirmed: "
            f"{why}. Poll order {order_id} before acting."
        )
        _safe_warn(warning, stacklevel=7)
        return (warning,)

    def _read_once(
        self, order_id: str, kwargs: dict[str, Any]
    ) -> tuple[Any, BaseException | None]:
        """Like _probe, without waiting for an order that Public does not show yet."""
        try:
            return self.sdk.get_order(order_id=order_id, **kwargs), None
        except NotFoundError:
            return None, None
        except Exception as exc:  # noqa: BLE001 - unknown
            return None, exc

    def _overfill_warning(
        self, original_id: str, new_id: str, kwargs: dict[str, Any]
    ) -> tuple[str, ...]:
        """A warning when the original filled in part before a new order took over from it."""
        original, _ = self._read_once(original_id, kwargs)
        if original is None or _filled(original) <= 0:
            return ()
        warning = (
            f"Order {original_id} filled {_filled(original)} before it was replaced by {new_id}. "
            f"Check the quantity of order {new_id}: together they may fill more than you wanted."
        )
        _safe_warn(warning, stacklevel=6)
        return (warning,)

    def _both_open_warning(
        self, original_id: str, new_id: str, kwargs: dict[str, Any]
    ) -> tuple[str, ...]:
        """A warning when Public named the original in its answer, and shows it open next to a
        new order."""
        original, _ = self._read_once(original_id, kwargs)
        status = _status_str(getattr(original, "status", "")) or "UNKNOWN"
        if status in ("REPLACED", "FILLED") or status in _DEAD_STATUSES:
            return ()
        warning = (
            f"Public made order {new_id} for the replace of order {original_id}, which still reads "
            f"{status}. Both may be working: read both before acting."
        )
        _safe_warn(warning, stacklevel=6)
        return (warning,)

    @staticmethod
    def _require_not_dead(
        original_id: str, order_id: str, order: Any, failure: Exception | None
    ) -> None:
        """Raise ReplaceIncompleteError when the order a replace led to is already dead."""
        status = _status_str(getattr(order, "status", ""))
        if status not in _DEAD_STATUSES:
            return
        raise ReplaceIncompleteError(
            original_id,
            f"after the replace, order {order_id} is {status} with {_filled(order)} filled. "
            f"Read order {order_id} before acting.",
            failure,
            replacement_order_id=order_id,
        ) from failure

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
                self._remember_live_id(new_id, confirmed=False)
            placed, read_error = self._probe(new_id, kwargs)
            if placed is not None:
                # Public has an order under this id, dead or not: re-sending it places nothing.
                self._remember_live_id(new_id, confirmed=True)
            placed_status = _status_str(getattr(placed, "status", ""))
            if placed is not None and placed_status not in _DEAD_STATUSES:
                stale = _stale_replacement(placed, new_id, cancel_sent_at)
                if stale:
                    self._incomplete(existing_order_id, translated, stale)
                note = (
                    f"Placing the replacement raised {type(exc).__name__}: {exc}, but Public has "
                    f"order {new_id} (status {placed_status or 'UNKNOWN'})."
                )
                _safe_warn(note)  # Path A bots see no GuardResult: tell them through warnings
                return placed, new_id, (note,)
            if placed is not None and _filled(placed) > 0:
                reason = (
                    f"the replacement reached Public ({type(exc).__name__}: {exc}) and "
                    f"{getattr(placed, 'filled_quantity', None)} of it filled before it ended "
                    f"{placed_status}. The original is cancelled. Nothing more is working in its "
                    f"place, but the filled part changed the position. Read order {new_id} before "
                    "acting."
                )
            elif placed is not None:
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
        self._remember_live_id(new_id, confirmed=True)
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
        """A replacement (atomic or cancel-then-place) must not reuse an id: Public treats a
        reused order_id as that order, and refuses a reused requestId with other terms."""
        new_id = translated.order_id
        reused = (
            new_id == existing_order_id
            or self._lookup(new_id, account_id) is not None
            or new_id in self._recent_live_ids
            or (self._live, new_id) in self._replaces.applied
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
                "treats a reused order_id as the same order, so no new order would be "
                "created. Give the replacement a new order_id. Nothing was sent.",
                order_id=existing_order_id,
                translated=translated,
            )

    def _replace_mode(self, existing_id: str, existing: Any, translated: TranslatedOrder) -> str:
        bracket_id = getattr(existing, "bracket_id", None)
        # Public can take a moment to show a new entry's bracket_id, so also go by what was sent.
        is_entry = str(bracket_id) == str(existing_id) or existing_id in self._replaces.entries
        if bracket_id or is_entry:
            if is_entry:
                self._reject(
                    f"Order {existing_id} is the entry of a bracket, or the first order of an OCO "
                    "pair. Public does not allow replacing it. Cancel it and place the same kind "
                    "of order again. Nothing was sent.",
                    order_id=existing_id,
                    translated=translated,
                )
            difference = _bracket_leg_difference(
                existing, translated, self.now().astimezone(_NY_TZ).date()
            )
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
                if order_id in self._recent_live_ids and isinstance(exc, NotFoundError)
                else "The read failed; try again in a moment."
                if not isinstance(exc, NotFoundError)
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
        # As on staging: an atomic replace changes the order in place, keeping its id, creation
        # time and bracket link. A cancel-then-place ends the original as CANCELLED and creates
        # an order under translated.order_id.
        now = self.now()
        key = _book_key(existing_id, account_id)
        with self._book_lock:
            # A cancel may have come in since the order was read. As in live, it wins.
            current = sim or _find_in(self.simulated_orders, existing_id, account_id)
            stopped = current is not None and current.status != _REPLACEABLE_STATUS
            if not stopped and mode == REPLACE_ATOMIC:
                if current is None:
                    current = self.simulated_orders[key] = SimulatedOrder(
                        order_id=existing_id,
                        status=_REPLACEABLE_STATUS,
                        created_at=_utc_or_none(getattr(existing, "created_at", None)) or now,
                        account_id=account_id,
                        at_broker=True,
                        bracket_id=existing_bracket,
                    )
                current.original = current.original or existing
                current.translated, current.shadow_of, current.replaced_at = translated, None, now
            elif not stopped:
                if current is None:
                    current = self.simulated_orders[key] = SimulatedOrder(
                        order_id=existing_id,
                        status=_REPLACEABLE_STATUS,
                        created_at=_utc_or_none(getattr(existing, "created_at", None)) or now,
                        shadow_of=existing,
                        account_id=account_id,
                        at_broker=True,
                        bracket_id=existing_bracket,
                    )
                current.status = "CANCELLED"
                current.replaced_by = translated.order_id
                current.closed_at = now
        if stopped:
            self._reject(
                f"Cannot replace order {existing_id}: it was cancelled while the replace was being "
                "checked. Nothing was sent.",
                order_id=existing_id,
                translated=translated,
            )
        if mode == REPLACE_ATOMIC:
            return
        self._simulate(
            translated.order_id,
            translated,
            account_id=sim.account_id if sim else account_id,
        )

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
        """Every rule, in order: the rules that need no preflight, then (unless
        ``require_preflight`` is False) the preflight and the rules that read it."""
        self._check_pre_preflight_rules(translated)
        preflight_resp = None
        if self.config.require_preflight:
            preflight_resp = self.preflight_translated(translated, account_id=account_id)
            self._check_post_preflight_rules(preflight_resp, translated)
        elif self.config.max_buying_power_requirement is not None:
            # GuardConfig refuses this combination; a config changed after it was built
            # must not skip the cap either.
            self._reject(
                f"max_buying_power_requirement={self.config.max_buying_power_requirement} is set "
                "but require_preflight is False, so the cap cannot be checked. Nothing was sent.",
                translated=translated,
            )
        return preflight_resp

    def _place(self, translated: TranslatedOrder, *, account_id: str | None) -> Any:
        kwargs = {"account_id": account_id} if account_id else {}
        entries = self._replaces.entries
        (entries.add if _is_bracket_entry(translated) else entries.discard)(translated.order_id)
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
        self._book_put(_book_key(order_id, account_id), SimulatedOrder(
            order_id=order_id,
            status=_REPLACEABLE_STATUS,
            created_at=_utc_or_none(created_at) or self.now(),
            translated=translated,
            account_id=account_id,
            at_broker=at_broker,
            bracket_id=bracket_id,
        ))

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
        # Read the clock first, whether or not a cutoff is set: a clock that has started to
        # return naive datetimes raises TypeError here, before anything is sent.
        now_ny = self.now().astimezone(_NY_TZ)
        # A limit on new risk must never keep a bot in a position it wants to leave.
        closing = _only_closes(translated)
        if not closing and translated.total_contracts > self.config.max_contracts_per_order:
            self._reject(
                f"Order has {translated.total_contracts} option contracts, exceeding "
                f"max_contracts_per_order={self.config.max_contracts_per_order}.",
                translated=translated,
            )

        if not closing and self.config.symbol_allowlist is not None:
            allowed = set(self.config.symbol_allowlist)
            disallowed = [u for u in translated.underlying_symbols if u not in allowed]
            if disallowed:
                self._reject(
                    f"Underlying(s) {disallowed} not in symbol_allowlist={sorted(allowed)}.",
                    translated=translated,
                )

        if self.config.zero_dte_cutoff_et is not None:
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
            oldest = self._recent_timestamps[0] if self._recent_timestamps else now_mono
            wait = max(0.0, 60.0 - (now_mono - oldest)) + 0.1
        reason = (
            f"Rate limit exceeded: {count} orders in last 60s "
            f"(max_orders_per_minute={self.config.max_orders_per_minute})."
        )
        self._audit_rejection(reason, translated=translated)
        raise GuardRateLimitError(reason, retry_after_s=wait)

    def _check_post_preflight_rules(self, preflight_resp: Any, translated: TranslatedOrder) -> None:
        """Apply max_buying_power_requirement to the preflight.

        When Public leaves out buying_power_requirement, the larger of |estimated_cost| and
        |order_value| is used instead, but only for an order whose cost bounds its
        requirement: one that pays (no negative amount, no negative multi-leg limit price),
        is not a single-leg option sale, and has no SELL leg that opens a short position.
        Any other order (a credit spread, a short option or a short sale) is refused, and so
        is a preflight with none of the three amounts or with an amount that is not a
        number. GuardConfig refuses the cap together with require_preflight=False, so
        whenever the cap is set it is checked or the order is refused.

        An order that only closes is not checked: the cap limits new risk, and Public still
        applies its own margin rules to the close."""
        cap = self.config.max_buying_power_requirement
        if cap is None or _only_closes(translated):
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
            unbounded = _cost_does_not_bound_requirement(translated, values)
            if unbounded:
                self._reject(
                    f"Preflight returned no buying_power_requirement, and the order {unbounded}, "
                    "so its estimated_cost and order_value do not bound what it requires; "
                    f"max_buying_power_requirement={cap} cannot be checked. Nothing was sent.",
                    translated=translated,
                )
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
        self._audit_rejection(reason, translated=translated, order_id=order_id)
        raise GuardRejectedError(reason)

    def _audit_rejection(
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
        try:
            ts = self.now()
        except Exception:  # noqa: BLE001 - a broken clock must not lose the record of a write
            ts = _wall_now()
        record: dict[str, object] = {
            "ts": ts.isoformat(),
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
    if status in _DEAD_STATUSES and _filled(order) > 0:
        return (
            f"Public reports order {order_id} as {status} with "
            f"{getattr(order, 'filled_quantity', None)} filled: either it treated order_id "
            f"{order_id} as an existing order, or the replacement filled in part before it ended. "
            "The original is cancelled. Nothing more is working in its place. Read order "
            f"{order_id} and check the position before acting."
        )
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


def _only_closes(translated: TranslatedOrder) -> bool:
    """True when every leg closes a position. An option leg must say CLOSE; a plain equity SELL
    counts as closing, as Public reads it. A roll, which also opens, is False."""
    req = translated.order_request
    legs: list[tuple[Any, Any, Any]]
    if isinstance(req, MultilegOrderRequest):
        legs = [(leg.instrument.type, leg.side, leg.open_close_indicator) for leg in req.legs]
    else:
        legs = [(req.instrument.type, req.order_side, req.open_close_indicator)]
    return bool(legs) and all(_open_close(*leg) == "CLOSE" for leg in legs)


def _cost_does_not_bound_requirement(
    translated: TranslatedOrder, values: dict[str, Decimal]
) -> str | None:
    """Why the preflight's |estimated_cost| and |order_value| may understate the order's
    buying-power requirement, or None when they bound it.

    They bound it only for an order that pays for what it buys. A credit (a negative amount
    or multi-leg limit price) or a single-leg option sale collects a premium, which says
    nothing about the margin it needs: selling one leg of a spread to close can leave the
    other leg uncovered. A SELL leg that opens a short position (a short option or a short
    sale) needs margin well beyond its premium. Selling shares to close needs none. An
    option SELL leg that does not say open or close counts as opening.
    """
    negative = sorted(name for name, value in values.items() if value < 0)
    if negative:
        return f"is a credit ({', '.join(negative)} negative)"
    req = translated.order_request
    legs: list[tuple[Any, Any, Any]]
    if isinstance(req, MultilegOrderRequest):
        if Decimal(str(req.limit_price)) < 0:
            return "is a multi-leg credit (negative limit price)"
        legs = [(leg.instrument.type, leg.side, leg.open_close_indicator) for leg in req.legs]
    else:
        if _status_str(req.order_side) == "SELL" and _status_str(req.instrument.type).endswith(
            "OPTION"
        ):
            return "sells an option (a credit)"
        legs = [(req.instrument.type, req.order_side, req.open_close_indicator)]
    for kind, side, open_close in legs:
        if _status_str(side) == "SELL" and _open_close(kind, side, open_close) != "CLOSE":
            return "has a SELL leg that opens a short position"
    return None


# An atomic replace request does not carry these, so the order keeps them.
_KEPT_BY_A_REPLACE = (
    "instrument", "side", "legs", "open_close_indicator", "equity_market_session",
)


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
                instrument=multileg_instrument(req.legs),
                type=req.type,
                side=OrderSide.BUY,  # Public reports BUY for credits and debits alike
                quantity=Decimal(req.quantity),
                limit_price=req.limit_price,
                legs=req.legs,
                equity_market_session=OrderMarketSession.REGULAR,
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
                equity_market_session=_view_session(req),
            )
        view.update(
            created_at=sim.created_at,
            filled_quantity=Decimal(0),
            trades=[],
            expiration=reported_expiration(
                req.expiration, order_symbols(req), sim.replaced_at or sim.created_at
            ),
        )
        if sim.original is not None:
            view.update({k: getattr(sim.original, k, None) for k in _KEPT_BY_A_REPLACE})
    view.update(
        order_id=sim.order_id,
        status=status,
        bracket_id=sim.bracket_id,
        closed_at=sim.closed_at,
        replaced_at=sim.replaced_at or view.get("replaced_at"),
        last_modified=(
            sim.closed_at or sim.replaced_at or view.get("last_modified") or sim.created_at
        ),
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
    """The OrderMarketSession Public reports for a single-leg request: the regular session when
    none was sent."""
    sent = _status_str(req.equity_market_session)
    if sent:
        return _VIEW_SESSIONS.get(sent, req.equity_market_session)
    return OrderMarketSession.REGULAR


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


def _bracket_leg_difference(
    existing: Any, translated: TranslatedOrder, today: dt.date
) -> str | None:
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
    if not _both_end_today(old_exp, req.expiration, req, today):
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


def _cents(value: Any) -> Decimal | None:
    """A price as the SDK sends it: rounded to cents, or None."""
    norm = None if value is None else Decimal(str(value))
    return None if norm is None else norm.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _both_end_today(a: Any, b: Any, request: Any, today: dt.date) -> bool:
    symbols = order_symbols(request)
    return is_day_order(a, symbols, today) and is_day_order(b, symbols, today)


def _has_terms(order: Any, translated: TranslatedOrder, today: dt.date) -> bool:
    """True when ``order`` (as Public reports it) is on the terms an atomic replace can change:
    type, quantity, limit price, stop price and expiration."""
    req = translated.order_request
    order_type = req.type if isinstance(req, MultilegOrderRequest) else req.order_type
    return (
        _status_str(getattr(order, "type", "")) == _status_str(order_type)
        and _norm(getattr(order, "quantity", None)) == _norm(req.quantity)
        and _cents(getattr(order, "limit_price", None)) == _cents(req.limit_price)
        and _cents(getattr(order, "stop_price", None)) == _cents(getattr(req, "stop_price", None))
        and (
            _same_expiration(getattr(order, "expiration", None), req.expiration)
            or _both_end_today(getattr(order, "expiration", None), req.expiration, req, today)
        )
    )


def _replace_request(existing_order_id: str, translated: TranslatedOrder) -> CancelAndReplaceRequest:
    req = translated.order_request
    if isinstance(req, MultilegOrderRequest):
        return CancelAndReplaceRequest(
            order_id=existing_order_id,
            request_id=translated.order_id,
            order_type=req.type,
            expiration=req.expiration,
            quantity=Decimal(req.quantity),
            limit_price=req.limit_price,
        )
    return CancelAndReplaceRequest(
        order_id=existing_order_id,
        request_id=translated.order_id,
        order_type=req.order_type,
        expiration=req.expiration,
        quantity=req.quantity,
        limit_price=req.limit_price,
        stop_price=req.stop_price,
    )
