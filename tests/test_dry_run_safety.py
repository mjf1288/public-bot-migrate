"""Dry-run must never change anything at the broker, and must follow the same plan as live.
Live replace must never over-fill, revive a cancelled order, or drop a change of intent."""

import datetime as dt
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from public_api_sdk import OrderStatus
from public_api_sdk.exceptions import APIError
from schwab.client import Client as SchwabClient
from schwab.orders.equities import equity_buy_limit
from schwab.orders.options import (
    bull_put_vertical_open,
    option_buy_to_close_limit,
    option_buy_to_open_limit,
)

from public_bot_migrate.compat.client import SchwabCompatClient, Utils
from public_bot_migrate.compat.mock_sdk import MockPublicSdkClient
from public_bot_migrate.exceptions import DryRunBlockedError, GuardRejectedError, ReplaceIncompleteError
from public_bot_migrate.guard.config import GuardConfig
from public_bot_migrate.translate.orders import translate_schwab_order
from public_bot_migrate.translate.responses import order_to_schwab_order

ACCT = "ACC123456"
REAL_ID = "11111111-1111-4111-8111-111111111111"
CALL = "SPY   261217C00720000"


def _clock() -> dt.datetime:
    return dt.datetime(2026, 12, 17, 15, 0, tzinfo=dt.timezone.utc)


def _spread(credit: str = "0.25", short: str = "713", qty: int = 1) -> Any:
    return bull_put_vertical_open("SPY   261217P00710000", f"SPY   261217P00{short}000", qty, credit)


def _client(
    sdk: MockPublicSdkClient,
    *,
    live: bool,
    tmp_path: Path | None = None,
    clock: Any = _clock,
    account: str = ACCT,
    **cfg: Any,
) -> SchwabCompatClient:
    audit = tmp_path / "audit.jsonl" if tmp_path else None
    cfg.setdefault("replace_cancel_timeout_s", 0.0)
    cfg.setdefault("zero_dte_cutoff_et", None)
    return SchwabCompatClient(
        sdk,
        default_account_id=account,
        guard_config=GuardConfig(live=live, audit_log_path=audit, **cfg),
        clock=clock,
    )


def _audit(tmp_path: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in (tmp_path / "audit.jsonl").read_text().splitlines()]


def _seed_real_order(sdk: MockPublicSdkClient, spec: Any = None) -> None:
    """Put a real working order at the (mock) broker, as if placed before the bot started."""
    sdk.place_multileg_order(translate_schwab_order(spec or _spread(), order_id=REAL_ID).order_request)
    sdk.placed_orders.clear()


def _place(c: SchwabCompatClient, spec: Any) -> str:
    oid = Utils.extract_order_id(c.place_order(ACCT, spec))
    assert oid is not None
    return oid


# --- Dry-run: nothing reaches the broker ---


def test_dry_run_cancel_leaves_real_order_alone_but_reads_back_cancelled(tmp_path: Path) -> None:
    sdk = MockPublicSdkClient()
    _seed_real_order(sdk)
    c = _client(sdk, live=False, tmp_path=tmp_path)

    resp = c.cancel_order(REAL_ID, ACCT)

    assert resp.headers["X-Public-Dry-Run"] == "true"
    assert sdk.broker_write_count == 0
    assert sdk.get_order(REAL_ID).status == OrderStatus.NEW
    view = c.get_order(REAL_ID, ACCT).json()
    assert (view["status"], view["dryRun"]) == ("CANCELED", True)
    assert _audit(tmp_path)[-1]["action"] == "dry_run_cancel_blocked"


def test_dry_run_price_replace_of_real_order_gets_new_id_like_live(tmp_path: Path) -> None:
    """Public's atomic replace ends the original as REPLACED and creates the replacement under
    a new id (the request's requestId); dry-run must show the same, in the view only."""
    sdk = MockPublicSdkClient()
    _seed_real_order(sdk)
    c = _client(sdk, live=False, tmp_path=tmp_path)

    resp = c.replace_order(ACCT, REAL_ID, _spread(credit="0.20"))

    assert sdk.broker_write_count == 0
    assert sdk.get_order(REAL_ID).limit_price == Decimal("-0.25")
    assert sdk.get_order(REAL_ID).status == OrderStatus.NEW
    new_id = Utils.extract_order_id(resp)
    assert new_id and new_id != REAL_ID
    assert c._last_guard_result.order_id == new_id
    old = c.get_order(REAL_ID, ACCT).json()
    assert (old["status"], old["replacedBy"], old["dryRun"]) == ("REPLACED", new_id, True)
    view = c.get_order(new_id, ACCT).json()
    assert (view["status"], view["orderType"], view["price"], view["dryRun"]) == (
        "WORKING", "NET_CREDIT", 0.2, True
    )
    record = _audit(tmp_path)[-1]
    assert (record["action"], record["mode"]) == ("dry_run_replace_blocked", "atomic")
    assert record["replaces"] == REAL_ID


def test_dry_run_strike_change_of_real_order_cancels_it_in_the_view_only() -> None:
    sdk = MockPublicSdkClient()
    _seed_real_order(sdk)
    c = _client(sdk, live=False)

    new_id = Utils.extract_order_id(c.replace_order(ACCT, REAL_ID, _spread(short="714")))

    assert new_id and new_id != REAL_ID
    assert sdk.broker_write_count == 0
    old = c.get_order(REAL_ID, ACCT).json()
    assert (old["status"], old["replacedBy"]) == ("CANCELED", new_id)
    assert c.get_order(new_id, ACCT).json()["status"] == "WORKING"
    listed = [o["orderId"] for o in c.get_orders_for_account(ACCT).json()]
    assert sorted(listed) == sorted([REAL_ID, new_id])  # the real order shows once, as its view


def test_dry_run_order_lifecycle_matches_live_ids() -> None:
    sdk = MockPublicSdkClient()
    c = _client(sdk, live=False)

    oid = _place(c, _spread(qty=2))
    assert c.get_order(oid, ACCT).json()["status"] == "WORKING"

    # Price-only replace: Public's atomic replace, so a new id with the new price and the
    # original reads REPLACED.
    priced = Utils.extract_order_id(c.replace_order(ACCT, oid, _spread(credit="0.30", qty=2)))
    assert priced and priced != oid
    assert c.get_order(priced, ACCT).json()["price"] == 0.3
    assert c.get_order(oid, ACCT).json()["status"] == "REPLACED"

    # Strike change of the live order (the replacement): cancel-then-place, so another new id
    # and the one it replaced reads CANCELED.
    new_id = Utils.extract_order_id(c.replace_order(ACCT, priced, _spread(short="714", qty=2)))
    assert new_id and new_id not in (oid, priced)
    assert c.get_order(priced, ACCT).json()["status"] == "CANCELED"

    c.cancel_order(new_id, ACCT)
    assert c.get_order(new_id, ACCT).json()["status"] == "CANCELED"
    canceled = c.get_orders_for_account(ACCT, status=SchwabClient.Order.Status.CANCELED).json()
    assert sorted(o["orderId"] for o in canceled) == sorted([priced, new_id])
    replaced = c.get_orders_for_account(ACCT, status=SchwabClient.Order.Status.REPLACED).json()
    assert [o["orderId"] for o in replaced] == [oid]
    assert c.get_orders_for_account(ACCT, status="WORKING").json() == []
    assert sdk.broker_write_count == 0


def test_dry_run_replace_of_cancelled_order_is_rejected_like_live() -> None:
    sdk = MockPublicSdkClient()
    c = _client(sdk, live=False)
    oid = _place(c, _spread())
    c.cancel_order(oid, ACCT)
    with pytest.raises(GuardRejectedError, match="status is CANCELLED"):
        c.replace_order(ACCT, oid, _spread(credit="0.20"))


def test_dry_run_replace_of_unreadable_order_is_rejected() -> None:
    sdk = MockPublicSdkClient()
    c = _client(sdk, live=False)
    with pytest.raises(GuardRejectedError, match="Cannot read order"):
        c.replace_order(ACCT, REAL_ID, _spread())
    assert sdk.broker_write_count == 0


def test_simulated_book_is_shared_by_clients_on_the_same_sdk() -> None:
    sdk = MockPublicSdkClient()
    a, b = _client(sdk, live=False), _client(sdk, live=False)
    oid = _place(a, _spread())
    assert b.get_order(oid, ACCT).json()["status"] == "WORKING"
    b.cancel_order(oid, ACCT)
    assert a.get_order(oid, ACCT).json()["status"] == "CANCELED"
    assert sdk.broker_write_count == 0


def test_raise_on_dry_run_leaves_the_simulated_book_untouched() -> None:
    sdk = MockPublicSdkClient()
    c = _client(sdk, live=False)
    with pytest.raises(DryRunBlockedError):
        c.guard.submit_translated(translate_schwab_order(_spread()), raise_on_dry_run=True)
    assert c.guard.simulated_orders == {}


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize(
    "status",
    ["PENDING_RECALL", "PENDING_ACTIVATION", "AWAITING_STOP_CONDITION", "AWAITING_PARENT_ORDER",
     "QUEUED", "ACCEPTED", "NEW"],
)
def test_status_filter_public_never_reports_matches_nothing(live: bool, status: str) -> None:
    """A 'cancel every AWAITING_STOP_CONDITION order' loop must not get every working order."""
    sdk = MockPublicSdkClient()
    c = _client(sdk, live=live)
    _place(c, _spread())
    assert c.get_orders_for_account(ACCT, status=SchwabClient.Order.Status[status]).json() == []


def test_get_orders_for_account_returns_real_orders_from_a_list() -> None:
    sdk = MockPublicSdkClient()
    c = _client(sdk, live=True)
    oid = _place(c, _spread())
    assert isinstance(sdk.search_orders(), list)  # same shape as publicdotcom-py
    assert [o["orderId"] for o in c.get_orders_for_account(ACCT).json()] == [oid]


# --- Live replace ---


def test_live_price_only_replace_is_atomic_and_gets_the_new_order_id(tmp_path: Path) -> None:
    sdk = MockPublicSdkClient()
    c = _client(sdk, live=True, tmp_path=tmp_path)
    oid = _place(c, _spread())

    resp = c.replace_order(ACCT, oid, _spread(credit="0.20"))

    new_id = Utils.extract_order_id(resp)
    assert new_id and new_id != oid
    assert c._last_guard_result.order_id == new_id
    assert sdk.cancelled_order_ids == []
    assert (sdk.replace_requests[0].order_id, sdk.replace_requests[0].request_id) == (oid, new_id)
    assert sdk.replace_requests[0].limit_price == Decimal("-0.20")
    assert sdk.get_order(new_id).limit_price == Decimal("-0.20")
    assert sdk.get_order(oid).status == OrderStatus.REPLACED
    assert sdk.get_order(oid).limit_price == Decimal("-0.25")
    record = _audit(tmp_path)[-1]
    assert (record["action"], record["mode"], record["replaces"]) == ("live_replace_submitted", "atomic", oid)


def test_live_single_leg_option_price_replace_is_atomic() -> None:
    sdk = MockPublicSdkClient()
    c = _client(sdk, live=True)
    oid = _place(c, option_buy_to_open_limit(CALL, 1, "1.00"))
    c.replace_order(ACCT, oid, option_buy_to_open_limit(CALL, 1, "1.10"))
    assert c._last_guard_result.replace_mode == "atomic"


def test_live_replace_that_flips_open_to_close_is_not_atomic() -> None:
    sdk = MockPublicSdkClient()
    c = _client(sdk, live=True)
    oid = _place(c, option_buy_to_open_limit(CALL, 1, "1.00"))

    c.replace_order(ACCT, oid, option_buy_to_close_limit(CALL, 1, "1.10"))

    assert c._last_guard_result.replace_mode == "cancel_then_place"
    assert sdk.replace_requests == []
    assert sdk.cancelled_order_ids == [oid]
    assert str(sdk.placed_orders[-1].open_close_indicator.value) == "CLOSE"


@pytest.mark.parametrize("with_session", [True, False])
def test_live_equity_replace_always_cancels_then_places(with_session: bool) -> None:
    def spec(price: str) -> Any:
        built = equity_buy_limit("AAPL", 10, price).build()
        if not with_session:
            built.pop("session")  # nothing beyond price differs, so only the equity rule applies
        return built

    sdk = MockPublicSdkClient()
    c = _client(sdk, live=True)
    oid = _place(c, spec("240.00"))
    c.replace_order(ACCT, oid, spec("241.00"))
    assert c._last_guard_result.replace_mode == "cancel_then_place"
    assert sdk.replace_requests == []


def test_live_replace_with_new_strikes_cancels_then_places(tmp_path: Path) -> None:
    sdk = MockPublicSdkClient()
    c = _client(sdk, live=True, tmp_path=tmp_path)
    oid = _place(c, _spread())

    resp = c.replace_order(ACCT, oid, _spread(short="714"))

    assert sdk.cancelled_order_ids == [oid]
    assert len(sdk.placed_orders) == 2
    assert Utils.extract_order_id(resp) != oid
    actions = [r["action"] for r in _audit(tmp_path)]
    assert actions[-2:] == ["live_cancel_submitted", "live_replace_submitted"]


@pytest.mark.parametrize(
    ("status", "filled", "match"),
    [
        (OrderStatus.PARTIALLY_FILLED, Decimal("1"), "status is PARTIALLY_FILLED"),
        (OrderStatus.NEW, Decimal("1"), "already filled"),
        (OrderStatus.QUEUED_CANCELLED, Decimal("0"), "status is QUEUED_CANCELLED"),
        (OrderStatus.PENDING_CANCEL, Decimal("0"), "status is PENDING_CANCEL"),
        (OrderStatus.FILLED, Decimal("2"), "status is FILLED"),
    ],
)
def test_live_replace_refuses_before_any_write(status: OrderStatus, filled: Decimal, match: str) -> None:
    sdk = MockPublicSdkClient()
    c = _client(sdk, live=True)
    oid = _place(c, _spread(qty=2))
    sdk.get_order(oid).status = status
    sdk.get_order(oid).filled_quantity = filled

    for spec in (_spread(credit="0.20", qty=2), _spread(short="714", qty=2)):  # atomic and leg change
        with pytest.raises(GuardRejectedError, match=match):
            c.replace_order(ACCT, oid, spec)
    assert sdk.replace_requests == [] and sdk.cancelled_order_ids == [] and len(sdk.placed_orders) == 1


def test_live_replace_of_unreadable_order_is_rejected_without_writes() -> None:
    sdk = MockPublicSdkClient()
    c = _client(sdk, live=True)
    with pytest.raises(GuardRejectedError, match="last 30 days"):
        c.replace_order(ACCT, REAL_ID, _spread())
    assert sdk.broker_write_count == 0


class _CancelOutcomeSdk(MockPublicSdkClient):
    """Broker where the cancel request leads to a chosen status and fill."""

    outcome: OrderStatus | None = None  # None: cancel accepted but never confirmed
    fill: Decimal = Decimal("0")

    def cancel_order(self, order_id: str, account_id: str | None = None) -> None:
        self.cancelled_order_ids.append(order_id)
        order = self._orders_by_id[order_id]
        if self.outcome is not None:
            order.status = self.outcome
        order.filled_quantity = self.fill


@pytest.mark.parametrize(
    ("outcome", "fill", "match"),
    [
        (None, Decimal("0"), "not confirmed"),
        (OrderStatus.FILLED, Decimal("2"), "2 filled"),
        (OrderStatus.CANCELLED, Decimal("1"), "over-fill"),
        (OrderStatus.EXPIRED, Decimal("1"), "over-fill"),
        (OrderStatus.REJECTED, Decimal("1"), "over-fill"),
        (OrderStatus.PENDING_CANCEL, Decimal("1"), "over-fill"),
    ],
)
def test_live_leg_change_never_places_unless_original_died_unfilled(
    tmp_path: Path, outcome: OrderStatus | None, fill: Decimal, match: str
) -> None:
    sdk = _CancelOutcomeSdk()
    sdk.outcome, sdk.fill = outcome, fill
    c = _client(sdk, live=True, tmp_path=tmp_path)
    oid = _place(c, _spread(qty=2))

    with pytest.raises(ReplaceIncompleteError, match=match) as info:
        c.replace_order(ACCT, oid, _spread(short="714", qty=2))

    # Not GuardRejectedError: that always means nothing was sent, and here a cancel was.
    assert not isinstance(info.value, GuardRejectedError)
    assert info.value.original_order_id == oid
    assert len(sdk.placed_orders) == 1
    records = _audit(tmp_path)
    assert records[-2]["action"] == "live_cancel_submitted"
    assert (records[-1]["action"], records[-1]["order_id"]) == ("live_replace_incomplete", oid)


@pytest.mark.parametrize("outcome", [OrderStatus.EXPIRED, OrderStatus.REJECTED])
def test_live_leg_change_places_when_original_died_unfilled(outcome: OrderStatus) -> None:
    sdk = _CancelOutcomeSdk()
    sdk.outcome = outcome
    c = _client(sdk, live=True)
    oid = _place(c, _spread())
    c.replace_order(ACCT, oid, _spread(short="714"))
    assert len(sdk.placed_orders) == 2


class _PlaceFailsSdk(MockPublicSdkClient):
    """Broker whose next placement fails: refused outright, or accepted with no answer."""

    fail_next_place: bool = False
    accept_then_time_out: bool = False

    def place_multileg_order(self, request: Any, account_id: str | None = None) -> Any:
        if self.fail_next_place:
            self.fail_next_place = False
            if self.accept_then_time_out:
                super().place_multileg_order(request, account_id)
                raise TimeoutError("read timed out")
            raise APIError("You currently have orders pending for this contract", status_code=400)
        return super().place_multileg_order(request, account_id)


def test_live_replace_reports_when_original_cancelled_but_new_order_refused(tmp_path: Path) -> None:
    sdk = _PlaceFailsSdk()
    c = _client(sdk, live=True, tmp_path=tmp_path)
    oid = _place(c, _spread())
    sdk.fail_next_place = True

    with pytest.raises(ReplaceIncompleteError, match="No order is working in its place") as info:
        c.replace_order(ACCT, oid, _spread(short="714"))

    assert info.value.original_order_id == oid
    assert info.value.replacement_order_id is not None
    assert sdk.get_order(oid).status == OrderStatus.CANCELLED
    actions = [r["action"] for r in _audit(tmp_path)]
    assert actions[-2:] == ["live_cancel_submitted", "live_replace_place_failed"]


def test_live_replace_that_reached_public_despite_a_timeout_is_reported_as_placed(
    tmp_path: Path,
) -> None:
    sdk = _PlaceFailsSdk()
    sdk.accept_then_time_out = True
    c = _client(sdk, live=True, tmp_path=tmp_path)
    oid = _place(c, _spread())
    sdk.fail_next_place = True

    # A Path A bot gets a plain 201, so the note also reaches it as a RuntimeWarning.
    with pytest.warns(RuntimeWarning, match="Public has order"):
        resp = c.replace_order(ACCT, oid, _spread(short="714"))

    new_id = Utils.extract_order_id(resp)
    assert new_id != oid and sdk.get_order(new_id).status == OrderStatus.NEW
    assert any("TimeoutError" in w and "Public has order" in w for w in c._last_guard_result.warnings)
    assert _audit(tmp_path)[-1]["action"] == "live_replace_submitted"


class _PlaceLostSdk(MockPublicSdkClient):
    def place_multileg_order(self, request: Any, account_id: str | None = None) -> Any:
        if self.placed_orders:
            raise ConnectionError("connection reset")
        return super().place_multileg_order(request, account_id)


def test_live_replace_with_unknown_placement_outcome_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    import public_bot_migrate.guard.engine as engine

    monkeypatch.setattr(engine, "_READ_AFTER_PLACE_RETRY_S", 0.0)
    sdk = _PlaceLostSdk()
    c = _client(sdk, live=True)
    oid = _place(c, _spread())

    with pytest.raises(ReplaceIncompleteError, match="may or may not have reached Public") as info:
        c.replace_order(ACCT, oid, _spread(short="714"))
    assert "No order is working" not in str(info.value)
    assert info.value.replacement_order_id in str(info.value)


def test_live_cancel_reaches_broker() -> None:
    sdk = MockPublicSdkClient()
    c = _client(sdk, live=True)
    oid = _place(c, _spread())
    assert c.cancel_order(oid, ACCT).headers["X-Public-Dry-Run"] == "false"
    assert sdk.cancelled_order_ids == [oid]


# --- Readback & audit ---


def test_multileg_order_reads_back_like_schwab() -> None:
    sdk = MockPublicSdkClient()
    t = translate_schwab_order(_spread(qty=3))
    sdk.place_multileg_order(t.order_request)
    out = order_to_schwab_order(sdk.get_order(t.order_id))
    assert (out["orderType"], out["price"]) == ("NET_CREDIT", 0.25)
    assert [leg["quantity"] for leg in out["orderLegCollection"]] == [3.0, 3.0]
    assert {leg["instruction"] for leg in out["orderLegCollection"]} == {"BUY_TO_OPEN", "SELL_TO_OPEN"}
    assert out["remainingQuantity"] == 3.0


def test_guard_rejection_audit_carries_order_id(tmp_path: Path) -> None:
    sdk = MockPublicSdkClient()
    c = _client(sdk, live=True, tmp_path=tmp_path, max_contracts_per_order=1)
    with pytest.raises(GuardRejectedError):
        c.place_order(ACCT, _spread())
    record = _audit(tmp_path)[-1]
    assert record["action"] == "guard_rejected"
    assert record["order_id"]
    assert record["underlyings"] == ["SPY"]
    assert record["contracts"] == 2


def test_read_back_then_replace_keeps_gtc_and_stop_terms() -> None:
    from schwab.orders.common import Duration, OrderType
    from schwab.orders.equities import equity_sell_market

    from public_bot_migrate.translate.schwab import parse_schwab_order

    sdk = MockPublicSdkClient()
    c = _client(sdk, live=False)
    gtc = option_buy_to_open_limit(CALL, 1, "1.00").set_duration(Duration.GOOD_TILL_CANCEL)
    with pytest.warns(UserWarning):
        oid = _place(c, gtc)
    back = c.get_order(oid, ACCT).json()
    assert back["duration"] == "GOOD_TILL_CANCEL" and back["cancelTime"]
    expiry = dt.datetime.fromisoformat(back["cancelTime"])
    assert (parse_schwab_order(back).duration.value, parse_schwab_order(back).good_till) == (
        "GTD", expiry
    )

    stop = equity_sell_market("AAPL", 10).set_order_type(OrderType.STOP).set_stop_price("230.00")
    sid = _place(c, stop)
    back = c.get_order(sid, ACCT).json()
    assert (back["orderType"], back["stopPrice"], back["session"]) == ("STOP", 230.0, "NORMAL")
    assert parse_schwab_order(back).stop_price == Decimal("230.0")


@pytest.mark.parametrize("live", [False, True])
def test_read_back_gtd_order_keeps_its_expiry_through_a_price_replace(live: bool) -> None:
    """A 2-day GTD order read back and re-priced stays a 2-day order (not now + 60 days)."""
    from public_api_sdk import (
        InstrumentType,
        OrderExpirationRequest,
        OrderInstrument,
        OrderRequest,
        OrderSide,
        OrderType,
        TimeInForce,
    )

    # Two days ahead of the wall clock: the builder refuses a past expiry.
    expiry = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2)).replace(microsecond=0)
    sdk = MockPublicSdkClient()
    seeded = sdk.place_order(
        OrderRequest(
            order_id=REAL_ID,
            instrument=OrderInstrument(symbol="SPY261217C00720000", type=InstrumentType.OPTION),
            order_side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            expiration=OrderExpirationRequest(time_in_force=TimeInForce.GTD, expiration_time=expiry),
            quantity=1,
            limit_price=Decimal("1.00"),
            open_close_indicator="OPEN",
        )
    )
    c = _client(sdk, live=live)
    back = c.get_order(seeded.order_id, ACCT).json()
    back["price"] = 1.05
    c.replace_order(ACCT, seeded.order_id, back)

    if live:
        assert sdk.replace_requests[-1].expiration.expiration_time == expiry
    view = c.guard.get_order(seeded.order_id, account_id=ACCT)
    assert view.expiration.expiration_time == expiry
    assert c._last_guard_result.replace_mode == "atomic"
