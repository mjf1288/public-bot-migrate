"""AFTER — Path A (drop-in shim): Covered Call Overlay on Public.com."""

import datetime as dt
import os
from zoneinfo import ZoneInfo

from schwab.orders.options import option_sell_to_open_limit

from public_bot_migrate import Client, Utils, easy_client  # <-- 1-line swap


def main() -> None:
    client = easy_client(
        api_key=os.environ.get("SCHWAB_API_KEY", "IGNORED"),
        app_secret=os.environ.get("SCHWAB_APP_SECRET", "IGNORED"),
        callback_url=os.environ.get("SCHWAB_CALLBACK_URL", "https://127.0.0.1:8182"),
        token_path=os.environ.get("SCHWAB_TOKEN_PATH", "/tmp/token.json"),
    )
    acct_hash = client.get_account_numbers().json()[0]["hashValue"]
    acct = client.get_account(acct_hash, fields=[Client.Account.Fields.POSITIONS]).json()

    today = dt.datetime.now(ZoneInfo("America/New_York")).date()
    for pos in acct["securitiesAccount"].get("positions", []):
        if pos["instrument"]["assetType"] != "EQUITY":
            continue
        contracts = int(pos["longQuantity"] // 100)
        if contracts < 1:
            continue

        symbol = pos["instrument"]["symbol"]
        chain = client.get_option_chain(
            symbol,
            contract_type=Client.Options.ContractType.CALL,
            strike_count=10,
            from_date=today,
            to_date=today + dt.timedelta(days=7),
        ).json()
        exp_key = next(iter(chain["callExpDateMap"]))
        calls = [c[0] for c in chain["callExpDateMap"][exp_key].values() if c[0]["bid"] > 0]
        target = min(calls, key=lambda c: abs(c["delta"] - 0.20))

        spec = option_sell_to_open_limit(target["symbol"], contracts, f"{target['mark']:.2f}")
        resp = client.place_order(acct_hash, spec)
        resp.raise_for_status()
        print(
            f"Covered call on {symbol} ({contracts}x): {Utils.extract_order_id(resp)} "
            f"dry_run={resp.headers.get('X-Public-Dry-Run')}"
        )


if __name__ == "__main__":
    main()
