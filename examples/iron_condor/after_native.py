"""AFTER — Path B (native publicdotcom-py + ExecutionGuard): 4-Leg SPY Iron Condor."""

import os
import uuid
from decimal import Decimal

from public_api_sdk import (
    ApiKeyAuthConfig,
    InstrumentType,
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

from public_bot_migrate import ExecutionGuard, GuardConfig


def first_account_if_unset(client: PublicApiClient) -> None:
    """Use the first account when PUBLIC_ACCOUNT_ID is not set: the SDK needs an account for
    account-scoped calls and does not pick one itself."""
    if not client.config.default_account_number:
        client.config.default_account_number = client.get_accounts().accounts[0].account_id

def main() -> None:
    client = PublicApiClient(
        ApiKeyAuthConfig(api_secret_key=os.environ["PUBLIC_API_SECRET_KEY"]),
        config=PublicApiClientConfiguration(default_account_number=os.environ.get("PUBLIC_ACCOUNT_ID")),
    )
    first_account_if_unset(client)
    guard = ExecutionGuard(client, GuardConfig.from_env())

    try:
        inst = OrderInstrument(symbol="SPY", type=InstrumentType.EQUITY)
        exp = client.get_option_expirations(OptionExpirationsRequest(instrument=inst)).expirations[0]
        chain = client.get_option_chain(OptionChainRequest(instrument=inst, expiration_date=exp))

        puts = [p for p in chain.puts if p.bid and p.bid > 0 and p.option_details and p.option_details.greeks]
        calls = [
            c for c in chain.calls if c.bid and c.bid > 0 and c.option_details and c.option_details.greeks
        ]

        sp = min(puts, key=lambda c: abs(Decimal(str(c.option_details.greeks.delta)) - Decimal("-0.20")))
        lp = min(
            puts,
            key=lambda c: abs(
                Decimal(str(c.option_details.strike_price))
                - (Decimal(str(sp.option_details.strike_price)) - Decimal("3"))
            ),
        )
        sc = min(calls, key=lambda c: abs(Decimal(str(c.option_details.greeks.delta)) - Decimal("0.20")))
        lc = min(
            calls,
            key=lambda c: abs(
                Decimal(str(c.option_details.strike_price))
                - (Decimal(str(sc.option_details.strike_price)) + Decimal("3"))
            ),
        )

        credit = max(
            Decimal("0.10"),
            (
                (Decimal(str(sp.option_details.mid_price)) - Decimal(str(lp.option_details.mid_price)))
                + (Decimal(str(sc.option_details.mid_price)) - Decimal(str(lc.option_details.mid_price)))
            ).quantize(Decimal("0.01")),
        )

        legs = [
            OrderLegRequest(
                instrument=LegInstrument(symbol=sp.instrument.symbol, type=LegInstrumentType.OPTION),
                side=OrderSide.SELL,
                open_close_indicator=OpenCloseIndicator.OPEN,
                ratio_quantity=1,
            ),
            OrderLegRequest(
                instrument=LegInstrument(symbol=lp.instrument.symbol, type=LegInstrumentType.OPTION),
                side=OrderSide.BUY,
                open_close_indicator=OpenCloseIndicator.OPEN,
                ratio_quantity=1,
            ),
            OrderLegRequest(
                instrument=LegInstrument(symbol=sc.instrument.symbol, type=LegInstrumentType.OPTION),
                side=OrderSide.SELL,
                open_close_indicator=OpenCloseIndicator.OPEN,
                ratio_quantity=1,
            ),
            OrderLegRequest(
                instrument=LegInstrument(symbol=lc.instrument.symbol, type=LegInstrumentType.OPTION),
                side=OrderSide.BUY,
                open_close_indicator=OpenCloseIndicator.OPEN,
                ratio_quantity=1,
            ),
        ]
        exp_req = OrderExpirationRequest(time_in_force=TimeInForce.DAY)
        pf = PreflightMultiLegRequest(
            order_type=OrderType.LIMIT, expiration=exp_req, quantity=1, limit_price=-credit, legs=legs
        )
        order = MultilegOrderRequest(
            order_id=str(uuid.uuid4()),
            quantity=1,
            type=OrderType.LIMIT,
            limit_price=-credit,
            expiration=exp_req,
            legs=legs,
        )

        res = guard.submit_native_order(order, pf)
        print(f"Strategy={res.preflight.strategy_name} submitted={res.submitted} order_id={res.order_id}")
    finally:
        client.close()


if __name__ == "__main__":
    main()
