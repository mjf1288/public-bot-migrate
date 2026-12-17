"""AFTER — Path A (drop-in shim): 4-Leg SPY Iron Condor using existing OrderBuilder."""

import datetime as dt
import os
from zoneinfo import ZoneInfo

from schwab.orders.common import (
    ComplexOrderStrategyType,
    Duration,
    OptionInstruction,
    OrderStrategyType,
    Session,
)
from schwab.orders.common import OrderType as SchwabOrderType
from schwab.orders.generic import OrderBuilder

from public_bot_migrate import Client, Utils, easy_client  # <-- 1-line swap


def main() -> None:
    client = easy_client(
        api_key=os.environ.get("SCHWAB_API_KEY", "IGNORED"),
        app_secret=os.environ.get("SCHWAB_APP_SECRET", "IGNORED"),
        callback_url=os.environ.get("SCHWAB_CALLBACK_URL", "https://127.0.0.1:8182"),
        token_path=os.environ.get("SCHWAB_TOKEN_PATH", "/tmp/token.json"),
    )
    acct_hash = client.get_account_numbers().json()[0]["hashValue"]
    today = dt.datetime.now(ZoneInfo("America/New_York")).date()

    chain = client.get_option_chain(
        "SPY",
        contract_type=Client.Options.ContractType.ALL,
        strike_count=12,
        from_date=today,
        to_date=today,
    ).json()

    put_exp = next(iter(chain["putExpDateMap"]))
    call_exp = next(iter(chain["callExpDateMap"]))
    puts = [c[0] for c in chain["putExpDateMap"][put_exp].values() if c[0]["bid"] > 0]
    calls = [c[0] for c in chain["callExpDateMap"][call_exp].values() if c[0]["bid"] > 0]

    short_put = min(puts, key=lambda c: abs(c["delta"] - (-0.20)))
    long_put = min(puts, key=lambda c: abs(c["strikePrice"] - (short_put["strikePrice"] - 3.0)))
    short_call = min(calls, key=lambda c: abs(c["delta"] - 0.20))
    long_call = min(calls, key=lambda c: abs(c["strikePrice"] - (short_call["strikePrice"] + 3.0)))

    credit = max(
        0.10,
        round(
            (short_put["mark"] - long_put["mark"]) + (short_call["mark"] - long_call["mark"]),
            2,
        ),
    )

    spec = (
        OrderBuilder()
        .set_order_type(SchwabOrderType.NET_CREDIT)
        .set_price(f"{credit:.2f}")
        .set_session(Session.NORMAL)
        .set_duration(Duration.DAY)
        .set_order_strategy_type(OrderStrategyType.SINGLE)
        .set_complex_order_strategy_type(ComplexOrderStrategyType.IRON_CONDOR)
        .add_option_leg(OptionInstruction.SELL_TO_OPEN, short_put["symbol"], 1)
        .add_option_leg(OptionInstruction.BUY_TO_OPEN, long_put["symbol"], 1)
        .add_option_leg(OptionInstruction.SELL_TO_OPEN, short_call["symbol"], 1)
        .add_option_leg(OptionInstruction.BUY_TO_OPEN, long_call["symbol"], 1)
    )

    resp = client.place_order(acct_hash, spec)
    resp.raise_for_status()
    print(
        "Iron Condor Order ID:",
        Utils.extract_order_id(resp),
        "dry_run=",
        resp.headers.get("X-Public-Dry-Run"),
    )


if __name__ == "__main__":
    main()
