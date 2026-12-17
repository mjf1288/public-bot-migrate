"""AFTER — Path A (2-line drop-in shim): 0DTE Bull Put Credit Spread on SPY, $XSP, or $SPX."""

import datetime as dt
import os
from zoneinfo import ZoneInfo

from schwab.orders.options import bull_put_vertical_open

from public_bot_migrate import Client, Utils, easy_client  # <-- 1-line swap

UNDERLYING = os.environ.get("UNDERLYING", "SPY")  # Try "$XSP" or "$SPX"
WING_WIDTH = 30.0 if "SPX" in UNDERLYING else 3.0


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
        UNDERLYING,
        contract_type=Client.Options.ContractType.PUT,
        strike_count=12,
        from_date=today,
        to_date=today,
    ).json()

    exp_key = next(iter(chain["putExpDateMap"]))
    puts = [c[0] for c in chain["putExpDateMap"][exp_key].values() if c[0]["bid"] > 0]
    short_put = min(puts, key=lambda c: abs(c["delta"] - (-0.20)))
    target_long_strike = short_put["strikePrice"] - WING_WIDTH
    long_put = min(puts, key=lambda c: abs(c["strikePrice"] - target_long_strike))

    net_credit = max(0.05, round(short_put["mark"] - long_put["mark"], 2))
    spec = bull_put_vertical_open(
        long_put_symbol=long_put["symbol"],
        short_put_symbol=short_put["symbol"],
        quantity=1,
        net_credit=f"{net_credit:.2f}",
    )

    preview = client.preview_order(acct_hash, spec)
    preview.raise_for_status()
    resp = client.place_order(acct_hash, spec)
    resp.raise_for_status()
    print(
        "Order ID:",
        Utils.extract_order_id(resp),
        "dry_run=",
        resp.headers.get("X-Public-Dry-Run"),
    )


if __name__ == "__main__":
    main()
