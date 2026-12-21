"""SPY put credit spread + QQQ call bracket bot, Tradier Brokerage REST API v1.

Raw REST with requests 2.32 (no Tradier library). Form-encoded bodies, Bearer token.

Weekdays (US/Eastern):
  08:30  buy 10 SPY shares in the pre-market session (limit, pre-market only)
  10:00  sell a 2-lot SPY put credit spread ~3% OTM, $5 wide, GTC; walk the credit down once
  10:30  buy 1 QQQ call with a take-profit and a stop-limit attached (OTOCO)

Set TRADIER_SANDBOX=1 to run against the paper account.
"""

import datetime as dt
import os
import time
from zoneinfo import ZoneInfo

import requests

TOKEN = os.environ["TRADIER_TOKEN"]
ACCOUNT = os.environ["TRADIER_ACCOUNT_ID"]
SANDBOX = os.environ.get("TRADIER_SANDBOX", "1") == "1"
BASE = "https://sandbox.tradier.com/v1" if SANDBOX else "https://api.tradier.com/v1"
HEADERS = {"Authorization": f"Bearer {TOKEN}", "Accept": "application/json"}
NY = ZoneInfo("America/New_York")

SPREAD_QTY = 2
WIDTH = 5
OTM_PCT = 0.03

WORKING = {"open", "partially_filled", "pending"}
TERMINAL = {"filled", "canceled", "rejected", "expired"}


def get(path, **params):
    r = requests.get(f"{BASE}{path}", headers=HEADERS, params=params, timeout=10)
    r.raise_for_status()
    return r.json()


def post_order(fields):
    r = requests.post(f"{BASE}/accounts/{ACCOUNT}/orders", headers=HEADERS, data=fields, timeout=10)
    r.raise_for_status()
    body = r.json()
    if "errors" in body:
        raise RuntimeError(f"order error: {body['errors']}")
    return body["order"]


def last_price(symbol):
    return float(get("/markets/quotes", symbols=symbol)["quotes"]["quote"]["last"])


def next_friday():
    today = dt.datetime.now(NY).date()
    return today + dt.timedelta(days=(4 - today.weekday()) % 7 or 7)


def chain(symbol, expiry, option_type):
    rows = get("/markets/options/chains", symbol=symbol, expiration=expiry.isoformat())["options"]["option"]
    return [o for o in rows if o["option_type"] == option_type]


def order_status(order_id):
    return get(f"/accounts/{ACCOUNT}/orders/{order_id}")["order"]["status"]


def wait_for(order_id, timeout_s=300):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        status = order_status(order_id)
        if status == "filled":
            return "filled"
        if status in TERMINAL:
            print(f"order {order_id} ended {status}")
            return status
        if status not in WORKING:
            print(f"order {order_id}: unexpected status {status}")
        time.sleep(5)
    return "working"


def premarket_buy():
    px = round(last_price("SPY") * 0.998, 2)
    order = post_order({
        "class": "equity", "symbol": "SPY", "side": "buy", "quantity": 10,
        "type": "limit", "price": px, "duration": "pre",
    })
    print(f"pre-market buy 10 SPY @ {px}: order {order['id']}")


def open_put_spread():
    expiry = next_friday()
    spot = last_price("SPY")
    puts = chain("SPY", expiry, "put")
    short = min(puts, key=lambda o: abs(o["strike"] - spot * (1 - OTM_PCT)))
    long = next(o for o in puts if o["strike"] == short["strike"] - WIDTH)
    credit = round((short["bid"] - long["ask"]) * 0.95, 2)

    spread = {
        "class": "multileg", "symbol": "SPY", "type": "credit", "price": credit, "duration": "gtc",
        "option_symbol[0]": short["symbol"], "side[0]": "sell_to_open", "quantity[0]": SPREAD_QTY,
        "option_symbol[1]": long["symbol"], "side[1]": "buy_to_open", "quantity[1]": SPREAD_QTY,
    }

    preview = post_order({**spread, "preview": "true"})
    if not preview.get("result"):
        print(f"preview failed, skipping: {preview}")
        return
    print(f"preview ok: margin_change={preview.get('margin_change')} cost={preview.get('cost')}")

    order_id = post_order(spread)["id"]
    print(f"spread {order_id}: {SPREAD_QTY}x {short['symbol']}/{long['symbol']} @ {credit} credit")

    if wait_for(order_id) == "working":
        new_credit = round(credit - 0.05, 2)
        r = requests.put(
            f"{BASE}/accounts/{ACCOUNT}/orders/{order_id}",
            headers=HEADERS, data={"type": "credit", "price": new_credit}, timeout=10,
        )
        r.raise_for_status()
        print(f"spread {order_id} repriced to {new_credit}")
        if wait_for(order_id) == "working":
            requests.delete(f"{BASE}/accounts/{ACCOUNT}/orders/{order_id}", headers=HEADERS, timeout=10)
            print(f"spread {order_id} cancelled, no fill")


def qqq_call_bracket():
    expiry = next_friday()
    spot = last_price("QQQ")
    calls = chain("QQQ", expiry, "call")
    atm = min(calls, key=lambda o: abs(o["strike"] - spot))
    entry = round((atm["bid"] + atm["ask"]) / 2, 2)
    order = post_order({
        "class": "otoco", "duration": "day",
        "symbol[0]": "QQQ", "option_symbol[0]": atm["symbol"], "side[0]": "buy_to_open",
        "quantity[0]": 1, "type[0]": "limit", "price[0]": entry,
        "symbol[1]": "QQQ", "option_symbol[1]": atm["symbol"], "side[1]": "sell_to_close",
        "quantity[1]": 1, "type[1]": "limit", "price[1]": round(entry * 1.5, 2),
        "symbol[2]": "QQQ", "option_symbol[2]": atm["symbol"], "side[2]": "sell_to_close",
        "quantity[2]": 1, "type[2]": "stop_limit",
        "stop[2]": round(entry * 0.6, 2), "price[2]": round(entry * 0.55, 2),
    })
    print(f"QQQ otoco {order['id']}: buy 1 {atm['symbol']} @ {entry}")


if __name__ == "__main__":
    ran = set()
    while True:
        now = dt.datetime.now(NY)
        key = (now.date(), now.hour, now.minute)
        if now.weekday() < 5 and key not in ran:
            if (now.hour, now.minute) == (8, 30):
                premarket_buy()
                ran.add(key)
            elif (now.hour, now.minute) == (10, 0):
                open_put_spread()
                ran.add(key)
            elif (now.hour, now.minute) == (10, 30):
                qqq_call_bracket()
                ran.add(key)
        time.sleep(20)
