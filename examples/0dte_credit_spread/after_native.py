"""AFTER — Path B (native publicdotcom-py + ExecutionGuard): 0DTE Bull Put Credit Spread."""

import os
import uuid
from decimal import Decimal

from public_api_sdk import (
    ApiKeyAuthConfig,
    LegInstrument,
    LegInstrumentType,
    MultilegOrderRequest,
    OpenCloseIndicator,
    OptionChainRequest,
    OptionExpirationsRequest,
    OrderExpirationRequest,
    OrderInstrument,
    OrderLegRequest,
    OrderSide,
    OrderType,
    PreflightMultiLegRequest,
    PublicApiClient,
    PublicApiClientConfiguration,
    TimeInForce,
)

from public_bot_migrate import ExecutionGuard, GuardConfig, normalize_underlying

UNDERLYING = os.environ.get("UNDERLYING", "SPY")  # "SPY", "XSP", or "SPX"
WING_WIDTH = Decimal("30") if UNDERLYING.upper().lstrip("$") == "SPX" else Decimal("3")



def first_account_if_unset(client: PublicApiClient) -> None:
    """Use the first account when PUBLIC_ACCOUNT_ID is not set: the SDK needs an account for
    account-scoped calls and does not pick one itself."""
    if not client.config.default_account_number:
        client.config.default_account_number = client.get_accounts().accounts[0].account_id

def main() -> None:
    secret = os.environ["PUBLIC_API_SECRET_KEY"]
    account_id = os.environ.get("PUBLIC_ACCOUNT_ID")

    client = PublicApiClient(
        ApiKeyAuthConfig(api_secret_key=secret, validity_minutes=60),
        config=PublicApiClientConfiguration(default_account_number=account_id),
    )
    first_account_if_unset(client)
    guard = ExecutionGuard(client, GuardConfig.from_env())

    try:
        sym, itype = normalize_underlying(UNDERLYING)
        inst = OrderInstrument(symbol=sym, type=itype)
        expirations = client.get_option_expirations(OptionExpirationsRequest(instrument=inst))
        nearest_exp = expirations.expirations[0]

        chain = client.get_option_chain(OptionChainRequest(instrument=inst, expiration_date=nearest_exp))
        puts = [
            p
            for p in chain.puts
            if p.bid
            and p.bid > 0
            and p.option_details
            and p.option_details.greeks
            and p.option_details.greeks.delta is not None
        ]
        short_put = min(
            puts,
            key=lambda p: abs(Decimal(str(p.option_details.greeks.delta)) - Decimal("-0.20")),
        )
        short_strike = Decimal(str(short_put.option_details.strike_price))
        long_put = min(
            puts,
            key=lambda p: abs(Decimal(str(p.option_details.strike_price)) - (short_strike - WING_WIDTH)),
        )

        credit = max(
            Decimal("0.05"),
            (
                Decimal(str(short_put.option_details.mid_price))
                - Decimal(str(long_put.option_details.mid_price))
            ).quantize(Decimal("0.01")),
        )
        # Public multi-leg API uses negative limit_price for net credits
        legs = [
            OrderLegRequest(
                instrument=LegInstrument(symbol=short_put.instrument.symbol, type=LegInstrumentType.OPTION),
                side=OrderSide.SELL,
                open_close_indicator=OpenCloseIndicator.OPEN,
                ratio_quantity=1,
            ),
            OrderLegRequest(
                instrument=LegInstrument(symbol=long_put.instrument.symbol, type=LegInstrumentType.OPTION),
                side=OrderSide.BUY,
                open_close_indicator=OpenCloseIndicator.OPEN,
                ratio_quantity=1,
            ),
        ]
        exp_req = OrderExpirationRequest(time_in_force=TimeInForce.DAY)
        preflight_req = PreflightMultiLegRequest(
            order_type=OrderType.LIMIT,
            expiration=exp_req,
            quantity=1,
            limit_price=-credit,
            legs=legs,
        )
        order_req = MultilegOrderRequest(
            order_id=str(uuid.uuid4()),
            quantity=1,
            type=OrderType.LIMIT,
            limit_price=-credit,
            expiration=exp_req,
            legs=legs,
        )

        result = guard.submit_native_order(order_req, preflight_req)
        print(
            f"Strategy={result.preflight.strategy_name} "
            f"submitted={result.submitted} dry_run={result.dry_run} order_id={result.order_id}"
        )
    finally:
        client.close()


if __name__ == "__main__":
    main()
