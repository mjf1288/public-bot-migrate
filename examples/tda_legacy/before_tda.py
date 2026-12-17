"""BEFORE (legacy TD Ameritrade tda-api — retired May 2024): Single-Leg Option Order."""

# Illustrative legacy script (tda-api is no longer functional).
# from tda.auth import easy_client
# from tda.orders.options import option_sell_to_open_limit

LEGACY_TDA_SYMBOL = "SPY_121726C720"  # TDA format: ROOT_MMDDYYCSTRIKE


def legacy_example() -> dict[str, object]:
    return {
        "orderStrategyType": "SINGLE",
        "orderType": "LIMIT",
        "price": "0.30",
        "duration": "DAY",
        "orderLegCollection": [
            {
                "instruction": "SELL_TO_OPEN",
                "quantity": 1,
                "instrument": {"symbol": LEGACY_TDA_SYMBOL, "assetType": "OPTION"},
            }
        ],
    }
