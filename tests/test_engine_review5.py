"""Fifth review of the execution guard: one replace per order at a time, the reused-id
warning, the buying-power fallback for credit and short orders, dead orders with fills,
aware clocks, the shared dry-run book under threads, the cap without a preflight,
warnings a Path A bot can see, and PlacementUncertainError's ``resent``."""

from __future__ import annotations

import datetime as dt
import json
import pickle
import socket
import sys
import threading
import time
import uuid
import warnings
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from public_api_sdk import (
    InstrumentType,
    LegInstrument,
    LegInstrumentType,
    MultilegOrderRequest,
    OpenCloseIndicator,
    OrderExpirationRequest,
    OrderInstrument,
    OrderLegRequest,
    OrderRequest,
    OrderSide,
    OrderStatus,
    OrderType,
    PreflightMultiLegRequest,
    PreflightRequest,
    TimeInForce,
)
from public_api_sdk.exceptions import APIError, NotFoundError, ServerError

import public_bot_migrate.guard.engine as engine
from public_bot_migrate.compat.client import SchwabCompatClient
from public_bot_migrate.compat.mock_sdk import MockPublicSdkClient
from public_bot_migrate.exceptions import (
    GuardRejectedError,
    PlacementUncertainError,
    ReplaceIncompleteError,
)
from public_bot_migrate.guard.config import GuardConfig
from public_bot_migrate.guard.engine import ExecutionGuard

ACCT = "ACC123456"
DAY = OrderExpirationRequest(time_in_force=TimeInForce.DAY)
UTC = dt.timezone.utc
_ALREADY_USED = "already used; Public treats it as the same order, so no new order was placed"


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every SDK here is a local mock; any socket connection is a bug in the test."""

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("network access blocked in tests")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


@pytest.fixture
def fast_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """Do not wait out Public's post-placement indexing window when an order is missing."""
    monkeypatch.setattr(engine, "_READ_AFTER_PLACE_RETRY_S", 0.0)


def _runtime_warnings(caught: list[warnings.WarningMessage], text: str = "") -> list[str]:
    """RuntimeWarnings recorded by ``warnings.catch_warnings(record=True)`` that contain
    ``text``. (``simplefilter("error")`` cannot show their absence: the guard emits them
    through _safe_warn, which swallows a warning turned into an error.)"""
    return [
        str(w.message)
        for w in caught
        if issubclass(w.category, RuntimeWarning) and text in str(w.message)
    ]


def _guard(sdk: Any, *, live: bool, tmp_path: Path | None = None, **cfg: Any) -> ExecutionGuard:
    cfg.setdefault("zero_dte_cutoff_et", None)
    cfg.setdefault("replace_cancel_timeout_s", 0.0)
    audit = tmp_path / "audit.jsonl" if tmp_path else None
    return ExecutionGuard(sdk, GuardConfig(live=live, audit_log_path=audit, **cfg))


def _single(
    symbol: str = "SPY261217C00720000",
    *,
    kind: InstrumentType = InstrumentType.OPTION,
    side: OrderSide = OrderSide.BUY,
    qty: str = "1",
    limit: str = "1.00",
    order_id: str | None = None,
    open_close: Any = "default",
) -> tuple[OrderRequest, PreflightRequest]:
    if open_close == "default":
        open_close = OpenCloseIndicator.OPEN if kind is InstrumentType.OPTION else None
    common: dict[str, Any] = {
        "instrument": OrderInstrument(symbol=symbol, type=kind),
        "order_side": side,
        "order_type": OrderType.LIMIT,
        "expiration": DAY,
        "quantity": Decimal(qty),
        "limit_price": Decimal(limit),
        "open_close_indicator": open_close,
    }
    return OrderRequest(order_id=order_id or str(uuid.uuid4()), **common), PreflightRequest(**common)


def _equity(limit: str = "240.00", **kw: Any) -> tuple[OrderRequest, PreflightRequest]:
    return _single("AAPL", kind=InstrumentType.EQUITY, limit=limit, **kw)


def _leg(symbol: str, side: OrderSide, open_close: OpenCloseIndicator) -> OrderLegRequest:
    return OrderLegRequest(
        instrument=LegInstrument(symbol=symbol, type=LegInstrumentType.OPTION),
        side=side, open_close_indicator=open_close, ratio_quantity=1,
    )


def _multileg(legs: list[OrderLegRequest], limit: str, qty: int = 1) -> tuple[Any, Any]:
    order = MultilegOrderRequest(
        order_id=str(uuid.uuid4()), quantity=qty, type=OrderType.LIMIT,
        limit_price=Decimal(limit), expiration=DAY, legs=legs,
    )
    pre = PreflightMultiLegRequest(
        order_type=OrderType.LIMIT, expiration=DAY, quantity=qty, limit_price=Decimal(limit),
        legs=legs,
    )
    return order, pre


def _spread(short: str = "713", limit: str = "-0.25", qty: int = 1) -> tuple[Any, Any]:
    """A put credit spread: sell the ``short`` put to open, buy the 710 put to open."""
    return _multileg(
        [
            _leg(f"SPY261217P00{short}000", OrderSide.SELL, OpenCloseIndicator.OPEN),
            _leg("SPY261217P00710000", OrderSide.BUY, OpenCloseIndicator.OPEN),
        ],
        limit,
        qty,
    )


# --- 1: one replace of an order at a time; a replaced original is not replaced again ---


class _SlowSdk(MockPublicSdkClient):
    """Reads and cancels take a while, as over the network."""

    def get_order(self, order_id: str, account_id: str | None = None) -> Any:
        time.sleep(0.03)
        return super().get_order(order_id, account_id)

    def cancel_order(self, order_id: str, account_id: str | None = None) -> None:
        time.sleep(0.05)
        super().cancel_order(order_id, account_id)


def _working_count(sdk: MockPublicSdkClient, g: ExecutionGuard, live: bool) -> int:
    if live:
        return sum(1 for o in sdk._orders_by_id.values() if o.status == OrderStatus.NEW)
    return sum(
        1 for s in g.simulated_orders.values() if s.translated is not None and s.status == "NEW"
    )


@pytest.mark.parametrize("live", [True, False])
def test_two_replaces_of_one_order_at_once_place_only_one(live: bool) -> None:
    sdk = _SlowSdk()
    g = _guard(sdk, live=live, replace_cancel_timeout_s=5.0)
    original = g.submit_native_order(*_spread()).order_id
    start = threading.Barrier(2)
    outcomes: list[str] = []
    lock = threading.Lock()

    def replace(short: str) -> None:
        start.wait(timeout=10)
        try:
            res = g.replace_native_order(original, *_spread(short=short))
            outcome = f"replaced:{res.replace_mode}"
        except GuardRejectedError as exc:
            outcome = "refused" if "still in progress" in str(exc) else f"other:{exc}"
        except Exception as exc:  # noqa: BLE001 - reported in the assertion
            outcome = f"{type(exc).__name__}:{exc}"
        with lock:
            outcomes.append(outcome)

    threads = [threading.Thread(target=replace, args=(s,)) for s in ("714", "715")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert sorted(outcomes) == ["refused", "replaced:cancel_then_place"], outcomes
    assert _working_count(sdk, g, live) == 1
    if live:
        assert sdk.cancelled_order_ids == [original]


@pytest.mark.parametrize("live", [True, False])
def test_an_original_a_finished_cancel_then_place_replaced_is_not_replaced_again(
    live: bool,
) -> None:
    sdk = MockPublicSdkClient()
    g = _guard(sdk, live=live)
    original = g.submit_native_order(*_spread()).order_id
    first = g.replace_native_order(original, *_spread(short="714"))
    assert first.replace_mode == "cancel_then_place"
    writes, preflights = sdk.broker_write_count, len(sdk.preflight_calls)

    with pytest.raises(GuardRejectedError, match=f"already replaced by order {first.order_id}"):
        g.replace_native_order(original, *_spread(short="715"))

    assert sdk.broker_write_count == writes and len(sdk.preflight_calls) == preflights
    # The replacement itself can be replaced, by another guard on the same client too.
    assert _guard(sdk, live=live).replace_native_order(
        first.order_id, *_spread(short="716")
    ).submitted is live


class _FirstCancelFailsSdk(MockPublicSdkClient):
    def cancel_order(self, order_id: str, account_id: str | None = None) -> None:
        if not self.cancelled_order_ids:
            self.cancelled_order_ids.append(order_id)
            raise ServerError("Bad Gateway", status_code=502)
        super().cancel_order(order_id, account_id)


def test_an_order_is_free_to_replace_again_once_a_replace_of_it_failed() -> None:
    sdk = _FirstCancelFailsSdk()
    g = _guard(sdk, live=True)
    original = g.submit_native_order(*_spread()).order_id
    reused, pre = _spread(short="714")
    with pytest.raises(GuardRejectedError, match="reuses order_id"):
        g.replace_native_order(original, reused.model_copy(update={"order_id": original}), pre)
    with pytest.raises(ReplaceIncompleteError, match="the cancel request failed"):
        g.replace_native_order(original, *_spread(short="714"))

    assert g.replace_native_order(original, *_spread(short="715")).submitted


def test_a_dry_run_replace_does_not_block_a_live_replace_of_the_real_order() -> None:
    sdk = MockPublicSdkClient()
    real = _guard(sdk, live=True).submit_native_order(*_spread()).order_id
    _guard(sdk, live=False).replace_native_order(real, *_spread(short="714"))
    assert _guard(sdk, live=True).replace_native_order(real, *_spread(short="715")).submitted


# --- 2: the reused-id warning knows a confirmed earlier use from an uncertain one ---


class _FailThenFillSdk(MockPublicSdkClient):
    """The first ``fails`` placements time out before reaching Public; then the order is
    created and fills at once (a marketable order). Without ``created_at``, Public's order
    leaves out its creation time (the field is optional in the SDK)."""

    def __init__(self, fails: int, *, created_at: bool = True) -> None:
        super().__init__()
        self.fails = fails
        self.created_at = created_at

    def place_order(self, request: Any, account_id: str | None = None) -> Any:
        if self.fails > 0:
            self.fails -= 1
            self.placed_orders.append(request)
            raise TimeoutError("read timed out")
        resp = super().place_order(request, account_id)
        order = self._orders_by_id[resp.order_id]
        order.status, order.filled_quantity = OrderStatus.FILLED, request.quantity
        if not self.created_at:
            order.created_at = None
        return resp


def test_fresh_re_send_after_placement_uncertain_that_fills_at_once_does_not_warn(
    fast_reads: None,
) -> None:
    sdk = _FailThenFillSdk(fails=2)
    g = _guard(sdk, live=True)
    order, pre = _equity("250.00")
    with pytest.raises(PlacementUncertainError):
        g.submit_native_order(order, pre)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        res = g.submit_native_order(order, pre)  # the re-send the error says is safe

    assert _runtime_warnings(caught, "already used") == []
    assert res.submitted and not any("already used" in w for w in res.warnings)
    assert [o.status for o in sdk._orders_by_id.values()] == [OrderStatus.FILLED]


def test_re_send_of_an_uncertain_id_that_fills_with_no_creation_time_says_it_cannot_tell(
    fast_reads: None,
) -> None:
    sdk = _FailThenFillSdk(fails=2, created_at=False)
    g = _guard(sdk, live=True)
    order, pre = _equity("250.00")
    with pytest.raises(PlacementUncertainError):
        g.submit_native_order(order, pre)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        res = g.submit_native_order(order, pre)

    # This send may well have placed it: "no new order was placed" would be a guess.
    assert _runtime_warnings(caught, "no new order") == []
    assert res.submitted and not any("no new order" in w for w in res.warnings)
    assert any("cannot tell whether this send placed it" in w for w in res.warnings)
    assert len(sdk._orders_by_id) == 1


def test_re_placing_an_id_public_accepted_this_session_warns_even_while_it_is_new() -> None:
    sdk = MockPublicSdkClient()
    g = _guard(sdk, live=True)
    order, pre = _equity("240.00")
    g.submit_native_order(order, pre)

    with pytest.warns(RuntimeWarning, match="no new order was placed"):
        again = g.submit_native_order(order, pre)

    assert any(_ALREADY_USED in w and "NEW" in w for w in again.warnings)
    assert len(sdk._orders_by_id) == 1


class _OlderOnResendSdk(MockPublicSdkClient):
    """The first placement times out twice without reaching Public; the re-send finds that
    Public already had an order under the id, created hours ago (Public is idempotent)."""

    def __init__(self) -> None:
        super().__init__()
        self.fails = 2

    def place_order(self, request: Any, account_id: str | None = None) -> Any:
        if self.fails > 0:
            self.fails -= 1
            self.placed_orders.append(request)
            raise TimeoutError("read timed out")
        resp = super().place_order(request, account_id)
        self._orders_by_id[resp.order_id].created_at = dt.datetime.now(UTC) - dt.timedelta(hours=3)
        return resp


def test_re_send_of_an_uncertain_id_that_returns_an_older_order_warns(fast_reads: None) -> None:
    sdk = _OlderOnResendSdk()
    g = _guard(sdk, live=True)
    order, pre = _equity("240.00")
    with pytest.raises(PlacementUncertainError):
        g.submit_native_order(order, pre)
    with pytest.warns(RuntimeWarning, match="no new order was placed"):
        res = g.submit_native_order(order, pre)
    assert any(_ALREADY_USED in w for w in res.warnings)


# --- 3: the cost fallback is used only where it bounds the buying-power requirement ---


class _NoRequirementSdk(MockPublicSdkClient):
    """Preflights that leave out buying_power_requirement (Optional in the SDK). With
    ``unsigned``, a credit's amounts come back positive, so only the order shows the credit."""

    def __init__(self, unsigned: bool = False) -> None:
        super().__init__()
        self.unsigned = unsigned

    def _strip(self, resp: Any) -> Any:
        resp.buying_power_requirement = None
        if self.unsigned:
            resp.order_value, resp.estimated_cost = abs(resp.order_value), abs(resp.estimated_cost)
        return resp

    def perform_preflight_calculation(self, request: Any, account_id: str | None = None) -> Any:
        return self._strip(super().perform_preflight_calculation(request, account_id))

    def perform_multi_leg_preflight_calculation(
        self, request: Any, account_id: str | None = None
    ) -> Any:
        return self._strip(super().perform_multi_leg_preflight_calculation(request, account_id))


@pytest.mark.parametrize(
    ("order", "why"),
    [
        (_spread(qty=100), "is a credit"),
        (_single(side=OrderSide.SELL, limit="1.00"), "sells an option"),
        (_equity(side=OrderSide.SELL, open_close=OpenCloseIndicator.OPEN), "opens a short"),
        (
            _multileg(
                [
                    _leg("SPY261217C00720000", OrderSide.BUY, OpenCloseIndicator.OPEN),
                    _leg("SPY261217C00725000", OrderSide.SELL, OpenCloseIndicator.OPEN),
                ],
                "1.50",
            ),
            "opens a short",
        ),
    ],
    ids=["credit-spread", "sell-to-open", "short-sale", "debit-spread"],
)
@pytest.mark.parametrize("unsigned", [False, True], ids=["signed", "unsigned"])
def test_without_a_requirement_a_credit_or_short_order_is_refused(
    order: Any, why: str, unsigned: bool
) -> None:
    sdk = _NoRequirementSdk(unsigned=unsigned)
    if unsigned and why == "is a credit":
        why = "multi-leg credit"  # the amounts no longer show it; the limit price does
    g = _guard(sdk, live=True, max_buying_power_requirement=Decimal("100000"),
               max_contracts_per_order=1000)
    with pytest.raises(GuardRejectedError, match=f"no buying_power_requirement.*{why}"):
        g.submit_native_order(*order)
    assert sdk.placed_orders == []


@pytest.mark.parametrize(
    "order",
    [
        _single(),
        _equity("240.00", qty="10"),
    ],
    ids=["buy-to-open", "buy-shares"],
)
def test_without_a_requirement_an_order_that_pays_is_checked_against_its_cost(order: Any) -> None:
    sdk = _NoRequirementSdk()
    assert _guard(sdk, live=True, max_buying_power_requirement=Decimal("100000")).submit_native_order(
        *order
    ).submitted
    with pytest.raises(GuardRejectedError, match="exceeds max_buying_power_requirement"):
        _guard(sdk, live=True, max_buying_power_requirement=Decimal("1")).submit_native_order(
            order[0].model_copy(update={"order_id": str(uuid.uuid4())}), order[1]
        )


@pytest.mark.parametrize(
    "order",
    [
        _single(side=OrderSide.SELL, open_close=OpenCloseIndicator.CLOSE),
        _equity("240.00", qty="10", side=OrderSide.SELL),
        _multileg(
            [  # closing a credit spread for a debit
                _leg("SPY261217P00713000", OrderSide.BUY, OpenCloseIndicator.CLOSE),
                _leg("SPY261217P00710000", OrderSide.SELL, OpenCloseIndicator.CLOSE),
            ],
            "0.10",
        ),
    ],
    ids=["sell-to-close", "sell-shares", "debit-close-spread"],
)
@pytest.mark.parametrize("unsigned", [False, True], ids=["signed", "unsigned"])
def test_the_cap_never_holds_back_a_close(order: Any, unsigned: bool) -> None:
    sdk = _NoRequirementSdk(unsigned=unsigned)
    guard = _guard(sdk, live=True, max_buying_power_requirement=Decimal("1"))
    assert guard.submit_native_order(*order).submitted


# --- 4: an order that ended after part of it filled is not a plain failure ---


class _DiesWithFillSdk(MockPublicSdkClient):
    """A placement that reaches Public, fills ``filled`` and is cancelled before the
    response is lost to a timeout. Only placements after the first ``ok`` succeed plainly."""

    def __init__(self, filled: str, ok: int = 0) -> None:
        super().__init__()
        self.filled, self.ok = Decimal(filled), ok

    def _die(self, oid: str) -> None:
        order = self._orders_by_id[oid]
        order.filled_quantity, order.status = self.filled, OrderStatus.CANCELLED
        raise TimeoutError("read timed out")

    def place_order(self, request: Any, account_id: str | None = None) -> Any:
        resp = super().place_order(request, account_id)
        if len(self.placed_orders) > self.ok:
            self._die(resp.order_id)
        return resp

    def place_multileg_order(self, request: Any, account_id: str | None = None) -> Any:
        resp = super().place_multileg_order(request, account_id)
        if len(self.placed_orders) > self.ok:
            self._die(resp.order_id)
        return resp


def test_live_place_found_cancelled_with_fills_after_a_timeout_is_reported_as_placed() -> None:
    sdk = _DiesWithFillSdk("60")
    g = _guard(sdk, live=True)
    order, pre = _equity("240.00", qty="100")

    with pytest.warns(RuntimeWarning, match="60 filled"):
        res = g.submit_native_order(order, pre)

    assert res.submitted and res.order_id == order.order_id
    assert res.order_response is sdk.get_order(order.order_id)
    assert any("CANCELLED with 60 filled" in w for w in res.warnings)
    assert len(sdk.placed_orders) == 1  # not re-sent


def test_replacement_that_filled_in_part_before_it_ended_says_so() -> None:
    sdk = _DiesWithFillSdk("1", ok=1)
    g = _guard(sdk, live=True)
    original = g.submit_native_order(*_spread(qty=3)).order_id
    new = _spread(short="714", qty=3)

    with pytest.raises(ReplaceIncompleteError) as info:
        g.replace_native_order(original, *new)

    assert "1 of it filled before it ended CANCELLED" in info.value.reason
    assert "No order is working" not in info.value.reason
    assert info.value.replacement_order_id == new[0].order_id


class _AcceptedThenDiesSdk(MockPublicSdkClient):
    """The replacement is accepted, then fills in part and is cancelled before it is read."""

    def place_multileg_order(self, request: Any, account_id: str | None = None) -> Any:
        resp = super().place_multileg_order(request, account_id)
        if len(self.placed_orders) > 1:
            order = self._orders_by_id[resp.order_id]
            order.filled_quantity, order.status = Decimal("2"), OrderStatus.CANCELLED
        return resp


def test_accepted_replacement_found_dead_with_fills_says_so() -> None:
    sdk = _AcceptedThenDiesSdk()
    g = _guard(sdk, live=True)
    original = g.submit_native_order(*_spread(qty=3)).order_id
    with pytest.raises(ReplaceIncompleteError) as info:
        g.replace_native_order(original, *_spread(short="714", qty=3))
    assert "CANCELLED with 2 filled" in info.value.reason
    assert "No order is working" not in info.value.reason


# --- 5: the clock must be timezone-aware ---


def _naive() -> dt.datetime:
    return dt.datetime(2026, 12, 17, 20, 50)  # what datetime.now() gives on a UTC host


def test_a_naive_clock_is_refused_when_the_guard_is_built() -> None:
    with pytest.raises(TypeError, match="clock must return a timezone-aware datetime"):
        ExecutionGuard(MockPublicSdkClient(), GuardConfig(live=False), clock=_naive)
    with pytest.raises(TypeError, match="timezone-aware"):
        SchwabCompatClient(MockPublicSdkClient(), default_account_id=ACCT,
                           guard_config=GuardConfig(live=False), clock=_naive)


class _Clock:
    """Aware 15:50 ET until ``turn()``; then naive, or raising."""

    def __init__(self) -> None:
        self.mode = "aware"

    def __call__(self) -> dt.datetime:
        if self.mode == "raise":
            raise OSError("clock source unavailable")
        value = dt.datetime(2026, 12, 17, 20, 50, tzinfo=UTC)
        return value.replace(tzinfo=None) if self.mode == "naive" else value


@pytest.mark.parametrize("cutoff", [dt.time(15, 45), None])
def test_a_clock_that_turns_naive_is_refused_before_anything_is_sent(cutoff: Any) -> None:
    sdk = MockPublicSdkClient()
    clock = _Clock()
    g = ExecutionGuard(sdk, GuardConfig(live=True, zero_dte_cutoff_et=cutoff), clock=clock)
    clock.mode = "naive"
    with pytest.raises(TypeError, match="timezone-aware"):
        g.submit_native_order(*_single("SPY261217C00720000"))
    assert sdk.broker_write_count == 0 and sdk.preflight_calls == []


def test_zero_dte_cutoff_reads_an_aware_clock_in_new_york_time() -> None:
    tokyo = ZoneInfo("Asia/Tokyo")
    late = dt.datetime(2026, 12, 18, 5, 50, tzinfo=tokyo)  # 15:50 ET on 2026-12-17
    g = ExecutionGuard(MockPublicSdkClient(), GuardConfig(live=False), clock=lambda: late)
    with pytest.raises(GuardRejectedError, match=r"current time 15:50 ET"):
        g.submit_native_order(*_single("SPY261217C00720000"))


@pytest.mark.parametrize("mode", ["naive", "raise"])
def test_audit_after_a_write_survives_a_clock_that_breaks(tmp_path: Path, mode: str) -> None:
    clock = _Clock()

    class _BreaksClockSdk(MockPublicSdkClient):
        def place_order(self, request: Any, account_id: str | None = None) -> Any:
            resp = super().place_order(request, account_id)
            clock.mode = mode
            return resp

    sdk = _BreaksClockSdk()
    g = ExecutionGuard(
        sdk, GuardConfig(live=True, zero_dte_cutoff_et=None, audit_log_path=tmp_path / "audit.jsonl"),
        clock=clock,
    )
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        res = g.submit_native_order(*_equity("240.00"))
    assert _runtime_warnings(caught, "audit record") == []  # "Could not write the audit record"
    assert res.submitted and not any("audit record" in w for w in res.warnings)
    records = [json.loads(x) for x in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert records[-1]["action"] == "live_order_submitted"
    assert dt.datetime.fromisoformat(records[-1]["ts"]).tzinfo is not None


def test_audit_time_is_the_guard_clock_in_utc(tmp_path: Path) -> None:
    ny = dt.datetime(2026, 12, 17, 10, 0, tzinfo=ZoneInfo("America/New_York"))
    g = ExecutionGuard(
        MockPublicSdkClient(),
        GuardConfig(live=False, zero_dte_cutoff_et=None, audit_log_path=tmp_path / "audit.jsonl"),
        clock=lambda: ny,
    )
    g.submit_native_order(*_equity("240.00"))
    record = json.loads((tmp_path / "audit.jsonl").read_text().splitlines()[-1])
    assert record["ts"] == "2026-12-17T15:00:00+00:00"


# --- 6: the shared dry-run book under threads ---


@pytest.fixture
def frequent_thread_switches() -> Iterator[None]:
    before = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        yield
    finally:
        sys.setswitchinterval(before)


def test_dry_run_book_can_be_scanned_while_another_thread_places(
    frequent_thread_switches: None,
) -> None:
    sdk = MockPublicSdkClient()
    g = _guard(sdk, live=False, max_orders_per_minute=100_000)
    first = g.submit_native_order(*_equity("240.00")).order_id
    errors: list[str] = []
    done = threading.Event()

    def place() -> None:
        try:
            for _ in range(1500):
                _guard(sdk, live=False, max_orders_per_minute=100_000).submit_native_order(
                    *_equity("240.00")
                )
        finally:
            done.set()

    def scan() -> None:
        while not done.is_set():
            try:
                g.get_order(first)  # no account: scans the whole book
                g.simulated_order_ids()
            except RuntimeError as exc:
                errors.append(str(exc))

    threads = [threading.Thread(target=place), threading.Thread(target=scan)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)

    assert errors == []
    assert len(g.simulated_order_ids()) == 1501


# --- 7: the buying-power cap needs the preflight ---


def test_buying_power_cap_without_preflight_is_a_config_error() -> None:
    with pytest.raises(ValueError, match="needs require_preflight=True"):
        GuardConfig(require_preflight=False, max_buying_power_requirement=Decimal("1000"))
    assert GuardConfig(require_preflight=False).max_buying_power_requirement is None


def test_buying_power_cap_is_not_skipped_by_a_config_changed_after_it_was_built() -> None:
    sdk = MockPublicSdkClient()
    cfg = GuardConfig(live=True, zero_dte_cutoff_et=None, max_buying_power_requirement=Decimal("1"))
    object.__setattr__(cfg, "require_preflight", False)
    with pytest.raises(GuardRejectedError, match="cap cannot be checked"):
        ExecutionGuard(sdk, cfg).submit_native_order(*_equity("250.00", qty="400"))
    assert sdk.placed_orders == []


def test_buying_power_cap_refuses_a_preflight_that_returned_nothing() -> None:
    class _EmptyPreflightSdk(MockPublicSdkClient):
        def perform_preflight_calculation(self, request: Any, account_id: str | None = None) -> Any:
            super().perform_preflight_calculation(request, account_id)
            return None

    sdk = _EmptyPreflightSdk()
    g = _guard(sdk, live=True, max_buying_power_requirement=Decimal("100000"))
    with pytest.raises(GuardRejectedError, match="cannot be checked"):
        g.submit_native_order(*_equity("250.00", qty="2"))
    assert sdk.placed_orders == []


# --- 8: live notices an order_id used in an earlier session ---


def _seed_older(sdk: MockPublicSdkClient, order: OrderRequest, status: OrderStatus) -> None:
    """Public already has ``order`` from an earlier session, created hours ago."""
    sdk.place_order(order)
    real = sdk.get_order(order.order_id)
    real.status, real.created_at = status, dt.datetime.now(UTC) - dt.timedelta(hours=3)
    sdk.placed_orders.clear()


def test_live_place_under_an_id_from_an_earlier_session_warns_no_new_order() -> None:
    sdk = MockPublicSdkClient()
    order, pre = _equity("240.00")
    _seed_older(sdk, order, OrderStatus.CANCELLED)

    with pytest.warns(RuntimeWarning, match="no new order was placed"):
        res = _guard(sdk, live=True).submit_native_order(order, pre)

    assert res.submitted
    assert any(_ALREADY_USED in w and "CANCELLED" in w for w in res.warnings)
    # The conclusion rests on comparing clocks, so the warning gives both times.
    created = sdk.get_order(order.order_id).created_at
    assert any(
        f"created at {created.isoformat()}" in w and "by this machine's clock" in w
        for w in res.warnings
    )
    assert len(sdk._orders_by_id) == 1


class _FillsAtOnceWithNoCreationTimeSdk(MockPublicSdkClient):
    """Public fills a marketable order at once and leaves out its creation time (the field
    is optional in the SDK)."""

    def place_order(self, request: Any, account_id: str | None = None) -> Any:
        resp = super().place_order(request, account_id)
        order = self._orders_by_id[resp.order_id]
        order.status, order.filled_quantity = OrderStatus.FILLED, request.quantity
        order.created_at = None
        return resp


def test_new_live_order_that_fills_at_once_with_no_creation_time_does_not_warn() -> None:
    sdk = _FillsAtOnceWithNoCreationTimeSdk()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        res = _guard(sdk, live=True).submit_native_order(*_equity("240.00"))
    assert _runtime_warnings(caught) == []
    assert res.submitted and res.warnings == ()
    assert len(sdk._orders_by_id) == 1


class _Interrupted(BaseException):
    """Stands for a KeyboardInterrupt or SystemExit that arrives during a network read."""


def test_live_placement_is_audited_before_it_is_read_back(tmp_path: Path) -> None:
    audit = tmp_path / "audit.jsonl"
    on_disk_at_read: list[str] = []

    class _InterruptedReadSdk(MockPublicSdkClient):
        def get_order(self, order_id: str, account_id: str | None = None) -> Any:
            if self.placed_orders:  # the read-back after the place
                on_disk_at_read.append(audit.read_text() if audit.exists() else "")
                raise _Interrupted()
            return super().get_order(order_id, account_id)

    sdk = _InterruptedReadSdk()
    with pytest.raises(_Interrupted):
        _guard(sdk, live=True, tmp_path=tmp_path).submit_native_order(*_equity("240.00"))

    assert len(sdk.placed_orders) == 1
    assert len(on_disk_at_read) == 1 and '"live_order_submitted"' in on_disk_at_read[0]
    actions = [json.loads(line)["action"] for line in audit.read_text().splitlines()]
    assert actions[-1] == "live_order_submitted"


class _ReadFailsAfterPlaceSdk(MockPublicSdkClient):
    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.error = error
        self.reads = 0

    def get_order(self, order_id: str, account_id: str | None = None) -> Any:
        self.reads += 1
        raise self.error


@pytest.mark.parametrize(
    "error",
    [NotFoundError("not indexed yet", status_code=404), ServerError("Bad Gateway", status_code=502)],
    ids=["404", "502"],
)
def test_live_read_back_that_fails_gives_no_warning_and_no_wait(error: Exception) -> None:
    sdk = _ReadFailsAfterPlaceSdk(error)
    start = time.monotonic()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        res = _guard(sdk, live=True).submit_native_order(*_equity("240.00"))
    assert _runtime_warnings(caught) == []
    assert res.submitted and res.warnings == ()
    assert sdk.reads == 1 and time.monotonic() - start < 1.0
    assert len(sdk.placed_orders) == 1


# --- 9: a dry-run cancel of an unknown id warns where a Path A bot can see it ---


def test_dry_run_cancel_of_an_unknown_id_emits_a_runtime_warning() -> None:
    unknown = "33333333-3333-4333-8333-333333333333"
    g = _guard(MockPublicSdkClient(), live=False)
    with pytest.warns(RuntimeWarning, match=f"no order {unknown}.*NotFoundError"):
        res = g.cancel_order(unknown)
    assert any("NotFoundError" in w for w in res.warnings)

    c = SchwabCompatClient(MockPublicSdkClient(), default_account_id=ACCT,
                           guard_config=GuardConfig(live=False, zero_dte_cutoff_et=None))
    with pytest.warns(RuntimeWarning, match="a live cancel of an unknown id may raise NotFoundError"):
        assert c.cancel_order(unknown, ACCT).status_code == 200


# --- 10: PlacementUncertainError says whether the order was re-sent ---


class _RefusedThenUnreadableSdk(MockPublicSdkClient):
    def __init__(self, refusal: Exception) -> None:
        super().__init__()
        self.refusal = refusal

    def place_order(self, request: Any, account_id: str | None = None) -> Any:
        self.placed_orders.append(request)
        raise self.refusal

    def get_order(self, order_id: str, account_id: str | None = None) -> Any:
        raise ServerError("Bad Gateway", status_code=502)


def test_definite_refusal_whose_lookup_fails_is_uncertain_and_not_re_sent() -> None:
    refusal = APIError("insufficient buying power", status_code=400)
    sdk = _RefusedThenUnreadableSdk(refusal)
    order, pre = _equity("240.00")

    with pytest.raises(PlacementUncertainError) as info:
        _guard(sdk, live=True).submit_native_order(order, pre)

    err = info.value
    assert err.resent is False and err.order_id == order.order_id
    assert err.cause is refusal and err.__cause__ is refusal
    assert "did not re-send" in str(err) and "re-sent it once" not in str(err)
    assert "Public refused this request" in str(err)
    assert len(sdk.placed_orders) == 1


def test_ambiguous_failure_re_sent_once_says_so(fast_reads: None) -> None:
    sdk = _FailThenFillSdk(fails=2)
    with pytest.raises(PlacementUncertainError) as info:
        _guard(sdk, live=True).submit_native_order(*_equity("240.00"))
    assert info.value.resent is True and "re-sent it once" in str(info.value)
    assert "Public had no order under that order_id afterwards" in str(info.value)  # a 404
    assert len(sdk.placed_orders) == 2


class _TimeoutThenUnreadableSdk(MockPublicSdkClient):
    """The first ``fails`` placements time out before reaching Public, and every read
    fails with a 502."""

    def __init__(self, fails: int) -> None:
        super().__init__()
        self.fails = fails

    def place_order(self, request: Any, account_id: str | None = None) -> Any:
        if self.fails > 0:
            self.fails -= 1
            self.placed_orders.append(request)
            raise TimeoutError("read timed out")
        return super().place_order(request, account_id)

    def get_order(self, order_id: str, account_id: str | None = None) -> Any:
        raise ServerError("Bad Gateway", status_code=502)


def test_re_send_after_a_lookup_that_failed_does_not_say_public_had_no_order() -> None:
    sdk = _TimeoutThenUnreadableSdk(fails=2)
    with pytest.raises(PlacementUncertainError) as info:
        _guard(sdk, live=True).submit_native_order(*_equity("240.00"))
    assert info.value.resent is True and len(sdk.placed_orders) == 2
    assert "looking for the order afterwards failed (ServerError" in str(info.value)
    assert "Public had no order" not in str(info.value)


def test_accepted_re_send_after_a_lookup_that_failed_does_not_say_public_had_no_order() -> None:
    sdk = _TimeoutThenUnreadableSdk(fails=1)
    with pytest.warns(RuntimeWarning, match="looking for the order afterwards failed"):
        res = _guard(sdk, live=True).submit_native_order(*_equity("240.00"))
    assert res.submitted and len(sdk.placed_orders) == 2
    assert any("looking for the order afterwards failed (ServerError" in w for w in res.warnings)
    assert not any("Public had no order" in w for w in res.warnings)


@pytest.mark.parametrize("resent", [True, False])
def test_placement_uncertain_keeps_resent_through_pickle(resent: bool) -> None:
    error = PlacementUncertainError("ord-1", TimeoutError("read timed out"), "looked", resent)
    back = pickle.loads(pickle.dumps(error))
    assert back.resent is resent and str(back) == str(error)
