# Tradier Brokerage API -> Public migration reference

> **Public side:** the Public columns here are summaries. Where they disagree with `public-target.md` (the kit's own, code-checked description of Public, the SDK and the guard), `public-target.md` wins. Settled facts: after a replace, `GuardResult.order_id` is the working order (an atomic replace normally keeps the original id, a cancel-then-place uses the fresh one); single-leg equity/option entries can carry BRACKET/OTO/OCO exits (take-profit limit, stop-loss stop or stop-limit); multi-leg orders cannot carry exits; trailing stops are not available through the kit. GTC becomes GTD: the kit uses 60 days out, or the option's expiration day if sooner, and Public's cap is 90 days. Bracket exits inherit the entry's time in force and expiration. Refuse a pre-market-only or post-market-only session; don't widen it to EXTENDED.

- Broker: Tradier Brokerage (REST + HTTP/WebSocket streaming). No official Python SDK.
- Last verified: 2026-12-17 (doc pages captured 2026-12-17; PyPI versions checked 2026-12-18; fact-checked 2026-12-18, see last section)
- Docs index (machine-readable, lists every page): https://docs.tradier.com/llms.txt  [S1]
- Re-check these pages at migration time (append `.md` for raw Markdown):
  - Place Order (overview, sessions, preview): https://docs.tradier.com/brokerage-api/trading/place-order [S2]
  - Equity / Option / Multileg / Combo: https://docs.tradier.com/brokerage-api/trading/place-equity-order , .../place-option-order , .../place-multileg-order , .../place-combo-order [S3-S6]
  - Advanced (OCO/OTO/OTOCO): .../trading/advanced-orders , .../place-oco-order , .../place-oto-order , .../place-otoco-order [S7-S10]
  - Change (PUT) / Cancel (DELETE) / Preview: .../trading/change-order , .../trading/cancel-order , .../trading/preview-order [S11-S13]
  - Orders queries: https://docs.tradier.com/brokerage-api/account-details/get-account-orders , .../get-single-order [S14,S15]
  - Errors (order error codes): https://docs.tradier.com/brokerage-api/overview/error-responses [S16]
  - Endpoints / Auth / Rate limits / FAQ: https://docs.tradier.com/brokerage-api/overview/endpoints , .../authentication , .../rate-limits , .../faq [S17-S20]
  - Streaming: https://docs.tradier.com/brokerage-api/streaming/http-streaming , .../websocket-market-data-streaming , .../websocket-account-data-streaming [S21-S23]
- Older bots/libraries link to `documentation.tradier.com/brokerage-api/...` (legacy host of the same docs) [S27].


## Contents
- 2. Python surfaces bots use
- 3. Order model mapping
- 4. Order lifecycle
- 5. What Public cannot express, and what to do
- 6. Market data, accounts, positions, streaming
- 7. Pitfalls (each can silently change the order or lose money)
- 8. Sources
- Fact-check (2026-12-17)

## 2. Python surfaces bots use

### 2.1 Libraries (none official; Tradier lists them "as-is, not supported or endorsed") [S24]

| Library (PyPI / import) | Version (PyPI) | Maintainer | Status / notes |
|---|---|---|---|
| `lumiwealth-tradier` / `from lumiwealth_tradier import Tradier` | 0.1.18 (2026-01-05) | Lumiwealth (D. MacLeod, R. Grzesik) | Active; backend for Lumibot. `Tradier(acct, token, is_paper=True)` -> `.orders`, `.account`, `.market`. Default is PAPER [S25,S27] |
| `lumibot` / `from lumibot.brokers import Tradier` | 4.6.131 (2026-12-18) | Lumiwealth (R. Grzesik) | Very active framework; config dict `{"ACCESS_TOKEN","ACCOUNT_NUMBER","PAPER"}`, env `TRADIER_ACCESS_TOKEN`, `TRADIER_ACCOUNT_NUMBER`, OAuth `TRADIER_TOKEN`, `TRADIER_REFRESH_TOKEN`, `TRADIER_OAUTH_CLIENT_ID/SECRET` [S26,S28] |
| `uvatradier` / `from uvatradier import Tradier, EquityOrder, OptionsOrder, Account, Quotes, OptionsData, Stream` | 0.4.7 (2024-10-15) | Tom Hammons (UVA) | Stale since 2024; constructor `(acct, token, live_trade=False)`: default is SANDBOX. Prints `wahoowa` on import [S29,S30] |
| `tradier-python` | 0.1.3 (2021) | Philip Eaton | Abandoned [S31] |
| `pytradier` (PyPI 0.1.0, 2024, E. Larchet) / `PyTradier` (GitHub rleonard21) | - | community | Rare; treat as raw REST [S24,S31] |
| `python-tradier` (GitHub cablehead) | not on PyPI | community | Old; raw REST [S24] |

Most bots skip the libraries and call REST directly with `requests`/`httpx` and form-encoded bodies.

### 2.2 Raw REST / streaming hosts (recognise these strings) [S17,S21-S23]

| Purpose | Live | Sandbox (paper) |
|---|---|---|
| REST | `https://api.tradier.com/v1/` | `https://sandbox.tradier.com/v1/` (15-min delayed data) |
| HTTP stream (market) | `https://stream.tradier.com/v1/markets/events` | none (no sandbox market streaming) [S20,S23] |
| WS market | `wss://ws.tradier.com/v1/markets/events` | none |
| WS account (beta) | `wss://ws.tradier.com/v1/accounts/events` | `wss://sandbox-ws.tradier.com/v1/accounts/events` |

- Orders: `POST /v1/accounts/{account_id}/orders` (form-encoded `application/x-www-form-urlencoded`, NOT JSON); `PUT .../orders/{order_id}`; `DELETE .../orders/{order_id}`; `GET .../orders`, `GET .../orders/{order_id}` [S3,S11,S12,S14,S15].
- Indexed form keys `side[0]`, `option_symbol[1]`, `type[2]` etc. identify multileg/combo/advanced orders [S2].
- Account ids look like `6YA00001`, `VA000001` [S2,S14].

### 2.3 Authentication (remove/replace during migration) [S18,S20]
- Personal use: static API token from web.tradier.com/user/api, header `Authorization: Bearer <token>`, plus `Accept: application/json` (default XML on some endpoints, notably streaming) [S21]. Personal tokens never expire [S20].
- Separate tokens for live and sandbox; mixing token and host -> 401 or "invalid api call as no apiproduct match found" [S16,S20].
- Partner OAuth2: `https://api.tradier.com/v1/oauth/authorize`, `POST /v1/oauth/accesstoken` (Basic auth clientId:secret), `POST /v1/oauth/refreshtoken` (partners only); access tokens 24 h; scopes `read write market trade stream` [S18].
- Replace all of this with Public's SDK auth; delete Tradier env vars from config/.env templates.

## 3. Order model mapping

### 3.1 Parameters per `class` [S2-S10]

| Tradier `class` | Key params | Public equivalent |
|---|---|---|
| `equity` | `symbol`, `side` in {buy, sell, sell_short, buy_to_cover}, `quantity` (whole shares), `type` in {market, limit, stop, stop_limit}, `price` (limit), `stop`, `duration` | Single-leg equity order. `buy`/`buy_to_cover` -> BUY; `sell` -> SELL (close long); `sell_short` -> SELL that opens a short (use Public's short-sale path; confirm the safety layer allows it). Prices map 1:1 |
| `option` | `symbol` (underlying), `option_symbol` (OCC), `side` in {buy_to_open, buy_to_close, sell_to_open, sell_to_close}, `quantity` (contracts), `type` in {market, limit, stop, stop_limit}, `price`, `stop`, `duration` | Single-leg option order: side BUY/SELL + open/close OPEN/CLOSE taken directly from the suffix |
| `multileg` | `symbol` (underlying), `type` in {market, debit, credit, even}, `price` (net, required for debit/credit/even), `duration`, legs `option_symbol[i]`, `side[i]`, `quantity[i]`; up to 4 option legs; no `stop` | Multi-leg (2-6 legs) LIMIT order with signed net price. `market` multileg has no Public equivalent (Public multi-leg is LIMIT only) |
| `combo` | as multileg, but leg 0 = equity (`side[0]` in {buy, buy_to_cover, sell, sell_short}, `quantity[0]` shares, `option_symbol[0]` null) + 1-2 option legs | Multi-leg with 1 equity leg (Public allows at most 1). Ratio convention for equity vs option legs: verify against Public SDK (unconfirmed here). Tradier combo `price` is documented only as "net premium for the entire order across all legs combined"; its unit when one leg is shares (e.g. buy-write 100 sh + 1 call) is unconfirmed [S5] |
| `oco` | 2 orders, indexed `symbol[i]`/`option_symbol[i]`, `side[i]`, `quantity[i]`, `type[i]` in {limit, stop, stop_limit} (types must differ), `price[i]`, `stop[i]`, `duration` (per-leg `duration[i]` allowed but both must match); both legs must be the same `symbol` (equity) or same `option_symbol` (options) [S7,S8] | Only if it is an exit pair on a single instrument; see section 5 |
| `oto` | leg0 trigger (limit/stop/stop_limit), leg1 triggered (market/limit/stop/stop_limit); per-leg `duration[i]` allowed | Public OTO only when leg0 is a single-leg LIMIT entry (Public entry must be LIMIT or MARKET, CORE) and leg1 is an exit on the same instrument; see section 5 |
| `otoco` | leg0 trigger (limit/stop/stop_limit) + legs 1-2 OCO (limit/stop/stop_limit; same symbol/option_symbol, different types); no market anywhere; per-leg `duration[i]` allowed if the main `duration` is omitted (legs 1-2 must match) [S7,S10] | Public BRACKET (take_profit limit + stop_loss stop) when leg0 is single-leg LIMIT, CORE session, whole qty; see section 5 |

Common optional params: `tag` (user string; lumiwealth-tradier validates `^[a-zA-Z0-9-]+$` [S27]) and `preview=true` [S13].

### 3.2 Multileg net price and credit/debit (MAPPING-CRITICAL) [S4,S5,S30]
- Direction is carried by `type`, not by the sign of `price`: `debit` = you pay, `credit` = you receive, `even` = zero net. `price` is the net premium for one full set of legs, per share (e.g. 1.50 = $150 per set at multiplier 100).
- All observed examples and libraries send a positive `price` with both `credit` and `debit` (uvatradier: "credit -> limit_price = MINimum premium willing to receive", validated `> 0`) [S30]. Whether Tradier accepts a negative `price`: unconfirmed.
- Conversion to Public signed net price:

| Tradier | Public net limit price |
|---|---|
| `type=debit, price=p` | `+p` (debit you pay) |
| `type=credit, price=p` | `-p` (credit you receive) |
| `type=even` (price 0) | `0` |
| `type=market` | No equivalent: refuse, or compute a LIMIT from current quotes and require human sign-off |

- Never copy `price` across without applying the sign from `type`. A credit spread sent as `+1.25` on Public is a debit order paying $1.25 -> would be rejected or fill at a loss.

### 3.3 Leg quantities vs Public ratios [S2,S4]
- Tradier legs carry ABSOLUTE quantities (`quantity[i]` = contracts for that leg); there is no order-level quantity for multileg/combo.
- Public: order quantity `Q` + per-leg ratios. Convert: `Q = gcd(quantity[i])`, `ratio[i] = quantity[i] / Q`. Example 3 short / 6 long -> Q=3, ratios 1:2.
- For ratio spreads, whether Tradier's net `price` is per smallest set (1:2) or per something else: docs say "per one full set of legs"; exact meaning for unequal quantities unconfirmed. Re-derive the net price from per-leg quotes before placing on Public.

### 3.4 Worked example: bull put credit spread
Sell 2x SPY 2027-01-15 600P, buy 2x SPY 2027-01-15 595P, for at least $1.25 net credit, day order.

Tradier (form fields):
```
class=multileg  symbol=SPY  type=credit  price=1.25  duration=day
option_symbol[0]=SPY270115P00600000  side[0]=sell_to_open  quantity[0]=2
option_symbol[1]=SPY270115P00595000  side[1]=buy_to_open   quantity[1]=2
```
Public equivalent (concept; use SDK names):
```
multi-leg order, type LIMIT, time_in_force DAY, quantity 2, limit (net) price -1.25
leg A: SPY270115P00600000, side SELL, open_close OPEN, ratio 1
leg B: SPY270115P00595000, side BUY,  open_close OPEN, ratio 1
```
Closing it later on Tradier: `type=debit price=0.40`, sides `buy_to_close` / `sell_to_close` -> Public net price `+0.40`, legs CLOSE.

### 3.5 Order types [S3,S4,S7]

| Tradier `type` | Valid in | Public |
|---|---|---|
| market | equity, option, multileg, combo, OTO leg1 | MARKET (single-leg). Multi-leg: not allowed (LIMIT only) |
| limit | equity, option, advanced legs | LIMIT |
| stop | equity, option, advanced legs | STOP |
| stop_limit | equity, option, advanced legs | STOP_LIMIT |
| debit / credit / even | multileg, combo (change-order accepts `debit` and `credit` only, not `even` [S11]) | LIMIT with signed net price (3.2) |
| trailing stop | not in any documented `type` enum; Lumibot marks trailing as unsupported on Tradier [S26] | n/a |
| MOC / LOC | not offered by Tradier | Public has MARKET_ON_CLOSE / LIMIT_ON_CLOSE (no source mapping needed) |

### 3.6 Duration / TIF and sessions [S2,S3,S16]

| Tradier `duration` | Meaning | Public |
|---|---|---|
| `day` | regular session day order | TIF DAY, session CORE |
| `gtc` | good-til-canceled (Tradier GTC lifetime: unconfirmed) | TIF GTD with expiry <= 90 days ahead; bot must re-place if it relied on longer GTC |
| `pre` | pre-market only, 07:00-09:24 ET; equity only; limit only; expires end of session; cannot be placed outside window | Refuse, and ask the user: Public has no pre-market-only session. EXTENDED runs 4:00 to 20:00 ET, so the order could fill all day. Offer EXTENDED plus a bot-side cancel at 09:24 only as a choice they accept |
| `post` | post-market only, 16:00-19:55 ET; same restrictions | Equity, DAY, EXTENDED, LIMIT; same caveat |

- Tradier rejects market+GTC (`MarketOrderIsGtc`) and short-stock GTC (`ShortOrderIsGtc`) [S16].
- No 24-hour session at Tradier; Public TWENTY_FOUR_HOURS is never the mapping target unless the user asks.
- Option orders in pre/post: not permitted by Tradier ("Only equity orders are permitted") [S2].

### 3.7 Open/close (position effect)
- Option sides always encode it (`*_to_open` / `*_to_close`); there is no omitted case on the wire [S4]. Tradier enforces it against positions: `UnexpectedSellOrderOption` (sell_to_close with no long), `UnexpectedBuyToCoverOrderOption` (buy_to_close with no short), `UnexpectedBuyOrderOption` (buy_to_open used to close a short), `UnexpectedSellShortOrderOption` (sell_to_open while long) [S16].
- Equity: `buy`/`sell` vs `sell_short`/`buy_to_cover` encode it and are enforced: `sell` with no long -> `UnexpectedSellOrder`; `sell` larger than long -> `LongPositionCrossZero`; `buy` against a short -> `UnexpectedBuyOrder` (must be `buy_to_cover`); `buy_to_cover` with no short -> `UnexpectedBuyToCoverOrder`; `sell_short` while long -> `UnexpectedSellShortOrder` [S16].
- Libraries that accept plain BUY/SELL for options infer the effect from positions (Lumibot `Broker.resolve_option_order_intent` in `lumibot/brokers/broker.py`, called from the Tradier broker's `_lumi_side2tradier` for single-leg option orders; it rejects over-closes) [S26]. When migrating such code, compute OPEN/CLOSE explicitly from current Public positions; never default to OPEN.

### 3.8 Option symbols and index roots [S2,S32,S33]
- Tradier `option_symbol` = OCC/OSI without spaces: `ROOT` + `YYMMDD` + `C|P` + strike*1000 zero-padded to 8 digits, e.g. `AAPL261002C00335000`. This is already Public compact OSI: copy unchanged, uppercase.
- Root may differ from underlying: `SPXW` (SPX weeklies/dailies, PM-settled), `SPX` (third-Friday monthly, AM-settled), `SPXO` (new AM-settled SPX weeklies, Cboe trade date 2026-11-09; whether Tradier lists SPXO: unconfirmed), `RUTW`/`RUT` [S41,S42]. Tradier `symbol` for the order is the underlying (`SPX`) while `option_symbol` uses the root (`SPXW...`) [S32]. Keep the root exactly; changing SPXW<->SPX changes the contract and settlement.
- `GET /v1/markets/options/lookup?underlying=SPX` and expirations/chains with `includeAllRoots=true` list extra roots; chain rows carry `root_symbol`, `contract_size`, `expiration_type` (`standard|weeklys|quarterlys|eom`) [S32,S33].
- Index multileg legs must share one expiration (`IndexOptionsOneExparyDate`) [S16].
- Adjusted/non-standard options rejected (`TradeNonStandardOptions`) [S16]; check `contract_size` != 100 before mapping.

## 4. Order lifecycle

| Step | Tradier behaviour | Public mapping / note |
|---|---|---|
| Place | `POST .../orders` -> `{"order":{"id":123456,"status":"ok","partner_id":...}}`. HTTP 200 even when downstream (risk, market center) rejects; check `GET` order for `errors` [S3,S16] | Public returns its own order id; store mapping old->new only for logs |
| Preview | same POST + `preview=true` -> cost, commission, fees, `margin_change`, `day_trades`, `result`; no order created, no id [S13] | Public preflight. A Tradier bot running with `preview=true` is a dry run: migrate to preflight-only, never to a live place |
| Status vocab (docs) | `pending, open, partially_filled, filled, expired, canceled, rejected, pending_cancel`; place/modify/cancel responses use `ok` [S14,S15] | pending->pending/new; open->open/working; partially_filled->partially filled; filled->filled; expired->expired; canceled->cancelled; rejected->rejected; pending_cancel->cancel pending. Lumibot also handles `error`, and since 4.6.x treats a place response with `status` `error`/`rejected` or an `errors` payload as a failed submission [S26]; older values like `calculated`, `accepted_for_bidding`, `held`: unconfirmed in current docs |
| Status filter spelling | query param doc text lists `cancelled` while status enum is `canceled` [S14] | match both |
| Cancel | `DELETE .../orders/{id}` -> `{"order":{"id":...,"status":"ok"}}`; the response `status` enum is `ok` or `pending_cancel`. Either means the request was accepted, not that the order is cancelled (downstream errors on cancel also come back as 200; check `GET` order) [S12,S16] | Public cancel is async too; wait for terminal status via stream/poll |
| Modify | `PUT .../orders/{id}` fields `type` (market, limit, stop, stop_limit, debit, credit), `duration`, `price`, `stop`, `tag`. NOT modifiable: `quantity`, `side`, `symbol` (cancel + new) [S11]. (The page's intro sentence mentions "changes in quantity"; its field table says No, so trust the table.) | Public cancel-and-replace can change price AND quantity, and normally keeps the order's id, like Tradier's modify. The guard cancels and places again when it can't replace atomically (always for equity), which gives a new id, so a migrated bot must switch to `GuardResult.order_id` after a replace. Advanced-order contingency cannot be changed (`OrderContingentChangeNotAllowed`) [S16] |
| Query today | `GET .../orders` = orders of the present-day market session; `limit` (default 25), `page`, `status`, `includeTags` [S14] | Public order list |
| Query one | `GET .../orders/{id}` (multileg has `num_legs`, `strategy`, `leg[]`) [S15] | Public get_order covers only 30 days |
| History | `GET .../accounts/{id}/history` (trades, fills, transfers) [S34] | Public history/activity endpoint |
| Fill fields | `avg_fill_price`, `exec_quantity`, `last_fill_price`, `last_fill_quantity`, `remaining_quantity`, `create_date`, `transaction_date` (ISO, examples in UTC `Z`) [S15] | map to Public fill fields |

JSON shape quirk: a single order/position/expiration is returned as an object, many as an array [S14,S33]. Code that does `if isinstance(x, dict): x=[x]` is Tradier-specific and can be dropped. Empty collections may come back as `null`/empty (lumiwealth checks `not data["orders"]`) [S27].

## 5. What Public cannot express, and what to do

| Tradier feature | Public status | Migration action |
|---|---|---|
| `multileg`/`combo` with `type=market` | Not supported (multi-leg LIMIT only) | Convert to LIMIT at a computed net price with explicit sign, or refuse. uvatradier spread helpers (`bull_put_spread`, etc.) ALWAYS send `type=market` [S30] |
| Multileg > 4 legs | n/a at Tradier (max 4) | Public allows up to 6; no action |
| `otoco` where leg0 is single-leg LIMIT and legs1/2 = limit + stop on same instrument | Public BRACKET (entry LIMIT, CORE, whole qty) | Map leg1 limit -> take_profit, leg2 stop -> stop_loss. Check `duration`: `pre/post` cannot map (Public needs CORE) |
| `otoco`/`oco` exit leg of type `stop_limit` | Public stop_loss takes stop_price + limit_price (STOP_LIMIT) for a single-leg entry | Map 1:1 when the entry is single-leg; otherwise bot-managed (public-target.md §6) |
| `otoco`/`oto`/`oco` where leg0 is `stop`/`stop_limit` (stop entry) | Public exits require LIMIT or MARKET entry | Restructure: place stop entry alone, add exits after fill via order stream |
| Advanced orders mixing instruments (leg0 equity, exits option, or leg0 differs from legs 1-2) | Exits must be on the entry instrument | Restructure: separate orders, bot monitors fills |
| `oco` on an existing position (no entry) | Public OCO: verify in Public SDK whether a standalone exit OCO is accepted (unconfirmed here) | Else: place one exit, monitor price stream, cancel/replace |
| Advanced orders around a multileg entry | Not possible on Tradier either (advanced legs are equity/option singles) [S7] | n/a; Public multi-leg cannot carry exits anyway |
| `duration=gtc` lasting > 90 days | GTD max 90 days | Use GTD 90d and add a re-placement job |
| `duration=pre/post` for options | Not allowed at Tradier | n/a |
| Change quantity in place | Tradier cannot; Public can | Bots that cancel+re-place to change qty may use Public cancel-and-replace |
| Trailing stops | Not on Tradier API, not on Public order request | If bot simulates trailing via polling, keep simulation using Public price stream |
| Fractional shares | Tradier: whole numbers only [S2,S3] | n/a; keep integer quantities |
| Routing/algos/Level 2 | Not offered (Level 1 only) [S20] | n/a |
| Position groups (`/positions/groups`) | Tradier-only bookkeeping [S1] | Drop or keep locally |

## 6. Market data, accounts, positions, streaming

| Bot call (Tradier) | Endpoint | Public concept |
|---|---|---|
| Quotes (+greeks) | `GET /v1/markets/quotes?symbols=A,B&greeks=true` (also POST for long lists) [S35] | Public quotes |
| Option expirations | `GET /v1/markets/options/expirations?symbol=&includeAllRoots=&strikes=&contractSize=&expirationType=` [S33] | Public option expirations |
| Option chain (+greeks, IV `mid_iv`, `smv_vol`) | `GET /v1/markets/options/chains?symbol=&expiration=YYYY-MM-DD&greeks=true` [S36] | Public option chain + greeks |
| Option strikes / lookup | `GET /v1/markets/options/strikes`, `/v1/markets/options/lookup` [S1,S32] | Public chain |
| Bars | `GET /v1/markets/history` (daily/weekly/monthly), `GET /v1/markets/timesales` (intraday) [S37,S38] | Public price history |
| Clock / calendar | `GET /v1/markets/clock`, `/v1/markets/calendar` [S1] | Public market hours or local calendar |
| Profile | `GET /v1/user/profile` (account numbers) [S18] | Public accounts |
| Balances | `GET /v1/accounts/{id}/balances` [S39] | Public portfolio/buying power |
| Positions | `GET /v1/accounts/{id}/positions`: `symbol` (OCC for options), `quantity` (negative = short), `cost_basis` (total), `date_acquired` [S40] | Public portfolio positions; check sign convention for shorts |
| Gain/loss | `GET /v1/accounts/{id}/gainloss` [S1] | Public tax lots / history |
| Market stream | `POST /v1/markets/events/session` -> `sessionid` (connect within 5 min); WS `wss://ws.tradier.com/v1/markets/events` send `{"symbols":[...],"sessionid":...,"filter":["quote","trade","summary","timesale","tradex"]}`; HTTP stream on `stream.tradier.com`; one session at a time; HTTP stream closes after 15 min of no data [S21,S22] | Public price stream |
| Account/order stream (beta) | `POST /v1/accounts/events/session`; WS `.../v1/accounts/events` send `{"events":["order"],"sessionid":...,"excludeAccounts":[]}`; payload has `id,status,type,price,stop_price,avg_fill_price,executed_quantity,remaining_quantity` [S23] | Public order/trade websocket |

## 7. Pitfalls (each can silently change the order or lose money)

1. Credit/debit sign: Tradier `price` positive + `type` gives direction; Public net price is signed (+debit, -credit). Always derive the sign from `type` (3.2).
2. `type=market` multilegs (default in uvatradier spread helpers; Lumibot default multileg type is `market` [S26,S30]) cannot be placed on Public; do not silently turn them into a limit at 0 or at a stale price.
3. Leg quantities are absolute on Tradier; Public uses ratios x order quantity. Sending Tradier quantities as Public ratios with quantity N multiplies size by N.
4. Leg order is not semantic at Tradier; uvatradier `bear_put_spread` puts buy_to_open at index 0, `bull_put_spread` puts sell_to_open at index 0 [S30]. Map each leg by its own side, never by position.
5. Open/close inference: code that sends BUY/SELL and lets a library infer to_open/to_close must compute OPEN/CLOSE from Public positions explicitly.
6. `sell` vs `sell_short` on equities: on Tradier these are different intents enforced against positions; on Public make sure a `sell_short` maps to an opening short, and `sell` never opens one.
7. Prices are per share; option notional = price x 100 (x `contract_size` if non-standard). Preview `cost`/`order_cost` are dollars [S13].
8. Root symbols: SPX (AM-settled monthly) vs SPXW (PM-settled) vs SPXO (AM-settled weeklies, new Nov 2026). Do not "normalise" SPXW to SPX or rebuild OSI from `symbol` + strike; copy `option_symbol` verbatim.
9. Extended hours: `pre`/`post` expire at session end (09:24 / 19:55 ET). Public EXTENDED semantics may differ; schedule explicit cancels if the bot depended on auto-expiry.
10. GTC -> GTD 90 days: long-lived GTC orders will expire on Public; add re-placement or alerting.
11. Place returns HTTP 200 + `status: ok` even when the order is later rejected; Tradier bots often poll `GET` for `errors`. On Public rely on order status/stream, not on HTTP 200.
12. `preview=true` bots are dry-run; never migrate them into live placement. Conversely, removing `preview` during cleanup turns a dry run into a live order.
13. Paper vs live: lumiwealth-tradier defaults `is_paper=True`, uvatradier defaults `live_trade=False`, Lumibot uses `PAPER` [S27,S28,S30]. Map the bot's paper flag to Public's corresponding environment deliberately; do not assume live.
14. Sandbox data is 15-min delayed and has no market stream [S20,S23]; thresholds tuned on sandbox fills may behave differently live.
15. Rate limits per token per minute: trading 60 (prod and sandbox); standard (/accounts, /orders reads, /users, /watchlists) 120 prod / 60 sandbox; market data 120 prod / 60 sandbox. Standard does NOT include placing orders. Exceeding returns HTTP 400 with plain-text body `Quota Violation: Expires <epoch-ms>` (Content-Type `plain/text`), not 429, per Tradier docs; Tradier says it confirmed this by live testing on the market-data category only (`/markets/quotes`), so behaviour for trading/standard categories is unconfirmed [S19,S16]. Remove Tradier-specific throttles/backoff and apply Public's limits.
16. Retry logic: lumiwealth-tradier retries GETs only and treats 404/502 as temporary [S27]; raw-REST bots that retry POSTs on timeout can duplicate orders; do not port blind POST retries to Public.
17. Modify cannot change quantity/side/symbol on Tradier; bot code that cancels then re-places has a window with no order; on Public use the guard's replace for price/qty (it chooses atomic when it can). Follow `GuardResult.order_id` afterwards: the same id after an atomic replace, a new one after a cancel-then-place.
18. Lumiwealth `modify()` sends `price`/`stop` only when truthy (a value of 0 is dropped) and never sends `type` [S27].
19. Single object vs list responses and possible null collections; drop Tradier normalisers, use Public SDK models.
20. Time zones: Tradier timestamps in examples are UTC ISO (`...Z`) while session windows are stated in ET [S2,S15]; streaming `date` fields are epoch ms [S21].
21. Order history: Tradier `GET orders` is today's session only; bots reconciling older orders use `/history`. Public `get_order` is limited to 30 days.
22. Tag: Tradier `tag` (letters, digits, dash) is often used to attribute orders per strategy (Lumibot filters by tag [S26]); preserve the attribution using Public's client-side reference mechanism or local storage.
23. Equity symbols with dots: lumiwealth-tradier converts `BRK.B` -> `BRK/B` before sending [S27]; convert back to Public's symbol format.

## 8. Sources
1. https://docs.tradier.com/llms.txt
2. https://docs.tradier.com/brokerage-api/trading/place-order
3. https://docs.tradier.com/brokerage-api/trading/place-equity-order
4. https://docs.tradier.com/brokerage-api/trading/place-multileg-order
5. https://docs.tradier.com/brokerage-api/trading/place-combo-order
6. https://docs.tradier.com/brokerage-api/trading/place-option-order
7. https://docs.tradier.com/brokerage-api/trading/advanced-orders
8. https://docs.tradier.com/brokerage-api/trading/place-oco-order
9. https://docs.tradier.com/brokerage-api/trading/place-oto-order
10. https://docs.tradier.com/brokerage-api/trading/place-otoco-order
11. https://docs.tradier.com/brokerage-api/trading/change-order
12. https://docs.tradier.com/brokerage-api/trading/cancel-order
13. https://docs.tradier.com/brokerage-api/trading/preview-order
14. https://docs.tradier.com/brokerage-api/account-details/get-account-orders
15. https://docs.tradier.com/brokerage-api/account-details/get-single-order
16. https://docs.tradier.com/brokerage-api/overview/error-responses
17. https://docs.tradier.com/brokerage-api/overview/endpoints
18. https://docs.tradier.com/brokerage-api/overview/authentication
19. https://docs.tradier.com/brokerage-api/overview/rate-limits
20. https://docs.tradier.com/brokerage-api/overview/faq
21. https://docs.tradier.com/brokerage-api/streaming/http-streaming
22. https://docs.tradier.com/brokerage-api/streaming/websocket-market-data-streaming
23. https://docs.tradier.com/brokerage-api/streaming/websocket-account-data-streaming
24. https://docs.tradier.com/brokerage-api/overview/libraries-and-open-source
25. https://pypi.org/project/lumiwealth-tradier/ (JSON: https://pypi.org/pypi/lumiwealth-tradier/json)
26. https://github.com/Lumiwealth/lumibot (lumibot/brokers/tradier.py)
27. https://github.com/Lumiwealth/lumiwealth-tradier (lumiwealth_tradier/base.py, orders.py, tradier.py)
28. https://pypi.org/project/lumibot/
29. https://pypi.org/project/uvatradier/
30. https://github.com/thammo4/uvatradier (uvatradier/base.py, options_order.py, stream.py)
31. https://pypi.org/project/tradier-python/ , https://pypi.org/project/pytradier/
32. https://docs.tradier.com/brokerage-api/market-data/get-lookup-options-symbols
33. https://docs.tradier.com/brokerage-api/market-data/get-options-expirations
34. https://docs.tradier.com/brokerage-api/account-details/get-account-history
35. https://docs.tradier.com/brokerage-api/market-data/get-quotes
36. https://docs.tradier.com/brokerage-api/market-data/get-options-chains
37. https://docs.tradier.com/brokerage-api/market-data/get-historical-pricing
38. https://docs.tradier.com/brokerage-api/market-data/get-time-and-sales
39. https://docs.tradier.com/brokerage-api/account-details/get-account-balance
40. https://docs.tradier.com/brokerage-api/positions/get-account-positions
41. https://www.cboe.com/tradable_products/sp_500/spx_options/specifications , https://www.cboe.com/tradable_products/sp_500/spx_weekly_options/specifications/
42. https://www.cboe.com/notices/content/?id=62365 (SPXO AM-settled weeklies, trade date 2026-11-09)
43. https://files.pythonhosted.org/ lumibot-4.6.131 wheel (lumibot/brokers/tradier.py, broker.py), lumiwealth_tradier-0.1.18 wheel, uvatradier-0.4.7 sdist (fact-check 2026-12-18)

## Fact-check (2026-12-17)

Method: re-fetched 16 Tradier doc pages live as `.md` on 2026-12-18 (place-order, equity/option/multileg/combo/oco/oto/otoco, change, cancel, preview, get-orders, get-single-order, error-responses, rate-limits, FAQ). All were byte-identical to the 2026-12-17 copies in raw/. Read the source of the published packages: the lumibot 4.6.131 wheel, the lumiwealth_tradier 0.1.18 wheel and the uvatradier 0.4.7 sdist. Checked PyPI JSON. Ran web searches for the open questions. Did not sign in anywhere, create accounts or call any trading endpoint.

### Verified (no change needed)
- Sides. Equity: buy, sell, sell_short, buy_to_cover. Option: buy_to_open, buy_to_close, sell_to_open, sell_to_close. Combo leg 0 takes equity sides and legs 1-2 take option sides. OCO/OTO/OTOCO legs accept both sets [S3-S10].
- Types. Equity/option: market, limit, stop, stop_limit. Multileg/combo: market, debit, credit, even (`price` is required for debit/credit/even and there is no `stop`). OCO legs and OTOCO legs 0-2: limit, stop, stop_limit. OTO leg 1 also allows market [S4-S10].
- Net price. Direction comes from `type`. `price` is the "net premium for the entire order (per one full set of legs)". The doc's own 4-leg example sends `type=credit price=1.00` (positive). uvatradier rejects `limit_price <= 0` for debit/credit. lumiwealth-tradier and Lumibot pass `price` through unchanged. The debit->+p / credit->-p mapping stands [S2,S4,S30,S43].
- Multileg has at most 4 legs. Combo is 1 equity leg + 1-2 option legs. Leg quantities are absolute ("quantity of shares/contracts for that leg") [S2,S4,S5].
- Durations: day, gtc, pre, post for every class. Pre is 7:00-9:24 AM and post is 4:00-7:55 PM (the doc says "EST" and writes "19:55 PM"). Equity only, limit only, expires at session end, cannot be placed outside the window [S2].
- `MarketOrderIsGtc`, `ShortOrderIsGtc`, `LongPositionCrossZero`, `UnexpectedSellOrderOption`, `UnexpectedBuyOrderOption`, `IndexOptionsOneExparyDate`, `TradeNonStandardOptions` and `OrderContingentChangeNotAllowed` exist with the meanings given [S16].
- Place returns 200 for downstream errors, and you have to check `GET` order for `errors`. Tradier says this is most likely on complex placement, modification and cancellation [S16].
- Modify (PUT) can change type (market, limit, stop, stop_limit, debit, credit), duration, price, stop and tag. It cannot change quantity, side or symbol [S11].
- Status enum: pending, open, partially_filled, filled, expired, canceled, rejected, pending_cancel. The filter text spells it `cancelled`. `limit` defaults to 25. GET orders covers only the present day's session [S14,S15].
- Rate limits: 60/120/120 in production and 60/60/60 in sandbox. The "Quota Violation" 400 is documented [S19].
- Option symbol is OCC without spaces (e.g. `AAPL261002C00335000`). Positions use negative quantity for shorts. Streaming gives 5 min to connect, one session at a time, and the HTTP stream closes after 15 min with no data. There is no sandbox streaming and sandbox data is delayed 15 min [S2,S20-S23,S40].
- Libraries (PyPI, 2026-12-18): lumiwealth-tradier 0.1.18 (uploaded 2026-01-05), `is_paper=True` default, tag regex `^[a-zA-Z0-9-]+$`, `BRK.B`->`BRK/B`, retries GETs only, treats 404/502 as temporary, `modify()` sends only truthy price/stop and never `type`. lumibot 4.6.131 (uploaded 2026-12-18 04:05 UTC; releases are near-daily, so re-check), config keys ACCESS_TOKEN/ACCOUNT_NUMBER/PAPER, env vars as listed, multileg defaults to `market`, trailing stops refused. uvatradier 0.4.7 (2024-10-15), `live_trade=False`, prints `wahoowa`, exports as listed, the four spread helpers hard-code `type=market` with leg order as stated. tradier-python 0.1.3 (2021). pytradier 0.1.0 (2024) [S25-S31,S43].

### Corrected (before -> after)
1. Order types table: "debit / credit / even ... (also accepted by change-order)" -> change-order accepts `debit` and `credit` only, not `even` [S11].
2. Cancel: response "`status":"ok"`" -> the response `status` enum is `ok` or `pending_cancel`. Neither confirms the cancel. Cancel downstream errors also return 200 [S12,S16].
3. OTOCO: no per-leg duration mentioned -> per-leg `duration[i]` is allowed when the main `duration` is omitted, and legs 1-2 must match. OCO: added that per-leg durations must match and that both legs must share `symbol`/`option_symbol` [S7,S8,S10].
4. Open/close enforcement: only `LongPositionCrossZero` was listed for equities -> added `UnexpectedSellOrder`, `UnexpectedBuyOrder` (a buy against a short must be `buy_to_cover`), `UnexpectedBuyToCoverOrder`, `UnexpectedSellShortOrder`, plus the option forms `UnexpectedBuyToCoverOrderOption` and `UnexpectedSellShortOrderOption` [S16].
5. Lumibot intent inference: "Lumibot `resolve_option_order_intent`" in the Tradier broker -> the method is defined in `lumibot/brokers/broker.py`, is called from Tradier `_lumi_side2tradier` for single-leg options, and rejects over-closes [S26,S43].
6. Lumibot status handling: "Lumibot also handles `error`" -> 4.6.131 also treats a place response with status `error`/`rejected` or an `errors` payload as a failed submission. The raw/lumibot_tradier.py copy predates this [S43].
7. Index roots: SPX/SPXW/RUT/RUTW only -> added `SPXO` (Cboe AM-settled SPX weeklies, trade date 2026-11-09) as another root to copy verbatim. Settlement facts are now cited to Cboe [S41,S42].
8. Rate-limit pitfall: "400 Quota Violation per Tradier docs" -> Tradier confirmed it by live testing on the market-data category (`/markets/quotes`) only. Content-Type is `plain/text`. The Standard category excludes placing orders [S19].
9. Modify row and pitfall 17: "Public cancel-and-replace keeps id" (stated as fact) -> marked "verify against Public SDK (unconfirmed here)". Also noted that the change-order intro says "changes in quantity", which contradicts its own field table. The table governs.
10. Combo row: added that the unit of combo `price` when one leg is shares is unconfirmed (the doc only says "net premium for the entire order across all legs combined").

### Still unconfirmed
- Whether Tradier accepts a negative multileg/combo `price`. No doc says so. Every example and library uses a positive value.
- What the net `price` means for unequal leg quantities (1:2 ratio spreads), and its unit for combo orders with a share leg.
- Whether PUT modify keeps the same order id. The path and response example suggest it does, but nothing states it.
- Tradier GTC lifetime. Searches found no Tradier statement, only other brokers' 90-day caps.
- Status values beyond the documented enum (calculated, accepted_for_bidding, held). `error` appears only in Lumibot code.
- Whether empty collections come back as `null`.
- Whether the 400 "Quota Violation" also applies to the trading and standard categories. Not tested here.
- Whether Tradier lists or accepts SPXO contracts.
- Public-side items, not researched here: whether a standalone OCO on an existing position is allowed, the combo equity-leg ratio convention, (for cancel-and-replace ids, see public-target.md).
