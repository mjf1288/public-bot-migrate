"""SPY weekly iron condor + QQQ swing bot (alpaca-py 0.45.0).

Every weekday at 10:00 ET:
  * clean up any SPY shares left over from an assignment
  * sell a SPY iron condor (~0.16 delta shorts, $5 wings) on next week's Friday expiry,
    walking the credit down a nickel at a time if it doesn't fill
  * if not already in QQQ, bid for 50 shares with a bracket: +3% target, -2% stop-limit
"""

import datetime as dt
import os
import time
from zoneinfo import ZoneInfo

from alpaca.data.historical.option import OptionHistoricalDataClient
from alpaca.data.historical.stock import StockHistoricalDataClient
from alpaca.data.requests import OptionChainRequest, StockLatestQuoteRequest
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import (
    OrderClass,
    OrderSide,
    OrderStatus,
    PositionIntent,
    QueryOrderStatus,
    TimeInForce,
)
from alpaca.trading.requests import (
    GetOrdersRequest,
    LimitOrderRequest,
    OptionLegRequest,
    ReplaceOrderRequest,
    StopLossRequest,
    TakeProfitRequest,
)

API_KEY = os.environ["APCA_API_KEY_ID"]
SECRET_KEY = os.environ["APCA_API_SECRET_KEY"]
CONDORS = int(os.environ.get("CONDORS", "3"))
QQQ_SHARES = int(os.environ.get("QQQ_SHARES", "50"))
SHORT_DELTA = 0.16
WING = 5
MAX_WALKS = 3
ET = ZoneInfo("America/New_York")

trading = TradingClient(API_KEY, SECRET_KEY, paper=True)
options_data = OptionHistoricalDataClient(API_KEY, SECRET_KEY)
stock_data = StockHistoricalDataClient(API_KEY, SECRET_KEY)


def next_week_friday(today):
    return today + dt.timedelta(days=(4 - today.weekday()) % 7 + 7)


def strike_of(osi):
    return int(osi[-8:]) / 1000


def pick_condor(expiry):
    chain = options_data.get_option_chain(OptionChainRequest(underlying_symbol="SPY", expiration_date=expiry))
    puts, calls = {}, {}
    for sym, snap in chain.items():
        if snap.greeks is None or snap.latest_quote is None:
            continue
        (calls if sym[-9] == "C" else puts)[strike_of(sym)] = (sym, snap)

    short_put_k = min(puts, key=lambda k: abs(puts[k][1].greeks.delta + SHORT_DELTA))
    short_call_k = min(calls, key=lambda k: abs(calls[k][1].greeks.delta - SHORT_DELTA))
    legs = {
        "long_put": puts[short_put_k - WING],
        "short_put": puts[short_put_k],
        "short_call": calls[short_call_k],
        "long_call": calls[short_call_k + WING],
    }
    mid = {name: (s.latest_quote.bid_price + s.latest_quote.ask_price) / 2 for name, (_, s) in legs.items()}
    credit = mid["short_put"] + mid["short_call"] - mid["long_put"] - mid["long_call"]
    return {name: sym for name, (sym, _) in legs.items()}, round(credit, 2)


def wait_for_fill(order_id, timeout_s=120):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        status = trading.get_order_by_id(order_id).status
        if status == OrderStatus.FILLED:
            return True
        if status in (OrderStatus.CANCELED, OrderStatus.REJECTED, OrderStatus.EXPIRED):
            return False
        time.sleep(5)
    return False


def sell_condor():
    expiry = next_week_friday(dt.datetime.now(ET).date())
    syms, credit = pick_condor(expiry)
    order = trading.submit_order(
        LimitOrderRequest(
            order_class=OrderClass.MLEG,
            qty=CONDORS,
            limit_price=-credit,
            time_in_force=TimeInForce.DAY,
            legs=[
                OptionLegRequest(symbol=syms["long_put"], ratio_qty=1, side=OrderSide.BUY, position_intent=PositionIntent.BUY_TO_OPEN),
                OptionLegRequest(symbol=syms["short_put"], ratio_qty=1, side=OrderSide.SELL, position_intent=PositionIntent.SELL_TO_OPEN),
                OptionLegRequest(symbol=syms["short_call"], ratio_qty=1, side=OrderSide.SELL, position_intent=PositionIntent.SELL_TO_OPEN),
                OptionLegRequest(symbol=syms["long_call"], ratio_qty=1, side=OrderSide.BUY, position_intent=PositionIntent.BUY_TO_OPEN),
            ],
        )
    )
    order_id = str(order.id)
    print(f"condor {order_id}: {CONDORS}x {sorted(syms.values())} for {credit} credit")

    for _ in range(MAX_WALKS):
        if wait_for_fill(order_id):
            print(f"condor filled at {credit}")
            return
        credit = round(credit - 0.05, 2)
        order = trading.replace_order_by_id(order_id, ReplaceOrderRequest(limit_price=-credit))
        order_id = str(order.id)
        print(f"walked condor to {credit} credit, now {order_id}")

    if not wait_for_fill(order_id):
        trading.cancel_order_by_id(order_id)
        print("condor not filled, cancelled")


def clean_up_assignment():
    for pos in trading.get_all_positions():
        if pos.symbol == "SPY":
            print(f"closing assigned SPY position: {pos.side} {pos.qty}")
            trading.close_position("SPY")


def open_qqq_swing():
    held = {p.symbol for p in trading.get_all_positions()}
    working = trading.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=["QQQ"]))
    if "QQQ" in held or working:
        return
    bid = stock_data.get_stock_latest_quote(StockLatestQuoteRequest(symbol_or_symbols="QQQ"))["QQQ"].bid_price
    entry = round(bid * 0.997, 2)
    order = trading.submit_order(
        LimitOrderRequest(
            symbol="QQQ",
            qty=QQQ_SHARES,
            side=OrderSide.BUY,
            limit_price=entry,
            time_in_force=TimeInForce.GTC,
            order_class=OrderClass.BRACKET,
            take_profit=TakeProfitRequest(limit_price=round(entry * 1.03, 2)),
            stop_loss=StopLossRequest(stop_price=round(entry * 0.98, 2), limit_price=round(entry * 0.975, 2)),
        )
    )
    print(f"QQQ bracket {order.id}: buy {QQQ_SHARES} @ {entry}")


if __name__ == "__main__":
    while True:
        now = dt.datetime.now(ET)
        if now.weekday() < 5 and now.hour == 10 and now.minute == 0:
            clean_up_assignment()
            sell_condor()
            open_qqq_swing()
            time.sleep(60)
        time.sleep(20)
