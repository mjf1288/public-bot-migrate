# tastytrade -> Public migration reference

> **Public side:** the Public columns here are summaries. Where they disagree with `public-target.md` (the kit's own, code-checked description of Public, the SDK and the guard), `public-target.md` wins. Settled facts: every replace creates a new order under the bot-chosen id (the original ends REPLACED); single-leg equity/option entries can carry BRACKET/OTO/OCO exits (take-profit limit, stop-loss stop or stop-limit); multi-leg orders cannot carry exits; trailing stops are not available through the kit. GTC becomes GTD: the kit uses 60 days out, or the option's expiration day if sooner, and Public's cap is 90 days. Bracket exits inherit the entry's time in force and expiration. Refuse a pre-market-only or post-market-only session; don't widen it to EXTENDED.

- **Broker:** tastytrade (formerly tastyworks), Open API (REST + account WebSocket + DXLink market-data WebSocket)
- **Last verified:** 2026-12-17
- **Scope:** Python bots trading US equities and equity options. Futures, future options, crypto (API crypto disabled since release 20260629 [S5]), and event contracts are out of scope for Public. Flag them and refuse.


## Contents
- 1. Official docs to re-check at migration time
- 2. Python surfaces bots use
- 3. Order model mapping
- 4. Order lifecycle
- 5. Things Public cannot express
- 6. Market data, accounts, positions, streaming
- 7. Pitfalls (each one silently changes the order or loses money)
- 8. Sources
- Fact-check (2026-12-17)

## 1. Official docs to re-check at migration time

| What | URL |
|---|---|
| Doc index (agent-first, every page also served as `.md`) | https://developer.tastytrade.com/llms.txt |
| Orders & order types (legs, price-effect, TIF, complex orders) | https://developer.tastytrade.com/docs/concepts/orders-and-order-types.md |
| Order lifecycle (statuses, replace) | https://developer.tastytrade.com/docs/concepts/order-lifecycle.md |
| Multi-leg spreads | https://developer.tastytrade.com/docs/guides/multi-leg-spreads.md |
| Orders reference (OpenAPI: submit, dry-run, PUT/PATCH replace, cancel, search) | https://developer.tastytrade.com/reference/orders |
| Instruments & symbology | https://developer.tastytrade.com/docs/concepts/instruments-and-symbology.md |
| Release notes (breaking changes, Accept-Version) | https://developer.tastytrade.com/docs/release-notes.md |
| API versions | https://developer.tastytrade.com/docs/concepts/api-versions.md |
| OAuth2 | https://developer.tastytrade.com/docs/authentication/oauth2.md |
| Sandbox (cert) | https://developer.tastytrade.com/docs/sandbox.md |
| Streaming (DXLink + account streamer) | https://developer.tastytrade.com/docs/concepts/streaming.md |
| Rate limits | https://developer.tastytrade.com/docs/guides/rate-limits-and-backoff.md |
| tastyware SDK source / releases / docs | https://github.com/tastyware/tastytrade , https://github.com/tastyware/tastytrade/releases , https://tastyworks-api.readthedocs.io/en/latest/ |

## 2. Python surfaces bots use

### 2.1 Libraries

| Package (PyPI) / import | Version (2026-12-17) | Maintainer | Status | Notes |
|---|---|---|---|---|
| `tastytrade` / `import tastytrade`, `from tastytrade import Session, Account, DXLinkStreamer, AlertStreamer` | **13.3.0** (2026-12-13) [S11][S12] | tastyware (Graeme Holliday), community, "unofficial" per pyproject | Active, most-used | Async-only since v12.0.0. Pydantic models. Python >= 3.11. Sends `Accept-Version: 20261012` (not in sandbox) [S12] |
| `tastytrade-sdk` / `from tastytrade_sdk import Tastytrade` | 1.2.0 latest stable on PyPI (uploaded 2025-05-20); 1.3.1a0 pre-release on PyPI (uploaded 2025-10-16) [S25] | tastytrade (official org, A. Mamparo) | **Archived** (GitHub `archived: true`, last push 2026-03-13; README archive notice) [S13] | Thin REST wrapper: `tasty.api.post('/accounts/.../orders', data={...})` with raw dasherized JSON. `tasty.market_data.subscribe(...)` |
| `tastyworks-api` / `import tastyworks` | 4.3.0 (2022-05-12) | tastyware (predecessor of `tastytrade`) | Dead. Used `/sessions` login, which is decommissioned [S5] | Bot cannot work today; migrate logic only |
| `tastytrade-api` (peter-oroszvari) | 1.1.2 (2023-05-03) | community | Dead | Same as above |
| Raw REST (`requests`/`httpx`/`aiohttp`) + `websockets` | n/a | n/a | Common | Look for the hosts below and dasherized JSON |

### 2.2 tastyware `tastytrade` version eras (recognise which one the bot targets)

| Era | Session/auth | Order price sign | Sync/async | Streamer classes |
|---|---|---|---|---|
| <= v6.x | `ProductionSession(login, pw)` / `CertificationSession` [S14][S23] | `price=Decimal('10')` positive **plus** `price_effect=PriceEffect.DEBIT/CREDIT` | sync | `DataStreamer`, `AlertStreamer` (v6.0 source) [S23] |
| v7.x | `ProductionSession` / `CertificationSession` (v7.0 source) [S23] | same (explicit `price_effect`) | sync | `DXFeedStreamer`, `DXLinkStreamer`, `AccountStreamer` (v7.0 source) [S23] |
| v8.x | `Session(login, password, ..., is_test=False)` (v8.0 source) [S23] | same as above (explicit `price_effect`) [S14] | sync only (no `a_` methods in v8.0 or v8.5 source) [S23] | `DXLinkStreamer`, `AccountStreamer`; `subscribe(EventType.QUOTE, [...])` [S23] |
| v9.0 - v10.x | `Session(login, pw)`; `OAuthSession` added v9.11 [S15] | **signed price on requests and responses: negative = debit, positive = credit** (PR #169). `NewOrder.price_effect` became a read-only computed field; `PlacedOrder.price` signed by a validator [S15][S23] | sync + `a_`-prefixed async variants (v9.0, PR #168) [S15] | `DXLinkStreamer`, `AlertStreamer`; `subscribe(Quote, [...])` (v9.0, PR #170) [S15] |
| v11.x | `Session(client_secret, refresh_token)` OAuth only (user/pw removed) [S16] | signed | sync + async | same |
| v12.x | same; optional args fall back to env `TT_SECRET`, `TT_REFRESH` (v12.1) [S17] | signed | **async-only** (v12.0) [S16] | same (v13.1 switched the HTTP client from httpx to httpx2 [S11]) |
| v13.x (current) | same; `PaperSession(api_key)` (tastyware's paid paper API, env `TW_API_KEY`) [S12] | signed (same convention as v9+). v13.0 replaced the computed `price_effect`/`value_effect` fields on request models with a serializer; response models were already signed since v9. New classes `LimitOrder`, `MarketOrder`, `StopOrder`, `StopLimitOrder`, `NotionalOrder`, `OCOOrder`, `OTOOrder`, `OTOCOOrder`; `NewOrder`/`NewComplexOrder` marked `@deprecated` in source [S11][S12] | async | same |

### 2.3 Authentication (to recognise and delete)

- Only OAuth2 works. `POST /sessions` (username/password, remember-token) fully decommissioned in release 20260211 [S5]. A bot still using it is already broken.
- Flow: `POST https://api.tastyworks.com/oauth/token` with JSON `{"grant_type":"refresh_token","refresh_token":...,"client_secret":...}`. Returns a 15-minute JWT `access_token`. Refresh token never expires and is not rotated [S4].
- Every request needs `Authorization: Bearer <token>` and a `User-Agent: product/version` header (missing UA -> 401) [S4][S19].
- Personal grants: client secret + refresh token from my.tastytrade.com -> API -> OAuth Applications [S4].
- Env vars seen in code: `TT_SECRET`, `TT_REFRESH` (tastyware >= 12.1) [S12]; `TT_CLIENT_ID`, `TT_CLIENT_SECRET`, `TT_REFRESH_TOKEN`, `API_BASE_URL` (tastytrade-sdk) [S13]; `TW_API_KEY` (tastyware paper) [S12]; older bots: `TASTY_USERNAME`/`TASTY_PASSWORD`-style names (free-form, unconfirmed naming).
- Account streamer auth: `"auth-token": "Bearer <access_token>"` in each message [S6]. DXLink auth: separate 24-hour quote token from `GET /api-quote-tokens` [S6].
- Remove all of the above. Replace with the Public SDK client built by the safety layer. Do not port token-refresh loops.

### 2.4 How to recognise tastytrade in code

| Signal | Examples |
|---|---|
| Imports | `tastytrade`, `tastytrade.order`, `tastytrade.instruments`, `tastytrade.dxfeed`, `tastytrade.utils.get_tasty_monthly`, `tastytrade_sdk`, `tastyworks` |
| Classes | `Session`, `ProductionSession`, `CertificationSession`, `PaperSession`, `Account`, `NewOrder`, `LimitOrder`, `OTOCOOrder`, `NewComplexOrder`, `Leg`, `OrderAction.BUY_TO_OPEN`, `PriceEffect.CREDIT`, `OrderTimeInForce.GTC`, `Option`, `Equity`, `NestedOptionChain`, `get_option_chain`, `DXLinkStreamer`, `AlertStreamer`, `AccountStreamer` (v7-v8), `DXFeedStreamer` (v7), `DataStreamer` (<= v6), `OAuthSession` (v9.11-v10) |
| Hosts | `api.tastyworks.com`, `api.cert.tastyworks.com` (sandbox), `streamer.tastyworks.com`, `streamer.cert.tastyworks.com`, `tastyware.dev/api` (tastyware paper), `api.tastytrade.com` (old default in tastytrade-sdk) [S3][S12][S13]; DXLink URL comes from `dxlink-url` in the quote-token response (do not hard-code) [S6] |
| JSON | dasherized keys: `order-type`, `time-in-force`, `price-effect`, `instrument-type`, `gtc-date`, `stop-trigger`, `external-identifier`, `account-number` |
| Strings | `"Buy to Open"`, `"Sell to Close"`, `"Equity Option"`, `"Debit"`, `"Credit"`, `"GTC Ext"`, OCC symbols with spaces like `"SPY   261218P00600000"`, streamer symbols like `".SPY261218P600"` |
| Account numbers | `5W...` style (e.g. `5WT00000`) [S6] |

## 3. Order model mapping

### 3.1 Request shape (raw REST)

`POST /accounts/{account_number}/orders` (dry-run: `/orders/dry-run`, same body). Required: `order-type`, `time-in-force`, `legs`. Leg required: `action`, `instrument-type`, `symbol`; `quantity` required except Notional Market [S1][S2].

| tastytrade field | Meaning | Public mapping |
|---|---|---|
| `legs[].action` | `Buy to Open`, `Sell to Open`, `Buy to Close`, `Sell to Close` (`Buy`/`Sell` futures only) | side BUY/SELL + open/close OPEN/CLOSE (options). Equity: drop open/close; `Sell to Open` on equity = short sale (see pitfalls) |
| `legs[].instrument-type` | `Equity`, `Equity Option` (also Future, Future Option, Cryptocurrency, Event Contract...) | EQUITY / OPTION; anything else -> refuse |
| `legs[].quantity` | **absolute** quantity per leg, positive, string decimal; whole contracts for options | single-leg: order quantity. multi-leg: see 3.4 (gcd -> order qty, leg qty / gcd -> ratio) |
| `legs[].symbol` | ticker or OCC 21-char symbol with spaces | ticker or compact OSI (3.6) |
| `order-type` | `Limit`, `Market`, `Stop`, `Stop Limit`, `Marketable Limit`, `Notional Market` (OpenAPI enum); the concepts page also names `Liquidity Allocation` [S1][S2] | LIMIT, MARKET, STOP, STOP_LIMIT; `Marketable Limit` -> unconfirmed semantics, refuse or ask; `Notional Market` -> refuse (Public order has share quantity; dollar-amount equity orders not in target facts); `Liquidity Allocation` -> refuse |
| `price` | limit price, **unsigned** string, per share / per spread unit (net) | LIMIT price; for multi-leg apply sign from `price-effect` (3.3) |
| `price-effect` | `Debit` (you pay) / `Credit` (you receive). Required with `price` | sign of Public net price: Debit -> positive, Credit -> negative |
| `stop-trigger` | stop price for Stop / Stop Limit | stop price |
| `time-in-force` | `Day`, `GTC`, `GTD`, `Ext`, `Ext Overnight`, `GTC Ext`, `GTC Ext Overnight`, `IOC` [S2] | see 3.7 |
| `gtc-date` | expiry `yyyy-mm-dd`, only with `GTD` [S2] | GTD expiration (must be <= 90 days ahead) |
| `external-identifier` | client tag, echoed back; API does **not** dedupe [S1] | Public client order id / idempotency mechanism of the safety layer |
| `source`, `automated-source`, `partition-key`, `preflight-id` | metadata | drop |
| `rules` (`route-after`, `cancel-at`, `conditions[]` with `gte`/`lte` on `last` price of a symbol, action `route`/`cancel`) [S2] | time- and price-conditional routing | **not expressible**: see section 5 |
| `advanced-instructions.strict-position-effect-validation` (default `false`) [S2] | official spec: "If the order should be rejected the open/close position effect is not valid", default `false` [S2]. tastyware docstring adds that when false the API turns a closing order whose position is gone into an opening order (not stated by tastytrade: unconfirmed) [S12] | Public CLOSE leg: do not silently convert; verify position first (pitfall P5) |

Limits: equity orders 1 leg; equity-option orders up to **4 legs**; two legs may not share a symbol [S1][S7]. Market orders: single leg only, TIF not GTC [S1]. Whether an equity leg may be combined with option legs (covered call / buy-write) in one tastytrade order: **unconfirmed** (docs say "Equity ... orders are limited to 1 leg") [S1].

### 3.2 Single-leg

| Case | tastytrade (raw) | tastyware v13 SDK | Public |
|---|---|---|---|
| Buy 100 AAPL limit 175.25 day | `{"order-type":"Limit","price":"175.25","price-effect":"Debit","time-in-force":"Day","legs":[{"instrument-type":"Equity","symbol":"AAPL","quantity":100,"action":"Buy to Open"}]}` [S8] | `LimitOrder(price=Decimal("-175.25"), legs=[eq.build_leg(100, OrderAction.BUY_TO_OPEN)])` | equity, BUY, qty 100, LIMIT 175.25, DAY, CORE |
| Sell to close 1 option, market | `order-type: Market`, no price, leg `Sell to Close` | `MarketOrder(legs=[opt.build_leg(1, OrderAction.SELL_TO_CLOSE)])` | option, SELL, CLOSE, qty 1, MARKET, DAY |
| Stop | `order-type: Stop`, `stop-trigger` | `StopOrder(stop_trigger=Decimal(...))` | STOP, stop price |
| Stop limit | `price` + `price-effect` + `stop-trigger` | `StopLimitOrder(price=..., stop_trigger=...)` | STOP_LIMIT |

Single-leg rule: `price-effect` must match the action (buy = Debit, sell = Credit); mismatch -> 422 `cant_buy_for_credit` [S1][S8]. Public single-leg limit prices are positive: take `abs()`.

### 3.3 Net price sign: the one place to get right

| Source | Debit (you pay 1.25) | Credit (you receive 1.25) |
|---|---|---|
| Raw REST | `"price":"1.25","price-effect":"Debit"` | `"price":"1.25","price-effect":"Credit"` |
| tastyware <= v8 | `price=Decimal('1.25'), price_effect=PriceEffect.DEBIT` | `price=Decimal('1.25'), price_effect=PriceEffect.CREDIT` |
| tastyware >= v9 (requests) | `price=Decimal('-1.25')` | `price=Decimal('1.25')` [S12][S15] |
| tastyware >= v13 responses (`PlacedOrder.price`) | `-1.25` | `1.25` [S12] |

Note: the readthedocs v9.6/v10.3.0 pages print sample `PlacedOrder` output with unsigned `price` and a `price_effect` field [S18]. That sample output is stale: the v9.0, v10.3.0 and v12.3.0 source has no `price_effect` field on `PlacedOrder` and signs `price` from the raw `price-effect` [S23]. Trust the source, not the sample output.
| tastyware v9-v12 responses (`PlacedOrder.price`) | `-1.25` (signed by `set_sign_for` validator since v9.0) [S23] | `1.25` |
| tastyware <= v8 responses | `price=1.25` + `price_effect=Debit` (unsigned) [S23] | `price=1.25` + `price_effect=Credit` |
| **Public multi-leg** | **+1.25** | **-1.25** |

**tastyware SDK sign is the OPPOSITE of Public's.** Mapping: `public_net_price = -tastyware_price` (v9+), or `+price if price_effect == Debit else -price` (raw / <= v8). Edge: tastyware serializes `price=0` with no `price-effect` (get_sign returns None for 0) [S12]; treat a zero-priced spread as "even" and confirm with the user.

### 3.4 Multi-leg quantities and worked credit-spread example

tastytrade has no order-level quantity: each leg carries its absolute contract count; `price` is the net per one spread unit. The official docs say only that `price` is the net debit/credit across all legs [S7]. The tastyware docs state that price is per quantity, not the total, and that a 4:2 ratio spread is priced like a 2:1 [S24]; SDK `average_fill_price` divides net fills by `size` or the gcd of leg quantities [S12]. Not stated by tastytrade itself: unconfirmed, confirm with a dry run. Public: `order.quantity = gcd(leg quantities)`, `leg.ratio = leg.quantity / gcd`.

Example: sell 2 SPY Jan-15-2027 600/595 put credit spreads for 1.25 credit, Day.

tastytrade raw REST:
```json
{"order-type":"Limit","time-in-force":"Day","price":"1.25","price-effect":"Credit",
 "legs":[
  {"instrument-type":"Equity Option","symbol":"SPY   270115P00600000","quantity":2,"action":"Sell to Open"},
  {"instrument-type":"Equity Option","symbol":"SPY   270115P00595000","quantity":2,"action":"Buy to Open"}]}
```
tastyware v13: `LimitOrder(time_in_force=OrderTimeInForce.DAY, price=Decimal("1.25"), legs=[short_put.build_leg(2, OrderAction.SELL_TO_OPEN), long_put.build_leg(2, OrderAction.BUY_TO_OPEN)])` (positive = credit).

Public equivalent: multi-leg, LIMIT, DAY, quantity **2**, net price **-1.25**, legs: `SPY270115P00600000` SELL OPEN ratio 1; `SPY270115P00595000` BUY OPEN ratio 1.

Ratio example: tastytrade legs 3 x BTO and 6 x STO -> Public quantity 3, ratios 1 and 2. Never copy leg quantities into Public ratios unchanged (would multiply size).

### 3.5 Open/close (position effect)

- Encoded in `action` (`... to Open` / `... to Close`); always present on equity and option legs (only futures use bare `Buy`/`Sell`) [S2].
- tastytrade default (`strict-position-effect-validation=false`): a closing order whose position no longer exists is converted to an opening order (per tastyware docstring only; the official spec says only that strict mode rejects an order whose open/close effect is not valid, so the auto-open behaviour is unconfirmed) [S2][S12]. A bot may rely on this unknowingly. On Public, check the position before sending a CLOSE leg; never emit OPEN as a fallback.

### 3.6 Symbols

| Format | Example | Where |
|---|---|---|
| OCC (tastytrade order/position symbol) | `SPY   261218P00600000` = root padded to 6 chars + `yymmdd` + C/P + strike x1000 8 digits [S3] | orders, positions, instruments |
| DXLink streamer symbol (options) | `.SPY261218P600`, `.SPXW261218C6025.5` style: `.` + root + yymmdd + C/P + strike without padding, decimals kept [S12] | streaming only; get from `streamer-symbol` field [S6] |
| Equity | `AAPL`, `BRK/A` (slash class shares; docs example) [S3] | |
| Index | `SPX` (quotes param `index=SPX`) [S9] | |
| Futures / future options | `/ESZ6`, `./ESZ6 E1AZ6 261207P3720` [S3] | refuse (out of scope) |

Conversion to compact OSI: OCC -> remove spaces (`symbol.replace(" ", "")`) -> `SPY261218P00600000`. Streamer -> OCC: use tastyware `Option.streamer_symbol_to_occ()` logic (strike int part zfill 5, decimals ljust 3) [S12] then remove spaces. Class-share equities: `BRK/B` -> check Public's ticker format (likely `BRK.B`; unconfirmed here). URL-encode spaces and `/` only in tastytrade paths [S3]; Public needs no padding.

Index options: SPX monthly (AM-settled) root `SPX`, weeklies/dailies (PM-settled) root `SPXW` [S3 example `SPXW  220520C04025000`]. `GET /option-chains/SPX/nested` returns a list with one chain per root; each expiration carries `settlement-type` and `expiration-type` [S12]. Keep the root exactly (SPX vs SPXW are different contracts and settlement). Also XSP, RUT/RUTW, VIX/VIXW, NDX/NDXP (same rule, verify the root in the chain). Whether Public supports a given index root: check Public instruments before migrating.

### 3.7 Time in force and sessions

| tastytrade TIF | Meaning | Public |
|---|---|---|
| `Day` | until regular close [S1] | DAY, session CORE |
| `GTC` | until filled/cancelled [S1] | **GTD** with expiration = today + 90 days max; tell user GTC semantics change; re-place on expiry if needed |
| `GTD` + `gtc-date` | until date [S1] | GTD; if `gtc-date` > 90 days ahead -> clamp and warn (or refuse) |
| `Ext` | day order that also works in pre/post-market. tastytrade.com (updated 2026-12-01): pre-market 6:00-8:30 CT, post-market 3:00-7:00 CT, eligible stocks/ETFs, limit orders only [S22]. The API docs do not tie the `Ext` enum to these hours: unconfirmed | DAY + session EXTENDED (equity only, LIMIT only) |
| `GTC Ext` | GTC + extended hours | GTD + EXTENDED |
| `Ext Overnight`, `GTC Ext Overnight` | include overnight session (SDK enum `OVERNIGHT`/`GTC_OVERNIGHT` added v12.2.0) [S17]. tastytrade.com lists 24-hour stock/ETF trading Sun 7:00 PM - Fri 7:00 PM CT for S&P 500 and Nasdaq-100 stocks and select ETFs [S22]; mapping of these enums to that session is unconfirmed | DAY/GTD + TWENTY_FOUR_HOURS (equity only). Unconfirmed on Public side: the local `public_api_sdk` `EquityMarketSession` enum has only `CORE` and `EXTENDED`; check the Public target facts before emitting TWENTY_FOUR_HOURS |
| `IOC` | immediate or cancel [S2] | **not in Public TIF list**: refuse, or emulate (LIMIT DAY + cancel after N seconds, user must approve) |

Options in extended sessions: limited products (NYSE American/Cboe early 7:30-9:25 ET and late 4:00-4:15 ET option sessions launched week of 2026-10-22; tastytrade Global Trading Hours: SPX/XSP/VIX/RUT options 7:15 PM-8:25 AM CT, select ETF/equity options 6:30-8:25 AM CT plus curb) [S20][S22]. Which API `time-in-force` a tastytrade bot used for GTH option orders is unconfirmed. Public sessions apply to equity; send option orders as DAY/CORE and refuse option `Ext*` TIFs.

## 4. Order lifecycle

### 4.1 Placement response

`POST /orders` returns `data.order` (with `id`, `status` often `Routed`, echoed `external-identifier`) plus `buying-power-effect`, `fee-calculation`, `warnings`, `errors` [S2][S8]. tastyware: `response.order.id`. Dry-run returns the same envelope without an id (v13 `UnplacedOrder`; before v13 `id=-1`) [S11]. Preflight failure = HTTP 422 `preflight_check_failure` with `errors[]` [S1].

**tastyware `Account.place_order(session, order, dry_run=True)`: dry_run DEFAULTS TO TRUE** in v13.3.0 source and also in v8.0 source (checked) [S12][S23]; treat it as the default in every tastyware version. A bot calling `place_order(session, order)` never traded. Map dry-run calls to Public preflight, live calls (`dry_run=False`) to place. Do not turn a dry-run call into a live order.

### 4.2 Status mapping

| tastytrade status | Phase [S7b] | Public status |
|---|---|---|
| `Received` | submission (often market closed) | NEW |
| `Routed`, `In Flight` | submission | NEW |
| `Contingent` | waiting on trigger / replacement waiting | NEW (no exact match; complex/replace only) |
| `Live` | working | NEW, or PARTIALLY_FILLED if any leg `fills` present / `remaining-quantity` < `quantity` (tastytrade has no partial status) |
| `Cancel Requested` | working | PENDING_CANCEL |
| `Replace Requested` | working (original being replaced) | PENDING_REPLACE |
| `Filled` | terminal (fills may lag ms; re-fetch) [S7b] | FILLED |
| `Cancelled` | terminal | CANCELLED (if `replacing-order-id` set: REPLACED) |
| `Expired` | terminal | EXPIRED |
| `Rejected` (`reject-reason`) | terminal | REJECTED |
| `Removed`, `Partially Removed` | terminal, admin action | CANCELLED (flag to user) |

### 4.3 Cancel

- `DELETE /accounts/{acct}/orders/{id}` -> `Cancel Requested` -> `Cancelled`; 422 if already terminal [S2]. Asynchronous, like Public. tastyware: `account.delete_order(session, id)`.
- Complex: `DELETE /complex-orders/{complex_id}` (complex id, not a component id) [S2].

### 4.4 Replace / modify

- `PUT /orders/{id}` or `PATCH /orders/{id}`: **only `price`, `order-type`, `time-in-force` may change** (operation descriptions) [S2]. The request body schema has no `legs` field (so legs and quantity cannot change); it does accept `gtc-date`, `stop-trigger`, `price-effect`, `value`, `rules`, `external-identifier`, but whether changing `gtc-date`/`stop-trigger` is accepted is unconfirmed [S2]. Any fill of the original aborts the replace [S2].
- Creates a **new order with a new id**: original goes `Replace Requested` -> `Cancelled` and gets `replacing-order-id`; the new one has `replaces-order-id`, sits `Contingent` until the original cancels [S2][S7b]. tastyware `account.replace_order(session, old_id, new_order)` returns the new `PlacedOrder` (legs excluded from body) [S12]; `follow_order` chains replaces using the new id [S12].
- Public cancel-and-replace also creates a **new order**: the bot supplies the new id up front (the guard sends `translated.order_id` as Public's `requestId`), and the original ends `REPLACED`. Migrated bot: keep the id-swap logic, but take the new id from `GuardResult.order_id`. Public replace can also change quantity; tastytrade bots did cancel + new order for that, and the guard may now do it atomically (behaviour change: note it).
- Dry-run of an edit: `POST /orders/{id}/dry-run` -> Public preflight of the replacement.

### 4.5 Queries

| tastytrade | Notes | Public |
|---|---|---|
| `GET /orders/{id}`; tastyware `get_order` | any age | get_order (only 30 days: keep local state for older ids) |
| `GET /orders/live`; `get_live_orders` | today's orders in any status + still-working GTC [S2] | list open/today orders |
| `GET /orders?start-date=...`; `get_order_history` | `start-date` or `start-at` **required** since order-api 20261012 (400 otherwise); requests without `Accept-Version` get 20250813, which is deprecated and will be removed on or after 2027-04-12 [S5]. tastyware v13.3.0 always sends one: it defaults `start_date` to the account-open date minus 1 day [S12] | order history (30-day window) |
| `GET /complex-orders[/live|/{id}]` | | n/a (refuse complex) |

## 5. Things Public cannot express

| tastytrade feature | Public | What the migrated bot does |
|---|---|---|
| OTOCO / OTO / OCO with **single-leg** equity or option entry, LIMIT take-profit + STOP stop-loss | BRACKET / OTO / OCO with take_profit limit and/or stop_loss stop; entry LIMIT or MARKET, CORE session, whole qty | Map. Check: entry TIF/session CORE, whole quantity, exit is `Stop` (a `Stop Limit` stop-loss has no Public equivalent: ask user to accept STOP or refuse). OTO with up to 3 triggered orders [S1] -> only one TP + one SL map |
| OTOCO with 2-3 OCO pairs (4 or 6 `orders`) [S1] (note: tastytrade rejects `Market` orders inside OTOCO `orders`; BLAST is deprecated and unsupported) | no | refuse; or one bracket and monitor the rest via stream |
| Any complex order whose trigger is multi-leg | multi-leg cannot carry exits | place spread, then manage exits in bot (stream fills, then place closing spread) |
| Standalone OCO on existing position | OCO (single leg) | map if single-leg; multi-leg -> monitor and send |
| PAIRS (ratio-price-triggered) [S1] | no | refuse |
| `rules`: `route-after`, `cancel-at`, price `conditions` (route/cancel when `last` crosses threshold) [S2] | no | bot-side scheduler / price-stream trigger, user approval required |
| `IOC` TIF | no | refuse or emulate (see 3.7) |
| `GTC` / far `GTD` | GTD <= 90 days | clamp + re-place |
| `Marketable Limit`, `Notional Market` | no | refuse (or convert notional to whole shares only with user approval) |
| Trailing stop | not in tastytrade API enums either [S2] | n/a; if bot emulates trailing by replace loops, keep as bot logic |
| Market multi-leg | tastytrade disallows too [S1]; Public LIMIT only | n/a |
| More than 4 legs | tastytrade max 4; Public max 6 | n/a |
| Fractional equity (`is-fractional-quantity-eligible`, decimal qty) [S3] | not covered in target facts | refuse non-integer quantities unless Public fractional confirmed |
| Futures, future options, crypto, event contracts | no | refuse |
| `strict-position-effect-validation=false` auto open | no | verify position, never auto-open |

## 6. Market data, accounts, positions, streaming

| Bot need | tastytrade (REST / tastyware) | Public concept |
|---|---|---|
| Accounts | `GET /customers/me/accounts` (`authority-level` owner/trade-only/read-only) [S10]; `Account.get(session)` | accounts list |
| Balances | `GET /accounts/{a}/balances` (`net-liquidating-value`, `derivative-buying-power`, `equity-buying-power`, `cash-balance`) [S10b]; `account.get_balances` | portfolio/buying power |
| Positions | `GET /accounts/{a}/positions`: `quantity` + `quantity-direction` Long/Short/Zero, `multiplier`, `average-open-price`, `close-price` [S10b]; `account.get_positions` (v13 `average_open_price` etc.) | portfolio positions (convert OCC symbol to OSI; short sign handling) |
| Quote snapshot | `GET /market-data/by-type?equity=...&equity-option=...&index=SPX` max **100 symbols total**; returns 502 in sandbox [S9][S3]; `get_market_data_by_type` | quotes |
| Option chain | `GET /option-chains/{sym}/nested` (strikes with call/put OCC symbols, `streamer-symbol`), `/compact`, detailed; tastyware `get_option_chain` -> `dict[date, list[Option]]`, `NestedOptionChain.get` | option chain / expirations |
| Greeks / IV | DXLink `Greeks` events; `GET /market-metrics` (IV rank etc.) [S6] | option greeks endpoint |
| Historical bars | no REST bars; DXLink `Candle` (`AAPL{=5m}`, `fromTime`) [S6]; tastyware `subscribe_candle` | price history |
| Market hours | `GET /market-time/equities/sessions/current` [S5idx]; tastyware `is_market_open_now()` uses NYSE calendar [S12] | market clock (keep tz-aware NY time) |
| Live quotes | DXLink: `GET /api-quote-tokens` (24h token, `dxlink-url`) -> WS `SETUP`/`AUTH`/`CHANNEL_REQUEST`/`FEED_SETUP`/`FEED_SUBSCRIPTION`/`KEEPALIVE` (60 s timeout) [S6]; tastyware `DXLinkStreamer.subscribe(Quote, [...])`, `listen(Quote)` | Public price stream |
| Order/fill updates | account streamer `wss://streamer.tastyworks.com`: `connect` with account numbers + `heartbeat` 2s-1m; full `Order` objects pushed [S6]; tastyware `AlertStreamer.subscribe_accounts`, `listen(PlacedOrder)` | Public order/trade websocket |
| Transactions | `GET /accounts/{a}/transactions`; `account.get_history` | history/activity |
| Buying-power check | `POST /orders/dry-run` (`buying-power-effect`, `fee-calculation`); `get_order_buying_power_effect` | preflight |

## 7. Pitfalls (each one silently changes the order or loses money)

| # | Pitfall | Fix |
|---|---|---|
| P1 | tastyware v9+ price sign (negative = debit) is the **opposite** of Public's (positive = debit) [S15] | `public = -tw_price`; unit-test with one debit and one credit spread |
| P2 | Raw REST and tastyware <= v8 send unsigned `price` + `price-effect`; dropping `price-effect` loses credit/debit | derive sign from `price-effect`, never from leg actions alone |
| P3 | <= v8 response objects unsigned + `price_effect`; v9+ responses signed (negative = debit) [S23]: P&L code that reads `order.price` changes meaning across the v8 -> v9 boundary. Do not trust readthedocs sample output for v9/v10 (stale) | identify SDK version from requirements/lockfile before mapping |
| P4 | `place_order(..., dry_run=True)` is the default [S12] | preserve dry-run vs live intent exactly |
| P5 | Closing order auto-converted to opening when position missing (default non-strict) [S12] | verify position before CLOSE; refuse rather than open |
| P6 | Leg quantities are absolute; Public uses ratios x order quantity | gcd reduce; assert `ratio*qty == original leg qty` |
| P7 | Price is per share / per spread unit, not total. The old tastyware example comment ("limit price, $10/share for a total value of $50" on a 5-share leg) is consistent with this [S15]; tastyware docs: per quantity, ratio spreads priced at the reduced ratio [S24] | never multiply by quantity or 100 in limit price |
| P8 | Option multiplier: position `multiplier` (usually 100) and `shares-per-contract`; adjusted options (deliverables) differ [S10b][S12] | read multiplier from Public instrument, not constant 100 |
| P9 | SPX vs SPXW (AM vs PM settlement, different last trading time) | keep root verbatim from the OCC string; check `settlement-type` |
| P10 | OCC spaces: `SPY   261218...` vs compact; stripping wrong chars or keeping spaces breaks the symbol; strike x1000 | strip spaces only; validate regex `^[A-Z0-9]{1,6}\d{6}[CP]\d{8}$` |
| P11 | Streamer symbols (`.SPY261218P600`) are not order symbols | never send streamer symbols to order endpoints; convert |
| P12 | GTC -> GTD 90 days; IOC unsupported; `Ext*` TIFs map to sessions | explicit mapping table; warn user |
| P13 | Replace makes a new id on both, but on Public the bot picks it (`GuardResult.order_id`) and there is no `Contingent` stage. Bots waiting for `Contingent` or reading `replaces-order-id` from the response will break or double-place | rewrite replace handling to track `GuardResult.order_id` |
| P14 | Replace cannot change quantity on tastytrade; bots cancel + re-place. On Public do not leave the original live while placing the new one (cancel is async: wait for CANCELLED) | wait for terminal status before re-placing |
| P15 | No dedupe: bots using `external-identifier` + history polling (tastyware `_place_order_safe`) [S1][S12] | map to Public idempotency/client order id; never blind-retry |
| P16 | No PARTIALLY_FILLED status on tastytrade; `Filled` can arrive before all leg fills are visible [S7b] | Public reports PARTIALLY_FILLED: handle it in state machine |
| P17 | Time zones: tastyware helpers use America/New_York; API timestamps UTC with `Z` or `+00:00`; session open 13:30/14:30 UTC by DST [S21] | tz-aware datetimes; read sessions from API |
| P18 | `get_tasty_monthly()` / `get_third_friday()` may return Thursday on holidays (since v13.2.3) [S11] | keep expiry selection logic but validate expiry exists in Public chain |
| P19 | Sandbox `api.cert.tastyworks.com` uses separate credentials, resets every 24 h, REST quote/market-data routes return 502 (one observation of a delayed DXLink feed working), fills from simulator, scripted tickers (`NAT` reject, `TK` rest, `SWBI` fill) [S3]; tastyware `PaperSession` hits `tastyware.dev`, not tastytrade | identify whether bot ran live or paper; map paper runs to Public safety-layer dry mode, not live |
| P20 | Rate limits: REST 429 without headers; ~8 h IP block on failed logins; DXLink 5 sessions, 25k subs, 100 Candle subs, 10k changes/min [S19] | don't port tight polling loops; use Public streams |
| P21 | `Sell to Open` on an equity leg = short sale | confirm short intent; Public short handling may differ |
| P22 | `price=0` spread: tastyware sends no `price-effect` [S12] | treat explicitly as even; confirm |
| P23 | Order search without `start-date` 400s on order-api 20261012; without `Accept-Version` the server serves old 20250813 [S5] | irrelevant after migration; but bot's history-based logic must use Public's 30-day window |
| P24 | Crypto disabled via API; futures not on Public | refuse those code paths |

## 8. Sources

1. [S1] Orders & Order Types - https://developer.tastytrade.com/docs/concepts/orders-and-order-types.md
2. [S2] Orders OpenAPI (submit, dry-run, PUT/PATCH replace, DELETE, enums, `rules`, `advanced-instructions`, `replaces-order-id`) - https://developer.tastytrade.com/reference/orders (saved as raw/tt/orders.json)
3. [S3] Sandbox - https://developer.tastytrade.com/docs/sandbox.md ; Instruments & Symbology - https://developer.tastytrade.com/docs/concepts/instruments-and-symbology.md
4. [S4] OAuth2 - https://developer.tastytrade.com/docs/authentication/oauth2.md
5. [S5] Release notes - https://developer.tastytrade.com/docs/release-notes.md ; API versions - https://developer.tastytrade.com/docs/concepts/api-versions.md ; doc index [S5idx] https://developer.tastytrade.com/llms.txt
6. [S6] Streaming - https://developer.tastytrade.com/docs/concepts/streaming.md
7. [S7] Multi-leg spreads - https://developer.tastytrade.com/docs/guides/multi-leg-spreads.md ; [S7b] Order lifecycle - https://developer.tastytrade.com/docs/concepts/order-lifecycle.md
8. [S8] Place an equity order - https://developer.tastytrade.com/docs/guides/place-an-equity-order.md
9. [S9] Market data - https://developer.tastytrade.com/docs/concepts/market-data.md
10. [S10] Accounts & customers - https://developer.tastytrade.com/docs/concepts/accounts-and-customers.md ; [S10b] Positions & balances - https://developer.tastytrade.com/docs/concepts/positions-and-balances.md
11. [S11] tastyware releases - https://github.com/tastyware/tastytrade/releases ; PyPI JSON - https://pypi.org/pypi/tastytrade/json
12. [S12] tastyware source v13.3.0 (commit f7efc4e, 2026-12-13): `tastytrade/__init__.py`, `order.py`, `account.py`, `session.py`, `instruments.py`, `utils.py`, `streamer.py`, `paper.py` - https://github.com/tastyware/tastytrade
13. [S13] tastytrade-sdk-python (archived) - https://github.com/tastytrade/tastytrade-sdk-python ; https://pypi.org/project/tastytrade-sdk/
14. [S14] tastyware README at v6.1 and v8.0 - https://pypi.org/pypi/tastytrade/6.1/json , https://pypi.org/pypi/tastytrade/8.0/json
15. [S15] tastyware v9.0 release notes (PR #168 `a_` async, PR #169 signed numbers, PR #170 `subscribe(Quote, ...)`) - https://github.com/tastyware/tastytrade/releases/tag/v9.0 (mirror: https://data.safetycli.com/packages/pypi/tastytrade/changelog?page=9); v9.11 `OAuthSession` - https://github.com/tastyware/tastytrade/releases/tag/v9.11
16. [S16] tastyware releases page 3 (v11.0.0 OAuth-only, v12.0.0 async-only) - https://github.com/tastyware/tastytrade/releases?page=3
17. [S17] tastyware releases page 2 (v12.1.0 env vars, v12.2.0 overnight TIFs) - https://github.com/tastyware/tastytrade/releases?page=2
18. [S18] tastyware docs v9.6 / v10.3.0 - https://tastyworks-api.readthedocs.io/en/v10.3.0/
19. [S19] Rate limits & backoff - https://developer.tastytrade.com/docs/guides/rate-limits-and-backoff.md ; FAQ - https://developer.tastytrade.com/docs/faq.md
20. [S20] tastytrade newsroom, extended-hours options (Oct 2026) - https://tastytrade.com/newsroom/news/extended-hours-options-trading-update/ ; Global Trading Hours - https://tastytrade.com/newsroom/press-releases/global-trading-hours
21. [S21] Dates & times - https://developer.tastytrade.com/docs/concepts/dates-and-times.md
22. [S22] tastytrade, After-hours trading (updated 2026-12-01: pre/post-market, 24-hour stock trading, Global Trading Hours) - https://tastytrade.com/after-hours-trading
23. [S23] tastyware source at tags v6.0, v7.0, v8.0, v8.5, v9.0, v10.3.0, v12.3.0 (`session.py`, `streamer.py`, `order.py`, `utils.py`, `account.py`) - https://github.com/tastyware/tastytrade/tree/v9.0/tastytrade (swap tag)
24. [S24] tastyware docs, instruments page ("price is per quantity, not the total"; ratio spreads) - https://tastyworks-api.readthedocs.io/en/latest/instruments.html (source `docs/instruments.rst`)
25. [S25] PyPI JSON for tastytrade-sdk - https://pypi.org/pypi/tastytrade-sdk/json ; tastyworks-api - https://pypi.org/pypi/tastyworks-api/json ; tastytrade-api - https://pypi.org/pypi/tastytrade-api/json

## Fact-check (2026-12-17)

Method: I re-fetched the official developer.tastytrade.com `.md` pages for orders, lifecycle, multi-leg spreads, symbology, sandbox, streaming, OAuth2, idempotency and release notes. All nine match the saved raw/tt copies byte for byte. I read the orders OpenAPI (raw/tt/orders.json) for enums and request schemas. For the tastyware SDK I read the source at tags v6.0, v7.0, v8.0, v8.5, v9.0, v10.3.0, v12.3.0 and v13.3.0, plus the GitHub release notes for v9.0 through v13.3.0. I also checked PyPI JSON for all four libraries, the GitHub archive flag on tastytrade-sdk-python, the tastytrade.com after-hours page (updated 2026-12-01) and the Oct 2026 newsroom article. I signed in nowhere, called no trading endpoint and installed nothing.

**Verified (no change needed)**
- Raw REST price is unsigned and comes with `price-effect` `Debit`/`Credit`. A single-leg order's `price-effect` must match the action, or it gets 422 `cant_buy_for_credit` [S1][S8]. Multi-leg `price` is the net across all legs [S7].
- Request sign in tastyware v9+: negative = debit, positive = credit (v9.0 PR #169; `get_sign` in the v13.3.0 source). This is the opposite of Public, so `public = -tw_price` holds. The worked example is correct: 2 SPY 600/595 put credit spreads at 1.25 credit become Public quantity 2, net -1.25, ratios 1/1. `price=0` serializes with no effect (`get_sign` returns None).
- `dry_run` defaults to `True` in `Account.place_order` (v13.3.0 source).
- Legs carry absolute quantities, which must be positive whole numbers for options. There is no order-level quantity [S1][S7].
- Action enum: `Buy to Open`, `Sell to Open`, `Buy to Close`, `Sell to Close`, `Buy`, `Sell`, `Allocate`. Order-type enum: `Limit`, `Market`, `Marketable Limit`, `Notional Market`, `Stop`, `Stop Limit`. TIF enum: `Day`, `Ext`, `Ext Overnight`, `GTC`, `GTC Ext`, `GTC Ext Overnight`, `GTD`, `IOC`. `gtc-date` only with GTD [S2].
- Leg limits: up to 4 legs for equity-option orders and 1 for equity orders. No two legs may share a symbol. Market orders must be single-leg and not GTC [S1][S7].
- Status enum (13 values) and phases. There is no partial-fill status, and `Filled` can show before every leg fill is visible [S2][S7b].
- PUT/PATCH replace: only `price`, `order-type` and `time-in-force` may change, and any fill aborts the replace. The replacement is `Contingent` until the original is `Cancelled`; it carries `replaces-order-id` and the original carries `replacing-order-id` [S2][S7b]. tastyware `replace_order` excludes `legs` from the body.
- No dedupe and no idempotency header; use `external-identifier` [S1].
- OCC format: root right-padded to 6 characters, then `yymmdd`, C/P, and strike x1000 in 8 digits. The SPXW example is from the docs. Streamer symbols come from `streamer-symbol`. `streamer_symbol_to_occ` logic matches [S3][S12].
- Release notes: `/sessions` was decommissioned in 20260211, crypto through the API was disabled in 20260629, and order searches need `start-date`/`start-at` since 20261012 (400 otherwise). Requests without `Accept-Version` get 20250813 [S5].
- OAuth: 15-minute access token; the refresh token never expires and is not rotated; `User-Agent` is required [S4].
- Sandbox: separate credentials, 24-hour reset, REST quote routes return 502, scripted tickers [S3].
- Rate limits: DXLink allows 5 sessions, 25k subscriptions, 100 Candle subscriptions and 10k changes per minute; failed logins can get the IP blocked for about 8 hours [S19]. `/market-data/by-type` takes at most 100 symbols [S9].
- tastyware: latest is 13.3.0 (PyPI upload 2026-12-13, requires Python >= 3.11). v11.0.0 is OAuth-only, v12.0.0 async-only, v12.1.0 added `TT_SECRET`/`TT_REFRESH`, v12.2.0 the overnight TIFs, and v13.0.0 the new order classes and `UnplacedOrder`. v13.2.3 changed the holiday Thursday rule for `get_third_friday`. `PAPER_URL=https://tastyware.dev/api`, and `PaperSession` reads `TW_API_KEY`.
- tastytrade-sdk env vars `TT_CLIENT_ID`, `TT_CLIENT_SECRET`, `TT_REFRESH_TOKEN`, `API_BASE_URL`, and the constructor default `api.tastytrade.com`. tastyworks-api is at 4.3.0 (2022-05-12) and tastytrade-api at 1.1.2 (2023-05-03).
- Extended-hours options: NYSE American/Cboe sessions launched the week of 2026-10-22 [S20].

**Corrected (before -> after)**
- tastyware v9-v12 response sign: "v9-v12 responses unsigned with `price_effect`; signed only from v13" -> responses have been signed since v9.0. In the v9.0, v10.3.0 and v12.3.0 source, `PlacedOrder` has no `price_effect` field, and a `set_sign_for` validator makes `price` negative for debits. The readthedocs v10.3.0 sample output that showed unsigned values is stale. The v13.0 change was on request models: the computed `price_effect`/`value_effect` fields were replaced by a serializer. Changed in sections 2.2 and 3.3 and pitfall P3. The real boundary for response meaning is v8 -> v9.
- dry_run default: "in v13" -> also `True` in the v8.0 source; treat it as the default in every tastyware version.
- Era table: "<= ~v7: `ProductionSession`/`CertificationSession`, `DataStreamer`" -> split into two rows. <= v6: `DataStreamer` and `AlertStreamer`. v7: Production/Certification sessions with `DXFeedStreamer`, `DXLinkStreamer` and `AccountStreamer`.
- Era table v8: "sync + `a_` async variants" -> sync only (no `a_` methods in the v8.0 or v8.5 source). `a_` methods arrived in v9.0 (PR #168). The v8 account streamer is `AccountStreamer`; `AlertStreamer` is v9+. Added `OAuthSession` (v9.11).
- Era table v12: "httpx-ws backend" -> the v13.1 HTTP client is httpx2 (v13.3.0 depends on `httpx2[ws]`).
- tastytrade-sdk: "1.2.0 on PyPI (last upload 2025-10-16); repo at 1.3.1a0" -> 1.2.0 is the latest stable (2025-05-20). 1.3.1a0 is a pre-release on PyPI (2025-10-16). The repo has GitHub `archived: true`.
- Pre-market hours: "7:00-8:30 CT (help-center, 404)" -> 6:00-8:30 CT, post-market 3:00-7:00 CT, limit orders only. Also added 24-hour stock/ETF trading (Sun 7 PM - Fri 7 PM CT) and the Global Trading Hours option windows, all from tastytrade.com/after-hours-trading (updated 2026-12-01).
- P7: "v6.1 README comment '$50 for 5 shares' (wrong/old)" -> the comment reads "$10/share for a total value of $50", which agrees with per-share pricing.
- Multi-leg per-unit price: "inferred from `average_fill_price`" -> stated explicitly in the tastyware docs: price is per quantity, and a 4:2 ratio is priced like a 2:1. Still not stated by tastytrade itself.
- `get_order_history` default: "unconfirmed" -> the v13.3.0 source defaults `start_date` to the account-open date minus 1 day, so it always sends `start-date`.
- Order types: added `Liquidity Allocation`, which the concepts page names but the OpenAPI enum leaves out; refuse it. Also noted that BLAST is deprecated, and that OTOCO `orders` may not contain `Market`.
- Replace body: "PUT (full body) ... legs and quantity must match" -> the PUT/PATCH body schema has no `legs` field. It does accept `gtc-date`, `stop-trigger`, `value` and `rules`.
- P23: added that order-api 20250813 is deprecated and will be removed on or after 2027-04-12.
- `strict-position-effect-validation`: now quotes the official description and marks the auto-open behaviour as tastyware-docstring-only (unconfirmed).
- S15 now points to the official GitHub v9.0 release instead of the safetycli mirror. Added sources S22-S25.

**Still unconfirmed**
- How the API TIF enums `Ext`, `GTC Ext`, `Ext Overnight` and `GTC Ext Overnight` map onto the tastytrade.com sessions. Also which TIF the API uses for Global Trading Hours option orders.
- Public side: `TWENTY_FOUR_HOURS`. The local `public_api_sdk` `EquityMarketSession` enum has only `CORE` and `EXTENDED`. Check the Public target facts before emitting it.
- That multi-leg `price` is per spread unit: the official docs don't say. Confirm with a dry run.
- The `strict-position-effect-validation=false` auto-open behaviour (tastyware docstring only).
- Whether PUT/PATCH can change `gtc-date` or `stop-trigger`. The fields are in the schema, but the descriptions say only price, order type and TIF may change.
- Whether an equity leg may be combined with option legs in one order (covered call / buy-write).
- What `Marketable Limit` and `Liquidity Allocation` do.
- Whether options accept stop and stop-limit orders.
- Exact version boundaries inside v6-v8: only the .0 tags plus v8.5 were checked.
- The DXLink production host. The docs give only a placeholder; read `dxlink-url` from the quote-token response.
- Public class-share ticker format (`BRK/B` vs `BRK.B`) and which index option roots Public supports.
