# Schwab-to-Public API Migration Map

Reference table mapping common `schwab-py` (and legacy `tda-api`) options workflows to `public-bot-migrate` (Path A) and native `publicdotcom-py` >= 0.2.2 (Path B).

## Authentication & Client

| `schwab-py` | `public-bot-migrate` (Path A) | Native `publicdotcom-py` (Path B) | Notes |
|---|---|---|---|
| `schwab.auth.easy_client(api_key, app_secret, callback_url, token_path)` | `public_bot_migrate.easy_client(...)` | `PublicApiClient(ApiKeyAuthConfig(api_secret_key=...))` | No OAuth browser callback, no 7-day refresh-token expiry. SDK auto-refreshes access tokens (`validity_minutes` 5–1440). |
| `client.token_age()` | Returns `0.0` | Handled automatically | Remove 7-day token expiry cron/alerts. |
| `client.get_account_numbers()` | Returns `[{"accountNumber": id, "hashValue": id}]` | `client.get_accounts()` | Public uses raw `account_id` directly (no account hashes). |

## Account & Positions

| `schwab-py` | `public-bot-migrate` (Path A) | Native `publicdotcom-py` (Path B) | Notes |
|---|---|---|---|
| `client.get_account(hash, fields=[POSITIONS])` | `securitiesAccount` dict with `currentBalances` + `positions` | `client.get_portfolio(account_id=...)` | Includes equity, buying power, positions, open orders, and multi-leg strategies. |

## Market Data & Option Chains

| `schwab-py` | `public-bot-migrate` (Path A) | Native `publicdotcom-py` (Path B) | Notes |
|---|---|---|---|
| `client.get_quote(sym)` / `get_quotes(syms)` | Schwab quote dict | `client.get_quotes([OrderInstrument(...)])` | `$SPX` / `$XSP` / `$NDX` / `$VIX` map to `InstrumentType.INDEX`. |
| `client.get_option_chain(sym, from_date, to_date, strike_count)` | Loops over expirations and returns `callExpDateMap` / `putExpDateMap` | `get_option_expirations()` + `get_option_chain(OptionChainRequest(...))` | Public returns one expiration per call with Greeks embedded in `option_details.greeks`. |
| `OptionSymbol('SPY', date, 'P', '713').build()` | Accepted as-is (`SPY   261217P00713000`) | Compact OSI: `SPY261217P00713000` | `to_public_option_symbol()` strips spaces, parses legacy TDA `SPY_121726P713`, and remaps `SPX` -> `SPXW`. |

## Orders, Preflight & Status

| `schwab-py` | `public-bot-migrate` (Path A) | Native `publicdotcom-py` (Path B) | Notes |
|---|---|---|---|
| `client.preview_order(hash, spec)` | Translates spec + calls Public preflight | `perform_preflight_calculation` / `perform_multi_leg_preflight_calculation` | Non-mutating cost, BPR, fee, and rebate estimate. |
| `client.place_order(hash, spec)` | Translates + runs `ExecutionGuard` (preflight + dry-run default) | `place_order` / `place_multileg_order` / `place_*_spread` | Multi-leg supports 2–6 legs (max 1 equity leg), `LIMIT` only. `NET_CREDIT` signs `limit_price` negative. |
| `Duration.GOOD_TILL_CANCEL` | Mapped to `TimeInForce.GTD` (60d) with warning | `OrderExpirationRequest(time_in_force=TimeInForce.GTD, expiration_time=...)` | Public supports `DAY` and `GTD` only. |
| `Utils.extract_order_id(resp)` | Reads `Location` header | `resp.order_id` | Public returns `order_id` directly. |
| `client.get_order(id, hash)` | Schwab order dict (`WORKING`, `FILLED`, `CANCELED`) | `client.get_order(order_id)` | Note: async placement may 404 for 1–2s; SDK wait helpers tolerate this. |
| `client.cancel_order(id, hash)` | Calls `sdk.cancel_order` | `client.cancel_order(order_id)` | Asynchronous cancellation. |

## Known Gaps (v1 Out of Scope)
- **No paper account on Public:** Verify offline via `public-bot-migrate verify` (mock SDK), then via live preflight (`--live-preflight`).
- **No `StreamClient` shim:** Use Public's native `client.stream` (WebSocket order/trade push) and `client.price_stream`.
- **No options `OCO` / `TRIGGER`:** Raises `UnsupportedOrderError` with guidance (use equity `OrderClass.BRACKET` or stream-managed exits).
