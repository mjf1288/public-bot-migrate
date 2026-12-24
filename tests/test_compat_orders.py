"""The schwab-py shim's order reads: listing, filters, readback round trips, 404s."""

import datetime as dt
import time
import warnings
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import httpx
import pytest
from public_api_sdk import OrderStatus
from public_api_sdk.exceptions import NotFoundError
from schwab.client import Client as SchwabClient
from schwab.orders.common import Duration, OrderType, Session
from schwab.orders.equities import equity_buy_limit, equity_sell_market
from schwab.orders.options import bull_put_vertical_open, option_buy_to_open_limit

from public_bot_migrate.compat.client import Client, SchwabCompatClient, Utils
from public_bot_migrate.compat.mock_sdk import MockPublicSdkClient
from public_bot_migrate.exceptions import UnsupportedOrderError
from public_bot_migrate.guard.config import GuardConfig
from public_bot_migrate.intent import Duration as IntentDuration
from public_bot_migrate.translate.public import build_public_order
from public_bot_migrate.translate.schwab import parse_schwab_order

ACCT = "ACC123456"
CALL = "SPY   261217C00720000"


def _client(sdk: MockPublicSdkClient, *, live: bool, account: str = ACCT) -> SchwabCompatClient:
    return SchwabCompatClient(
        sdk, default_account_id=account, guard_config=GuardConfig(live=live, zero_dte_cutoff_et=None)
    )


def _spread(credit: str = "0.25") -> Any:
    return bull_put_vertical_open("SPY   261217P00710000", "SPY   261217P00713000", 1, credit)


def _place(c: SchwabCompatClient, spec: Any) -> str:
    oid = Utils.extract_order_id(c.place_order(ACCT, spec))
    assert oid
    return oid


def _ids(resp: Any) -> list[str]:
    return [o["orderId"] for o in resp.json()]


# --- Date window ---


@pytest.fixture
def new_york_tz(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Run under a non-UTC local zone, so a naive time or date read as local time shows."""
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_default_window_is_60_days_not_30(new_york_tz: None) -> None:
    sdk = MockPublicSdkClient()
    c = _client(sdk, live=True)
    now = dt.datetime.now(dt.timezone.utc)
    inside, outside = _place(c, _spread()), _place(c, _spread())
    sdk.get_order(inside).created_at = now - dt.timedelta(days=45)
    sdk.get_order(outside).created_at = now - dt.timedelta(days=61)
    assert _ids(c.get_orders_for_account(ACCT)) == [inside]


def test_naive_window_is_utc_and_a_date_is_midnight_utc(new_york_tz: None) -> None:
    sdk = MockPublicSdkClient()
    c = _client(sdk, live=True)
    day = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=10)).date()
    midnight = dt.datetime(day.year, day.month, day.day, tzinfo=dt.timezone.utc)
    early, late_before = _place(c, _spread()), _place(c, _spread())
    sdk.get_order(early).created_at = midnight + dt.timedelta(hours=2)  # 21:00 the day before in NY
    sdk.get_order(late_before).created_at = midnight - dt.timedelta(hours=1)

    by_date = c.get_orders_for_account(ACCT, from_entered_datetime=day, to_entered_datetime=day
                                       + dt.timedelta(days=1))
    assert _ids(by_date) == [early]
    created = midnight + dt.timedelta(hours=2)
    naive = c.get_orders_for_account(
        ACCT,
        from_entered_datetime=(created - dt.timedelta(hours=1)).replace(tzinfo=None),
        to_entered_datetime=(created + dt.timedelta(hours=1)).replace(tzinfo=None),
    )
    assert _ids(naive) == [early]


def test_window_uses_the_guard_clock_like_dry_run_orders() -> None:
    sdk = MockPublicSdkClient()
    then = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=90)
    c = SchwabCompatClient(
        sdk,
        default_account_id=ACCT,
        guard_config=GuardConfig(live=False, zero_dte_cutoff_et=None),
        clock=lambda: then,
    )
    mine = _place(c, _spread())
    assert _ids(c.get_orders_for_account(ACCT)) == [mine]
    recent = c.get_orders_for_account(ACCT, from_entered_datetime=then - dt.timedelta(minutes=15))
    assert _ids(recent) == [mine]


def test_date_window_is_passed_through_and_defaults_to_60_days() -> None:
    sdk = MockPublicSdkClient()
    c = _client(sdk, live=True)
    now = dt.datetime.now(dt.timezone.utc)
    old, recent, ancient = (_place(c, _spread()) for _ in range(3))
    sdk.get_order(old).created_at = now - dt.timedelta(days=5)
    sdk.get_order(ancient).created_at = now - dt.timedelta(days=90)

    today = c.get_orders_for_account(ACCT, from_entered_datetime=now - dt.timedelta(hours=1))
    assert _ids(today) == [recent]
    assert sorted(_ids(c.get_orders_for_account(ACCT))) == sorted([old, recent])
    naive_window = c.get_orders_for_account(
        ACCT,
        from_entered_datetime=(now - dt.timedelta(days=6)).replace(tzinfo=None),
        to_entered_datetime=(now - dt.timedelta(days=4)).replace(tzinfo=None),
    )
    assert _ids(naive_window) == [old]


def test_unknown_keyword_is_an_error_not_silently_ignored() -> None:
    c = _client(MockPublicSdkClient(), live=True)
    with pytest.raises(TypeError):
        c.get_orders_for_account(ACCT, from_entered_time=dt.datetime.now())  # type: ignore[call-arg]


# --- Status filters agree with readback ---


def test_working_filter_includes_partly_filled_and_pending_cancel_includes_queued() -> None:
    sdk = MockPublicSdkClient()
    c = _client(sdk, live=True)
    new, partial, queued, done = (_place(c, _spread()) for _ in range(4))
    sdk.get_order(partial).status = OrderStatus.PARTIALLY_FILLED
    sdk.get_order(queued).status = OrderStatus.QUEUED_CANCELLED
    sdk.get_order(done).status = OrderStatus.FILLED

    working = c.get_orders_for_account(ACCT, status=SchwabClient.Order.Status.WORKING)
    assert sorted(_ids(working)) == sorted([new, partial])
    assert all(c.get_order(oid, ACCT).json()["status"] == "WORKING" for oid in (new, partial))
    assert _ids(c.get_orders_for_account(ACCT, status="PENDING_CANCEL")) == [queued]
    assert _ids(c.get_orders_for_account(ACCT, status=Client.Order.Status.FILLED)) == [done]


def test_unknown_public_status_reads_back_unknown_not_working() -> None:
    sdk = MockPublicSdkClient()
    c = _client(sdk, live=True)
    oid = _place(c, _spread())
    sdk.get_order(oid).status = OrderStatus.UNKNOWN
    assert c.get_order(oid, ACCT).json()["status"] == "UNKNOWN"
    assert c.get_orders_for_account(ACCT, status="WORKING").json() == []


@pytest.mark.parametrize("live", [False, True])
def test_unknown_status_filter_lists_orders_that_read_back_unknown(live: bool) -> None:
    sdk = MockPublicSdkClient()
    unknown, working = _place(_client(sdk, live=True), _spread()), _place(
        _client(sdk, live=True), _spread()
    )
    sdk.get_order(unknown).status = OrderStatus.UNKNOWN
    c = _client(sdk, live=live)
    assert _ids(c.get_orders_for_account(ACCT, status=Client.Order.Status.UNKNOWN)) == [unknown]
    assert _ids(c.get_orders_for_account(ACCT, status="WORKING")) == [working]


def test_merged_status_searches_are_sorted_newest_first() -> None:
    sdk = MockPublicSdkClient()
    c = _client(sdk, live=True)
    now = dt.datetime.now(dt.timezone.utc)
    old_new, fresh_partial = _place(c, _spread()), _place(c, _spread())
    sdk.get_order(old_new).created_at = now - dt.timedelta(hours=2)
    sdk.get_order(fresh_partial).created_at = now - dt.timedelta(minutes=1)
    sdk.get_order(fresh_partial).status = OrderStatus.PARTIALLY_FILLED
    working = c.get_orders_for_account(ACCT, status="WORKING")
    assert _ids(working) == [fresh_partial, old_new]
    assert _ids(c.get_orders_for_account(ACCT, status="WORKING", max_results=1)) == [fresh_partial]
    assert all(o["enteredTime"].endswith("+0000") for o in working.json())


def test_max_results_zero_means_no_limit_and_negative_is_an_error() -> None:
    sdk = MockPublicSdkClient()
    c = _client(sdk, live=True)
    placed = {_place(c, _spread()) for _ in range(3)}
    assert set(_ids(c.get_orders_for_account(ACCT, max_results=0))) == placed
    with pytest.raises(ValueError, match="max_results"):
        c.get_orders_for_account(ACCT, max_results=-1)


def test_shim_status_enum_has_every_schwab_status() -> None:
    assert {s.name for s in Client.Order.Status} == {s.name for s in SchwabClient.Order.Status}


# --- Dry-run listing ---


def test_dry_run_orders_come_first_so_max_results_keeps_them() -> None:
    sdk = MockPublicSdkClient()
    real = _client(sdk, live=True)
    for _ in range(3):
        _place(real, _spread())
    c = _client(sdk, live=False)
    mine = _place(c, _spread())
    assert _ids(c.get_orders_for_account(ACCT, max_results=1)) == [mine]


def test_dry_run_orders_belong_to_their_account() -> None:
    sdk = MockPublicSdkClient()
    a = _client(sdk, live=False, account="ACCT_A")
    b = _client(sdk, live=False, account="ACCT_B")
    oid = Utils.extract_order_id(a.place_order("ACCT_A", _spread()))
    assert oid not in _ids(b.get_orders_for_account("ACCT_B"))
    assert b.get_order(oid, "ACCT_B").status_code == 404
    b.cancel_order(oid, "ACCT_B")
    assert a.get_order(oid, "ACCT_A").json()["status"] == "WORKING"


# --- 404s ---


class _SlowIndexSdk(MockPublicSdkClient):
    """Public indexes new orders asynchronously: get_order 404s briefly after placement."""

    misses: int = 2

    def get_order(self, order_id: str, account_id: str | None = None) -> Any:
        if self.misses > 0:
            self.misses -= 1
            raise NotFoundError("not indexed yet", status_code=404)
        return super().get_order(order_id, account_id)


def test_get_order_right_after_live_placement_retries_the_brief_404() -> None:
    sdk = _SlowIndexSdk()
    c = _client(sdk, live=True)
    oid = _place(c, _spread())
    resp = c.get_order(oid, ACCT)
    assert (resp.status_code, resp.json()["status"]) == (200, "WORKING")


def test_404_raises_httpx_status_error_like_schwab_py() -> None:
    c = _client(MockPublicSdkClient(), live=True)
    resp = c.get_order("00000000-0000-4000-8000-000000000000", ACCT)
    try:
        resp.raise_for_status()
    except httpx.HTTPStatusError as exc:  # the handler a schwab-py bot already has
        assert exc.response.status_code == 404
        assert "not found" in exc.response.json()["error"]
        assert isinstance(exc, RuntimeError)
    else:
        pytest.fail("raise_for_status did not raise")


def test_get_order_of_unknown_id_is_a_404_response_like_schwab_py() -> None:
    resp = _client(MockPublicSdkClient(), live=True).get_order("nope", ACCT)
    assert resp.status_code == 404 and not resp.is_success


# --- Readback round trips ---


@pytest.mark.parametrize("live", [False, True])
def test_extended_session_order_reads_back_and_replaces_as_extended(live: bool) -> None:
    sdk = MockPublicSdkClient()
    c = _client(sdk, live=live)
    oid = _place(c, equity_buy_limit("AAPL", 10, "240.00").set_session(Session.SEAMLESS))
    back = c.get_order(oid, ACCT).json()
    assert back["session"] == "SEAMLESS"
    assert parse_schwab_order(back).session is not None
    assert parse_schwab_order(back).session.value == "EXTENDED"  # type: ignore[union-attr]


@pytest.mark.parametrize("live", [False, True])
def test_option_symbols_read_back_in_schwab_format(live: bool) -> None:
    c = _client(MockPublicSdkClient(), live=live)
    oid = _place(c, option_buy_to_open_limit(CALL, 1, "1.00"))
    assert c.get_order(oid, ACCT).json()["orderLegCollection"][0]["instrument"]["symbol"] == CALL
    sid = _place(c, _spread())
    legs = c.get_order(sid, ACCT).json()["orderLegCollection"]
    assert {leg["instrument"]["symbol"] for leg in legs} == {
        "SPY   261217P00710000", "SPY   261217P00713000"
    }


@pytest.mark.parametrize("live", [False, True])
def test_read_back_order_round_trips_to_the_same_public_terms(live: bool) -> None:
    sdk = MockPublicSdkClient()
    c = _client(sdk, live=live)
    # The GTC order is built 10 days ago, so its expiry (then + 60 days) differs from what a
    # GTC built today would get. Only an expiry carried through the read-back matches it.
    then = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=10)
    later = then + dt.timedelta(days=200)  # outlives the 60 days
    call = f"SPY   {later:%y%m%d}C00720000"
    for spec in (
        _spread(),
        option_buy_to_open_limit(call, 2, "1.00").set_duration(Duration.GOOD_TILL_CANCEL),
        equity_sell_market("AAPL", 10).set_order_type(OrderType.STOP).set_stop_price("230.00"),
    ):
        first = parse_schwab_order(spec)
        is_gtc = first.duration is IntentDuration.GTC
        with pytest.warns(UserWarning) if is_gtc else _nullcontext():
            sent = build_public_order(first, now_utc=then)
        oid = c.guard.submit_translated(sent, account_id=ACCT, raise_on_dry_run=False).order_id
        back = c.get_order(oid, ACCT).json()
        again = parse_schwab_order(back)
        assert (again.price_type, again.limit_price, again.stop_price) == (
            first.price_type, first.limit_price, first.stop_price
        )
        original = sent.order_request.expiration
        if is_gtc:
            # A GTC order reads back with its cancelTime: it parses as GTD at that time.
            assert original.expiration_time is not None
            assert dt.datetime.fromisoformat(back["cancelTime"]) == original.expiration_time
            assert (again.duration, again.good_till) == (
                IntentDuration.GTD, original.expiration_time
            )
        with warnings.catch_warnings():
            warnings.simplefilter("error")  # no fresh GTC -> GTD mapping on the way back
            rebuilt = build_public_order(again)
        assert rebuilt.order_request.expiration == original
        assert [(leg.side, leg.quantity, leg.position_effect) for leg in again.legs] == [
            (leg.side, leg.quantity, leg.position_effect) for leg in first.legs
        ]


class _nullcontext:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: object) -> None:
        return None


# --- Input validation ---


@pytest.mark.parametrize("price", ["nan", "inf", "-inf"])
def test_non_finite_prices_are_unsupported_not_raw_errors(price: str) -> None:
    spec = option_buy_to_open_limit(CALL, 1, "1.00").build()
    spec["price"] = price
    with pytest.raises(UnsupportedOrderError, match="finite"):
        parse_schwab_order(spec)


@pytest.mark.parametrize(
    ("field", "value", "build"),
    [
        ("price", "1e30", lambda: option_buy_to_open_limit(CALL, 1, "1.00")),
        ("price", 1e26, lambda: option_buy_to_open_limit(CALL, 1, "1.00")),
        ("price", "1e27", _spread),
        ("stopPrice", "1e30",
         lambda: equity_sell_market("AAPL", 10).set_order_type(OrderType.STOP).set_stop_price("1")),
    ],
)
def test_huge_prices_are_unsupported_and_nothing_is_sent(field: str, value: Any, build: Any) -> None:
    spec = build().build()
    spec[field] = value
    for live in (False, True):
        sdk = MockPublicSdkClient()
        with pytest.raises(UnsupportedOrderError, match="too large"):
            _client(sdk, live=live).place_order(ACCT, spec)
        assert sdk.broker_write_count == 0


def test_malformed_option_symbol_date_is_unsupported() -> None:
    spec = option_buy_to_open_limit(CALL, 1, "1.00").build()
    spec["orderLegCollection"][0]["instrument"]["symbol"] = "SPY   261340C00720000"
    with pytest.raises(UnsupportedOrderError, match="invalid date"):
        parse_schwab_order(spec)


@pytest.mark.parametrize(
    ("side", "stop", "sent"),
    [("SELL", "230.004", Decimal("230.01")), ("BUY", "230.009", Decimal("230.00"))],
)
def test_stop_price_is_sent_in_cents_toward_earlier_trigger(side: str, stop: str, sent: Decimal) -> None:
    from public_bot_migrate.translate.orders import translate_schwab_order

    spec = {
        "orderType": "STOP",
        "stopPrice": stop,
        "duration": "DAY",
        "session": "NORMAL",
        "orderLegCollection": [
            {"instruction": side, "quantity": 10, "instrument": {"symbol": "AAPL", "assetType": "EQUITY"}}
        ],
    }
    assert translate_schwab_order(spec).order_request.stop_price == sent
    spec["stopPrice"] = "0.004" if side == "BUY" else "0"
    with pytest.raises(UnsupportedOrderError, match="Stop price"):
        translate_schwab_order(spec)
