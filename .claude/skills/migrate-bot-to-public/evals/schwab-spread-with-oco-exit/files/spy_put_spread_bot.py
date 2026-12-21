"""SPY weekly bull put spread bot (schwab-py 1.x).

Every weekday at 10:00 ET: sell a ~0.20 delta put, buy the put $5 below, for a net credit.
When the entry fills, attach an OCO exit: take profit at 50% of the credit, or stop out
at 2x the credit. A 100-share SPY hedge is held with a 1% trailing stop.
"""

import datetime as dt
import os
import time

from schwab import auth
from schwab.orders.common import (
    Duration,
    OrderType,
    Session,
    StopPriceLinkBasis,
    StopPriceLinkType,
    one_cancels_other,
)
from schwab.orders.equities import equity_buy_market, equity_sell_market
from schwab.orders.options import (
    OptionSymbol,
    bull_put_vertical_close,
    bull_put_vertical_open,
)
from schwab.utils import Utils

API_KEY = os.environ["SCHWAB_API_KEY"]
APP_SECRET = os.environ["SCHWAB_APP_SECRET"]
TOKEN_PATH = os.environ.get("SCHWAB_TOKEN_PATH", "token.json")
CONTRACTS = int(os.environ.get("CONTRACTS", "2"))
WIDTH = 5

client = auth.easy_client(API_KEY, APP_SECRET, "https://127.0.0.1:8182", TOKEN_PATH)
account_hash = client.get_account_numbers().json()[0]["hashValue"]
utils = Utils(client, account_hash)


def pick_strikes():
    today = dt.date.today()
    expiry = today + dt.timedelta(days=(4 - today.weekday()) % 7 or 7)  # next Friday
    chain = client.get_option_chain(
        "SPY",
        contract_type=client.Options.ContractType.PUT,
        from_date=expiry,
        to_date=expiry,
        strike_count=40,
    ).json()
    puts = [c for strikes in chain["putExpDateMap"].values() for cs in strikes.values() for c in cs]
    short = min(puts, key=lambda c: abs(c["delta"] + 0.20))
    long_strike = short["strikePrice"] - WIDTH
    long = next(c for c in puts if c["strikePrice"] == long_strike)
    return expiry, short, long


def wait_for_fill(order_id, timeout_s=600):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        status = client.get_order(order_id, account_hash).json()["status"]
        if status == "FILLED":
            return True
        if status in ("CANCELED", "REJECTED", "EXPIRED"):
            return False
        time.sleep(5)
    client.cancel_order(order_id, account_hash)
    return False


def open_spread():
    expiry, short, long = pick_strikes()
    credit = round((short["bid"] - long["ask"]) * 0.95, 2)
    short_sym = OptionSymbol("SPY", expiry, "P", str(short["strikePrice"])).build()
    long_sym = OptionSymbol("SPY", expiry, "P", str(long["strikePrice"])).build()

    entry = bull_put_vertical_open(long_sym, short_sym, CONTRACTS, credit).set_duration(Duration.DAY)
    resp = client.place_order(account_hash, entry)
    order_id = utils.extract_order_id(resp)
    print(f"entry {order_id}: {CONTRACTS}x SPY {short['strikePrice']}/{long['strikePrice']}P @ {credit} credit")

    if not wait_for_fill(order_id):
        # walk the price down once and try again
        new_credit = round(credit - 0.05, 2)
        replacement = bull_put_vertical_open(long_sym, short_sym, CONTRACTS, new_credit)
        client.replace_order(account_hash, order_id, replacement)
        if not wait_for_fill(order_id):
            return

    take_profit = bull_put_vertical_close(long_sym, short_sym, CONTRACTS, round(credit * 0.5, 2))
    stop_out = bull_put_vertical_close(long_sym, short_sym, CONTRACTS, round(credit * 2, 2))
    exit_oco = one_cancels_other(
        take_profit.set_duration(Duration.GOOD_TILL_CANCEL),
        stop_out.set_duration(Duration.GOOD_TILL_CANCEL),
    )
    client.place_order(account_hash, exit_oco)


def ensure_hedge():
    positions = client.get_account(account_hash, fields=client.Account.Fields.POSITIONS).json()
    held = {
        p["instrument"]["symbol"]: p["longQuantity"]
        for p in positions["securitiesAccount"].get("positions", [])
    }
    if held.get("SPY", 0) >= 100:
        return
    client.place_order(account_hash, equity_buy_market("SPY", 100).set_session(Session.NORMAL))
    trail = (
        equity_sell_market("SPY", 100)
        .set_order_type(OrderType.TRAILING_STOP)
        .set_stop_price_link_basis(StopPriceLinkBasis.LAST)
        .set_stop_price_link_type(StopPriceLinkType.PERCENT)
        .set_stop_price_offset(1)
        .set_duration(Duration.GOOD_TILL_CANCEL)
    )
    client.place_order(account_hash, trail)


if __name__ == "__main__":
    while True:
        now = dt.datetime.now()
        if now.weekday() < 5 and now.hour == 10 and now.minute == 0:
            ensure_hedge()
            open_spread()
            time.sleep(60)
        time.sleep(20)
