"""AFTER — Path B (native publicdotcom-py + ExecutionGuard): Covered Call Overlay."""

import os
import uuid
from decimal import Decimal

from public_api_sdk import (
    ApiKeyAuthConfig,
    InstrumentType,
    OpenCloseIndicator,
    OptionChainRequest,
    OptionExpirationsRequest,
    OrderExpirationRequest,
    OrderInstrument,
    OrderRequest,
    OrderSide,
    OrderType,
    PreflightRequest,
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
        portfolio = client.get_portfolio()
        for pos in portfolio.positions:
            if str(pos.instrument.type).upper() != "EQUITY":
                continue
            contracts = int(pos.quantity // 100)
            if contracts < 1:
                continue

            inst = OrderInstrument(symbol=pos.instrument.symbol, type=InstrumentType.EQUITY)
            exp = client.get_option_expirations(OptionExpirationsRequest(instrument=inst)).expirations[0]
            chain = client.get_option_chain(OptionChainRequest(instrument=inst, expiration_date=exp))
            calls = [
                c for c in chain.calls if c.bid and c.bid > 0 and c.option_details and c.option_details.greeks
            ]
            target = min(
                calls, key=lambda c: abs(Decimal(str(c.option_details.greeks.delta)) - Decimal("0.20"))
            )

            opt_inst = OrderInstrument(symbol=target.instrument.symbol, type=InstrumentType.OPTION)
            exp_req = OrderExpirationRequest(time_in_force=TimeInForce.DAY)
            limit_px = Decimal(str(target.option_details.mid_price))

            pf = PreflightRequest(
                instrument=opt_inst,
                order_side=OrderSide.SELL,
                order_type=OrderType.LIMIT,
                expiration=exp_req,
                quantity=Decimal(contracts),
                limit_price=limit_px,
                open_close_indicator=OpenCloseIndicator.OPEN,
            )
            order = OrderRequest(
                order_id=str(uuid.uuid4()),
                instrument=opt_inst,
                order_side=OrderSide.SELL,
                order_type=OrderType.LIMIT,
                expiration=exp_req,
                quantity=Decimal(contracts),
                limit_price=limit_px,
                open_close_indicator=OpenCloseIndicator.OPEN,
            )
            res = guard.submit_native_order(order, pf)
            print(
                f"{pos.instrument.symbol}: {contracts}x {target.instrument.symbol} submitted={res.submitted}"
            )
    finally:
        client.close()


if __name__ == "__main__":
    main()
