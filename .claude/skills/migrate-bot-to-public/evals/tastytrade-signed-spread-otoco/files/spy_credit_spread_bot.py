"""SPY put credit spread + XLE swing bot (tastytrade 13.3.0, tastyware SDK, async).

Weekdays at 09:45 ET: sell a SPY put ~5% OTM 30-45 DTE, buy the put $5 below, for a credit.
Every 5 minutes while the spread is open: buy it back at 50% of the credit (GTC).
Once a day at 10:00 ET: buy 100 XLE on a limit with a take-profit and a stop attached (OTOCO).
"""

import asyncio
import datetime as dt
import os
from decimal import Decimal
from zoneinfo import ZoneInfo

from tastytrade import Account, DXLinkStreamer, Session
from tastytrade.dxfeed import Quote
from tastytrade.instruments import Equity, get_option_chain
from tastytrade.order import NewComplexOrder, NewOrder, OrderAction, OrderStatus, OrderTimeInForce, OrderType

NY = ZoneInfo("America/New_York")
ACCOUNT_NUMBER = os.environ["TT_ACCOUNT"]
CONTRACTS = int(os.environ.get("CONTRACTS", "3"))
WIDTH = Decimal("5")
OTM_PCT = Decimal("0.05")
SWING_SYMBOL = "XLE"
SWING_SHARES = 100

state = {"spread": None, "swing_day": None}


def occ(root, expiry, right, strike):
    return f"{root:<6}{expiry:%y%m%d}{right}{int(strike * 1000):08d}"


async def quotes(session, symbols):
    got = {}
    async with DXLinkStreamer(session) as streamer:
        await streamer.subscribe(Quote, symbols)
        async for q in streamer.listen(Quote):
            got[q.event_symbol] = q
            if len(got) == len(symbols):
                return got


def mid(q):
    return (Decimal(str(q.bid_price)) + Decimal(str(q.ask_price))) / 2


async def wait_for_fill(session, account, order_id, timeout_s=300):
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        order = await account.get_order(session, order_id)
        if order.status == OrderStatus.FILLED:
            return True
        if order.status in (OrderStatus.CANCELLED, OrderStatus.REJECTED, OrderStatus.EXPIRED):
            return False
        await asyncio.sleep(10)
    return False


async def open_spread(session, account):
    chain = await get_option_chain(session, "SPY")
    today = dt.datetime.now(NY).date()
    expiry = min((d for d in chain if 30 <= (d - today).days <= 45), key=lambda d: (d - today).days)
    spot = mid((await quotes(session, ["SPY"]))["SPY"])
    short_strike = (spot * (1 - OTM_PCT)).quantize(Decimal("1"))
    by_symbol = {o.symbol: o for o in chain[expiry]}
    short_put = by_symbol[occ("SPY", expiry, "P", short_strike)]
    long_put = by_symbol[occ("SPY", expiry, "P", short_strike - WIDTH)]

    q = await quotes(session, [short_put.streamer_symbol, long_put.streamer_symbol])
    credit = (mid(q[short_put.streamer_symbol]) - mid(q[long_put.streamer_symbol])).quantize(Decimal("0.01"))
    if credit < Decimal("0.50"):
        return

    def entry_at(price):
        return NewOrder(
            time_in_force=OrderTimeInForce.DAY,
            order_type=OrderType.LIMIT,
            legs=[
                short_put.build_leg(CONTRACTS, OrderAction.SELL_TO_OPEN),
                long_put.build_leg(CONTRACTS, OrderAction.BUY_TO_OPEN),
            ],
            price=price,  # positive: we collect the credit
        )

    check = await account.place_order(session, entry_at(credit), dry_run=True)
    if check.errors:
        print("dry run rejected:", check.errors)
        return
    placed = await account.place_order(session, entry_at(credit), dry_run=False)
    order_id = placed.order.id
    print(f"entry {order_id}: {CONTRACTS}x {short_put.symbol} / {long_put.symbol} @ {credit} cr")

    for _ in range(3):
        if await wait_for_fill(session, account, order_id):
            break
        credit -= Decimal("0.05")
        replaced = await account.replace_order(session, order_id, entry_at(credit))
        order_id = replaced.id
    else:
        if not await wait_for_fill(session, account, order_id):
            await account.delete_order(session, order_id)
            return

    state["spread"] = {"short": short_put, "long": long_put, "credit": credit, "close_id": None}


async def manage_spread(session, account):
    spread = state["spread"]
    if spread is None or spread["close_id"] is not None:
        return
    short_put, long_put = spread["short"], spread["long"]
    q = await quotes(session, [short_put.streamer_symbol, long_put.streamer_symbol])
    cost_to_close = mid(q[short_put.streamer_symbol]) - mid(q[long_put.streamer_symbol])
    target = (spread["credit"] * Decimal("0.5")).quantize(Decimal("0.01"))
    if cost_to_close > target:
        return

    close = NewOrder(
        time_in_force=OrderTimeInForce.GTC,
        order_type=OrderType.LIMIT,
        legs=[
            short_put.build_leg(CONTRACTS, OrderAction.BUY_TO_CLOSE),
            long_put.build_leg(CONTRACTS, OrderAction.SELL_TO_CLOSE),
        ],
        price=-target,  # negative: we pay a debit to close
    )
    await account.place_order(session, close, dry_run=True)
    placed = await account.place_order(session, close, dry_run=False)
    spread["close_id"] = placed.order.id


async def swing_entry(session, account):
    xle = await Equity.get(session, SWING_SYMBOL)
    last = mid((await quotes(session, [SWING_SYMBOL]))[SWING_SYMBOL])
    entry_px = (last * Decimal("0.995")).quantize(Decimal("0.01"))
    otoco = NewComplexOrder(
        trigger_order=NewOrder(
            time_in_force=OrderTimeInForce.DAY,
            order_type=OrderType.LIMIT,
            legs=[xle.build_leg(SWING_SHARES, OrderAction.BUY_TO_OPEN)],
            price=-entry_px,
        ),
        orders=[
            NewOrder(
                time_in_force=OrderTimeInForce.GTC,
                order_type=OrderType.LIMIT,
                legs=[xle.build_leg(SWING_SHARES, OrderAction.SELL_TO_CLOSE)],
                price=(entry_px * Decimal("1.04")).quantize(Decimal("0.01")),
            ),
            NewOrder(
                time_in_force=OrderTimeInForce.GTC,
                order_type=OrderType.STOP,
                legs=[xle.build_leg(SWING_SHARES, OrderAction.SELL_TO_CLOSE)],
                stop_trigger=(entry_px * Decimal("0.98")).quantize(Decimal("0.01")),
            ),
        ],
    )
    await account.place_complex_order(session, otoco, dry_run=True)
    await account.place_complex_order(session, otoco, dry_run=False)


async def main():
    session = Session(os.environ["TT_SECRET"], os.environ["TT_REFRESH"])
    account = next(a for a in await Account.get(session) if a.account_number == ACCOUNT_NUMBER)
    while True:
        now = dt.datetime.now(NY)
        if now.weekday() < 5:
            if now.hour == 9 and now.minute == 45 and state["spread"] is None:
                await open_spread(session, account)
            if now.hour == 10 and now.minute == 0 and state["swing_day"] != now.date():
                await swing_entry(session, account)
                state["swing_day"] = now.date()
            if 10 <= now.hour < 16 and now.minute % 5 == 0:
                await manage_spread(session, account)
        await asyncio.sleep(60)


if __name__ == "__main__":
    asyncio.run(main())
