"""SPY options bot for IBKR (ib_async 3.1.0, TWS / IB Gateway API).

Weekday schedule (US/Eastern):
  08:00  make sure 100 SPY shares are held (pre-market limit buy) with a 1.5% trailing stop
  10:00  sell 2 put credit spreads ~3% OTM, $5 wide, ~1 week out; walk the credit down if unfilled
  10:05  buy 1 ATM call ~30 days out with a bracket: take profit +50%, stop -40%

Connects to a running TWS / Gateway. Host, port, client id and account come from the environment.
"""

import datetime as dt
import os
from decimal import Decimal
from zoneinfo import ZoneInfo

from ib_async import IB, Bag, ComboLeg, LimitOrder, Option, Order, Stock, StopOrder

IB_HOST = os.environ.get("IB_HOST", "127.0.0.1")
IB_PORT = int(os.environ.get("IB_PORT", "7497"))
IB_CLIENT_ID = int(os.environ.get("IB_CLIENT_ID", "7"))
IB_ACCOUNT = os.environ["IB_ACCOUNT"]

SPREADS = 2
WIDTH = 5
MIN_CREDIT = Decimal("0.40")
CALL_QTY = 1
HEDGE_SHARES = 100
ET = ZoneInfo("America/New_York")

ib = IB()
spy = Stock("SPY", "SMART", "USD")
done_today: set[str] = set()


def on_status(trade):
    s = trade.orderStatus
    print(f"[{trade.order.orderId}] {trade.order.action} {trade.contract.symbol} {s.status} "
          f"filled={s.filled} remaining={s.remaining} avg={s.avgFillPrice}")


def mid(t) -> float:
    return round((t.bid + t.ask) / 2, 2)


def spot() -> float:
    [t] = ib.reqTickers(spy)
    return mid(t)


def option_chain():
    chains = ib.reqSecDefOptParams(spy.symbol, "", spy.secType, spy.conId)
    return next(c for c in chains if c.exchange == "SMART" and c.tradingClass == "SPY")


def pick_expiry(chain, min_days, max_days) -> str:
    today = dt.datetime.now(ET).date()
    for exp in sorted(chain.expirations):
        days = (dt.datetime.strptime(exp, "%Y%m%d").date() - today).days
        if min_days <= days <= max_days:
            return exp
    raise RuntimeError(f"no expiry {min_days}-{max_days}d out")


def ensure_hedge():
    held = sum(p.position for p in ib.positions(IB_ACCOUNT)
               if p.contract.secType == "STK" and p.contract.symbol == "SPY")
    if held >= HEDGE_SHARES:
        return
    px = Decimal(str(round(spot() * 1.002, 2)))
    buy = LimitOrder("BUY", HEDGE_SHARES - held, px, account=IB_ACCOUNT, tif="DAY", outsideRth=True)
    trade = ib.placeOrder(spy, buy)
    trade.filledEvent += lambda t: place_trailing_stop()
    print(f"hedge: buying {HEDGE_SHARES - held} SPY @ {px} (outside RTH ok)")


def place_trailing_stop():
    trail = Order(action="SELL", orderType="TRAIL", totalQuantity=HEDGE_SHARES,
                  trailingPercent=Decimal("1.5"), tif="GTC", outsideRth=True, account=IB_ACCOUNT)
    ib.placeOrder(spy, trail)
    print("hedge: 1.5% trailing stop working")


def open_put_spread():
    chain = option_chain()
    expiry = pick_expiry(chain, 5, 10)
    target = spot() * 0.97
    short_k = max(k for k in chain.strikes if k <= target)
    long_k = short_k - WIDTH
    short_put = Option("SPY", expiry, short_k, "P", "SMART", multiplier="100", currency="USD")
    long_put = Option("SPY", expiry, long_k, "P", "SMART", multiplier="100", currency="USD")
    ib.qualifyContracts(short_put, long_put)

    t_short, t_long = ib.reqTickers(short_put, long_put)
    credit = Decimal(str(round(t_short.bid - t_long.ask, 2)))
    if credit < MIN_CREDIT:
        print(f"spread: credit {credit} below minimum, skipping")
        return

    # combo = the bear put spread (long the higher put); we SELL it to collect the credit
    combo = Bag(symbol="SPY", exchange="SMART", currency="USD", comboLegs=[
        ComboLeg(conId=short_put.conId, ratio=1, action="BUY", exchange="SMART"),
        ComboLeg(conId=long_put.conId, ratio=1, action="SELL", exchange="SMART"),
    ])
    order = LimitOrder("SELL", SPREADS, credit, account=IB_ACCOUNT, tif="DAY")
    trade = ib.placeOrder(combo, order)
    trade.filledEvent += lambda t: print(f"spread filled: {SPREADS}x {short_k}/{long_k}P {expiry}")
    print(f"spread [{trade.order.orderId}]: {SPREADS}x SPY {expiry} {short_k}/{long_k}P for {credit} credit")

    # walk the credit down a nickel at a time until filled or we hit the floor
    limit = credit
    while True:
        for _ in range(12):
            ib.sleep(5)
            if trade.isDone():
                return
        new_credit = limit - Decimal("0.05")
        if new_credit < MIN_CREDIT:
            ib.cancelOrder(trade.order)
            print(f"spread [{trade.order.orderId}]: no fill above {MIN_CREDIT}, cancelled")
            return
        limit = new_credit
        trade.order.lmtPrice = new_credit
        ib.placeOrder(combo, trade.order)
        print(f"spread [{trade.order.orderId}]: modified to {new_credit} credit")


def open_call_with_bracket():
    chain = option_chain()
    expiry = pick_expiry(chain, 25, 40)
    s = spot()
    strike = min(chain.strikes, key=lambda k: abs(k - s))
    call = Option("SPY", expiry, strike, "C", "SMART", multiplier="100", currency="USD")
    ib.qualifyContracts(call)
    [t] = ib.reqTickers(call)
    entry_px = Decimal(str(mid(t)))
    tp_px = (entry_px * Decimal("1.50")).quantize(Decimal("0.01"))
    sl_px = (entry_px * Decimal("0.60")).quantize(Decimal("0.01"))

    parent = LimitOrder("BUY", CALL_QTY, entry_px, account=IB_ACCOUNT, tif="DAY", transmit=False)
    parent_trade = ib.placeOrder(call, parent)
    pid = parent_trade.order.orderId
    take_profit = LimitOrder("SELL", CALL_QTY, tp_px, account=IB_ACCOUNT, tif="DAY",
                             parentId=pid, transmit=False)
    stop_loss = StopOrder("SELL", CALL_QTY, sl_px, account=IB_ACCOUNT, tif="DAY",
                          parentId=pid, transmit=True)
    ib.placeOrder(call, take_profit)
    ib.placeOrder(call, stop_loss)
    parent_trade.filledEvent += lambda tr: print(f"call [{pid}] filled, bracket {tp_px}/{sl_px} live")
    print(f"call [{pid}]: BUY {CALL_QTY} SPY {expiry} {strike}C @ {entry_px} TP {tp_px} SL {sl_px}")


def run_once_if_due(now):
    # each job runs once per weekday, at its time or as soon after as the loop gets there
    # (the spread's credit walk can block past 10:05), but never after the 16:00 close
    if now.weekday() >= 5 or (now.hour, now.minute) >= (16, 0):
        return
    jobs = [((8, 0), ensure_hedge), ((10, 0), open_put_spread), ((10, 5), open_call_with_bracket)]
    for at, job in jobs:
        key = f"{now.date()} {job.__name__}"
        if (now.hour, now.minute) >= at and key not in done_today:
            done_today.add(key)
            job()


if __name__ == "__main__":
    ib.connect(IB_HOST, IB_PORT, clientId=IB_CLIENT_ID)
    ib.qualifyContracts(spy)
    ib.orderStatusEvent += on_status
    while True:
        run_once_if_due(dt.datetime.now(ET))
        ib.sleep(20)
