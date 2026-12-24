"""staging/check_replace_behaviour.py, run offline against a fake that acts like staging."""

import datetime as dt
import importlib.util
import uuid
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from public_api_sdk import InstrumentType, OrderSide, OrderStatus, OrderType
from public_api_sdk.exceptions import NotFoundError, ServerError
from public_api_sdk.exceptions import ValidationError as ApiValidationError

from public_bot_migrate.compat.mock_sdk import MockPublicSdkClient

_PATH = Path(__file__).resolve().parent.parent / "staging" / "check_replace_behaviour.py"
_SPEC = importlib.util.spec_from_file_location("check_replace_behaviour", _PATH)
assert _SPEC and _SPEC.loader
script = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(script)


class _Staging(MockPublicSdkClient):
    """Fills market orders, creates exits, and refuses to move one of two exits."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.shares = Decimal(5)  # held before the run: must still be there afterwards
        self.fills = True
        self.exits_show = True

    def get_quotes(self, instruments: Any, account_id: str | None = None) -> Any:
        return [SimpleNamespace(last=Decimal("12.34"), bid=None, ask=None) for _ in instruments]

    def _expiry(self) -> dt.date:
        return dt.datetime.now(ZoneInfo("America/New_York")).date()

    def get_option_expirations(self, request: Any, account_id: str | None = None) -> Any:
        return SimpleNamespace(expirations=[str(self._expiry() + dt.timedelta(days=d)) for d in (0, 3, 30)])

    def get_option_chain(self, request: Any, account_id: str | None = None) -> Any:
        day = dt.date.fromisoformat(request.expiration_date).strftime("%y%m%d")
        return SimpleNamespace(calls=[SimpleNamespace(
            instrument=SimpleNamespace(symbol=f"SPY{day}C{k * 1000:08d}"),
            bid=Decimal(20 - k), ask=Decimal(20 - k) + Decimal("0.05"),
        ) for k in range(10, 18)])

    def get_portfolio(self, account_id: str | None = None) -> Any:
        return SimpleNamespace(orders=list(self._orders_by_id.values()), positions=[
            SimpleNamespace(instrument=SimpleNamespace(symbol="F"), quantity=self.shares)])

    def place_order(self, order_request: Any, account_id: str | None = None) -> Any:
        resp = super().place_order(order_request, account_id)
        order = self._orders_by_id[resp.order_id]
        if order_request.order_type != OrderType.MARKET or not self.fills:
            return resp
        order.status, order.filled_quantity = OrderStatus.FILLED, order.quantity
        self.shares += order.quantity if order_request.order_side == OrderSide.BUY else -order.quantity
        exits = [(OrderType.LIMIT, "limit_price", order_request.take_profit),
                 (OrderType.STOP, "stop_price", order_request.stop_loss)]
        exits = [e for e in exits if e[2]] if self.exits_show else []
        for kind, field, leg in exits:
            oid = str(uuid.uuid4())
            self._orders_by_id[oid] = SimpleNamespace(**{
                **vars(order), "order_id": oid, "type": kind, "side": OrderSide.SELL,
                "status": OrderStatus.NEW, "filled_quantity": Decimal(0), "limit_price": None,
                "stop_price": None, field: getattr(leg, field)})
        return resp

    def cancel_and_replace_order(self, request: Any, account_id: str | None = None) -> Any:
        bracket = self._orders_by_id[request.order_id].bracket_id
        siblings = [o for o in self._orders_by_id.values()
                    if bracket and o.bracket_id == bracket and o.status == OrderStatus.NEW]
        if len(siblings) > 1:
            raise ApiValidationError("active pending order", 400, {"code": 101})
        return super().cancel_and_replace_order(request, account_id)


def _run(sdk: Any, *names: str) -> Any:
    run = script.Run(sdk, equity="F", underlying="SPY", timeout=0.0, pause=0.0)
    run.run(list(names) or list(script.CHECKS))
    return run


def _open(sdk: Any) -> list[Any]:
    return [o for o in sdk._orders_by_id.values() if script.text(o.status) not in script.DONE]


def test_every_check_gets_an_answer_and_leaves_nothing_behind(capsys: Any) -> None:
    sdk = _Staging()
    run = _run(sdk)
    assert run.report(), capsys.readouterr().out
    assert run.leftovers == [] and _open(sdk) == [] and sdk.shares == 5
    assert run.answers["ratio"]["leg ratios"] == [1, 2]
    assert run.answers["option"]["second replace of the same order works"] is True
    assert run.answers["equity"]["request id exists as an order"] is False


def test_a_new_order_under_the_request_id_is_reported_and_cancelled(capsys: Any) -> None:
    sdk = _Staging(replace_creates_order=True)
    run = _run(sdk, "equity")
    assert run.answers["equity"]["request id exists as an order"] is True
    assert run.answers["equity"]["second replace of the same order works"] is True
    assert not run.report() and "CHANGED (was True)" in capsys.readouterr().out
    assert _open(sdk) == []


@pytest.mark.parametrize("name", ["equity", "spread", "oto", "bracket"])
@pytest.mark.parametrize("exc", [RuntimeError("lost"), KeyboardInterrupt()])
def test_an_error_midway_still_cleans_up(name: str, exc: BaseException) -> None:
    sdk = _Staging()

    def fail(*_: Any, **__: Any) -> Any:
        raise exc

    sdk.cancel_and_replace_order = fail  # type: ignore[method-assign]
    if isinstance(exc, KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            _run(sdk, name)
    else:
        assert _run(sdk, name).leftovers == []
    assert _open(sdk) == [] and sdk.shares == 5


def test_entry_that_does_not_fill_is_cancelled_and_nothing_is_sold() -> None:
    sdk = _Staging()
    sdk.fills = False
    run = _run(sdk, "bracket")
    assert _open(sdk) == [] and sdk.shares == 5 and len(sdk.placed_orders) == 1
    assert any("did not fill" in n for n in run.notes)


def test_what_cannot_be_undone_is_listed_and_stops_the_run() -> None:
    sdk = _Staging()
    sdk.cancel_order = lambda *a, **k: None  # type: ignore[method-assign]
    run = _run(sdk, "equity", "option")
    assert "still open" in run.leftovers[0] and "option" not in run.answers


def test_a_position_that_does_not_show_the_share_is_reported() -> None:
    sdk = _Staging()
    run = script.Run(sdk, equity="F", underlying="SPY", timeout=0.0, pause=0.0)
    run.held = lambda: Decimal(5)
    run.run(["oto"])
    assert "position changed by 0, expected 1" in run.leftovers[0]


@pytest.mark.parametrize("name", ["equity", "option", "spread", "ratio", "same-day"])
@pytest.mark.parametrize("filled, status", [(1, "FILLED"), (1, "CANCELLED")])
def test_a_resting_order_that_filled_is_listed(name: str, filled: int, status: str) -> None:
    sdk = _Staging()
    read = sdk.get_order

    def surprise(order_id: str, account_id: str | None = None) -> Any:
        order = read(order_id, account_id)
        order.status, order.filled_quantity = OrderStatus(status), Decimal(filled)
        return order

    sdk.get_order = surprise  # type: ignore[method-assign]
    [line] = _run(sdk, name).leftovers
    assert "filled 1 but was meant to rest" in line


@pytest.mark.parametrize("name", ["equity", "spread", "oto"])
def test_an_order_whose_answer_was_lost_is_found_and_undone(name: str) -> None:
    sdk = _Staging()
    hidden = {"reads": 2}
    read, place, place_legs = sdk.get_order, sdk.place_order, sdk.place_multileg_order

    def lose(send: Any) -> Any:
        def sent(request: Any, account_id: str | None = None) -> Any:
            send(request, account_id)
            if request.order_id == sdk.placed_orders[0].order_id:
                raise TimeoutError("read timed out")
            return SimpleNamespace(order_id=request.order_id)
        return sent

    def late(order_id: str, account_id: str | None = None) -> Any:
        if hidden["reads"]:
            hidden["reads"] -= 1
            raise NotFoundError("not yet", 404, {})
        return read(order_id, account_id)

    sdk.place_order, sdk.place_multileg_order = lose(place), lose(place_legs)  # type: ignore[method-assign]
    sdk.get_order = late  # type: ignore[method-assign]
    run = script.Run(sdk, equity="F", underlying="SPY", timeout=0.5, pause=0.0)
    run.run([name])
    assert run.leftovers == [] and _open(sdk) == [] and sdk.shares == 5


def test_an_order_that_never_shows_is_listed() -> None:
    sdk = _Staging()

    def lost(*_: Any, **__: Any) -> Any:
        raise TimeoutError("read timed out")

    sdk.place_order = lost  # type: ignore[method-assign]
    assert "never became visible" in _run(sdk, "equity").leftovers[0]


def test_nothing_is_sold_while_an_exit_may_be_open() -> None:
    sdk = _Staging()
    sdk.exits_show = False
    assert "only 0 of 2 exits" in _run(sdk, "bracket").leftovers[0]
    assert sdk.shares == 6
    sdk = _Staging()
    sdk.cancel_order = lambda *a, **k: None  # type: ignore[method-assign]
    assert any("1 F bought by this run may still be held" in x for x in _run(sdk, "oto").leftovers)
    assert sdk.shares == 6


@pytest.mark.parametrize("name", ["equity", "bracket"])
def test_an_outage_is_not_taken_for_a_refusal(name: str) -> None:
    sdk = _Staging()

    def down(*_: Any, **__: Any) -> Any:
        raise ServerError("unavailable", 503, {})

    sdk.cancel_and_replace_order = down  # type: ignore[method-assign]
    run = _run(sdk, name)
    assert not run.report() and not any("accepted" in q or "refused" in q for q in run.answers[name])
    assert run.leftovers == [] and _open(sdk) == []


def test_refused_quantity_change_is_told_apart_from_a_refused_second_replace() -> None:
    sdk = _Staging()
    real = sdk.cancel_and_replace_order

    def no_quantity(request: Any, account_id: str | None = None) -> Any:
        if request.quantity != 1:
            raise ApiValidationError("quantity", 400, {"code": 7})
        return real(request, account_id)

    sdk.cancel_and_replace_order = no_quantity  # type: ignore[method-assign]
    got = _run(sdk, "option").answers["option"]
    assert got["second replace of the same order works"] and not got["quantity can be changed"]


def test_the_account_id_is_removed_from_error_texts() -> None:
    sdk = _Staging()

    def fail(*_: Any, **__: Any) -> Any:
        raise ConnectionError("Max retries exceeded with url: /trading/ACC9/quotes")

    sdk.get_quotes = fail  # type: ignore[method-assign]
    run = script.Run(sdk, equity="F", underlying="SPY", timeout=0.0, pause=0.0, account="ACC9")
    run.run(["equity"])
    assert "Max retries" in str(run.notes) and "ACC9" not in str(run.notes)


def test_open_orders_on_the_stock_skip_the_check() -> None:
    sdk = _Staging()
    sdk.place_order(script._buy("F", InstrumentType.EQUITY, limit_price=Decimal("1.00")))
    run = _run(sdk, "oto")
    assert any("already has open orders" in n for n in run.notes) and len(sdk.placed_orders) == 1


@pytest.mark.parametrize("url", ["", "https://api.public.com", "http://staging.example.com",
                                 "https://api.public.com/staging"])
def test_only_a_staging_host_is_accepted(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in (("API_SECRET_KEY", "k"), ("BASE_URL", url), ("ACCOUNT_ID", "A")):
        monkeypatch.setenv(f"STAGING_{name}", value)
    with pytest.raises(SystemExit, match="STAGING_BASE_URL"):
        script.main(["--allow-orders"])


def test_without_allow_orders_it_only_prints_the_plan(capsys: Any) -> None:
    assert script.main([]) == 0
    assert "Nothing was sent" in capsys.readouterr().out


def test_record_leaves_out_headers_and_the_account_id() -> None:
    hooks: dict[str, list[Any]] = {"response": []}
    raw: list[dict[str, Any]] = []
    client = SimpleNamespace(api_client=SimpleNamespace(session=SimpleNamespace(hooks=hooks)))
    script.record_orders(client, "ACC9", raw)
    sent = SimpleNamespace(url="https://staging.example.com/trading/ACC9/order", method="PUT",
                           body=b'{"a": "ACC9"}', headers={"Authorization": "Bearer secret"})
    hooks["response"][0](SimpleNamespace(request=sent, status_code=200, text='{"accountNumber": "ACC9"}'))
    assert len(raw) == 1 and "ACC9" not in str(raw) and "secret" not in str(raw)
