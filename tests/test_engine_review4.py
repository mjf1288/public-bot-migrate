"""Fourth review of the execution guard: live recovery after a failed placement, reused
order_ids, the rate limit under threads, the buying-power fallback, audit warnings that
cannot raise, picklable errors, dry-run views, equity open/close and config types."""

from __future__ import annotations

import datetime as dt
import itertools
import multiprocessing
import pickle
import threading
import time
import uuid
import warnings
from collections.abc import Callable, Iterator
from concurrent.futures import ProcessPoolExecutor
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from public_api_sdk import (
    EquityMarketSession,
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
from public_api_sdk.exceptions import APIError, NotFoundError, RateLimitError, ServerError
from public_api_sdk.models.order import OrderMarketSession

import public_bot_migrate.guard.engine as engine
from public_bot_migrate.compat.client import SchwabCompatClient, Utils
from public_bot_migrate.compat.mock_sdk import MockPublicSdkClient
from public_bot_migrate.exceptions import (
    DryRunBlockedError,
    GuardRejectedError,
    MigrationError,
    PlacementUncertainError,
    ReplaceIncompleteError,
)
from public_bot_migrate.guard.config import GuardConfig
from public_bot_migrate.guard.engine import ExecutionGuard

ACCT = "ACC123456"
DAY = OrderExpirationRequest(time_in_force=TimeInForce.DAY)
UTC = dt.timezone.utc
FIXED = dt.datetime(2026, 12, 17, 15, 0, tzinfo=UTC)


def _guard(sdk: Any, *, live: bool, tmp_path: Path | None = None, **cfg: Any) -> ExecutionGuard:
    cfg.setdefault("zero_dte_cutoff_et", None)
    cfg.setdefault("replace_cancel_timeout_s", 0.0)
    audit = tmp_path / "audit.jsonl" if tmp_path else None
    return ExecutionGuard(sdk, GuardConfig(live=live, audit_log_path=audit, **cfg))


def _actions(tmp_path: Path) -> list[str]:
    import json

    return [json.loads(x)["action"] for x in (tmp_path / "audit.jsonl").read_text().splitlines()]


def _single(
    symbol: str = "SPY261217C00720000",
    *,
    kind: InstrumentType = InstrumentType.OPTION,
    side: OrderSide = OrderSide.BUY,
    order_type: OrderType = OrderType.LIMIT,
    qty: str = "1",
    limit: str | None = "1.00",
    stop: str | None = None,
    order_id: str | None = None,
    open_close: Any = "default",
    session: EquityMarketSession | None = None,
) -> tuple[OrderRequest, PreflightRequest]:
    if open_close == "default":
        open_close = OpenCloseIndicator.OPEN if kind is InstrumentType.OPTION else None
    common: dict[str, Any] = {
        "instrument": OrderInstrument(symbol=symbol, type=kind),
        "order_side": side,
        "order_type": order_type,
        "expiration": DAY,
        "quantity": Decimal(qty),
        "limit_price": Decimal(limit) if limit else None,
        "stop_price": Decimal(stop) if stop else None,
        "open_close_indicator": open_close,
        "equity_market_session": session,
    }
    return OrderRequest(order_id=order_id or str(uuid.uuid4()), **common), PreflightRequest(**common)


def _equity(limit: str | None = "240.00", order_id: str | None = None, **kw: Any) -> Any:
    return _single("AAPL", kind=InstrumentType.EQUITY, limit=limit, order_id=order_id, **kw)


def _spread(short: str = "713", limit: str = "-0.25") -> tuple[MultilegOrderRequest, Any]:
    legs = [
        OrderLegRequest(
            instrument=LegInstrument(symbol=f"SPY261217P00{short}000", type=LegInstrumentType.OPTION),
            side=OrderSide.SELL, open_close_indicator=OpenCloseIndicator.OPEN, ratio_quantity=1,
        ),
        OrderLegRequest(
            instrument=LegInstrument(symbol="SPY261217P00710000", type=LegInstrumentType.OPTION),
            side=OrderSide.BUY, open_close_indicator=OpenCloseIndicator.OPEN, ratio_quantity=1,
        ),
    ]
    order = MultilegOrderRequest(
        order_id=str(uuid.uuid4()), quantity=1, type=OrderType.LIMIT,
        limit_price=Decimal(limit), expiration=DAY, legs=legs,
    )
    pre = PreflightMultiLegRequest(
        order_type=OrderType.LIMIT, expiration=DAY, quantity=1, limit_price=Decimal(limit), legs=legs
    )
    return order, pre


@pytest.fixture
def fast_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """Do not wait out Public's post-placement indexing window when an order is missing."""
    monkeypatch.setattr(engine, "_READ_AFTER_PLACE_RETRY_S", 0.0)


def _parse_error() -> Exception:
    """The pydantic ValidationError the SDK raises when a 2xx answer cannot be parsed."""
    from public_api_sdk import OrderResult

    try:
        OrderResult(**{})
    except Exception as exc:  # noqa: BLE001
        return exc
    raise AssertionError("OrderResult accepted an empty body")


# --- engine 0: a failed replacement placement is probed before it is called refused ---


class _ReplacementFailsSdk(MockPublicSdkClient):
    """The replacement's placement raises ``error``, after creating the order or not."""

    def __init__(self, error: Exception, *, creates: bool) -> None:
        super().__init__()
        self.error, self.creates = error, creates

    def place_multileg_order(self, request: Any, account_id: str | None = None) -> Any:
        if not self._orders_by_id:  # the original
            return super().place_multileg_order(request, account_id)
        if self.creates:
            super().place_multileg_order(request, account_id)
        else:
            self.placed_orders.append(request)
        raise self.error


@pytest.mark.parametrize(
    "error",
    [RateLimitError("Too Many Requests"), _parse_error()],
    ids=["5xx-created-then-429", "2xx-with-unparseable-body"],
)
def test_replacement_that_public_created_despite_the_error_is_returned_as_placed(
    error: Exception,
) -> None:
    sdk = _ReplacementFailsSdk(error, creates=True)
    g = _guard(sdk, live=True)
    oid = g.submit_native_order(*_spread()).order_id
    new = _spread(short="714")

    with pytest.warns(RuntimeWarning, match="Public has order"):
        res = g.replace_native_order(oid, *new)

    assert res.submitted and res.replace_mode == "cancel_then_place"
    assert res.order_id == new[0].order_id
    assert any("Public has order" in w for w in res.warnings)
    assert sdk.get_order(oid).status == OrderStatus.CANCELLED
    assert sdk.get_order(new[0].order_id).status == OrderStatus.NEW


@pytest.mark.parametrize(
    "error",
    [RateLimitError("Too Many Requests"), APIError("Request Timeout", status_code=408),
     ServerError("Bad Gateway", status_code=502), _parse_error()],
    ids=["429", "408", "502", "parse-error"],
)
def test_replacement_failure_that_may_follow_sdk_retries_is_not_called_a_refusal(
    fast_reads: None, error: Exception
) -> None:
    sdk = _ReplacementFailsSdk(error, creates=False)
    g = _guard(sdk, live=True)
    oid = g.submit_native_order(*_spread()).order_id
    new = _spread(short="714")

    with pytest.raises(ReplaceIncompleteError, match="may or may not have reached Public") as info:
        g.replace_native_order(oid, *new)

    assert "earlier attempt may have been accepted" in str(info.value)
    assert "No order is working" not in str(info.value)
    assert info.value.replacement_order_id == new[0].order_id


def test_replacement_refused_with_a_4xx_and_not_found_says_nothing_is_working() -> None:
    sdk = _ReplacementFailsSdk(APIError("orders pending for this contract", status_code=400),
                               creates=False)
    g = _guard(sdk, live=True)
    oid = g.submit_native_order(*_spread()).order_id
    start = time.monotonic()
    with pytest.raises(ReplaceIncompleteError, match="No order is working in its place"):
        g.replace_native_order(oid, *_spread(short="714"))
    assert time.monotonic() - start < 1.0  # a definite refusal does not wait out the 404 window


def test_replacement_refused_with_a_4xx_after_an_earlier_attempt_created_it_is_found() -> None:
    sdk = _ReplacementFailsSdk(APIError("orders pending for this contract", status_code=400),
                               creates=True)
    g = _guard(sdk, live=True)
    oid = g.submit_native_order(*_spread()).order_id
    with pytest.warns(RuntimeWarning, match="Public has order"):
        assert g.replace_native_order(oid, *_spread(short="714")).submitted


# --- engine 1: the replacement is read back; an id Public already had is not a new order ---


class _OlderOrderSdk(MockPublicSdkClient):
    """Public already has an order under some order_id that get_order did not show before
    the replace (older than 30 days, or not indexed yet). Placing under that id returns the
    older order (Public is idempotent) and, when ``reveal`` is set, makes it readable."""

    def __init__(self) -> None:
        super().__init__()
        self.hidden: set[str] = set()
        self.reveal = True

    def get_order(self, order_id: str, account_id: str | None = None) -> Any:
        if order_id in self.hidden:
            raise NotFoundError(f"Order {order_id} not found", status_code=404)
        return super().get_order(order_id, account_id)

    def place_order(self, request: Any, account_id: str | None = None) -> Any:
        if self.reveal:
            self.hidden.discard(request.order_id)
        return super().place_order(request, account_id)

    def seed_older(self, order_id: str, status: OrderStatus, age: dt.timedelta) -> None:
        super().place_order(_equity("200.00", order_id=order_id)[0])
        order = self._orders_by_id[order_id]
        order.status = status
        order.created_at = dt.datetime.now(UTC) - age  # relative to the real clock, as Public's
        self.hidden.add(order_id)
        self.placed_orders.clear()


@pytest.mark.parametrize(
    ("status", "match"),
    [
        (OrderStatus.FILLED, "treated order_id .* as an existing order"),
        (OrderStatus.CANCELLED, "No order is working in its place"),
        (OrderStatus.NEW, "treated order_id .* as an existing order"),
    ],
)
def test_cancel_then_place_onto_an_order_public_already_had_raises(
    tmp_path: Path, status: OrderStatus, match: str
) -> None:
    sdk = _OlderOrderSdk()
    old_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "roll-AAPL"))
    sdk.seed_older(old_id, status, dt.timedelta(hours=2))
    g = _guard(sdk, live=True, tmp_path=tmp_path)
    target = g.submit_native_order(*_equity("240.00")).order_id

    with pytest.raises(ReplaceIncompleteError, match=match) as info:
        g.replace_native_order(target, *_equity("241.00", order_id=old_id))

    assert info.value.replacement_order_id == old_id
    assert sdk.get_order(target).status == OrderStatus.CANCELLED
    assert _actions(tmp_path)[-1] == "live_replace_incomplete"


def test_cancel_then_place_whose_replacement_never_shows_up_is_uncertain(fast_reads: None) -> None:
    sdk = _OlderOrderSdk()
    sdk.reveal = False  # older than 30 days: get_order never shows it
    old_id = str(uuid.uuid4())
    sdk.seed_older(old_id, OrderStatus.FILLED, dt.timedelta(days=40))
    g = _guard(sdk, live=True)
    target = g.submit_native_order(*_equity("240.00")).order_id

    with pytest.raises(ReplaceIncompleteError, match="uncertain, not definite") as info:
        g.replace_native_order(target, *_equity("241.00", order_id=old_id))
    assert info.value.replacement_order_id == old_id


class _InstantFillSdk(MockPublicSdkClient):
    def place_order(self, request: Any, account_id: str | None = None) -> Any:
        resp = super().place_order(request, account_id)
        if len(self._orders_by_id) > 1:  # the replacement fills at once
            self._orders_by_id[resp.order_id].status = OrderStatus.FILLED
        return resp


def test_a_fresh_replacement_that_fills_at_once_is_a_successful_replace() -> None:
    sdk = _InstantFillSdk()
    g = _guard(sdk, live=True)
    target = g.submit_native_order(*_equity("240.00")).order_id
    res = g.replace_native_order(target, *_equity("246.00"))
    assert res.submitted and res.replace_mode == "cancel_then_place"


# --- engine 2: a reused order_id is the same order, live and in dry-run ---


_ALREADY_USED = "already used; Public treats it as the same order, so no new order was placed"


def test_live_place_under_an_id_used_earlier_this_session_warns_no_new_order() -> None:
    sdk = MockPublicSdkClient()
    g = _guard(sdk, live=True)
    order, pre = _equity("240.00")
    g.submit_native_order(order, pre)
    g.cancel_order(order.order_id)

    again = g.submit_native_order(order, pre)

    assert any(_ALREADY_USED in w for w in again.warnings)
    assert sdk.get_order(order.order_id).status == OrderStatus.CANCELLED


class _PlaceScriptSdk(MockPublicSdkClient):
    """place_order follows a script of (error or None, creates the order first)."""

    def __init__(self, script: list[tuple[Exception | None, bool]]) -> None:
        super().__init__()
        self.script = list(script)

    def place_order(self, request: Any, account_id: str | None = None) -> Any:
        if self.script:
            error, creates = self.script.pop(0)
            if error is not None:
                if creates:
                    super().place_order(request, account_id)
                else:
                    self.placed_orders.append(request)
                raise error
        return super().place_order(request, account_id)


def test_live_re_send_of_an_id_that_never_reached_public_does_not_warn(fast_reads: None) -> None:
    sdk = _PlaceScriptSdk([(TimeoutError("read timed out"), False)] * 2)
    g = _guard(sdk, live=True)
    order, pre = _equity("240.00")
    with pytest.raises(PlacementUncertainError):
        g.submit_native_order(order, pre)
    assert order.order_id in g._recent_live_ids

    res = g.submit_native_order(order, pre)  # the bot re-sends, as the error says is safe

    assert res.submitted and not any("already used" in w for w in res.warnings)
    assert len(sdk._orders_by_id) == 1


def test_dry_run_place_under_an_id_public_already_has_serves_public_order() -> None:
    sdk = MockPublicSdkClient()
    order, pre = _equity("240.00")
    sdk.place_order(order)  # an earlier live session
    sdk.get_order(order.order_id).status = OrderStatus.CANCELLED
    g = _guard(sdk, live=False)

    res = g.submit_native_order(order, pre)

    assert any("already used" in w and "CANCELLED" in w for w in res.warnings)
    assert g.simulated_order_ids() == []
    assert g.get_order(order.order_id).status == OrderStatus.CANCELLED


class _HidingSdk(MockPublicSdkClient):
    def __init__(self) -> None:
        super().__init__()
        self.hidden: set[str] = set()

    def get_order(self, order_id: str, account_id: str | None = None) -> Any:
        if order_id in self.hidden:
            raise NotFoundError(f"Order {order_id} not found", status_code=404)
        return super().get_order(order_id, account_id)


def test_dry_run_place_under_an_id_a_live_guard_used_this_session_is_not_simulated() -> None:
    sdk = _HidingSdk()
    order, pre = _equity("240.00")
    _guard(sdk, live=True).submit_native_order(order, pre)
    sdk.hidden.add(order.order_id)  # not indexed yet: only the session's memory knows it

    res = _guard(sdk, live=False).submit_native_order(order, pre)

    assert any("already used by a live order this session" in w for w in res.warnings)
    assert _guard(sdk, live=False).simulated_order_ids() == []


class _BrokenReadSdk(MockPublicSdkClient):
    def get_order(self, order_id: str, account_id: str | None = None) -> Any:
        raise ServerError("Bad Gateway", status_code=502)


def test_dry_run_place_whose_id_cannot_be_checked_is_simulated_with_a_warning() -> None:
    g = _guard(_BrokenReadSdk(), live=False)
    order, pre = _equity("240.00")
    res = g.submit_native_order(order, pre)
    assert any("Could not check whether order_id" in w for w in res.warnings)
    assert g.simulated_order_ids() == [order.order_id]


# --- engine 3: the rate limit holds when threads place at the same time ---


class _SlowPreflightSdk(MockPublicSdkClient):
    def perform_multi_leg_preflight_calculation(self, request: Any, account_id: str | None = None) -> Any:
        time.sleep(0.05)
        return super().perform_multi_leg_preflight_calculation(request, account_id)


@pytest.mark.parametrize("live", [False, True])
def test_rate_limit_holds_for_threads_placing_at_once(live: bool) -> None:
    sdk = _SlowPreflightSdk()
    g = _guard(sdk, live=live, max_orders_per_minute=2)
    start = threading.Barrier(6)
    results: list[str] = []
    lock = threading.Lock()

    def place() -> None:
        start.wait(timeout=10)
        try:
            g.submit_native_order(*_spread())
            outcome = "placed"
        except GuardRejectedError as exc:
            outcome = "rate-limited" if "Rate limit exceeded" in str(exc) else str(exc)
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=place) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert sorted(results) == ["placed"] * 2 + ["rate-limited"] * 4
    assert len(sdk.placed_orders) == (2 if live else 0)


# --- engine 4: a buying-power cap never fails open ---


class _PreflightWithoutSdk(MockPublicSdkClient):
    """Preflight answers that leave out some amounts (the SDK declares them Optional)."""

    def __init__(self, *missing: str) -> None:
        super().__init__()
        self.missing = missing

    def perform_preflight_calculation(self, request: Any, account_id: str | None = None) -> Any:
        resp = super().perform_preflight_calculation(request, account_id)
        for name in self.missing:
            setattr(resp, name, None)
        return resp


@pytest.mark.parametrize(
    "missing",
    [("buying_power_requirement",), ("buying_power_requirement", "estimated_cost")],
)
def test_buying_power_cap_falls_back_when_preflight_has_no_requirement(missing: tuple[str, ...]) -> None:
    sdk = _PreflightWithoutSdk(*missing)
    g = _guard(sdk, live=True, max_buying_power_requirement=Decimal("100"))
    with pytest.raises(GuardRejectedError, match="exceeds max_buying_power_requirement"):
        g.submit_native_order(*_equity("250.00", qty="200"))
    assert sdk.placed_orders == []
    ok = _guard(sdk, live=True, max_buying_power_requirement=Decimal("100000"))
    assert ok.submit_native_order(*_equity("250.00", qty="200")).submitted


def test_buying_power_cap_refuses_a_preflight_with_no_amount_at_all() -> None:
    sdk = _PreflightWithoutSdk("buying_power_requirement", "estimated_cost", "order_value")
    g = _guard(sdk, live=True, max_buying_power_requirement=Decimal("100000"))
    with pytest.raises(GuardRejectedError, match="cannot be checked"):
        g.submit_native_order(*_equity("250.00", qty="2"))
    assert sdk.placed_orders == []


# --- engine 5: a live placement that fails is probed, re-sent once, or reported uncertain ---


def test_live_place_that_reached_public_before_a_timeout_is_returned_as_placed(tmp_path: Path) -> None:
    sdk = _PlaceScriptSdk([(TimeoutError("read timed out"), True)])
    g = _guard(sdk, live=True, tmp_path=tmp_path)
    order, pre = _equity("240.00")
    with pytest.warns(RuntimeWarning, match="Public has the order"):
        res = g.submit_native_order(order, pre)
    assert res.submitted and res.order_id == order.order_id
    assert len(sdk.placed_orders) == 1 and len(sdk._orders_by_id) == 1  # not re-sent
    assert _actions(tmp_path)[-3:] == ["live_order_failed", "live_order_probe", "live_order_submitted"]


def test_live_place_lost_before_public_is_re_sent_once_under_the_same_id(
    fast_reads: None, tmp_path: Path
) -> None:
    sdk = _PlaceScriptSdk([(TimeoutError("read timed out"), False)])
    g = _guard(sdk, live=True, tmp_path=tmp_path)
    order, pre = _equity("240.00")
    with pytest.warns(RuntimeWarning, match="re-sent it once"):
        res = g.submit_native_order(order, pre)
    assert res.submitted and res.order_id == order.order_id
    assert [r.order_id for r in sdk.placed_orders] == [order.order_id] * 2
    assert len(sdk._orders_by_id) == 1
    assert _actions(tmp_path)[-4:] == [
        "live_order_failed", "live_order_probe", "live_order_resent", "live_order_submitted"
    ]


def test_live_place_that_cannot_be_confirmed_raises_placement_uncertain(
    fast_reads: None, tmp_path: Path
) -> None:
    sdk = _PlaceScriptSdk([(TimeoutError("read timed out"), False), (ConnectionError("reset"), False)])
    g = _guard(sdk, live=True, tmp_path=tmp_path)
    order, pre = _equity("240.00")
    with pytest.raises(PlacementUncertainError, match="Re-sending the same request") as info:
        g.submit_native_order(order, pre)
    assert info.value.order_id == order.order_id and isinstance(info.value, MigrationError)
    assert isinstance(info.value.cause, ConnectionError)
    assert len(sdk.placed_orders) == 2 and sdk._orders_by_id == {}
    assert _actions(tmp_path)[-1] == "live_order_uncertain"


def test_live_place_refused_with_a_4xx_is_re_raised_without_a_re_send(tmp_path: Path) -> None:
    refusal = APIError("insufficient buying power", status_code=400)
    sdk = _PlaceScriptSdk([(refusal, False)])
    g = _guard(sdk, live=True, tmp_path=tmp_path)
    with pytest.raises(APIError) as info:
        g.submit_native_order(*_equity("240.00"))
    assert info.value is refusal and len(sdk.placed_orders) == 1
    assert _actions(tmp_path)[-1] == "live_order_refused"


def test_live_place_found_dead_after_a_timeout_re_raises() -> None:
    class _RejectedSdk(_PlaceScriptSdk):
        def place_order(self, request: Any, account_id: str | None = None) -> Any:
            try:
                return super().place_order(request, account_id)
            finally:
                if request.order_id in self._orders_by_id:
                    self._orders_by_id[request.order_id].status = OrderStatus.REJECTED

    sdk = _RejectedSdk([(TimeoutError("read timed out"), True)])
    with pytest.raises(TimeoutError):
        _guard(sdk, live=True).submit_native_order(*_equity("240.00"))
    assert len(sdk.placed_orders) == 1


def test_path_a_place_that_times_out_after_reaching_public_returns_its_id() -> None:
    from schwab.orders.equities import equity_buy_limit

    sdk = _PlaceScriptSdk([(TimeoutError("read timed out"), True)])
    c = SchwabCompatClient(
        sdk, default_account_id=ACCT, guard_config=GuardConfig(live=True, zero_dte_cutoff_et=None)
    )
    with pytest.warns(RuntimeWarning, match="Public has the order"):
        resp = c.place_order(ACCT, equity_buy_limit("AAPL", 10, "240.00"))
    oid = Utils.extract_order_id(resp)
    assert resp.status_code == 201 and oid is not None
    assert sdk.get_order(oid).status == OrderStatus.NEW and len(sdk._orders_by_id) == 1


def test_path_a_place_that_cannot_be_confirmed_tells_the_bot_the_order_id(fast_reads: None) -> None:
    from schwab.orders.equities import equity_buy_limit

    sdk = _PlaceScriptSdk([(TimeoutError("read timed out"), False)] * 2)
    c = SchwabCompatClient(
        sdk, default_account_id=ACCT, guard_config=GuardConfig(live=True, zero_dte_cutoff_et=None)
    )
    with pytest.raises(PlacementUncertainError) as info:
        c.place_order(ACCT, equity_buy_limit("AAPL", 10, "240.00"))
    assert info.value.order_id == sdk.placed_orders[0].order_id
    assert c.get_order(info.value.order_id, ACCT).status_code == 404  # the bot can look it up


# --- engine 6 and docs-tests 9: warnings after a write never raise ---


@pytest.mark.parametrize("failure", [PermissionError("read-only"), TypeError("not JSON serializable")])
def test_audit_failure_after_a_write_never_raises_even_with_warnings_as_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    sdk = MockPublicSdkClient()
    g = _guard(sdk, live=True, tmp_path=tmp_path)

    def broken(**record: Any) -> None:
        raise failure

    monkeypatch.setattr(g, "_write_audit", broken)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        res = g.submit_native_order(*_equity("240.00"))
        rep = g.replace_native_order(res.order_id, *_equity("241.00"))
        cancel = g.cancel_order(rep.order_id)
    assert res.submitted and any("audit record" in w for w in res.warnings)
    assert rep.submitted and rep.replace_mode == "cancel_then_place"
    assert cancel.submitted and sdk.cancelled_order_ids == [res.order_id, rep.order_id]


def test_note_for_a_replacement_found_after_an_error_cannot_raise_either() -> None:
    sdk = _ReplacementFailsSdk(TimeoutError("read timed out"), creates=True)
    g = _guard(sdk, live=True)
    oid = g.submit_native_order(*_spread()).order_id
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        res = g.replace_native_order(oid, *_spread(short="714"))
    assert res.submitted and any("Public has order" in w for w in res.warnings)


# --- engine 7: the guard's errors survive pickling and process pools ---


class _Unpicklable(Exception):
    def __init__(self) -> None:
        super().__init__("socket state")
        self.lock = threading.Lock()


def _errors() -> list[Exception]:
    return [
        ReplaceIncompleteError("orig-1", "the cancel was not confirmed", ValueError("x"),
                               replacement_order_id="new-2"),
        GuardRejectedError("too many contracts", {"n": 30}),
        DryRunBlockedError({"order_value": "1"}),
        PlacementUncertainError("ord-3", TimeoutError("read timed out"), detail="looked twice"),
    ]


@pytest.mark.parametrize("error", _errors(), ids=lambda e: type(e).__name__)
def test_guard_errors_round_trip_through_pickle(error: Exception) -> None:
    back = pickle.loads(pickle.dumps(error))
    assert type(back) is type(error) and str(back) == str(error)
    for name, value in vars(error).items():
        got = getattr(back, name)
        if isinstance(value, BaseException):
            assert (type(got), str(got)) == (type(value), str(value)), name
        else:
            assert got == value, name


def test_an_unpicklable_cause_travels_as_its_repr() -> None:
    cause = _Unpicklable()
    for error in (
        ReplaceIncompleteError("orig-1", "stopped", cause, replacement_order_id="new-2"),
        PlacementUncertainError("ord-3", cause),
    ):
        back: Any = pickle.loads(pickle.dumps(error))
        assert back.cause == repr(cause)
    assert back.order_id == "ord-3"


def _raise_in_worker(index: int) -> None:
    raise _errors()[index]


def test_guard_errors_cross_a_process_pool() -> None:
    method = "fork" if "fork" in multiprocessing.get_all_start_methods() else "spawn"
    with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context(method)) as pool:
        for index, expected in enumerate(_errors()):
            with pytest.raises(type(expected)) as info:
                pool.submit(_raise_in_worker, index).result(timeout=60)
            assert str(info.value) == str(expected)


# --- engine 8: dry-run views report the session the way Public does ---


@pytest.mark.parametrize(
    ("sent", "reported"),
    [
        (None, OrderMarketSession.REGULAR),
        (EquityMarketSession.CORE, OrderMarketSession.REGULAR),
        (EquityMarketSession.EXTENDED, OrderMarketSession.REST_OF_DAY),
        (EquityMarketSession.TWENTY_FOUR_HOURS, OrderMarketSession.TWENTY_FOUR_HOURS),
    ],
)
def test_dry_run_equity_view_reports_the_session_like_public(
    sent: EquityMarketSession | None, reported: OrderMarketSession
) -> None:
    sdk = MockPublicSdkClient()
    order, pre = _equity("240.00", session=sent)
    dry = _guard(sdk, live=False)
    view = dry.get_order(dry.submit_native_order(order, pre).order_id)
    assert view.equity_market_session is reported
    if sent is not EquityMarketSession.TWENTY_FOUR_HOURS:  # the mock knows CORE/EXTENDED only
        live = _guard(sdk, live=True)
        real = live.get_order(live.submit_native_order(*_equity("240.00", session=sent)).order_id)
        assert real.equity_market_session == view.equity_market_session


def test_dry_run_option_view_reports_no_session() -> None:
    g = _guard(MockPublicSdkClient(), live=False)
    assert g.get_order(g.submit_native_order(*_single()).order_id).equity_market_session is None


def _enum_str(value: Any) -> str:
    return str(getattr(value, "value", value))


def _exit_leg(sdk: MockPublicSdkClient, *, open_close: Any, session: Any = "REGULAR") -> str:
    """A bracket's stop exit leg, read back with the open/close and session Public reports."""
    order, _ = _equity(None, side=OrderSide.SELL, order_type=OrderType.STOP, qty="10", stop="230.00")
    sdk.place_order(order)
    real = sdk.get_order(order.order_id)
    real.bracket_id = "22222222-2222-4222-8222-222222222222"
    real.open_close_indicator = open_close
    real.equity_market_session = session
    return order.order_id


def _exit_replacement(**kw: Any) -> Any:
    return _equity(None, side=OrderSide.SELL, order_type=OrderType.STOP, qty="10", stop="232.00", **kw)


@pytest.mark.parametrize("live", [False, True])
def test_bracket_exit_leg_session_check_knows_both_vocabularies(live: bool) -> None:
    sdk = MockPublicSdkClient()
    regular = _exit_leg(sdk, open_close=OpenCloseIndicator.CLOSE, session=OrderMarketSession.REGULAR)
    g = _guard(sdk, live=live)
    first = g.replace_native_order(regular, *_exit_replacement(session=EquityMarketSession.CORE))
    assert first.replace_mode == "atomic" and first.order_id != regular
    # The atomic replace ended the original REPLACED; the next re-price targets the new id.
    assert _enum_str(g.get_order(regular).status) == "REPLACED"
    with pytest.raises(GuardRejectedError, match="market session"):
        g.replace_native_order(
            first.order_id, *_exit_replacement(session=EquityMarketSession.TWENTY_FOUR_HOURS)
        )
    all_day = _exit_leg(sdk, open_close=OpenCloseIndicator.CLOSE, session="TWENTY_FOUR_HOURS")
    assert g.replace_native_order(
        all_day, *_exit_replacement(session=EquityMarketSession.TWENTY_FOUR_HOURS)
    ).replace_mode == "atomic"


# --- client 0: equity open/close as Public reports it ---


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize("reported", [OpenCloseIndicator.CLOSE, None], ids=["public-shape", "no-oc"])
@pytest.mark.parametrize("requested", [None, OpenCloseIndicator.CLOSE], ids=["req-none", "req-close"])
def test_bracket_exit_leg_price_change_matches_equity_open_close_like_public(
    live: bool, reported: Any, requested: Any
) -> None:
    sdk = MockPublicSdkClient()
    oid = _exit_leg(sdk, open_close=reported)
    g = _guard(sdk, live=live)
    new, pre = _exit_replacement(open_close=requested)
    res = g.replace_native_order(oid, new, pre)
    # Public's atomic replace gives the replacement a new id (the request's requestId).
    assert res.replace_mode == "atomic" and res.order_id == new.order_id != oid
    assert sdk.cancelled_order_ids == []
    assert _enum_str(g.get_order(oid).status) == "REPLACED"
    assert g.get_order(res.order_id).bracket_id == "22222222-2222-4222-8222-222222222222"


@pytest.mark.parametrize("live", [False, True])
def test_bracket_exit_leg_turned_into_a_short_sale_is_refused(live: bool) -> None:
    sdk = MockPublicSdkClient()
    oid = _exit_leg(sdk, open_close=OpenCloseIndicator.CLOSE)
    with pytest.raises(GuardRejectedError, match="symbol, side or open/close"):
        _guard(sdk, live=live).replace_native_order(
            oid, *_exit_replacement(open_close=OpenCloseIndicator.OPEN)
        )
    assert sdk.cancelled_order_ids == [] and sdk.replace_requests == []


@pytest.mark.parametrize("live", [False, True])
def test_path_a_exit_leg_replace_against_public_shaped_order_is_atomic(live: bool) -> None:
    from schwab.orders.common import OrderType as SchwabOrderType
    from schwab.orders.equities import equity_sell_market

    sdk = MockPublicSdkClient()
    oid = _exit_leg(sdk, open_close=OpenCloseIndicator.CLOSE)
    c = SchwabCompatClient(
        sdk, default_account_id=ACCT,
        guard_config=GuardConfig(live=live, zero_dte_cutoff_et=None, replace_cancel_timeout_s=0.0),
    )
    resp = c.replace_order(ACCT, oid, equity_sell_market("AAPL", 10).set_order_type(
        SchwabOrderType.STOP).set_stop_price("232.00"))
    assert c._last_guard_result.replace_mode == "atomic"
    new_id = Utils.extract_order_id(resp)
    assert new_id != oid and c._last_guard_result.order_id == new_id
    assert c.get_order(oid, ACCT).json()["status"] == "REPLACED"
    back = c.get_order(new_id, ACCT).json()
    back["stopPrice"] = 233.0
    resp2 = c.replace_order(ACCT, new_id, back)  # the read-back spec, re-priced
    assert c._last_guard_result.replace_mode == "atomic"
    newer_id = Utils.extract_order_id(resp2)
    assert newer_id not in (oid, new_id)
    assert c.get_order(new_id, ACCT).json()["status"] == "REPLACED"


# --- engine 9: dry-run cancel of an id Public does not have ---


def test_dry_run_cancel_of_an_unknown_id_warns_that_live_may_raise() -> None:
    g = _guard(MockPublicSdkClient(), live=False)
    res = g.cancel_order("33333333-3333-4333-8333-333333333333")
    assert res.dry_run and not res.submitted
    assert any("no order 33333333" in w and "NotFoundError" in w for w in res.warnings)


# --- engine 10: GuardConfig types ---


@pytest.mark.parametrize("value", ["false", "0", "1", 1, 0, None])
def test_guard_config_live_must_be_a_bool(value: Any) -> None:
    with pytest.raises(TypeError, match="live must be True or False"):
        GuardConfig(live=value)


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("require_preflight", "no", TypeError),
        ("max_orders_per_minute", "10", TypeError),
        ("max_orders_per_minute", True, TypeError),
        ("max_contracts_per_order", 2.5, TypeError),
        ("max_contracts_per_order", -1, ValueError),
        ("max_buying_power_requirement", 500.0, TypeError),
        ("max_buying_power_requirement", "500", TypeError),
        ("max_buying_power_requirement", Decimal("NaN"), ValueError),
        ("replace_cancel_timeout_s", "10", TypeError),
        ("replace_cancel_timeout_s", -1, ValueError),
        ("replace_cancel_timeout_s", float("nan"), ValueError),
    ],
)
def test_guard_config_checks_field_types(field: str, value: Any, error: type[Exception]) -> None:
    with pytest.raises(error, match=field):
        GuardConfig(**{field: value})


def test_guard_config_accepts_an_int_cap_and_timeout() -> None:
    cfg = GuardConfig(max_buying_power_requirement=500, replace_cancel_timeout_s=3)
    assert cfg.max_buying_power_requirement == Decimal("500")
    assert isinstance(cfg.max_buying_power_requirement, Decimal)
    assert cfg.replace_cancel_timeout_s == 3.0 and isinstance(cfg.replace_cancel_timeout_s, float)


def test_guard_trades_live_only_when_live_is_exactly_true() -> None:
    cfg = GuardConfig(zero_dte_cutoff_et=None)
    object.__setattr__(cfg, "live", "false")  # slipped past the type check somehow
    sdk = MockPublicSdkClient()
    res = ExecutionGuard(sdk, cfg).submit_native_order(*_equity("240.00"))
    assert res.dry_run and sdk.placed_orders == []


# --- client 6 and 7: dry-run listing order and naive clocks ---


def _ticking(start: dt.datetime) -> Callable[[], dt.datetime]:
    seconds: Iterator[int] = itertools.count()
    return lambda: start + dt.timedelta(seconds=next(seconds))


def test_dry_run_listing_sorts_a_cancelled_real_order_by_its_own_creation_time() -> None:
    from schwab.orders.equities import equity_buy_limit

    sdk = MockPublicSdkClient()
    real, _ = _equity("240.00")
    sdk.place_order(real)
    sdk.get_order(real.order_id).created_at = FIXED - dt.timedelta(days=10)
    c = SchwabCompatClient(
        sdk, default_account_id=ACCT,
        guard_config=GuardConfig(live=False, zero_dte_cutoff_et=None), clock=_ticking(FIXED),
    )
    new_id = Utils.extract_order_id(c.place_order(ACCT, equity_buy_limit("AAPL", 5, "239.00")))
    c.cancel_order(real.order_id, ACCT)

    assert c.guard.simulated_order_ids(ACCT) == [new_id, real.order_id]
    listed = c.get_orders_for_account(ACCT).json()
    assert [o["orderId"] for o in listed] == [new_id, real.order_id]
    assert [o["orderId"] for o in c.get_orders_for_account(ACCT, max_results=1).json()] == [new_id]


def test_non_utc_clock_and_real_orders_list_together() -> None:
    # Review 5 refuses a naive clock (tests/test_engine_review5.py); an aware clock in any
    # zone is stored as UTC and lists with real orders' times.
    from zoneinfo import ZoneInfo

    sdk = MockPublicSdkClient()
    real, _ = _single(limit="1.00")
    sdk.place_order(real)
    g = ExecutionGuard(
        sdk, GuardConfig(live=False, zero_dte_cutoff_et=None),
        clock=lambda: dt.datetime(2026, 12, 17, 10, 0, tzinfo=ZoneInfo("America/New_York")),
    )
    oid = g.submit_native_order(*_single(limit="1.20")).order_id
    res = g.replace_native_order(real.order_id, *_single(limit="1.05"))
    assert res.replace_mode == "atomic" and res.order_id != real.order_id

    # The dry-run shadow of the real order (now REPLACED) and its replacement, under the new
    # id, both list with the order placed under the non-UTC clock.
    assert set(g.simulated_order_ids()) == {oid, real.order_id, res.order_id}
    assert all(s.created_at.tzinfo is not None for s in g.simulated_orders.values())
    assert g.now() == dt.datetime(2026, 12, 17, 15, 0, tzinfo=UTC) and g.now().tzinfo is UTC


# --- docs-tests 8: the errors bots are told to catch import from the package ---


def test_errors_bots_must_handle_import_from_the_package_and_the_guard() -> None:
    import public_bot_migrate
    import public_bot_migrate.guard as guard_pkg
    from public_bot_migrate import PlacementUncertainError as RootPlacement
    from public_bot_migrate import ReplaceIncompleteError as RootReplace
    from public_bot_migrate.guard import PlacementUncertainError as GuardPlacement
    from public_bot_migrate.guard import ReplaceIncompleteError as GuardReplace

    assert RootReplace is GuardReplace is ReplaceIncompleteError
    assert RootPlacement is GuardPlacement is PlacementUncertainError
    for name in ("ReplaceIncompleteError", "PlacementUncertainError"):
        assert name in public_bot_migrate.__all__ and name in guard_pkg.__all__

