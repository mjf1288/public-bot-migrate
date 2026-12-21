"""Atomic cancel-and-replace: new ids, unclear answers, and never two working orders."""

import uuid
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
        super().__init__()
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


@pytest.mark.parametrize("live", [False, True])
def test_original_that_still_reads_new_after_a_replace_is_not_replaced_twice(live: bool) -> None:
    sdk = _Sdk()
    g, oid = _placed(sdk, live=live)
    first = g.replace_native_order(oid, *_order("1.10")).order_id
    if live:
        sdk._orders_by_id[oid].status = OrderStatus.NEW  # Public's replace is asynchronous
    sent = len(sdk.replace_requests)
    with pytest.raises(GuardRejectedError, match=f"already replaced by order {first}"):
        _guard(sdk, live=live).replace_native_order(oid, *_order("1.20"))
    assert (len(sdk.replace_requests), sdk.cancelled_order_ids) == (sent, [])
    assert g.replace_native_order(first, *_order("1.20")).submitted is live


def test_answer_naming_another_order_reports_the_earlier_replacement() -> None:
    sdk = _Sdk()
    g, oid = _placed(sdk)
    sdk.answer = "99999999-9999-4999-8999-999999999999"
    new = _order("1.10")
    sdk.hidden.add(new[0].order_id)
    with pytest.raises(ReplaceIncompleteError, match="already replaced by") as err:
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
