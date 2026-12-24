# Schwab Trader API (and schwab-py / Schwabdev / legacy tda-api) -> Public migration reference

> **Public side:** the Public columns here are summaries. Where they disagree with `public-target.md` (the kit's own, code-checked description of Public, the SDK and the guard), `public-target.md` wins. Settled facts: after a replace, `GuardResult.order_id` is the working order (an atomic replace normally keeps the original id, a cancel-then-place uses the fresh one); single-leg equity/option entries can carry BRACKET/OTO/OCO exits (take-profit limit, stop-loss stop or stop-limit); multi-leg orders cannot carry exits; trailing stops are not available through the kit. GTC becomes GTD: the kit uses 60 days out, or the option's expiration day if sooner, and Public's cap is 90 days. Bracket exits inherit the entry's time in force and expiration. Refuse a pre-market-only or post-market-only session; don't widen it to EXTENDED.

- Broker: Charles Schwab, "Trader API - Individual" (successor of the TD Ameritrade API; TDA API turned off 2024-05-10 [S12])
- Last verified: 2026-12-17
- Official docs to re-check at migration time (developer portal pages need a login; they returned HTTP 403 to anonymous fetches during this run):
  - Product page: https://developer.schwab.com/products/trader-api--individual
  - Spec (accounts/orders schema): https://developer.schwab.com/products/trader-api--individual/details/specifications/Retail%20Trader%20API%20Production
  - Order examples: https://developer.schwab.com/products/trader-api--individual/details/documentation/Retail%20Trader%20API%20Production
  - schwab-py docs (best public reference, backed by live tests against real accounts): https://schwab-py.readthedocs.io/en/latest/ , v2 changes: https://schwab-py.readthedocs.io/en/latest/v2.html
  - schwab-py live tests (behaviour of the real API, re-read before trusting any edge case): https://github.com/alexgolec/schwab-py/tree/main/livetests
  - Schwabdev docs: https://tylerebowers.github.io/Schwabdev/

Legend: [Sn] = source in section 8. "UNCONFIRMED" = could not be verified from a primary/public source in this run.

---


## Contents
- 1. What changed recently (read first)
- 2. Python surfaces bots use
- 3. Order model mapping
- 4. Order lifecycle
- 5. What Public cannot express, and what to do
- 6. Market data, accounts, positions, streaming
- 7. Pitfalls (each can silently change the order or lose money)
- 8. Sources
- Fact-check (2026-12-17)

## 1. What changed recently (read first)

| Date | Change | Impact on migration | Src |
|---|---|---|---|
| 2026-11-15 | schwab-py **1.6.0** released (first release since 1.5.1, 2025-06-30). Emits a deprecation warning telling users to pin `<2.0` or prepare for 2.0 | Bots pinned to 1.x still accept float prices; main branch (future 2.0) differs | [S1][S2][S3] |
| 2026-11-15..12-07 (main, unreleased 2.0) | Prices must be **strings**; **negative price strings raise ValueError** (Schwab silently strips the sign); `httpx` -> `httpx2`; `websockets.legacy` -> `websockets.asyncio`; tz-aware datetimes required; `Destination` / `set_destination_link_name` removed (routing was never honoured); level-one option field `STRIKE_TYPE` renamed `STRIKE_PRICE`; `set_cancel_time`, `set_price_offset`, NEWS_HEADLINE stream, `base_url` param added | A bot may be on 1.x or on a 2.0 alpha; recognise both spellings | [S3][S4] |
| 2026-11-12 | Schwab announced an MCP server (pilot, thinkorswim-enabled accounts) and extended pre/post-market **options** trading on ~30 symbols | Not a Trader API change; whether API orders can use the options extended session is UNCONFIRMED | [S16] |
| 2026-08-09 | Schwabdev 4.0.0 (param validation, retries, Trader Context submodule) | Second-most-used library; method names changed in 3.0 | [S13] |
| 2024-05-10 | TD Ameritrade API turned off; `tda-api` defunct (last release 1.6.0, 2022-06-07) | Any `import tda` bot is already broken; migrate straight to Public | [S12] |

Token rules (unchanged, still current): access token valid **30 minutes**; refresh token valid **~7 days**, after which a full browser login is required (`OAuthError: invalid_client: refresh token invalid`). Schwab enforces this; there is no way to extend it [S5].

---

## 2. Python surfaces bots use

### 2.1 Libraries

| Library | Import / PyPI | Current version | Maintainer | Status |
|---|---|---|---|---|
| schwab-py | `import schwab` / `schwab-py` | 1.6.0 (2026-11-15), Python >=3.11; repo main active (last push 2026-12-07) | Alex Golec (alexgolec) | Active; 2.0 in prerelease, breaking [S1][S2][S3] |
| Schwabdev | `import schwabdev` / `schwabdev` | 4.0.0 (2026-08-09) | Tyler Bowers (tylerebowers) | Active [S13] |
| schwab-api | `from schwab_api import Schwab` / `schwab-api` | 0.4.3 (2024-07-20) | itsjafer | Unofficial: drives the schwab.com website login with username/password (not the Trader API). Stale. [S14] |
| tda-api | `import tda` / `tda-api` | 1.6.0 (2022-06-07) | alexgolec | Defunct (TDA API off since 2024-05-10) [S12] |
| Raw REST | `requests` / `httpx` to `https://api.schwabapi.com` | n/a | n/a | Same JSON order schema as below |

### 2.2 How to recognise Schwab in code

| Signal | Examples |
|---|---|
| Imports | `import schwab`, `from schwab import auth, client`, `from schwab.orders.options import ...`, `from schwab.orders.equities import ...`, `from schwab.orders.common import OrderType, Duration, Session, OptionInstruction, ComplexOrderStrategyType, OrderStrategyType`, `from schwab.orders.generic import OrderBuilder`, `from schwab.streaming import StreamClient`, `from schwab.utils import Utils`; `import schwabdev` (`schwabdev.Client`, `ClientAsync`, `Stream`, `StreamAsync`); legacy `import tda` |
| Hosts | `https://api.schwabapi.com` (REST and OAuth: `/v1/oauth/authorize`, `/v1/oauth/token`), REST paths `/trader/v1/...` and `/marketdata/v1/...`; websocket URL is not hardcoded, it comes from `GET /trader/v1/userPreference` -> `streamerInfo[0].streamerSocketUrl` [S6][S7][S8]. Legacy: `api.tdameritrade.com`, `auth.tdameritrade.com` |
| Strings | `"orderLegCollection"`, `"orderStrategyType"`, `"complexOrderStrategyType"`, `"NET_CREDIT"`, `"NET_DEBIT"`, `"BUY_TO_OPEN"`, `"hashValue"`, `"accountNumbers"`, padded option symbols like `"SPY   261218P00600000"`, `"$SPX"`, TDA-era `"SPY_121622C335"` |
| Config | `api_key`/`app_key`, `app_secret`, `callback_url` (typically `https://127.0.0.1:8182` for schwab-py, `https://127.0.0.1` for Schwabdev), `token.json` / `~/.schwabdev/tokens.db` |

### 2.3 Authentication (to recognise and remove)

| Library | Auth code to delete | Notes |
|---|---|---|
| schwab-py | `auth.easy_client(api_key, app_secret, callback_url, token_path)`, `auth.client_from_token_file(...)`, `client_from_login_flow(...)` (local HTTPS server on callback port, self-signed cert), `client_from_manual_flow(...)`, `client_from_access_functions(api_key, app_secret, token_read_func, token_write_func)`, `get_auth_context` + `client_from_received_url`, CLI `schwab-generate-token`; `client.token_age()`, `client.revoke()` (2.0) | OAuth2 authorization code; token file is library-managed JSON; sharing one token file between processes locks one out [S5][S6] |
| Schwabdev | `schwabdev.Client(app_key, app_secret, callback_url=..., tokens_db=..., encryption=..., call_on_auth=...)`, `client.update_tokens(force_refresh_token=True)` | sqlite token DB, optional Fernet encryption [S13] |
| Raw | POST `https://api.schwabapi.com/v1/oauth/token` with Basic auth (app key:secret), `grant_type=authorization_code|refresh_token`; `Authorization: Bearer` on calls | Remove token cron jobs / "re-login every 7 days" reminders too |
| Account id | `client.get_account_numbers()` -> `[{"accountNumber","hashValue"}]`; every account-scoped call uses **hashValue**, not the account number | Map to Public account id; delete hash lookup [S6] |

Replace all of the above with the Public SDK/safety-layer client construction. There is no Schwab paper/sandbox host: public product list shows Production only, and schwab-py's own tests run against real accounts using `preview_order` (UNCONFIRMED as an official statement) [S3][S17].

---

## 3. Order model mapping

### 3.1 Schwab order JSON (what `OrderBuilder.build()` / Schwabdev dict produce) [S8][S9]

```
{ "session": NORMAL|AM|PM|SEAMLESS, "duration": DAY|GOOD_TILL_CANCEL|FILL_OR_KILL|...,
  "orderType": MARKET|LIMIT|STOP|STOP_LIMIT|TRAILING_STOP|TRAILING_STOP_LIMIT|MARKET_ON_CLOSE|LIMIT_ON_CLOSE|NET_DEBIT|NET_CREDIT|NET_ZERO|EXERCISE|CABINET|NON_MARKETABLE,
  "price": "1.25", "stopPrice": "...", "quantity": n (order-level; see pitfall P4),
  "complexOrderStrategyType": NONE|VERTICAL|IRON_CONDOR|BUTTERFLY|CALENDAR|DIAGONAL|STRADDLE|STRANGLE|COVERED|CUSTOM|...,
  "orderStrategyType": SINGLE|OCO|TRIGGER|...,  "childOrderStrategies": [...],
  "specialInstruction": ALL_OR_NONE|DO_NOT_REDUCE|ALL_OR_NONE_DO_NOT_REDUCE, "cancelTime": ...,
  "orderLegCollection": [ { "instruction": ..., "quantity": n, "instrument": {"assetType": EQUITY|OPTION, "symbol": ...} } ] }
```

### 3.2 Field mapping table

| Concept | Schwab expression | Public target | Risk / notes |
|---|---|---|---|
| Single-leg equity | 1 leg, `assetType EQUITY`, instruction `BUY` / `SELL` / `SELL_SHORT` / `BUY_TO_COVER`, leg `quantity` = shares; templates `equity_buy_limit(symbol, qty, price)` etc. | Single-leg equity order, quantity = leg quantity. BUY -> BUY; SELL -> SELL (+ CLOSE); `SELL_SHORT` -> SELL + `open_close_indicator=OPEN`; `BUY_TO_COVER` -> BUY + `open_close_indicator=CLOSE` | Public expresses shorts through openCloseIndicator on equity orders (SELL-to-OPEN / BUY-to-CLOSE); if null Public defaults BUY->OPEN, SELL->CLOSE, so an unflagged SELL_SHORT would be sent as a closing sell. Shorting needs a margin account; hard-to-borrow needs `locateId` (or Public locates at placement) [S9][S10][S18][S20] |
| Single-leg option | 1 leg, `assetType OPTION`, instruction `BUY_TO_OPEN` / `SELL_TO_OPEN` / `BUY_TO_CLOSE` / `SELL_TO_CLOSE`, leg `quantity` = contracts, `price` = per-share premium | Single-leg option: side from first word (BUY/SELL), open_close OPEN/CLOSE from suffix, quantity = contracts, limit price unchanged (per share) | Open/close is inside the instruction and cannot be omitted on Schwab options; Schwab echoes derived `positionEffect` OPENING/CLOSING [S10][S11] |
| Multi-leg option | `orderType` NET_DEBIT / NET_CREDIT / NET_ZERO, `complexOrderStrategyType` (e.g. VERTICAL), `orderStrategyType SINGLE`, 2+ legs each with **absolute** contract `quantity`, one **unsigned** `price` = net per-share amount for one unit | Multi-leg LIMIT, 2-6 legs (max 1 equity leg); each leg side + OPEN/CLOSE + `ratio_quantity`; order `quantity`; `limit_price` **signed**: NET_DEBIT p -> +p, NET_CREDIT p -> -p, NET_ZERO -> 0 | THE critical mapping. Sign lives in `orderType`, never in `price` (P1, P2). Public: "positive for a net debit and negative for a net credit" [S19]. Ratios = leg qty / gcd(all leg qtys); Public quantity = gcd (P4) [S9][S10][S11][S19] |
| Credit/debit indication | `orderType` NET_CREDIT vs NET_DEBIT. Preview echo normalises both to `"orderType":"LIMIT"` with `strategy` VERTICAL etc. | sign of `limit_price` | When reading back orders/preview, the echo loses the credit/debit word; recompute from legs, never from echoed orderType (UNCONFIRMED whether `get_order` also normalises) [S11] |
| Covered / collar with stock | equity leg + option leg(s), `complexOrderStrategyType COVERED` / `COLLAR_WITH_STOCK` | Multi-leg with 1 equity leg (ratio: shares per unit, e.g. 100 equity : 1 option) | Schwab equity leg quantity is shares (e.g. 100) vs option leg contracts (1) -> ratios 100:1 after gcd. Public docs: `ratioQuantity` is "typically 1 for an option leg and 100 for an equity leg" [S19]. Non-100 share counts (e.g. 150 shares : 1 call) give odd ratios; refuse or ask |
| Order types | MARKET, LIMIT, STOP, STOP_LIMIT, MARKET_ON_CLOSE, LIMIT_ON_CLOSE | same names on Public's single-leg endpoint (LOC needs limitPrice) [S20][S21] | Whether Public restricts MOC/LOC to equities: UNCONFIRMED. Note: this repo's SDK `OrderType` enum lists only MARKET/LIMIT/STOP/STOP_LIMIT |
| | TRAILING_STOP, TRAILING_STOP_LIMIT (fields `stopPriceLinkBasis`, `stopPriceLinkType`, `stopPriceOffset`, `priceLinkBasis/Type`, `priceOffset`) | Public's web docs describe a trailing stop-loss (`stopLoss.trailingStop`) on single-leg BRACKET/OTO, but the OpenAPI spec and SDK 0.2.2 have no field for it and the guard cannot simulate a trail: through this kit, treat trailing stops as unsupported and emulate (see public-target.md §6) unless a newer SDK adds the field [S21]. No standalone trailing order | Standalone Schwab trailing stop: refuse or emulate (section 5). Schwab BID/ASK/MARK link bases have no Public equivalent [S4][S11][S21] |
| | NET_DEBIT / NET_CREDIT / NET_ZERO | multi-leg LIMIT with signed price | Schwab MARKET on a multi-leg: Public multi-leg is LIMIT only -> refuse |
| | EXERCISE, CABINET, NON_MARKETABLE | none | Refuse |
| TIF (`duration`) | DAY | DAY | |
| | GOOD_TILL_CANCEL (lives 6 months or until `cancelTime`; cancelTime must be within 6 months, only honoured with GTC) | GTD, expiration = min(cancelTime or +6mo, now + 90 days) | Public GTD cap is 90 days [S20][S21]: a long-lived GTC will expire earlier; bot must re-place (P8). Public docs say GTC is accepted but hidden from the schema (web-app orders); do not target it [S19][S22]. Schwab cancelTime on non-GTC orders is silently dropped [S9][S11] |
| | FILL_OR_KILL (accepted on LIMIT, rejected on STOP) | none | Refuse, or DAY LIMIT + immediate cancel if unfilled (not equivalent: allows partials) [S11] |
| | IMMEDIATE_OR_CANCEL, END_OF_WEEK, END_OF_MONTH, NEXT_END_OF_MONTH | n/a | Schwab itself rejects these at validation (400 "Invalid value"); code using them never worked [S9][S11] |
| Session | NORMAL (9:30-16:00 ET) | CORE | |
| | AM (8:00-9:30 ET), PM (16:00-20:00 ET) | Refuse, and ask the user (the kit refuses it too) | Public EXTENDED = 4:00 a.m.-8:00 p.m. ET (pre + core + post), DAY only, whole shares, max 10,000 shares/order [S21][S22]. A bot that wanted *only* pre-market or *only* after-hours will be broadened; Schwab GTC + AM/PM cannot be mapped (EXTENDED is DAY-only) [S9] |
| | SEAMLESS (= NORMAL + AM + PM, excludes overnight) | EXTENDED (same DAY/whole-share limits) | SEAMLESS spans 8:00-20:00 on Schwab; Public EXTENDED starts at 4:00. Schwab API has no overnight session value per schwab-py; do not map anything to TWENTY_FOUR_HOURS (exists on Public: around the clock, 5 days/week) unless bot asks for overnight [S9][S21] |
| | Options sessions | Public sessions are equity concepts (`equityMarketSession`); option orders = core hours | Public options extended hours: UNCONFIRMED (not documented). Schwab options extended hours (Nov 2026, ~30 products, reported 7:30-9:25 and 16:00-16:15 ET) via API: UNCONFIRMED [S16] |
| Open/close | Options: in instruction (`*_TO_OPEN` / `*_TO_CLOSE`), mandatory. Equities: BUY/SELL vs SELL_SHORT/BUY_TO_COVER | `open_close_indicator` OPEN/CLOSE on every option leg (required by the SDK and multi-leg endpoint); also on equity legs for shorts | Always set it explicitly. Public's server default when null is BUY->OPEN, SELL->CLOSE, so a dropped SELL_TO_OPEN becomes a close attempt and a dropped BUY_TO_CLOSE opens a new long (P5) [S19][S20] |
| Exits attached | `orderStrategyType TRIGGER` parent with child (often `OCO` with LIMIT take-profit + STOP/STOP_LIMIT stop) | single-leg entry (equity or option): BRACKET (TP+SL) or OTO with LIMIT or MARKET entry; OCO with LIMIT entry only; CORE session, whole qty, at least one of takeProfit/stopLoss. stopLoss is STOP, or STOP_LIMIT if its `limitPrice` is given [S21] | Only for single-leg entries. Multi-leg parent with children -> cannot carry exits on Public (section 5). Schwab STOP_LIMIT children map to stopLoss with limitPrice [S8][S10][S21] |
| Special instructions | ALL_OR_NONE, DO_NOT_REDUCE | none | Drop only with user sign-off (AON changes fill behaviour) |
| Routing | `requestedDestination` rejected for every value; `destinationLinkName` ignored (Dec 2026) | none | Delete; no behaviour lost [S4] |
| Fractional | Not supported for Schwab API orders (per Schwabdev docs) | n/a | UNCONFIRMED officially [S13] |

### 3.3 Worked example: bull put credit spread

Sell SPY 2026-12-18 600 put / buy 590 put, 2 spreads, for at least $1.25 credit per spread (per-share, i.e. $125 per spread, $250 total).

Schwab (schwab-py template `bull_put_vertical_open(long_put_symbol, short_put_symbol, quantity, net_credit)` produces) [S10]:
```json
{ "session": "NORMAL", "duration": "DAY", "orderType": "NET_CREDIT",
  "complexOrderStrategyType": "VERTICAL", "price": "1.25", "quantity": 2,
  "orderStrategyType": "SINGLE",
  "orderLegCollection": [
    {"instruction": "BUY_TO_OPEN",  "quantity": 2, "instrument": {"assetType": "OPTION", "symbol": "SPY   261218P00590000"}},
    {"instruction": "SELL_TO_OPEN", "quantity": 2, "instrument": {"assetType": "OPTION", "symbol": "SPY   261218P00600000"}} ] }
```
Equivalent Public multi-leg order:
```
type=LIMIT, quantity=2, limit_price=-1.25 (negative = credit received), expiration=DAY
legs: [ {OPTION SPY261218P00590000, side=BUY,  open_close=OPEN, ratio_quantity=1},
        {OPTION SPY261218P00600000, side=SELL, open_close=OPEN, ratio_quantity=1} ]
```
Closing it later on Schwab is `bull_put_vertical_close(...)` = NET_DEBIT with SELL_TO_CLOSE 590 / BUY_TO_CLOSE 600 -> Public limit_price **positive**, both legs CLOSE.
Note the schwab-py vertical template parameters are named by role, and the order varies: bull_call/bull_put take `(long, short, ...)`, bear_call/bear_put take `(short, long, ...)`. In every case the lower strike comes first [S10]. Map by leg instruction in the built JSON, not by argument position.

### 3.4 Option symbols

| Format | Example | Conversion |
|---|---|---|
| Schwab (OSI, root left-justified with spaces to 6 chars) | `SPY   261218P00600000`, `SPXW  261218C06000000` | Public compact OSI = remove the padding spaces: `sym[:6].rstrip() + sym[6:]` -> `SPY261218P00600000` |
| Public compact OSI -> Schwab | `SPY261218P00600000` | root = everything before the last 15 chars; `root.ljust(6) + last15` |
| schwab-py builder | `OptionSymbol('SPY', datetime.date(2026,12,18), 'P', '600').build()`; `OptionSymbol.parse_symbol(s)` (expects padded form) | strike digits = strike x 1000, 8 digits [S10] |
| TDA legacy (tda-api) | `SPY_121622C335` (= UNDERLYING_MMDDYY + C/P + strike) | Expiry is MMDDYY (not YYMMDD); rebuild fully [S12b] |

Never build a symbol by string-replacing a date: YYMMDD vs MMDDYY confusion changes the expiry (P6). Prefer symbols taken from the chain (`get_option_chain`, keys `callExpDateMap`/`putExpDateMap` -> `"YYYY-MM-DD:DTE"` -> strike -> [contract]) [S11].

Index options: roots `SPX` (monthly, AM-settled, 3rd Friday) vs `SPXW` (weeklies/dailies, PM-settled), likewise `NDX`/`NDXP`, `RUT`/`RUTW`. Root goes into the symbol (`SPXW  ...`). Index underlying quotes use `$` prefix (`$SPX`, `$DJI`, `$COMPX`) [S6]. Preserve the root exactly; SPX vs SPXW with the same date/strike are different contracts with different settlement (P7).

---

## 4. Order lifecycle

| Step | Schwab | Public equivalent | Notes |
|---|---|---|---|
| Place | `POST /trader/v1/accounts/{hash}/orders`; schwab-py `client.place_order(hash, order)`; Schwabdev `client.place_order(hash, order)`. Success body is **empty**; order id only in the `Location` header (`.../accounts/{hash}/orders/{orderId}`); `Utils(client, hash).extract_order_id(resp)` | Public order request carries the client-chosen `order_id` (RFC 4122 UUID, idempotent dedup key) [S20] | Schwabdev notes the id may be missing when the order fills instantly; bot code that does `resp.json()` on place is a bug on Schwab [S6][S13] |
| Preview | `POST /trader/v1/accounts/{hash}/previewOrder` (`preview_order`) returns `orderStrategy` echo + `orderValidationResult` (rejects/warns) + fees | Preflight endpoint | Preview echo normalises NET_* to LIMIT, derives quantity from legs, strips sign of price [S11] |
| Cancel | `DELETE /trader/v1/accounts/{hash}/orders/{id}` (`cancel_order(order_id, hash)` in schwab-py: **order_id first**) | Async cancel; poll/stream for CANCELLED | Note argument order differs between schwab-py (`order_id, hash`) and Schwabdev (`hash, order_id`) [S6][S13] |
| Replace | `PUT /trader/v1/accounts/{hash}/orders/{id}` with a full new order spec (`replace_order(hash, id, spec)`); old order is canceled (status REPLACED) and a **new order with a new id** is created | Public replace (PUT) takes the open order's `orderId` plus a new client-generated `requestId`; the spec calls that the "Id of the new order", but on staging the order keeps its own id; asynchronous (poll get order); changes orderType/expiration/quantity/prices only | Schwab always gives a **new id**; Public normally keeps the id. Keep the id-swap logic, but take the id from `GuardResult.order_id` every time: it may be unchanged. Never send parallel replaces for one order. Structural changes (legs, symbols, session) become cancel + new order. How the new Schwab id is returned (Location header on PUT): UNCONFIRMED [S6][S21][S22] |
| Get one | `GET /trader/v1/accounts/{hash}/orders/{id}` (`get_order(order_id, hash)`) | get order by `orderId` (no age limit stated) | |
| Query | `GET /trader/v1/accounts/{hash}/orders` and `/trader/v1/orders` (all accounts), `fromEnteredTime`/`toEnteredTime` required ISO (window <= 1 year, any age), `maxResults` (max 5000, live-tested), single `status` filter; schwab-py defaults to last 60 days | Public search orders: up to 500 orders from the last 30 days [S18] | Bots that reconcile older orders need another store [S6][S11b][S18] |
| Rate limits | Per-app order limit chosen at app registration (schwab-py recommends 120 order requests/min; exceeding -> "throttled and your orders will be rejected"); Schwabdev states 120 API requests/min, 120 orders/min, 4000 order-related calls/day, 500 streamed tickers, and HTTP 429 on excess | Public: 10 requests/second per account across all endpoints, 429 on excess [S18] | Schwab exact limits and 429 behaviour: UNCONFIRMED from Schwab primary docs (Schwabdev is secondary) [S5b][S13] |

Order response fields (from Schwabdev sample of `order_details`): `orderId`, `status`, `filledQuantity`, `remainingQuantity`, `cancelable`, `editable`, `enteredTime`, `orderLegCollection[].positionEffect`, `orderActivityCollection[]` (executions) [S13].

### 4.1 Status mapping (Schwab `Order.Status` -> Public `OrderStatus`) [S6]

| Schwab | Public | Note |
|---|---|---|
| NEW, ACCEPTED, QUEUED, WORKING, PENDING_ACTIVATION, AWAITING_PARENT_ORDER, AWAITING_CONDITION, AWAITING_STOP_CONDITION, AWAITING_MANUAL_REVIEW, AWAITING_UR_OUT, AWAITING_RELEASE_TIME, PENDING_ACKNOWLEDGEMENT | NEW (or PARTIALLY_FILLED if `filledQuantity > 0`) | Schwab has **no** PARTIALLY_FILLED status: a partial is WORKING with filledQuantity > 0 |
| FILLED | FILLED | |
| CANCELED (one L) | CANCELLED (two L) | String compare bugs |
| PENDING_CANCEL | PENDING_CANCEL | |
| PENDING_REPLACE | PENDING_REPLACE | |
| REPLACED | REPLACED | On Schwab the live order now has a different id |
| REJECTED | REJECTED | |
| EXPIRED | EXPIRED | |
| PENDING_RECALL, UNKNOWN | treat as unknown; alert | no Public equivalent |
| (none) | QUEUED_CANCELLED | Public-only status (in SDK `OrderStatus`); treat as cancelled [S23] |

Public status names above are from this repo's SDK `OrderStatus` enum (NEW, PARTIALLY_FILLED, CANCELLED, QUEUED_CANCELLED, FILLED, REJECTED, PENDING_REPLACE, PENDING_CANCEL, EXPIRED, REPLACED) [S23]; Public's web docs do not list them.

---

## 5. What Public cannot express, and what to do

| Schwab feature | How it appears | Migrated bot should |
|---|---|---|
| Exits on multi-leg (TRIGGER parent = spread, child OCO with spread TP/SL) | `first_triggers_second(spread, one_cancels_other(tp, sl))` (multi-leg endpoint has no exit fields [S19]) | Place the spread alone; monitor fills via Public order stream; place/cancel exit spreads from the bot (stop-loss on a spread becomes a bot-side condition then a LIMIT multi-leg); or refuse |
| OCO / OTO with children that differ from Public's single-leg BRACKET/OTO/OCO shape (e.g. child on another symbol, child STOP_LIMIT, child in another session, GTC parent) | `orderStrategyType OCO/TRIGGER` with arbitrary children | Restructure into Public single-leg BRACKET/OTO/OCO if it fits exactly (BRACKET/OTO entry LIMIT/MARKET, OCO entry LIMIT only; CORE, whole qty); otherwise emulate with stream monitoring or refuse [S21] |
| Nested composites (TRIGGER -> TRIGGER, OCO of 3+) | deep `childOrderStrategies` | Refuse; explain |
| Trailing stop / trailing stop limit | `TRAILING_STOP*` + link basis/type/offset | Public's web docs describe a trailing stop-loss (`stopLoss.trailingStop`) on single-leg BRACKET/OTO, but the OpenAPI spec and SDK 0.2.2 have no field for it and the guard cannot simulate a trail: through this kit, treat trailing stops as unsupported and emulate (see public-target.md §6) unless a newer SDK adds the field [S21]. Standalone, or BID/ASK/MARK-linked: refuse, or emulate with price stream + replace of a STOP (document slippage/latency risk) |
| Price-linked limits (`priceLinkBasis` BID/ASK/MARK...) | conditional limits | Refuse or compute price client-side |
| FILL_OR_KILL | `duration` | Refuse, or LIMIT DAY + cancel after N s (not atomic) |
| GTC > 90 days / cancelTime > 90 days | `GOOD_TILL_CANCEL` | GTD at 90 days + scheduled re-placement |
| ALL_OR_NONE / DO_NOT_REDUCE | `specialInstruction` | Drop only with user consent |
| Multi-leg MARKET | MARKET + 2 legs | Refuse or convert to marketable LIMIT with explicit user-approved price |
| > 6 legs, > 1 equity leg | large custom combos | Split only if legs are independent; otherwise refuse |
| EXERCISE orders | `orderType EXERCISE` | Refuse (manual action) |
| Options extended hours / Schwab-only sessions (AM-only, PM-only), GTC in AM/PM/SEAMLESS | `session AM/PM/SEAMLESS` | AM-only or PM-only: refuse and ask. SEAMLESS equity DAY orders: map to EXTENDED (4:00-20:00 ET, whole shares) with a warning. GTC + extended session: refuse or split into daily DAY re-placement. Options: refuse (Public options extended hours UNCONFIRMED) [S21] |
| Direct routing | `requestedDestination` / `destinationLinkName` | Delete (never worked on Schwab either) [S4] |
| Fractional shares | n/a on Schwab API | nothing to migrate [S13] |

---

## 6. Market data, accounts, positions, streaming

| Bot need | Schwab call (schwab-py / Schwabdev / REST) | Public concept |
|---|---|---|
| Accounts + hashes | `get_account_numbers()` / `linked_accounts()` / `GET /trader/v1/accounts/accountNumbers` | Public accounts list |
| Balances, positions | `get_account(hash, fields=Client.Account.Fields.POSITIONS)`, `get_accounts(fields=...)` / `account_details(hash, fields="positions")` -> `securitiesAccount.positions[]` with separate `longQuantity` / `shortQuantity` (both >= 0), `averagePrice`, market values | Public portfolio/positions (check sign convention for shorts) [S13] |
| Orders | section 4 | |
| Transactions / fills history | `get_transactions(hash, ...)` / `transactions(...)` -> `/trader/v1/accounts/{hash}/transactions` | Public history |
| User prefs / stream creds | `get_user_preferences()` -> `streamerInfo` | n/a |
| Quotes | `get_quote(sym)`, `get_quotes([..])` (use `get_quotes` for symbols with `/` or `$`) -> `/marketdata/v1/quotes` | Public quotes |
| Option chain | `get_option_chain(symbol, contract_type, strike_count, strike_range, from_date, to_date, strategy, ...)` -> `/marketdata/v1/chains`; maps `callExpDateMap`/`putExpDateMap` | Public option chain + expirations + greeks |
| Expirations | `get_option_expiration_chain(symbol)` -> `/marketdata/v1/expirationchain` | Public option expirations |
| Price history | `get_price_history(...)`, `get_price_history_every_minute/five/ten/fifteen/thirty_minutes/day/week` -> `/marketdata/v1/pricehistory` | Public price history / bars |
| Market hours | `get_market_hours(markets, date=)` -> `/marketdata/v1/markets` | Public market calendar/hours (UNCONFIRMED exact SDK call) |
| Movers, instruments | `get_movers('$SPX'...)`, `get_instruments`, `get_instrument_by_cusip` | instrument lookup |
| Streaming (websocket) | `StreamClient(client, account_id=...)`: `login()`, `level_one_equity_subs`, `level_one_option_subs`, `chart_equity_subs`, `nasdaq_book_subs`/`nyse_book_subs`/`options_book_subs`, `screener_*`, futures/forex level one, NEWS_HEADLINE (2.0), `account_activity_sub()` (ACCT_ACTIVITY: fields ACCOUNT, MESSAGE_TYPE, MESSAGE_DATA) ; Schwabdev `schwabdev.Stream(client)` | Public price stream (quotes) and order/trade websocket (replaces ACCT_ACTIVITY). Order-book (level 2) and screener streams: no stated Public equivalent |

ACCT_ACTIVITY message-type vocabulary on Schwab: UNCONFIRMED (schwab-py still links TDA-era docs). Treat account-activity handlers as "order changed -> re-fetch order" and re-implement on Public's order stream [S7].

---

## 7. Pitfalls (each can silently change the order or lose money)

| # | Pitfall | Correct handling |
|---|---|---|
| P1 | **Credit/debit lives in `orderType`, not in `price`.** Schwab `price` is always a positive magnitude. Mapping NET_CREDIT "1.25" to Public `limit_price=1.25` turns a credit spread into paying a $1.25 debit | NET_CREDIT -> negative, NET_DEBIT -> positive, NET_ZERO -> 0 |
| P2 | **Schwab silently strips the sign of `price` and `stopPrice`**: `-1.50` on a NET_DEBIT is accepted as a 1.50 debit. Bots that compute "negative = credit" and send it to Schwab were already wrong; do not "preserve" that bug's semantics by reading old logs | Derive intent from legs/orderType; schwab-py 2.0 now raises on negative strings. (Observed through previewOrder echoes; the schwab-py v2 notes state submitted orders are affected the same way) [S3][S11] |
| P3 | Preview/readback echo normalises NET_DEBIT/NET_CREDIT to `LIMIT` | Never infer credit vs debit from echoed orderType; recompute from leg instructions + bot logic [S11] |
| P4 | **Leg quantities are absolute contracts on Schwab; order-level `quantity` is ignored** (preview derives quantity from legs). Public uses ratio per leg x one order quantity. Copying Schwab leg qty 2 into Public ratio while also setting quantity 2 = 4 spreads | Public quantity = gcd(leg qtys); ratio = leg qty / gcd. 1x2 ratio of 3 units: Schwab legs 3 and 6 -> Public ratios 1,2 quantity 3. Evidence: live test shows order-level quantity 7 over a 1-share leg echoes 1 (single-leg equity); Schwab's own vertical example (mirrored by Schwabdev) has legs of 2 and no order-level quantity. Unequal-leg (ratio) spreads were not live-tested: UNCONFIRMED, preview before trusting [S11][S13] |
| P5 | Open/close defaulting. Every Schwab option instruction encodes it. Public defaults a null openCloseIndicator to OPEN for BUY and CLOSE for SELL, so a dropped indicator turns SELL_TO_OPEN into a close and BUY_TO_CLOSE into a new long | BUY_TO_OPEN -> BUY+OPEN, SELL_TO_OPEN -> SELL+OPEN, BUY_TO_CLOSE -> BUY+CLOSE, SELL_TO_CLOSE -> SELL+CLOSE; SELL_SHORT -> SELL+OPEN, BUY_TO_COVER -> BUY+CLOSE; always send it explicitly, assert one-to-one [S20] |
| P6 | Expiry encoding: Schwab OSI uses YYMMDD; TDA legacy used MMDDYY; padded vs compact root | Use the conversion in 3.4; validate against Public chain before sending |
| P7 | SPX (AM-settled monthly) vs SPXW (PM-settled) roots; same strike/date, different settlement and last trading time | Preserve root verbatim; never normalise SPXW -> SPX |
| P8 | GTC: Schwab up to 6 months; Public GTD max 90 days | Set GTD <= 90 days and schedule re-entry; tell the user |
| P9 | Prices are per share; option notional = price x quantity x 100 (Schwab preview orderValue confirms multiplier 100) | Do not multiply by 100 when mapping limit prices; check non-standard multipliers on adjusted contracts [S11] |
| P10 | Price precision: Schwab allows 2 decimals >= $1, 4 decimals < $1; flags violations. schwab-py 1.x truncated floats; 2.0 requires strings | Round to Public tick rules explicitly using Decimal [S9][S11] |
| P11 | Partial fills: Schwab status stays WORKING with `filledQuantity > 0` | Map to PARTIALLY_FILLED using filled qty, not status string |
| P12 | Replace on Schwab = new order id; old id becomes REPLACED. Bot state keyed on order id is rewritten after each replace | Public normally keeps the order's id (staging, November 2026). Keep the id-swapping logic and store `GuardResult.order_id`, which may be the same id (no Location header parsing). Replace is async: poll that id; never parallel-replace [S22] |
| P13 | `CANCELED` vs Public `CANCELLED` spelling | Map explicitly |
| P14 | Account hash vs account number | Remove hash plumbing; Public account id differs |
| P15 | Time zones: schwab-py 1.x formatted naive datetimes as UTC (`Z`) for order/transaction queries (and also stamped tz-aware ones with `Z` without converting, shifting them) and as local time for price history; 2.0 requires tz-aware | When porting date logic, make all times tz-aware America/New_York or UTC explicitly [S3] |
| P16 | `cancel_order(order_id, account_hash)` argument order (schwab-py) vs Schwabdev `(account_hash, order_id)` | Read each call site; swapped args were silently tolerated only if both are strings |
| P17 | Composite helpers misuse: placing child orders first and then wrapping them executes all of them | When mapping, inspect the built JSON, not variable names [S10b] |
| P18 | 0DTE: Schwab previewOrder rejects same-day expiries with "Symbol is expired" | Do not port 0DTE-skip hacks blindly; check Public behaviour [S11] |
| P19 | No paper host on Schwab: there is no "paper vs live" URL switch to map; any `paper=True` flag in a Schwab bot is bot-local | Use Public's preflight endpoints; Public's docs describe their examples as running against a live production account and mention no sandbox, so never assume one [S19] |
| P20 | Token expiry: refresh token ~7 days; bots often swallow `invalid_client` and keep running without trading | Remove; Public auth differs |
| P21 | Order rate limit per app (e.g. 120/min) and Schwabdev-stated 4000/day; tight cancel/replace loops get rejected | Public: 10 req/s per account across all endpoints, 429 -> exponential backoff [S18] |
| P22 | Strategy chain `strategy=ANALYTICAL` inputs ignored by Schwab (per schwab-py) | Do not rely on Schwab-computed theoretical values when comparing [S1 commits] |

---

## 8. Sources

1. [S1] schwab-py on PyPI (version 1.6.0, release history): https://pypi.org/project/schwab-py/ (JSON: https://pypi.org/pypi/schwab-py/json); commit log https://github.com/alexgolec/schwab-py/commits/main
2. [S2] schwab-py repo, tag v1.6.0 = commit d72974b5 (2026-11-15): https://github.com/alexgolec/schwab-py
3. [S3] schwab-py v2.0 announcement / compatibility changes: https://github.com/alexgolec/schwab-py/blob/main/docs/v2.rst (rendered https://schwab-py.readthedocs.io/en/latest/v2.html)
4. [S4] PR #336 "Enshrine order-routing behavior; remove vestigial Destination API": https://github.com/alexgolec/schwab-py/pull/336
5. [S5] schwab-py auth docs (30-min access token, 7-day refresh, token file rules): https://github.com/alexgolec/schwab-py/blob/main/docs/auth.rst ; [S5b] getting started (order limit 120 recommendation, callback URL): https://github.com/alexgolec/schwab-py/blob/main/docs/getting-started.rst
6. [S6] schwab-py client source (endpoints, Order.Status, place/replace/cancel/preview): https://github.com/alexgolec/schwab-py/blob/main/schwab/client/base.py ; utils (`extract_order_id`, Location header): https://github.com/alexgolec/schwab-py/blob/main/schwab/utils.py ; auth source: https://github.com/alexgolec/schwab-py/blob/main/schwab/auth.py
7. [S7] schwab-py streaming source and docs: https://github.com/alexgolec/schwab-py/blob/main/schwab/streaming.py , https://github.com/alexgolec/schwab-py/blob/main/docs/streaming.rst
8. [S8] schwab-py OrderBuilder reference (order JSON, price semantics, negative price note, composite orders): https://github.com/alexgolec/schwab-py/blob/main/docs/order-builder.rst ; builder source https://github.com/alexgolec/schwab-py/blob/main/schwab/orders/generic.py
9. [S9] schwab-py enums (Duration notes incl. rejected values, Session hours, OrderType, instructions, strategies): https://github.com/alexgolec/schwab-py/blob/main/schwab/orders/common.py
10. [S10] schwab-py option templates and OptionSymbol: https://github.com/alexgolec/schwab-py/blob/main/schwab/orders/options.py ; [S10b] order templates doc: https://github.com/alexgolec/schwab-py/blob/main/docs/order-templates.rst
11. [S11] schwab-py live tests against the real API (preview echo, sign stripping, leg-derived quantity, multiplier, durations, cancelTime 6-month rule, precision, 0DTE): https://github.com/alexgolec/schwab-py/blob/main/livetests/test_preview_order.py ; [S11b] order query window: https://github.com/alexgolec/schwab-py/blob/main/livetests/test_orders_readonly.py
12. [S12] tda-api README (defunct since 2024-05-10): https://github.com/alexgolec/tda-api ; [S12b] tda-api option symbol format: https://github.com/alexgolec/tda-api/blob/master/tda/orders/options.py ; PyPI https://pypi.org/project/tda-api/
13. [S13] Schwabdev: PyPI https://pypi.org/project/schwabdev/ ; docs https://tylerebowers.github.io/Schwabdev/ ; raw pages: https://github.com/tylerebowers/Schwabdev/blob/main/docs/pages-raw/orders.md (120 orders/min, 4000/day, Location header, no fractional), .../client.md, .../api.md (120 requests/min, response samples), .../changelog.md
14. [S14] schwab-api (unofficial web-login library): https://pypi.org/project/schwab-api/ , https://github.com/itsjafer/schwab-api
15. [S15] Schwab developer portal (login-gated; 403 anonymously): https://developer.schwab.com/products/trader-api--individual
16. [S16] Schwab press release 2026-11-12 (MCP server, extended-hours options on ~30 symbols): https://pressroom.aboutschwab.com/news-details/2026/Schwab-Announces-Platform-Enhancements-Including-MCP-Server-to-Connect-Clients-AI-Platforms-With-Their-Schwab-Accounts/default.aspx
17. [S17] Third-party note that public Trader API pages list only Production products (secondary): https://www.quantvps.com/blog/schwab-api-thinkorswim-guide
18. [S18] Public API FAQ (EXTENDED 4am-8pm ET, shorting from margin account, GTD up to 90 days, search orders 500/30 days, 10 req/s per account, 429): https://public.com/api/docs/faq
19. [S19] Public place multileg order (LIMIT only, 2-6 legs, max 1 equity leg, limitPrice positive debit / negative credit, ratioQuantity typically 1 option / 100 equity, openCloseIndicator on option legs, GTC hidden): https://public.com/api/docs/resources/order-placement/place-multileg-order
20. [S20] Public place order (order types incl. MOC/LOC, sessions CORE/EXTENDED/TWENTY_FOUR_HOURS, extended = DAY only, openCloseIndicator default BUY->OPEN / SELL->CLOSE and use for shorts, locateId, orderId UUID dedup, GTD <= 90 days): https://public.com/api/docs/resources/order-placement/place-order
21. [S21] Public advanced orders (BRACKET/OTO/OCO rules, stopLoss STOP or STOP_LIMIT, trailingStop, MOC/LOC, sessions, GTD, cancel-and-replace): https://public.com/api/docs/additional-info/advanced-orders
22. [S22] Public replace order (orderId = order being replaced, requestId described as the id of the new order, async): https://public.com/api/docs/resources/order-placement/replace-order
23. [S23] Public Python SDK in this repo, `src/public_api_sdk/models/order.py` (`OrderStatus`, `OrderType`, `TimeInForce`, `EquityMarketSession`, 90-day GTD validator) and `models/option.py` (`ratio_quantity`, `open_close_indicator` required for OPTION legs)
24. [S24] tda-api source, OptionSymbol docstring and `%m%d%y` parser: https://raw.githubusercontent.com/alexgolec/tda-api/master/tda/orders/options.py

---

## Fact-check (2026-12-17)

Method: re-read schwab-py source/docs/livetests (main, commit 696de47d, 2026-12-07; raw copies in raw/schwab/), Schwabdev docs, PyPI JSON and the GitHub API, tda-api source, and Public's official API docs (public.com/api/docs) plus this repo's Public SDK. No sign-in and no trading endpoints were called. developer.schwab.com is still login-gated, so Schwab-side order facts rest on schwab-py livetests (real-account previewOrder probes), not on Schwab's own schema.

**Verified**
- Library versions/dates (PyPI): schwab-py 1.6.0 (2026-11-15, prior 1.5.1 2025-06-30, Python >=3.11); Schwabdev 4.0.0 (2026-08-09); schwab-api 0.4.3 (2024-07-20); tda-api 1.6.0 (2022-06-07). schwab-py main last push 2026-12-07; no 2.0 prerelease on PyPI yet. tda-api README: TDA turned off 2024-05-10.
- schwab-py v2 notes: 1.x deprecation warning (pin `<2.0`), prices must be strings, negative price strings raise ValueError, httpx -> httpx2, websockets.legacy -> websockets.asyncio, tz-aware datetimes required, Destination/`set_destination_link_name` removed (`requestedDestination` rejected for every value as of Dec 2026), STRIKE_TYPE -> STRIKE_PRICE.
- Token rules: access token 30 min, refresh token about 7 days (schwab-py auth docs).
- Livetests: price/stopPrice sign silently stripped (incl. negative NET_DEBIT echoed as a 1.5 debit); vertical NET_DEBIT/NET_CREDIT echoed as orderType LIMIT in preview; order-level quantity ignored, quantity derived from legs; orderValue = price x quantity x 100 for options; IOC/END_OF_WEEK/END_OF_MONTH/NEXT_END_OF_MONTH rejected with 400 "Invalid value"; FOK accepted on LIMIT and rejected on STOP; cancelTime > 6 months rejected, dropped on non-GTC; precision rule (2 decimals >= $1, 4 below); 0DTE preview "Symbol is expired"; order query window <= 1 year, maxResults <= 5000.
- schwab-py enums: Session hours (AM 8:00-9:30, PM 16:00-20:00, SEAMLESS = NORMAL+AM+PM, no overnight), GTC = 6 months or cancel date, Order.Status list (no PARTIALLY_FILLED; CANCELED one L), option/equity instructions, OrderType list.
- Templates: bull_put_vertical_open(long, short, qty, net_credit) -> NET_CREDIT, BUY_TO_OPEN long + SELL_TO_OPEN short, leg qty = order qty; close = NET_DEBIT SELL_TO_CLOSE/BUY_TO_CLOSE. The worked example JSON matches.
- Option symbols: schwab-py `'{:<6}{yymmdd}{C|P}{strike*1000:08d}'` and `parse_symbol` uses `symbol[:6].rstrip()`; tda-api format `UNDERLYING_MMDDYY{C|P}strike` (`%m%d%y`); Public uses compact OSI (`AAPL260116C00270000` in SDK README).
- place_order returns the id only via Location header (`Utils.extract_order_id`); replace_order docstring: old order canceled, new order created; cancel_order(order_id, hash) argument order.
- Public: multi-leg LIMIT only, 2-6 legs, max 1 equity leg, limitPrice positive = debit / negative = credit, ratioQuantity typically 1 (option) / 100 (equity) so a 100:1 covered-call ratio is the documented norm; GTD max 90 days; search orders 500 / 30 days; CANCELLED spelling (SDK enum).
- Schwab press release 2026-11-12 (MCP server pilot, extended-hours options on ~30 products) exists.

**Corrected (before -> after)**
- Public cancel-and-replace: the spec calls `requestId` the id of the new order, but recorded staging responses keep the original id. Follow `GuardResult.order_id` (section 4, P12).
- Public trailing stops "not available" -> available only as `stopLoss.trailingStop` on a single-leg BRACKET/OTO (AMOUNT/PERCENTAGE, optional limitOffset); standalone trailing still unsupported (3.2, section 5).
- "Children with STOP_LIMIT lose their limit on Public's stop_loss (stop price only)" -> Public stopLoss becomes STOP_LIMIT when its limitPrice is set.
- Public OCO "entry LIMIT or MARKET" -> OCO entry LIMIT only (BRACKET/OTO accept LIMIT or MARKET).
- "Public history only 30 days via get_order" -> the 30-day / 500-order limit applies to search orders; get order by id has no stated limit.
- SELL_SHORT/BUY_TO_COVER "check Public's short-sale handling" -> SELL + openCloseIndicator OPEN / BUY + CLOSE; margin account required; locateId for hard-to-borrow.
- Open/close guidance "never default to OPEN" -> Public's null default is BUY->OPEN, SELL->CLOSE; always send the indicator explicitly (P5).
- Session mapping "EXTENDED semantics must be checked" -> Public EXTENDED = 4:00-20:00 ET, DAY only, whole shares, <= 10,000 shares; GTC + AM/PM/SEAMLESS cannot map directly; TWENTY_FOUR_HOURS exists on Public.
- "MOC/LOC equity only on Public" -> UNCONFIRMED (docs list MOC/LOC as order types without an asset restriction; this repo's SDK enum lacks them).
- Rate limits "Public limits differ" -> Public 10 req/s per account, 429; added Schwabdev's 429 and 500-ticker statements (secondary).
- Vertical template note "lower strike first regardless of which leg is long" -> parameters are named by role (bull: long, short; bear: short, long); lower strike is first in all four.
- P15 added that 1.x also stamped tz-aware datetimes with `Z` without converting.
- P4 gcd mapping now flagged as inferred: only single-leg and equal-leg verticals were live-tested.

**Still unconfirmed**
1. Anything only in Schwab's login-gated portal: official order schema, rate limits, whether throttling returns 429 (Schwabdev says 429; schwab-py says "throttled and rejected").
2. Schwab general request limit (120/min) and 4000/day: Schwabdev only.
3. How Schwab returns the new order id after replace (Location header on PUT likely).
4. Whether Schwab `get_order` (not just preview) reports NET_CREDIT/NET_DEBIT as LIMIT.
5. Absolute leg quantities on unequal-ratio Schwab spreads (e.g. 1x2): not live-tested.
6. Sign stripping on placed (not previewed) orders: stated by schwab-py v2 notes, observed only via preview.
7. ACCT_ACTIVITY message types.
8. Whether Schwab API orders can use the new options extended-hours session; reported hours are from secondary coverage.
9. Schwab has no paper/sandbox (secondary source plus real-account livetests).
10. Fractional shares unsupported through the Schwab API (Schwabdev only).
11. Position field names longQuantity/shortQuantity/averagePrice (Schwabdev sample only).
12. Market orders on Schwab multi-leg (irrelevant: Public multi-leg is LIMIT only).
13. Public: whether replace's 200 response `orderId` is the new or original id; whether MOC/LOC are equity-only; whether options trade in EXTENDED; order status names beyond the SDK enum; any hard ratioQuantity limits.
