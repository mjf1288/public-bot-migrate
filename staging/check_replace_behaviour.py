"""Check on Public's STAGING how a replaced order behaves. It places small test orders.

    export STAGING_API_SECRET_KEY=... STAGING_BASE_URL=https://... STAGING_ACCOUNT_ID=...
    python staging/check_replace_behaviour.py                  # prints the plan, sends nothing
    python staging/check_replace_behaviour.py --allow-orders   # runs it (regular market hours)

docs/staging-test-plan.md says what each check answers and what the kit does with the answer.
The script refuses any host without "staging" in its name. It cancels every order it placed and
sells the shares it bought, also after an error or Ctrl-C, and lists anything it could not undo.
Exit code: 0 all answers as expected, 1 some differ or are missing, 2 not run, 3 clean up by hand.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import time
import uuid
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from public_api_sdk import (
    ApiKeyAuthConfig,
    CancelAndReplaceRequest,
    InstrumentType,
    LegInstrument,
    LegInstrumentType,
    MultilegOrderRequest,
    OpenCloseIndicator,
    OptionChainRequest,
    OptionExpirationsRequest,
    OrderExpirationRequest,
    OrderInstrument,
    OrderLegRequest,
    OrderRequest,
    OrderSide,
    OrderStatus,
    OrderType,
    PublicApiClient,
    PublicApiClientConfiguration,
    TimeInForce,
)
from public_api_sdk.exceptions import APIError, NotFoundError
from public_api_sdk.models.order import OrderClass, StopLoss, TakeProfit

DAY = OrderExpirationRequest(time_in_force=TimeInForce.DAY)
CENT = Decimal("0.01")
DONE = {"FILLED", "CANCELLED", "REJECTED", "EXPIRED", "REPLACED"}

CHECKS = {
    "equity": "limit buy of 1 share at half the price: replace twice, then cancel",
    "option": "limit buy of 1 call at $0.05: replace the price twice, then the quantity, then cancel",
    "spread": "2 call spreads at $0.05: read back, replace twice, then cancel",
    "ratio": "a 1x2 call ratio spread at $0.05: read back, replace twice, then cancel",
    "same-day": "limit buy of 1 call that expires today at $0.05, as DAY: replace twice, then cancel",
    "oto": "BUYS 1 share with a stop attached: move the stop twice, cancel it, sell the share",
    "bracket": "BUYS 1 share with a target and a stop: try to move each, cancel, sell the share",
}

# What staging answered in November and December 2026 (None: not known yet, so this run settles it).
_REPLACE = {
    "replace answers with the original id": True,
    "original id shows the new terms": True,
    "request id exists as an order": None,
    "second replace of the same order works": None,
    "same request again changes nothing": True,
    "same request id with other terms is refused": True,
    "refusal code of a reused request id": 163,
    "cancel by the original id works": True,
}
EXPECTED: dict[str, dict[str, Any]] = {
    "equity": _REPLACE,
    "option": {**_REPLACE, "quantity can be changed": None},
    "spread": {
        **_REPLACE, "instrument type": "MULTI_LEG_INSTRUMENT", "side": "BUY",
        "quantity": "2", "leg ratios": None,
    },
    "ratio": {
        **_REPLACE, "instrument type": "MULTI_LEG_INSTRUMENT", "side": "BUY",
        "quantity": "1", "leg ratios": None,
    },
    "same-day": {**_REPLACE, "time in force": "GTD"},
    "oto": {
        "exits found": 1, "STOP: move accepted": True, "STOP: keeps its id": True,
        "STOP: keeps its bracket id": True, "STOP: second move accepted": None,
    },
    "bracket": {
        "exits found": 2, "LIMIT: move accepted": False, "LIMIT: refusal code": 101,
        "LIMIT: old price kept": True, "STOP: move accepted": False, "STOP: refusal code": 101,
        "STOP: old price kept": True,
        "exits still open after the attempts": 2,
    },
}


class Skipped(Exception):
    """The check could not start; nothing about replaces was learned."""


def text(value: Any) -> str:
    return str(getattr(value, "value", value))


def number(value: Any) -> str:
    return format(Decimal(str(value)).normalize(), "f")


class Run:
    def __init__(self, client: Any, *, equity: str, underlying: str, timeout: float = 30.0,
                 pause: float = 1.0, account: str = "") -> None:
        self.client = client
        self.equity = equity
        self.underlying = underlying
        self.timeout = timeout
        self.pause = pause
        self.account = account
        self.answers: dict[str, dict[str, Any]] = {}
        self.notes: list[str] = []
        self.leftovers: list[str] = []
        self._start_check()

    def _start_check(self) -> None:
        self._sent: list[str] = []  # new orders that may exist, in the order sent
        self._request_ids: list[str] = []  # ids of replaces, which may turn out to be orders
        self._bought: str | None = None  # the entry that buys a share
        self._exits: set[str] = set()  # exits of that entry, once seen
        self._exits_due = 0

    # --- Small helpers ---

    def clean(self, message: str) -> str:
        """Error texts can hold a URL with the account id."""
        return message.replace(self.account, "ACCOUNT") if self.account else message

    def note(self, message: str) -> None:
        self.notes.append(self.clean(message))
        print(f"    {self.notes[-1]}")

    def leftover(self, message: str) -> None:
        self.leftovers.append(self.clean(message))

    def find(self, order_id: str) -> Any:
        try:
            return self.client.get_order(order_id)
        except NotFoundError:
            return None

    def wait(self, order_id: str, ready: Callable[[Any], bool], timeout: float | None = None) -> Any:
        """The order once ``ready(order)`` holds, or as last seen when time is up."""
        end = time.monotonic() + (self.timeout if timeout is None else timeout)
        while True:
            order = self.find(order_id)
            if order is not None and ready(order):
                return order
            if time.monotonic() >= end:
                return order
            time.sleep(self.pause)

    def place(self, request: Any) -> str:
        self._sent.append(request.order_id)  # before sending: a lost answer still gets cleaned up
        send = self.client.place_multileg_order if hasattr(request, "legs") else self.client.place_order
        try:
            send(request)
        except APIError as exc:
            if exc.status_code != 400:
                raise
            self._sent.remove(request.order_id)  # refused, so there is no order
            raise Skipped(f"order refused: {exc}") from exc
        return str(request.order_id)

    def rest(self, request: Any) -> Any:
        """Place an order that should stay open, and return it as Public shows it."""
        oid = self.place(request)
        order = self.wait(oid, lambda o: text(o.status) == "NEW" or text(o.status) in DONE)
        if order is None or text(order.status) != "NEW":
            seen = "not visible" if order is None else text(order.status)
            reason = getattr(order, "reject_reason", None)
            raise Skipped(f"order {oid} is not resting ({seen}, reason: {reason})")
        return order

    def replace(self, order: Any, request_id: str, **change: Any) -> Any:
        """Send a replace with the order's own terms, except for ``change``."""
        self._request_ids.append(request_id)  # Public's spec says that this becomes the new order's id
        terms = {
            "order_type": order.type, "quantity": order.quantity, "limit_price": order.limit_price,
            "stop_price": order.stop_price, "expiration": DAY, **change,
        }
        return self.client.cancel_and_replace_order(CancelAndReplaceRequest(
            order_id=order.order_id, request_id=request_id,
            **{k: v for k, v in terms.items() if v is not None},
        ))

    def price(self, symbol: str, kind: InstrumentType = InstrumentType.EQUITY) -> Decimal:
        [quote] = self.client.get_quotes([OrderInstrument(symbol=symbol, type=kind)])
        if not quote.last:
            raise Skipped(f"no price for {symbol}")
        return Decimal(str(quote.last))

    def calls(self, days: tuple[int, int] = (21, 63)) -> list[Any]:
        """Neighbouring calls just above the money, or for today just below it, each with an ask
        over $1, which a bid of $0.15 cannot reach."""
        instrument = OrderInstrument(symbol=self.underlying, type=InstrumentType.EQUITY)
        today = dt.datetime.now(ZoneInfo("America/New_York")).date()
        dates = sorted(self.client.get_option_expirations(
            OptionExpirationsRequest(instrument=instrument)).expirations)
        window = [d for d in dates if days[0] <= (dt.date.fromisoformat(str(d)) - today).days <= days[1]]
        if not window:
            raise Skipped(f"no {self.underlying} expiration {days[0]} to {days[1]} days out")
        chain = self.client.get_option_chain(
            OptionChainRequest(instrument=instrument, expiration_date=str(window[0])))
        last = self.price(self.underlying)
        good = [q for q in chain.calls if q.ask and Decimal(str(q.ask)) > 1
                and q.bid and Decimal(str(q.bid)) >= Decimal("0.50")
                and (_strike(q.instrument.symbol) >= last) == (days[1] > 0)]
        good.sort(key=lambda q: abs(_strike(q.instrument.symbol) - last))
        if len(good) < 3:
            raise Skipped(f"fewer than 3 {self.underlying} calls near the money with an ask over $1")
        return good[:3]

    # --- Checks on resting orders ---

    def walk(self, name: str, request: Any, first: dict[str, Any], second: dict[str, Any],
             quantity: Decimal | None = None) -> None:
        """Replace a resting order twice, repeat a request, then cancel by the original id."""
        got = self.answers[name]
        order = self.rest(request)
        oid = str(order.order_id)
        if getattr(order, "legs", None):
            got["instrument type"] = text(order.instrument.type)
            got["side"] = text(order.side)
            got["quantity"] = number(order.quantity)
            got["leg ratios"] = [int(leg.ratio_quantity) for leg in order.legs]
            self.note(f"instrument {order.instrument.symbol}, limit {order.limit_price}")
        if name == "same-day":
            got["time in force"] = text(order.expiration.time_in_force)
            self.note(f"expires {order.expiration.expiration_time}")

        rid = str(uuid.uuid4())
        sent = time.monotonic()
        answer = self.replace(order, rid, **first)
        got["replace answers with the original id"] = str(answer.order_id) == oid
        after = self.wait(oid, lambda o: _has(o, first))
        got["original id shows the new terms"] = _has(after, first)
        self.note(f"after the replace: {_brief(after)}, {time.monotonic() - sent:.1f} s after sending")
        replacement = self.find(rid)
        got["request id exists as an order"] = replacement is not None
        working = after
        if replacement is not None:
            self.note(f"order under the request id: {_brief(replacement)}")
            if text(replacement.status) == "NEW":
                working = replacement
        if working is None or text(working.status) != "NEW":
            self.note("no order is working after the replace, so the rest was not tried")
            return

        # Repeats use the order as it was, so the request is the same to the last field.
        self.replace(order, rid, **first)
        time.sleep(self.pause)
        got["same request again changes nothing"] = _has(self.find(str(working.order_id)), first)
        code = self.refusal(order, rid, second)
        got["same request id with other terms is refused"] = code is not None
        if code is not None:
            got["refusal code of a reused request id"] = code

        working = self.again(name, "second replace of the same order works", working, second)
        if quantity is not None and working is not None:
            self.again(name, "quantity can be changed", working, {**second, "quantity": quantity})

        try:
            self.client.cancel_order(oid)
        except APIError as exc:
            if exc.status_code != 400:
                raise
            got["cancel by the original id works"] = False
            self.note(f"cancel refused: {exc}")
            return
        gone = self.wait(oid, lambda o: text(o.status) in DONE)
        got["cancel by the original id works"] = gone is not None and text(gone.status) == "CANCELLED"

    def again(self, name: str, question: str, order: Any, change: dict[str, Any]) -> Any:
        """Replace the working order once more. Returns it on its new terms, or None."""
        rid = str(uuid.uuid4())
        moved = None
        if self.refusal(order, rid, change) is None:
            oid = str(order.order_id)
            moved = self.wait(oid, lambda o: _has(o, change) or text(o.status) == "REPLACED")
            if not _has(moved, change):  # Public made a new order, as its docs describe
                moved = self.find(rid)
        done = moved is not None and _has(moved, change) and text(moved.status) == "NEW"
        self.answers[name][question] = done
        self.note(f"{question}: {_brief(moved)}")
        return moved if done else None

    def refusal(self, order: Any, request_id: str, change: dict[str, Any]) -> Any:
        """Send a replace. None when Public accepts it, or Public's code when it refuses.

        Only HTTP 400 is a refusal. An outage or a rate limit says nothing about replaces, so it
        stops the check and leaves the question without an answer."""
        try:
            self.replace(order, request_id, **change)
        except APIError as exc:
            if exc.status_code != 400:
                raise
            code = exc.response_data.get("code") if isinstance(exc.response_data, dict) else None
            self.note(f"refused with code {code}: {str(exc)[:160]}")
            return code or "none given"
        return None

    def check_equity(self) -> None:
        low = (self.price(self.equity) / 2).quantize(CENT)
        self.walk("equity", _buy(self.equity, limit_price=low),
                  {"limit_price": low + CENT}, {"limit_price": low + 2 * CENT})

    def check_option(self) -> None:
        symbol = self.calls()[0].instrument.symbol
        request = _buy(symbol, InstrumentType.OPTION, limit_price=Decimal("0.05"),
                       open_close_indicator=OpenCloseIndicator.OPEN)
        self.walk("option", request, {"limit_price": Decimal("0.10")},
                  {"limit_price": Decimal("0.15")}, quantity=Decimal(2))

    def check_same_day(self) -> None:
        symbol = self.calls((0, 0))[0].instrument.symbol
        request = _buy(symbol, InstrumentType.OPTION, limit_price=Decimal("0.05"),
                       open_close_indicator=OpenCloseIndicator.OPEN)
        self.walk("same-day", request, {"limit_price": Decimal("0.10")},
                  {"limit_price": Decimal("0.15")})

    def check_spread(self) -> None:
        near, _, far = self.calls()
        # Buying `near` and selling `far` must be worth clearly more than the $0.15 bid here.
        if Decimal(str(near.bid)) - Decimal(str(far.ask)) < Decimal("0.30"):
            raise Skipped("the spread is too cheap to rest at $0.05")
        self.walk("spread", _legs(2, (near, OrderSide.BUY, 1), (far, OrderSide.SELL, 1)),
                  {"limit_price": Decimal("0.10")}, {"limit_price": Decimal("0.15")})

    def check_ratio(self) -> None:
        near, far, _ = self.calls()
        if 2 * Decimal(str(far.bid)) - Decimal(str(near.ask)) < Decimal("0.30"):
            raise Skipped("the ratio spread is too cheap to rest at $0.05")
        self.walk("ratio", _legs(1, (near, OrderSide.SELL, 1), (far, OrderSide.BUY, 2)),
                  {"limit_price": Decimal("0.10")}, {"limit_price": Decimal("0.15")})

    # --- Checks on exits, which exist only after the entry fills ---

    def enter(self, name: str, **exits: Any) -> list[Any]:
        """Buy one share with exits attached; return the exits that Public created."""
        request = _buy(self.equity, order_type=OrderType.MARKET, **exits)
        self._bought = request.order_id
        self._exits_due = EXPECTED[name]["exits found"]
        oid = self.place(request)
        entry = self.wait(oid, lambda o: text(o.status) in DONE)
        if entry is None or text(entry.status) != "FILLED":
            raise Skipped(f"the entry did not fill ({_brief(entry)}); is the market open?")
        found = self.wait_for_exits(oid)
        self.answers[name]["exits found"] = len(found)
        return found

    def open_exits(self, entry_id: str) -> list[Any]:
        """The open exits of an entry. Public gives them the entry's order id as bracket id."""
        found = [o for o in self.client.get_portfolio().orders
                 if getattr(o, "bracket_id", None) == entry_id and o.order_id != entry_id
                 and text(o.status) not in DONE]
        self._exits.update(str(o.order_id) for o in found)
        return found

    def wait_for_exits(self, entry_id: str) -> list[Any]:
        """The open exits, once as many as expected have been seen or time is up."""
        end = time.monotonic() + self.timeout
        while True:
            found = self.open_exits(entry_id)
            if len(self._exits) >= self._exits_due or time.monotonic() >= end:
                return found
            time.sleep(self.pause)

    def move(self, name: str, exit_: Any) -> None:
        """Try to move one exit by a cent, away from the market, and see what is left."""
        got, kind, oid = self.answers[name], text(exit_.type), str(exit_.order_id)
        # Let the exit settle first: a replace right after creation fails for other reasons.
        exit_ = self.wait(oid, lambda o: text(o.status) == "NEW")
        if exit_ is None or text(exit_.status) != "NEW":
            self.note(f"{kind} exit is not working: {_brief(exit_)}")
            return
        field, step = ("stop_price", -CENT) if kind == "STOP" else ("limit_price", CENT)
        old = Decimal(str(getattr(exit_, field)))
        change = {field: old + step}
        code = self.refusal(exit_, str(uuid.uuid4()), change)
        got[f"{kind}: move accepted"] = code is None
        if code is not None:
            got[f"{kind}: refusal code"] = code
            got[f"{kind}: old price kept"] = _has(self.find(oid), {field: old})
            return
        after = self.wait(oid, lambda o: _has(o, change))
        got[f"{kind}: keeps its id"] = _has(after, change) and text(after.status) == "NEW"
        got[f"{kind}: keeps its bracket id"] = (
            after is not None and after.bracket_id == exit_.bracket_id
        )
        self.note(f"{kind} exit after the move: {_brief(after)}")
        if name == "oto" and got[f"{kind}: keeps its id"]:
            self.again(name, f"{kind}: second move accepted", after, {field: old + 2 * step})

    def check_oto(self) -> None:
        stop = (self.price(self.equity) * Decimal("0.7")).quantize(CENT)
        for exit_ in self.enter("oto", order_class=OrderClass.OTO,
                                stop_loss=StopLoss(stop_price=stop)):
            self.move("oto", exit_)

    def check_bracket(self) -> None:
        last = self.price(self.equity)
        exits = self.enter(
            "bracket", order_class=OrderClass.BRACKET,
            take_profit=TakeProfit(limit_price=(last * Decimal("1.3")).quantize(CENT)),
            stop_loss=StopLoss(stop_price=(last * Decimal("0.7")).quantize(CENT)),
        )
        for exit_ in exits:
            self.move("bracket", exit_)
        if exits:
            left = [self.find(str(e.order_id)) for e in exits]
            self.answers["bracket"]["exits still open after the attempts"] = sum(
                o is not None and text(o.status) not in DONE for o in left)

    # --- Running and cleaning up ---

    def held(self) -> Decimal:
        return sum((Decimal(str(p.quantity)) for p in self.client.get_portfolio().positions
                    if p.instrument.symbol == self.equity), Decimal(0))

    def run(self, names: list[str]) -> None:
        for name in names:
            print(f"\n{name}: {CHECKS[name]}")
            self.answers[name] = {}
            self._start_check()
            before = self.held()
            try:
                if name in ("equity", "oto", "bracket") and self.busy():
                    raise Skipped(f"{self.equity} already has open orders, which would affect the answers")
                getattr(self, f"check_{name.replace('-', '_')}")()
            except Skipped as exc:
                self.note(f"SKIPPED: {exc}")
            except Exception as exc:  # one failed check must not stop the others
                self.note(f"STOPPED EARLY: {type(exc).__name__}: {exc}")
            finally:
                self.clean_up(before)
            if self.leftovers:
                print("    stopping here: clean up first")
                return

    def busy(self) -> bool:
        return any(o.instrument.symbol == self.equity and text(o.status) not in DONE
                   for o in self.client.get_portfolio().orders)

    def clean_up(self, before: Decimal) -> None:
        """Cancel this check's orders and sell the share it bought. List whatever is left."""
        try:
            for oid in [*self._sent, *self._request_ids]:
                order = self.close_order(oid)
                if order is None:
                    if oid in self._sent:
                        self.leftover(f"order {oid} was sent but never became visible")
                elif oid != self._bought and _filled(order) > 0:
                    self.leftover(f"order {oid} filled {number(_filled(order))} but was meant to rest: "
                                  f"close {', '.join(_symbols(order))}")
            entry = self.find(self._bought) if self._bought else None
            if entry is not None and _filled(entry) > 0:
                self.undo_purchase(entry, before)
        except BaseException as exc:
            self.leftover(f"clean-up stopped ({type(exc).__name__}: {exc}); check the {self.equity} "
                          f"position and orders {', '.join(self._sent + sorted(self._exits))}")
            if not isinstance(exc, Exception):
                raise

    def undo_purchase(self, entry: Any, before: Decimal) -> None:
        entry_id, bought = str(entry.order_id), _filled(entry)
        held = f"{number(bought)} {self.equity} bought by this run may still be held"
        self.wait_for_exits(entry_id)
        if len(self._exits) < self._exits_due:
            self.leftover(f"only {len(self._exits)} of {self._exits_due} exits of order {entry_id} "
                          f"showed up, so nothing was sold: {held}, and an exit may still appear")
            return
        closed = [self.close_order(oid) for oid in sorted(self._exits)]
        if any(o is None or text(o.status) not in DONE for o in closed):
            self.leftover(f"an exit is not closed, so nothing was sold: {held}")
            return
        # An exit may have sold the share, and the position can lag. Sell only when both agree.
        owed = bought - sum((_filled(o) for o in closed), Decimal(0))
        end = time.monotonic() + self.timeout
        while (extra := self.held() - before) != owed and time.monotonic() < end:
            time.sleep(self.pause)
        if extra != owed:
            self.leftover(f"the {self.equity} position changed by {number(extra)}, expected "
                          f"{number(owed)}, so nothing was sold: {held}")
        elif owed > 0:
            self.sell(owed)
        for order in self.open_exits(entry_id):
            self.leftover(f"exit {order.order_id} is still open ({_brief(order)})")

    def close_order(self, oid: str) -> Any:
        """Cancel the order if it is open, and return its final state (None: no such order)."""
        # A new order can take a moment to show, also when its answer was lost.
        order = self.wait(oid, lambda o: True) if oid in self._sent else self.find(oid)
        if order is None or text(order.status) in DONE:
            return order
        try:
            self.client.cancel_order(oid)
        except APIError as exc:
            self.note(f"cancel of {oid}: {exc}")
        order = self.wait(oid, lambda o: text(o.status) in DONE)
        if order is None or text(order.status) not in DONE:
            self.leftover(f"order {oid} is still open ({_brief(order)})")
        return order

    def sell(self, quantity: Decimal) -> None:
        request = OrderRequest(
            order_id=str(uuid.uuid4()), order_side=OrderSide.SELL, order_type=OrderType.MARKET,
            instrument=OrderInstrument(symbol=self.equity, type=InstrumentType.EQUITY),
            expiration=DAY, quantity=quantity,
        )
        self.client.place_order(request)
        sold = self.wait(request.order_id, lambda o: text(o.status) in DONE)
        if sold is None or text(sold.status) != OrderStatus.FILLED.value:
            self.leftover(
                f"{number(quantity)} {self.equity} not sold: order {request.order_id}, {_brief(sold)}")
        else:
            self.note(f"sold the {number(quantity)} {self.equity} that this check bought")

    def report(self) -> bool:
        """Print each answer next to the expected one. True when all are known and as expected."""
        good = True
        print("\nResults")
        for name, got in self.answers.items():
            for question, expected in EXPECTED[name].items():
                answer = got.get(question)
                if question not in got:
                    verdict, good = "NO ANSWER", False
                elif expected is None:
                    verdict = "NEW"
                elif answer == expected:
                    verdict = "as before"
                else:
                    verdict, good = f"CHANGED (was {expected})", False
                print(f"  {name:8} {question:46} {answer!s:22} {verdict}")
            for question in got.keys() - EXPECTED[name].keys():
                print(f"  {name:8} {question:46} {got[question]!s:22} NEW")
        for line in self.leftovers:
            print(f"  CLEAN UP BY HAND: {line}")
        return good


def _filled(order: Any) -> Decimal:
    return Decimal(str(order.filled_quantity or 0))


def _symbols(order: Any) -> list[str]:
    return [str(part.instrument.symbol) for part in (order.legs or [order])]


def _strike(symbol: str) -> Decimal:
    return Decimal(symbol[-8:]) / 1000


def _has(order: Any, terms: dict[str, Any]) -> bool:
    return order is not None and all(
        getattr(order, k) is not None and Decimal(str(getattr(order, k))) == v for k, v in terms.items()
    )


def _brief(order: Any) -> str:
    if order is None:
        return "not found"
    return (f"{text(order.status)}, quantity {order.quantity}, limit {order.limit_price}, "
            f"stop {order.stop_price}")


def _buy(symbol: str, kind: InstrumentType = InstrumentType.EQUITY,
         order_type: OrderType = OrderType.LIMIT, **terms: Any) -> OrderRequest:
    return OrderRequest(
        order_id=str(uuid.uuid4()), instrument=OrderInstrument(symbol=symbol, type=kind),
        order_side=OrderSide.BUY, order_type=order_type, expiration=DAY, quantity=Decimal(1), **terms,
    )


def _legs(quantity: int, *legs: tuple[Any, OrderSide, int]) -> MultilegOrderRequest:
    return MultilegOrderRequest(
        order_id=str(uuid.uuid4()), quantity=quantity, type=OrderType.LIMIT,
        limit_price=Decimal("0.05"), expiration=DAY,
        legs=[OrderLegRequest(
            instrument=LegInstrument(symbol=quote.instrument.symbol, type=LegInstrumentType.OPTION),
            side=side, open_close_indicator=OpenCloseIndicator.OPEN, ratio_quantity=ratio,
        ) for quote, side, ratio in legs],
    )


def settings() -> tuple[str, str, str]:
    """Key, host and account from the environment. Anything but a staging host is refused."""
    values = [os.environ.get(n, "").strip() for n in
              ("STAGING_API_SECRET_KEY", "STAGING_BASE_URL", "STAGING_ACCOUNT_ID")]
    if not all(values):
        raise SystemExit("Set STAGING_API_SECRET_KEY, STAGING_BASE_URL and STAGING_ACCOUNT_ID.")
    url = urlparse(values[1])
    if url.scheme != "https" or "staging" not in (url.hostname or ""):
        raise SystemExit("STAGING_BASE_URL must be an https URL whose host name contains 'staging'.")
    return values[0], values[1].rstrip("/"), values[2]


def record_orders(client: Any, account: str, raw: list[dict[str, Any]]) -> None:
    """Keep the order requests and responses as sent, without headers or the account id."""

    def keep(response: Any, *_: Any, **__: Any) -> None:
        if "/order" not in response.request.url:
            return
        body = response.request.body
        raw.append({
            "at": dt.datetime.now(dt.UTC).isoformat() if hasattr(dt, "UTC") else time.time(),
            "request": f"{response.request.method} {urlparse(response.request.url).path}"
                       .replace(account, "ACCOUNT"),
            "body": (body.decode() if isinstance(body, bytes) else body or "").replace(account, "ACCOUNT"),
            "status": response.status_code,
            "response": response.text.replace(account, "ACCOUNT"),
        })

    client.api_client.session.hooks["response"].append(keep)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check replace behaviour on Public's staging.")
    parser.add_argument("--allow-orders", action="store_true", help="place the test orders")
    parser.add_argument("--only", nargs="+", choices=list(CHECKS), default=list(CHECKS))
    parser.add_argument("--equity", default="F", help="stock to trade, 1 share at a time")
    parser.add_argument("--underlying", default="SPY", help="underlying of the option orders")
    parser.add_argument("--out", default="staging-results.json", help="where to write the results")
    args = parser.parse_args(argv)
    if not args.allow_orders:
        print("Nothing was sent. With --allow-orders this places orders on staging:\n")
        for name in args.only:
            print(f"  {name:8} {CHECKS[name]}")
        print(f"\nShares: {args.equity}. Options: {args.underlying}. Run it in regular market hours.")
        return 0

    key, base_url, account = settings()
    client = PublicApiClient(
        ApiKeyAuthConfig(api_secret_key=key),
        config=PublicApiClientConfiguration(default_account_number=account, base_url=base_url),
    )
    raw: list[dict[str, Any]] = []
    run = Run(client, equity=args.equity, underlying=args.underlying, account=account)
    try:
        if account not in [a.account_id for a in client.get_accounts().accounts]:
            print("This key cannot see STAGING_ACCOUNT_ID. Nothing was sent.")
            return 2
        record_orders(client, account, raw)
        try:
            run.run(args.only)
        finally:
            good = run.report()
            Path(args.out).write_text(run.clean(json.dumps({
                "answers": run.answers, "notes": run.notes, "leftovers": run.leftovers, "raw": raw,
            }, indent=2, default=str)))
            print(f"\nWrote {args.out}")
    finally:
        client.close()
    return 3 if run.leftovers else 0 if good else 1


if __name__ == "__main__":
    sys.exit(main())
