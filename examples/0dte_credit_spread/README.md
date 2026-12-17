# Example: 0DTE Bull Put Credit Spread (SPY, XSP, SPXW)

Demonstrates migrating a ~20-delta 0DTE vertical put credit spread from `schwab-py` to Public.com.

## What changes in Path A (drop-in shim)
```diff
-from schwab.auth import easy_client
-from schwab.client import Client
-from schwab.utils import Utils
+from public_bot_migrate import Client, Utils, easy_client
```

Everything else — `bull_put_vertical_open`, `get_option_chain`, `preview_order`, `place_order`, and `Utils.extract_order_id` — stays unchanged.

## Verify offline (zero API keys needed)
```bash
public-bot-migrate scan examples/0dte_credit_spread/before_schwab.py
public-bot-migrate verify examples/0dte_credit_spread/after_shim.py
```

## Notes on index options (XSP and SPXW)
- Set `UNDERLYING="$XSP"` or `UNDERLYING="$SPX"` to run on cash-settled index options.
- Public lists PM-settled index series only, so SPX expirations (including third Fridays) return under `SPXW`.
- XSP carries `$0.00` exchange fee per contract for 9 or fewer contracts (`$0.07` above 9). Stock/ETF options (SPY) earn up to `$0.10` per contract in API rebates with `$0` commissions.
