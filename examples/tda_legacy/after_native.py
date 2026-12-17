"""AFTER: Legacy tda-api option spec converted directly to Public.com with ExecutionGuard."""

from public_bot_migrate import (
    ExecutionGuard,
    GuardConfig,
    MockPublicSdkClient,
    to_public_option_symbol,
    translate_schwab_order,
)


def main() -> None:
    tda_symbol = "SPY_121726C720"
    public_osi = to_public_option_symbol(tda_symbol)
    print(f"Converted TDA symbol {tda_symbol} -> Public OSI {public_osi}")

    legacy_spec = {
        "orderStrategyType": "SINGLE",
        "orderType": "LIMIT",
        "price": "0.30",
        "duration": "DAY",
        "orderLegCollection": [
            {
                "instruction": "SELL_TO_OPEN",
                "quantity": 1,
                "instrument": {"symbol": tda_symbol, "assetType": "OPTION"},
            }
        ],
    }

    translated = translate_schwab_order(legacy_spec)
    guard = ExecutionGuard(MockPublicSdkClient(), GuardConfig(live=False, zero_dte_cutoff_et=None))
    result = guard.submit_translated(translated)
    print(f"Preflight passed: submitted={result.submitted} dry_run={result.dry_run} id={result.order_id}")


if __name__ == "__main__":
    main()
