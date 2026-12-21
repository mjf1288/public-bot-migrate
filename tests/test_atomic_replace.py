"""Atomic cancel-and-replace: which id is working, unclear answers, never two working orders.

On Public's staging the order keeps its id. Public's API spec says the replacement is a new
order under ``requestId``. The guard has to be right in both cases, so both are tested:
``_Kept`` acts like staging, ``_Sdk`` like the spec."""

import uuid
import warnings
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from public_api_sdk import (
    InstrumentType,
    OpenCloseIndicator,
    OrderExpirationRequest,
    OrderInstrument,
    OrderRequest,
    OrderSide,
    OrderStatus,
    OrderType,
    PreflightRequest,
    TimeInForce,
)
from public_api_sdk.exceptions import NotFoundError, ServerError
from public_api_sdk.exceptions import ValidationError as ApiValidationError

from public_bot_migrate.compat.mock_sdk import MockPublicSdkClient
from public_bot_migrate.exceptions import GuardRejectedError, ReplaceIncompleteError
from public_bot_migrate.guard.config import GuardConfig
from public_bot_migrate.guard.engine import ExecutionGuard, _ReplaceRegistry


def _guard(sdk: Any, *, live: bool = True) -> ExecutionGuard:
    cfg = GuardConfig(live=live, zero_dte_cutoff_et=None, replace_cancel_timeout_s=0.0)
    return ExecutionGuard(sdk, cfg, sleeper=lambda _s: None)


def _order(
    limit: str = "1.00", order_id: str | None = None, symbol: str = "SPY261217C00720000"
) -> tuple[OrderRequest, PreflightRequest]:
    common: dict[str, Any] = {
        "instrument": OrderInstrument(symbol=symbol, type=InstrumentType.OPTION),
        "order_side": OrderSide.BUY,
        "order_type": OrderType.LIMIT,
        "expiration": OrderExpirationRequest(time_in_force=TimeInForce.DAY),
        "quantity": Decimal("1"),
        "limit_price": Decimal(limit),
        "open_close_indicator": OpenCloseIndicator.OPEN,
    }
    return OrderRequest(order_id=order_id or str(uuid.uuid4()), **common), PreflightRequest(**common)


class _Sdk(MockPublicSdkClient):
    """``fail`` is raised by cancel_and_replace_order, after applying it when ``applied``.
    ``hidden`` ids answer 404; ``answer`` overrides the response's order_id."""

    fail: Exception | None = None
    applied = False
    answer: str | None = None

    def __init__(self) -> None:
        super().__init__(replace_creates_order=True)
        self.hidden: set[str] = set()
        self.unreadable: set[str] = set()

    def cancel_and_replace_order(self, request: Any, account_id: str | None = None) -> Any:
        if self.fail is not None and not self.applied:
            self.replace_requests.append(request)
            raise self.fail
        resp = super().cancel_and_replace_order(request, account_id)
        if self.fail is not None:
            raise self.fail
        return SimpleNamespace(order_id=self.answer) if self.answer else resp

    def get_order(self, order_id: str, account_id: str | None = None) -> Any:
        if order_id in self.unreadable:
            raise ServerError("unavailable", status_code=503)
        if order_id in self.hidden:
            raise NotFoundError("not found", status_code=404)
        return super().get_order(order_id, account_id)


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("public_bot_migrate.guard.engine._READ_AFTER_PLACE_RETRY_S", 0.0)


def _placed(sdk: Any, **kw: Any) -> tuple[ExecutionGuard, str]:
    g = _guard(sdk, **kw)
    return g, g.submit_native_order(*_order()).order_id


def _working(sdk: MockPublicSdkClient) -> list[str]:
    return [i for i, o in sdk._orders_by_id.items() if o.status == OrderStatus.NEW]


UNCLEAR = [ServerError("Bad Gateway", status_code=502), TimeoutError("read timed out")]


@pytest.mark.parametrize("live", [False, True])
def test_atomic_replacement_may_not_reuse_the_original_or_an_existing_id(live: bool) -> None:
    sdk = _Sdk()
    g, oid = _placed(sdk, live=live)
    other = g.submit_native_order(*_order()).order_id
    for reused in (oid, other):
        with pytest.raises(GuardRejectedError, match="reuses order_id"):
            g.replace_native_order(oid, *_order("1.10", reused))
    assert sdk.replace_requests == []


@pytest.mark.parametrize("exc", UNCLEAR)
def test_unclear_answer_with_nothing_at_public_never_leads_to_two_orders(exc: Exception) -> None:
    sdk = _Sdk()
    g, oid = _placed(sdk)
    lost = _order("1.10")
    sdk.fail = exc
    with pytest.raises(ReplaceIncompleteError, match="no clear answer") as err:
        g.replace_native_order(oid, *lost)
    assert err.value.replacement_order_id == lost[0].order_id
    sdk.fail = None

    # Submitting the lost replacement as a new order would leave both working: refused.
    # Another guard on the same client refuses it too.
    placed = len(sdk.placed_orders)
    for guard in (g, _guard(sdk)):
        with pytest.raises(GuardRejectedError, match="could leave both working"):
            guard.submit_native_order(*lost)
    assert len(sdk.placed_orders) == placed

    # The advice that works: replace the original again under a fresh id.
    again = g.replace_native_order(oid, *_order("1.10"))
    assert again.order_id not in (oid, lost[0].order_id)
    assert _working(sdk) == [again.order_id]


@pytest.mark.parametrize("exc", [*UNCLEAR, ApiValidationError("bad", 400, {})])
def test_error_after_the_replace_went_through_is_reported_as_done(exc: Exception) -> None:
    # The 400 is what a retry inside the SDK can get when its first attempt was accepted.
    sdk = _Sdk()
    g, oid = _placed(sdk)
    sdk.fail, sdk.applied = exc, True
    new = _order("1.10")
    with pytest.warns(RuntimeWarning, match="but Public has the replacement"):
        res = g.replace_native_order(oid, *new)
    assert (res.submitted, res.order_id) == (True, new[0].order_id)
    assert any("Public has the replacement" in w for w in res.warnings)
    assert _working(sdk) == [res.order_id]


def test_definite_refusal_is_reraised_and_the_original_can_be_replaced_later() -> None:
    sdk = _Sdk()
    g, oid = _placed(sdk)
    sdk.fail = ApiValidationError("bad price", 400, {})
    new = _order("1.10")
    with pytest.raises(ApiValidationError, match="bad price"):
        g.replace_native_order(oid, *new)
    sdk.fail = None
    # Nothing is unresolved: the same id may still be used.
    assert g.replace_native_order(oid, *new).order_id == new[0].order_id


def test_refusal_while_the_original_reads_replaced_is_not_reported_as_a_refusal() -> None:
    sdk = _Sdk()
    g, oid = _placed(sdk)
    sdk.fail, sdk.applied = ApiValidationError("already replaced", 400, {}), True
    new = _order("1.10")
    sdk.hidden.add(new[0].order_id)  # the replacement is not visible yet
    with pytest.raises(ReplaceIncompleteError, match="no clear answer"):
        g.replace_native_order(oid, *new)


def test_refusal_that_cannot_be_checked_is_not_reported_as_a_refusal() -> None:
    sdk = _Sdk()
    g, oid = _placed(sdk)
    sdk.fail = ApiValidationError("bad", 400, {})

    def fail_reads(request: Any, account_id: str | None = None) -> Any:
        sdk.unreadable.add(oid)
        raise ApiValidationError("bad", 400, {})

    sdk.cancel_and_replace_order = fail_reads  # type: ignore[method-assign]
    with pytest.raises(ReplaceIncompleteError):
        g.replace_native_order(oid, *_order("1.10"))


def test_original_that_still_reads_new_after_a_replace_is_not_replaced_twice() -> None:
    sdk = _Sdk()
    g, oid = _placed(sdk)
    first = g.replace_native_order(oid, *_order("1.10")).order_id
    sdk._orders_by_id[oid].status = OrderStatus.NEW  # Public's replace is asynchronous
    sent = len(sdk.replace_requests)
    with pytest.raises(GuardRejectedError, match=f"already replaced by order {first}"):
        _guard(sdk).replace_native_order(oid, *_order("1.20"))
    assert (len(sdk.replace_requests), sdk.cancelled_order_ids) == (sent, [])
    assert g.replace_native_order(first, *_order("1.20")).submitted


def test_answer_naming_another_order_reports_the_earlier_replacement() -> None:
    sdk = _Sdk()
    g, oid = _placed(sdk)
    sdk.answer = "99999999-9999-4999-8999-999999999999"
    new = _order("1.10")
    sdk.hidden.add(new[0].order_id)
    with pytest.raises(ReplaceIncompleteError, match="which is neither order") as err:
        g.replace_native_order(oid, *new)
    assert err.value.replacement_order_id == sdk.answer


def test_accepted_replacement_not_visible_yet_is_returned_with_a_warning() -> None:
    sdk = _Sdk()
    g, oid = _placed(sdk)
    new = _order("1.10")
    sdk.hidden.add(new[0].order_id)
    with pytest.warns(RuntimeWarning, match="is not confirmed"):
        res = g.replace_native_order(oid, *new)
    assert res.submitted and res.order_id == new[0].order_id and res.warnings


def test_accepted_replacement_that_public_then_rejects_is_not_reported_as_done() -> None:
    sdk = _Sdk()
    g, oid = _placed(sdk)
    real = sdk.get_order

    def rejected(order_id: str, account_id: str | None = None) -> Any:
        order = real(order_id, account_id)
        if getattr(order, "replaces", None):
            order.status = OrderStatus.REJECTED
        return order

    sdk.get_order = rejected  # type: ignore[method-assign]
    with pytest.raises(ReplaceIncompleteError, match="REJECTED"):
        g.replace_native_order(oid, *_order("1.10"))


def test_replacement_of_an_order_submitted_again_warns_no_new_order() -> None:
    sdk = _Sdk()
    g, oid = _placed(sdk)
    new = _order("1.10")
    g.replace_native_order(oid, *new)
    with pytest.warns(RuntimeWarning, match="already used"):
        g.submit_native_order(*new)


def test_two_replaces_in_progress_cannot_share_a_replacement_id() -> None:
    reg = _ReplaceRegistry()
    assert reg.begin((True, "A", "one"), "new") is None
    assert reg.begin((True, "A", "two"), "new") == ("id_in_flight", "one")
    assert reg.begin((False, "A", "two"), "new") is None  # dry-run is separate
    reg.end((True, "A", "one"))
    assert reg.begin((True, "A", "two"), "new") is None


def test_mock_replacement_starts_unfilled() -> None:
    sdk = _Sdk()
    g, oid = _placed(sdk)
    order = sdk._orders_by_id[oid]
    order.status, order.filled_quantity = OrderStatus.PARTIALLY_FILLED, Decimal("1")
    new_id = str(uuid.uuid4())
    sdk.cancel_and_replace_order(SimpleNamespace(
        order_id=oid, request_id=new_id, order_type=OrderType.LIMIT, quantity=Decimal("2"),
        limit_price=Decimal("1.10"), stop_price=None, expiration=None,
    ))
    assert sdk.get_order(new_id).filled_quantity == Decimal("0")


def test_failed_read_before_a_replace_is_not_blamed_on_indexing() -> None:
    sdk = _Sdk()
    g, oid = _placed(sdk)
    sdk.unreadable.add(oid)
    with pytest.raises(GuardRejectedError, match="The read failed") as err:
        g.replace_native_order(oid, *_order("1.10"))
    assert "indexed" not in str(err.value) and sdk.replace_requests == []


# --- The order keeps its id, as on Public's staging ---


class _Kept(_Sdk):
    """``stale`` reads show the order as it was before the replace that many times."""

    stale = 0

    def __init__(self) -> None:
        super().__init__()
        self.replace_creates_order = False
        self._before: Any = None

    def cancel_and_replace_order(self, request: Any, account_id: str | None = None) -> Any:
        self._before = SimpleNamespace(**vars(self._orders_by_id[request.order_id]))
        return super().cancel_and_replace_order(request, account_id)

    def get_order(self, order_id: str, account_id: str | None = None) -> Any:
        order = super().get_order(order_id, account_id)
        if self._before is not None and self.stale > 0 and order_id == self._before.order_id:
            self.stale -= 1
            return self._before
        return order


@pytest.mark.parametrize("live", [False, True])
def test_price_walk_follows_the_id_that_public_kept(live: bool) -> None:
    sdk = _Kept()
    g, oid = _placed(sdk, live=live)
    tracked = oid
    for price in ("1.05", "1.10", "1.15"):
        res = g.replace_native_order(tracked, *_order(price))
        assert (res.order_id, res.submitted, res.warnings) == (oid, live, ())
        tracked = res.order_id
        assert g.get_order(tracked).limit_price == Decimal(price)
    g.cancel_order(tracked)
    assert g.get_order(tracked).status == OrderStatus.CANCELLED
    assert sdk.broker_write_count == (5 if live else 0) and _working(sdk) == []


def test_replace_of_a_real_order_in_dry_run_leaves_it_alone_and_keeps_its_id() -> None:
    sdk = _Kept()
    _, oid = _placed(sdk)
    dry = _guard(sdk, live=False)
    assert dry.replace_native_order(oid, *_order("1.10")).order_id == oid
    assert dry.get_order(oid).limit_price == Decimal("1.10")
    assert sdk.get_order(oid).limit_price == Decimal("1.00") and sdk.replace_requests == []


def test_replace_that_shows_a_moment_later_is_waited_for(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("public_bot_migrate.guard.engine._READ_AFTER_PLACE_RETRY_S", 5.0)
    sdk = _Kept()
    g, oid = _placed(sdk)
    sdk.stale = 4  # the first read is the guard's check before the replace
    res = g.replace_native_order(oid, *_order("1.10"))
    assert (res.order_id, res.warnings, sdk.stale) == (oid, (), 0)


@pytest.mark.parametrize("problem", ["old terms", "unreadable"])
def test_accepted_replace_that_does_not_show_is_returned_with_a_warning(problem: str) -> None:
    sdk = _Kept()
    g, oid = _placed(sdk)
    real = sdk.cancel_and_replace_order

    def accept(request: Any, account_id: str | None = None) -> Any:
        resp = real(request, account_id)
        if problem == "unreadable":
            sdk.unreadable.add(oid)
        else:
            sdk.stale = 99
        return resp

    sdk.cancel_and_replace_order = accept  # type: ignore[method-assign]
    with pytest.warns(RuntimeWarning, match="change is not confirmed"):
        res = g.replace_native_order(oid, *_order("1.10"))
    assert (res.submitted, res.order_id) == (True, oid) and res.warnings


@pytest.mark.parametrize("exc", [*UNCLEAR, ApiValidationError("bad", 400, {})])
def test_error_after_the_order_took_its_new_terms_is_reported_as_done(exc: Exception) -> None:
    sdk = _Kept()
    g, oid = _placed(sdk)
    sdk.fail, sdk.applied = exc, True
    with pytest.warns(RuntimeWarning, match="on its new terms"):
        res = g.replace_native_order(oid, *_order("1.10"))
    assert (res.submitted, res.order_id) == (True, oid)


@pytest.mark.parametrize("exc", UNCLEAR)
def test_lost_replace_can_be_sent_again_but_never_as_a_new_order(exc: Exception) -> None:
    sdk = _Kept()
    g, oid = _placed(sdk)
    lost = _order("1.10")
    sdk.fail = exc
    with pytest.raises(ReplaceIncompleteError, match="no clear answer"):
        g.replace_native_order(oid, *lost)
    sdk.fail = None
    with pytest.raises(GuardRejectedError, match="could leave both working"):
        g.submit_native_order(*lost)
    assert g.replace_native_order(oid, *_order("1.10")).order_id == oid
    assert _working(sdk) == [oid] and sdk.get_order(oid).limit_price == Decimal("1.10")


def test_refusal_leaves_the_order_as_it_was_and_replaceable() -> None:
    # Staging refuses to move one exit of a bracket that has two (400, code 101 or 157).
    sdk = _Kept()
    g, oid = _placed(sdk)
    sdk.fail = ApiValidationError("You have an active pending order", 400, {"code": 101})
    with pytest.raises(ApiValidationError, match="active pending order"):
        g.replace_native_order(oid, *_order("1.10"))
    sdk.fail = None
    assert g.replace_native_order(oid, *_order("1.20")).order_id == oid


@pytest.mark.parametrize("live", [False, True])
def test_applied_replacement_cannot_be_submitted_or_used_again(live: bool) -> None:
    sdk = _Kept()
    g, oid = _placed(sdk, live=live)
    new = _order("1.10")
    g.replace_native_order(oid, *new)
    for guard in (g, _guard(sdk, live=live)):
        with pytest.raises(GuardRejectedError, match="would place a second order"):
            guard.submit_native_order(*new)
        with pytest.raises(GuardRejectedError, match="Give the replacement a new order_id"):
            guard.replace_native_order(oid, *new)
    assert _working(sdk) == ([oid] if live else [])


@pytest.mark.parametrize("status", [OrderStatus.CANCELLED, OrderStatus.REJECTED])
def test_order_that_died_after_the_replace_is_not_reported_as_done(status: Any) -> None:
    sdk = _Kept()
    g, oid = _placed(sdk)
    real = sdk.cancel_and_replace_order

    def die(request: Any, account_id: str | None = None) -> Any:
        resp = real(request, account_id)
        sdk._orders_by_id[oid].status = status
        return resp

    sdk.cancel_and_replace_order = die  # type: ignore[method-assign]
    with pytest.raises(ReplaceIncompleteError, match=status.value) as err:
        g.replace_native_order(oid, *_order("1.10"))
    assert err.value.replacement_order_id == oid


def test_original_id_in_the_answer_but_replaced_status_leads_to_the_new_order() -> None:
    sdk = _Sdk()  # makes a new order, but answers with the original's id
    g, oid = _placed(sdk)
    sdk.answer = oid
    new = _order("1.10")
    assert g.replace_native_order(oid, *new).order_id == new[0].order_id


def test_mock_refuses_a_request_id_reused_with_other_terms() -> None:
    sdk = MockPublicSdkClient()
    _, oid = _placed(sdk)
    rid = str(uuid.uuid4())

    def send(price: str) -> Any:
        return sdk.cancel_and_replace_order(SimpleNamespace(
            order_id=oid, request_id=rid, order_type=OrderType.LIMIT, quantity=Decimal("1"),
            limit_price=Decimal(price), stop_price=None, expiration=None,
        ))

    assert send("1.10").order_id == send("1.10").order_id == oid
    with pytest.raises(ApiValidationError, match="already in use"):
        send("1.20")
    assert sdk.get_order(oid).limit_price == Decimal("1.10")


# --- Found in review: ways to end up with two working orders, or a wrong answer ---


def test_warnings_as_errors_do_not_hide_an_applied_replace() -> None:
    sdk = _Kept()
    g, oid = _placed(sdk)
    new = _order("1.10")
    sdk.fail, sdk.applied = UNCLEAR[0], True
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        res = g.replace_native_order(oid, *new)
    assert (res.submitted, res.order_id) == (True, oid) and "on its new terms" in res.warnings[0]
    with pytest.raises(GuardRejectedError, match="second order"):
        g.submit_native_order(*new)


def test_replacement_id_cannot_be_submitted_while_its_replace_is_in_progress() -> None:
    sdk = _Kept()
    g, oid = _placed(sdk)
    new, real = _order("1.10"), sdk.cancel_and_replace_order

    def submit_midway(request: Any, account_id: str | None = None) -> Any:
        with pytest.raises(GuardRejectedError, match="still in progress"):
            _guard(sdk).submit_native_order(*new)
        return real(request, account_id)

    sdk.cancel_and_replace_order = submit_midway  # type: ignore[method-assign]
    assert g.replace_native_order(oid, *new).order_id == oid
    assert _working(sdk) == [oid]


def test_replace_cannot_use_an_id_that_is_being_placed_right_now() -> None:
    sdk = _Kept()
    g, oid = _placed(sdk)
    new, real = _order("1.10"), sdk.place_order

    def replace_midway(request: Any, account_id: str | None = None) -> Any:
        with pytest.raises(GuardRejectedError, match="being placed as a new order"):
            _guard(sdk).replace_native_order(oid, *new)
        return real(request, account_id)

    sdk.place_order = replace_midway  # type: ignore[method-assign]
    assert g.submit_native_order(*new).order_id == new[0].order_id
    assert sdk.replace_requests == []


@pytest.mark.parametrize("exc", [ApiValidationError("late", 400, {}), UNCLEAR[0]])
def test_error_is_checked_again_until_the_new_terms_show(
    exc: Exception, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("public_bot_migrate.guard.engine._READ_AFTER_PLACE_RETRY_S", 5.0)
    sdk = _Kept()
    g, oid = _placed(sdk)
    sdk.fail, sdk.applied, sdk.stale = exc, True, 3
    with pytest.warns(RuntimeWarning, match="on its new terms"):
        assert g.replace_native_order(oid, *_order("1.10")).order_id == oid


def test_order_that_filled_on_its_old_terms_is_not_reported_as_replaced() -> None:
    sdk = _Kept()
    g, oid = _placed(sdk)

    def fill_first(request: Any, account_id: str | None = None) -> Any:
        order = sdk._orders_by_id[oid]
        order.status, order.filled_quantity = OrderStatus.FILLED, order.quantity
        return SimpleNamespace(order_id=oid)

    sdk.cancel_and_replace_order = fill_first  # type: ignore[method-assign]
    with pytest.raises(ReplaceIncompleteError, match="filled on its old terms"):
        g.replace_native_order(oid, *_order("1.10"))


@pytest.mark.parametrize("stop", ["interrupt", "other id"])
def test_whatever_stops_a_sent_replace_its_id_is_not_placed_as_a_new_order(stop: str) -> None:
    sdk = _Kept()
    g, oid = _placed(sdk)
    new = _order("1.10")
    if stop == "interrupt":
        def interrupted(*_: Any, **__: Any) -> Any:
            raise KeyboardInterrupt

        sdk.cancel_and_replace_order = interrupted  # type: ignore[method-assign]
    else:
        sdk.answer = str(uuid.uuid4())
    with pytest.raises((KeyboardInterrupt, ReplaceIncompleteError)):
        g.replace_native_order(oid, *new)
    with pytest.raises(GuardRejectedError, match="could leave both working"):
        g.submit_native_order(*new)
    assert _working(sdk) == [oid]


def test_refused_replacement_can_still_be_placed_as_a_new_order() -> None:
    sdk = _Kept()
    g, oid = _placed(sdk)
    new = _order("1.10")
    sdk.fail = ApiValidationError("bad tick", 400, {})
    with pytest.raises(ApiValidationError):
        g.replace_native_order(oid, *new)
    g.cancel_order(oid)
    assert g.submit_native_order(*new).order_id == new[0].order_id


def test_new_order_is_found_when_the_answer_names_an_original_that_still_reads_new() -> None:
    sdk = _Sdk()
    g, oid = _placed(sdk)
    new, real = _order("1.10"), sdk.cancel_and_replace_order

    def slow_status(request: Any, account_id: str | None = None) -> Any:
        real(request, account_id)
        sdk._orders_by_id[oid].status = OrderStatus.PENDING_REPLACE
        return SimpleNamespace(order_id=oid)

    sdk.cancel_and_replace_order = slow_status  # type: ignore[method-assign]
    with pytest.warns(RuntimeWarning, match="Both may be working"):
        assert g.replace_native_order(oid, *new).order_id == new[0].order_id


@pytest.mark.parametrize("status", [OrderStatus.FILLED, OrderStatus.CANCELLED])
def test_refusal_for_an_order_that_is_already_final_is_reported_at_once(
    status: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("public_bot_migrate.guard.engine._READ_AFTER_PLACE_RETRY_S", 5.0)
    sdk = _Kept()
    g, oid = _placed(sdk)

    def too_late(*_: Any, **__: Any) -> Any:
        sdk._orders_by_id[oid].status = status
        raise ApiValidationError("too late", 400, {})

    sdk.cancel_and_replace_order = too_late  # type: ignore[method-assign]
    g._sleep = lambda _: pytest.fail("waited")
    with pytest.raises(ApiValidationError, match="too late"):
        g.replace_native_order(oid, *_order("1.10"))


def test_partial_fill_before_a_new_order_took_over_is_reported() -> None:
    sdk = _Sdk()
    g, oid = _placed(sdk)
    real = sdk.cancel_and_replace_order

    def fill_some(request: Any, account_id: str | None = None) -> Any:
        resp = real(request, account_id)
        sdk._orders_by_id[oid].filled_quantity = Decimal("0.5")
        return resp

    sdk.cancel_and_replace_order = fill_some  # type: ignore[method-assign]
    with pytest.warns(RuntimeWarning, match="filled 0.5 before it was replaced"):
        assert g.replace_native_order(oid, *_order("1.10")).warnings


@pytest.mark.parametrize("real_order", [True, False])
def test_dry_run_cancel_during_a_replace_wins(real_order: bool) -> None:
    sdk = _Kept()
    g, oid = _placed(sdk, live=real_order)
    dry, new = _guard(sdk, live=False), _order("1.10")
    read = sdk.get_order

    def cancel_midway(order_id: str, account_id: str | None = None) -> Any:
        if order_id == new[0].order_id:
            sdk.get_order = read  # type: ignore[method-assign]
            dry.cancel_order(oid)
        return read(order_id, account_id)

    sdk.get_order = cancel_midway  # type: ignore[method-assign]
    with pytest.raises(GuardRejectedError, match="was cancelled while"):
        dry.replace_native_order(oid, *new)
    assert dry.get_order(oid).status == OrderStatus.CANCELLED


def test_dry_run_replace_keeps_what_a_replace_cannot_change() -> None:
    sdk = _Kept()
    _, oid = _placed(sdk)
    sdk._orders_by_id[oid].equity_market_session = "REGULAR"
    dry = _guard(sdk, live=False)
    assert dry.get_order(oid).replaced_at is None
    for price in ("1.10", "1.15"):
        dry.replace_native_order(oid, *_order(price))
        view = dry.get_order(oid)
        assert (view.limit_price, view.equity_market_session) == (Decimal(price), "REGULAR")
        assert view.replaced_at is not None


def test_order_read_before_a_replace_on_the_mock_keeps_its_old_price() -> None:
    sdk = _Kept()
    g, oid = _placed(sdk)
    before = g.get_order(oid)
    g.replace_native_order(oid, *_order("1.10"))
    assert before.limit_price == Decimal("1.00")
