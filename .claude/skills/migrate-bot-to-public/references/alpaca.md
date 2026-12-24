# Alpaca (Trading API, options incl. multi-leg `mleg`) -> Public migration reference

> **Public side:** the Public columns here are summaries. Where they disagree with `public-target.md` (the kit's own, code-checked description of Public, the SDK and the guard), `public-target.md` wins. Settled facts: after a replace, `GuardResult.order_id` is the working order (an atomic replace normally keeps the original id, a cancel-then-place uses the fresh one); single-leg equity/option entries can carry BRACKET/OTO/OCO exits (take-profit limit, stop-loss stop or stop-limit); multi-leg orders cannot carry exits; trailing stops are not available through the kit. GTC becomes GTD: the kit uses 60 days out, or the option's expiration day if sooner, and Public's cap is 90 days. Bracket exits inherit the entry's time in force and expiration. Refuse a pre-market-only or post-market-only session; don't widen it to EXTENDED.

- Broker: Alpaca Securities LLC, Trading API v2 (retail/self-directed). Broker API (partner) noted only where it differs.
- Last verified: 2026-12-17 (docs fetched 2026-12-17/18; page `updatedAt` stamps noted in Sources)
- Re-check these official pages at migration time (Alpaca changes options features often; the 2026 additions were options extended hours, GTD for event contracts, index options):
  - Options overview + validations: https://docs.alpaca.markets/us/docs/options-trading
  - Multi-leg (Level 3): https://docs.alpaca.markets/us/docs/options-level-3-trading
  - Create order (OpenAPI, authoritative for fields/enums/sign): https://docs.alpaca.markets/us/reference/postorder
  - Replace order: https://docs.alpaca.markets/us/reference/patchorderbyorderid-1
  - Cancel order: https://docs.alpaca.markets/us/reference/deleteorderbyorderid-1
  - List orders: https://docs.alpaca.markets/us/reference/getallorders-1
  - Order guide (TIF tables, bracket/OCO/OTO, lifecycle, extended hours): https://docs.alpaca.markets/us/docs/orders-at-alpaca
  - Equity options extended hours FAQ: https://docs.alpaca.markets/us/docs/equity-options-extended-hours-faq
  - Expiration / 0DTE FAQ: https://docs.alpaca.markets/us/docs/options-expiration-0-dte-faq-1
  - trade_updates websocket: https://docs.alpaca.markets/us/docs/websocket-streaming
  - Auth + hosts: https://docs.alpaca.markets/us/docs/authentication ; Paper: https://docs.alpaca.markets/us/docs/paper-trading
  - Machine-readable index of all pages: https://docs.alpaca.markets/us/llms.txt ; OpenAPI: https://docs.alpaca.markets/openapi/trading-api.json
  - alpaca-py source: https://github.com/alpacahq/alpaca-py (alpaca/trading/requests.py, enums.py, client.py)


## Contents
- 1. Python surfaces bots use
- 2. Order model mapping
- 3. Order lifecycle
- 4. Things Public cannot express (and what to do)
- 5. Market data, accounts, positions, streaming
- 6. Pitfalls (silent order changes / money loss)
- 7. Unconfirmed / conflicting (verify at migration time)
- 8. Sources
- Fact-check (2026-12-17)

## 1. Python surfaces bots use

| Surface | Version / status (2026-12-17) | Maintainer | Notes |
|---|---|---|---|
| `alpaca-py` (PyPI `alpaca-py`, import `alpaca`) | 0.45.0 (2026-11-05), Python >=3.10, actively developed | Alpaca (alpacahq) | Official SDK. Supports `OrderClass.MLEG`, `OptionLegRequest`, `PositionIntent`. [S10][S11] |
| `alpaca-trade-api` (import `alpaca_trade_api`) | 3.2.0 (2024-01-12); GitHub repo **archived** (archive date not exposed; last push 2024-12-02) | Alpaca (legacy) | No `legs`/`mleg`/`position_intent` params in `submit_order`, and `submit_order` **defaults `side="buy"`, `type="market"`, `time_in_force="day"`** (pitfall 22); options bots on it use raw REST (`api._request` / `requests`). [S12][S13] |
| Raw REST | `POST/GET/PATCH/DELETE {base}/v2/orders...` | - | Common in mleg bots written before alpaca-py supported mleg. [S3] |
| Trade-events websocket | `wss://api.alpaca.markets/stream` / `wss://paper-api.alpaca.markets/stream`, stream `trade_updates` | - | Binary frames on paper. [S8] |
| Market-data websocket | `wss://stream.data.alpaca.markets/v1beta1/{indicative|opra}` (options, msgpack only) | - | [S16] |
| Wrappers seen in the wild | lumibot, backtrader-alpaca, etc. (community) | third party | Not covered; look for underlying alpaca-py / REST calls. |

### How a bot authenticates (recognise and remove)
| Pattern | Where |
|---|---|
| Headers `APCA-API-KEY-ID` / `APCA-API-SECRET-KEY` (case-insensitive) | Raw REST and websockets. Trading API also accepts HTTP Basic (key id = user, secret = password). OAuth client-credentials flow is "not yet available for Trading API"; OAuth bearer tokens exist for Connect apps (`oauth_token=` in alpaca-py). [S7] |
| Env vars `APCA_API_KEY_ID`, `APCA_API_SECRET_KEY`, `APCA_API_BASE_URL`, `APCA_API_DATA_URL`, `APCA_API_STREAM_URL`, `APCA_API_OAUTH_TOKEN`, `APCA_RETRY_MAX/WAIT/CODES` | Legacy `alpaca-trade-api` reads these. [S13] |
| `TradingClient(api_key, secret_key, paper=True|False, oauth_token=..., url_override=...)` | alpaca-py. `paper` **defaults to True**. [S11] |
| Websocket auth message `{"action":"authenticate","data":{"key_id":..,"secret_key":..}}` (or `auth` with key/secret on data stream) | [S8][S17] |
Remove all of the above; Public auth goes through the safety layer. Paper and live keys are different credentials. [S7]

### How to recognise Alpaca in code
- Imports: `from alpaca.trading.client import TradingClient`, `alpaca.trading.requests` (`MarketOrderRequest`, `LimitOrderRequest`, `StopOrderRequest`, `StopLimitOrderRequest`, `TrailingStopOrderRequest`, `OptionLegRequest`, `ReplaceOrderRequest`, `GetOrdersRequest`, `GetOptionContractsRequest`, `ClosePositionRequest`, `TakeProfitRequest`, `StopLossRequest`), `alpaca.trading.enums` (`OrderSide`, `OrderType`, `OrderClass`, `TimeInForce`, `PositionIntent`, `QueryOrderStatus`), `alpaca.trading.stream.TradingStream`, `alpaca.data.historical.option.OptionHistoricalDataClient`, `alpaca.data.live.option.OptionDataStream`, `alpaca.data.enums.OptionsFeed`; legacy `import alpaca_trade_api as tradeapi; tradeapi.REST(...)`, `tradeapi.Stream`.
- Hosts (from alpaca-py `BaseURL`): `https://api.alpaca.markets` (live), `https://paper-api.alpaca.markets` (paper), `https://data.alpaca.markets`, `wss://stream.data.alpaca.markets`, `wss://api.alpaca.markets/stream`, `wss://paper-api.alpaca.markets/stream`; Broker API `broker-api(.sandbox).alpaca.markets`, `authx.alpaca.markets`. [S14][S7]
- JSON keys: `order_class: "mleg"`, `legs`, `ratio_qty`, `position_intent`, `client_order_id`, `extended_hours`, `time_in_force`.

## 2. Order model mapping

### 2.1 Request fields (POST /v2/orders) -> Public
| Alpaca field | Meaning | Public mapping | Order-changing risk |
|---|---|---|---|
| `symbol` | ticker, OCC option symbol, or **asset UUID**; omitted for mleg [S3] | instrument symbol (equity) / compact OSI (option) | If a UUID is passed, resolve via `GET /v2/options/contracts/{symbol_or_id}` or `/v2/assets/{id}` first. |
| `qty` (string) | shares / contracts; for mleg = number of strategy units [S3] | order quantity | Options: must be whole [S1]. Equity fractional allowed on Alpaca only for market+day [S3]. |
| `notional` | dollar amount; market+day only; not allowed for options [S1][S3] | none for options; Public equity notional: verify in Public SDK | Do not convert silently to qty at stale price. |
| `side` `buy`/`sell` | required except mleg [S3] | BUY/SELL | - |
| `type` | `market, limit, stop, stop_limit, trailing_stop` [S3] | MARKET/LIMIT/STOP/STOP_LIMIT | trailing_stop has no Public equivalent (sec 5). |
| `time_in_force` | see 2.5 | DAY / GTD | GTC -> GTD (<=90d). |
| `limit_price`, `stop_price` | per-share premium for options (e.g. 1.05 = $105/contract) [S2] | same field, same unit (confirm Public is per-share premium) | Never multiply by 100. |
| `extended_hours` bool | see 2.6 | equity session (CORE/EXTENDED/...) | Options ETH has no clear Public equivalent (sec 5). |
| `order_class` | `simple`/"" , `bracket`, `oco`, `oto`, `mleg` [S3] | single-leg / BRACKET / OCO / OTO / multi-leg | Alpaca bracket/oco/oto are **equity only** [S3]. |
| `position_intent` | `buy_to_open, buy_to_close, sell_to_open, sell_to_close` [S3] | side + OPEN/CLOSE | See 2.7. |
| `legs[]` (mleg) | `{symbol, ratio_qty, side, position_intent}`, max 4 [S3] | multi-leg legs (Public allows 2-6) | - |
| `take_profit.limit_price`, `stop_loss.stop_price` (+opt `stop_loss.limit_price`) | bracket/oco/oto exits [S6] | Public take_profit limit / stop_loss stop (+ optional limit_price -> STOP_LIMIT) | Maps 1:1, including a stop-limit exit. |
| `client_order_id` (<=128 chars, unique) | idempotency/tracking [S3] | keep in bot-side map; Public order id is the key | Bots that look up orders by client id need a local map. |
| `advanced_instructions` | Elite Smart Router DMA/TWAP/VWAP, destination, display_qty [S3][S18] | none | Refuse / strip with user consent (sec 5). |
| `trail_price` / `trail_percent` | trailing stop [S3] | none | sec 5. |
| `expires_at` | only with `gtd`, which is **event-contract only** [S3] | n/a | - |

### 2.2 Single-leg equity
| Alpaca | Public |
|---|---|
| `MarketOrderRequest(symbol="SPY", qty=10, side=BUY, time_in_force=DAY)` | equity MARKET BUY 10, DAY, CORE |
| `LimitOrderRequest(..., limit_price=600, extended_hours=True, time_in_force=DAY)` | equity LIMIT, session EXTENDED (Alpaca ext. hours = limit + day/gtc only [S6]) |
| `time_in_force=CLS` + market/limit | MARKET_ON_CLOSE / LIMIT_ON_CLOSE |
| `time_in_force=OPG` (MOO/LOO) | **no Public equivalent** listed -> refuse or ask |
| `IOC` / `FOK` | **no Public equivalent** -> refuse, or DAY limit + immediate cancel-on-timeout (behaviour differs; ask) |
| bracket / oto / oco equity | Public BRACKET/OTO/OCO (single-leg, CORE, whole qty, entry LIMIT or MARKET). Alpaca brackets allow `gtc` (Public: DAY or GTD, so flag) and stop-limit SL (Public supports it via stop_loss.limit_price). |

### 2.3 Single-leg option
Alpaca validations for options: whole `qty`, no `notional`, TIF `day` or `gtc`, type `market|limit|stop|stop_limit` (stop types single-leg only); `extended_hours` only for designated symbols (2.6) [S1][S3][S9].
| Alpaca | Public |
|---|---|
| `{"symbol":"AAPL261218C00250000","qty":"2","side":"sell","type":"limit","limit_price":"1.05","time_in_force":"day","position_intent":"sell_to_open"}` | option LIMIT SELL 2 AAPL261218C00250000 @1.05, OPEN, DAY |
| `stop` / `stop_limit` option | Public STOP / STOP_LIMIT option |
| Alpaca options cannot carry bracket/oco/oto (order_class only simple/mleg for options [S3]) | Public CAN attach exits to single-leg option entry; only add if user asks (behaviour change). |

### 2.4 Multi-leg option (`order_class: "mleg"`)
| Aspect | Alpaca rule | Source | Public mapping |
|---|---|---|---|
| Legs | 2-4 legs (alpaca-py enforces >=2, <=4, unique symbols) | [S3][S11] | 2-6 legs, at most 1 equity leg |
| Leg quantity | `ratio_qty` = proportion; ratios must be in lowest terms (GCD = 1), else rejected | [S2] | leg ratio (copy as-is) |
| Order quantity | top-level `qty` (required) = number of strategy units; fills per leg = qty x ratio_qty | [S3] | order quantity |
| Leg side | `side` per leg; optional in the REST schema (`MLegOrderLeg` requires only `symbol`, `ratio_qty`); alpaca-py `OptionLegRequest` requires at least one of `side` / `position_intent` | [S3][S11] | derive BUY from `buy_to_*`, SELL from `sell_to_*` |
| Open/close | `position_intent` per leg | [S2][S3] | OPEN / CLOSE per leg |
| Types | `market` or `limit` only | [S3][S11] | **LIMIT only** -> market mleg must become a limit (ask user for price policy, e.g. from preflight / quote mid) |
| TIF | `day`, `gtc` | [S3][S9] | DAY / GTD |
| **Net price sign** | `limit_price` **positive = debit (you pay), negative = credit (you receive)** | [S3] postorder + patch schema; alpaca-py `LimitOrderRequest` docstring [S11] | **Same convention as Public**: copy sign unchanged |
| Equity leg | L3 page: "MLeg orders that include an equity leg are not supported"; ETH FAQ says for ETH "An order with a stock leg is not supported", yet lists error "equity legs are allowed only with a corresponding amount of call contracts" (hints covered-call combos may exist in RTH) | [S2][S9] | **unconfirmed**; treat as not supported on Alpaca; if a bot sends one, Public allows 1 equity leg |
| Uncovered legs | an mleg is accepted only if all its legs are covered within the same mleg (e.g. two short calls rejected) | [S2] | Public rules may differ: preflight first |
| Index options | same-expiration only; no calendars/diagonals | [S20] | - |
| Parent `side` in responses | the only documented mleg response (trade_updates fill example) is a two-long-leg combo whose parent shows `side: "buy"`; parent `side` semantics for spreads/credits are **undocumented (unconfirmed)**; derive direction from leg `side`/`position_intent` only | [S8] example | ignore parent side |

Docs inconsistency to know: the Level 3 guide's iron-condor example (buy 190P, sell 195P, sell 205C, buy 210C = short condor, a credit) uses `"limit_price": "1.80"` (positive), and its roll examples use positive 2.05. The OpenAPI reference (postorder and patch) and alpaca-py both say negative = credit [S2][S3][S11]. Treat the reference as authoritative, but **when migrating, check the bot's own sign handling**: a bot that sends positive prices for credits was relying on behaviour that contradicts the spec; ask the user and verify with Public preflight before mapping. If nobody can answer and the strategy, fill accounting or docs say credit, send a credit, keep it from going live until confirmed, and tell the user that **the old results don't carry over**: a positive limit offered to pay, so those paper fills came at prices a real credit order won't get.

#### Worked credit-spread example (bull put credit spread, 2 units)
Alpaca (raw JSON):
```json
{"order_class":"mleg","qty":"2","type":"limit","limit_price":"-1.25","time_in_force":"day",
 "legs":[{"symbol":"SPY261218P00600000","ratio_qty":"1","side":"sell","position_intent":"sell_to_open"},
         {"symbol":"SPY261218P00590000","ratio_qty":"1","side":"buy","position_intent":"buy_to_open"}]}
```
alpaca-py:
```python
LimitOrderRequest(order_class=OrderClass.MLEG, qty=2, limit_price=-1.25, time_in_force=TimeInForce.DAY,
  legs=[OptionLegRequest(symbol="SPY261218P00600000", ratio_qty=1, side=OrderSide.SELL, position_intent=PositionIntent.SELL_TO_OPEN),
        OptionLegRequest(symbol="SPY261218P00590000", ratio_qty=1, side=OrderSide.BUY, position_intent=PositionIntent.BUY_TO_OPEN)])
```
Public equivalent: multi-leg LIMIT, quantity 2, DAY, net price **-1.25** (credit, receive $125 per unit, $250 total before fees), legs: SELL OPEN SPY261218P00600000 ratio 1; BUY OPEN SPY261218P00590000 ratio 1. Run preflight; expected max-loss BPR = (600-590 - 1.25) x 100 x 2 = $1,750 (Public's figure governs).
Closing it later: Alpaca `limit_price:"0.40"` (debit), legs `buy_to_close` 600P / `sell_to_close` 590P -> Public net price +0.40, legs BUY CLOSE / SELL CLOSE.

### 2.5 Time in force
| Alpaca | Allowed for | Public | Note |
|---|---|---|---|
| `day` | all | DAY | Queued to next session if sent after close [S3]. |
| `gtc` | equity, options (single & mleg) | GTD, expiry <= 90 days | Alpaca auto-cancels GTC after 90 days anyway (aged-order policy, 4:15pm ET on `expires_at`) [S6]. Pick expiry = min(bot intent, 90d); ask if unclear. |
| `opg`, `cls`, `ioc`, `fok` | equity only (options: No per TIF table) [S6] | `cls` -> MOC/LOC; others none | |
| `gtd` + `expires_at` | event contracts only [S3] | - | |
Note: alpaca-py `TimeInForce` docstring still says options "day" only; the API reference says `day, gtc` [S3][S11]. Trust the API reference.

### 2.6 Sessions / extended hours
| Asset | Alpaca | Public |
|---|---|---|
| Equity | `extended_hours=true`, limit + day/gtc only; overnight 8pm-4am Sun-Fri, pre 4-9:30am, after 4-8pm ET [S6] | EXTENDED; overnight -> TWENTY_FOUR_HOURS (confirm session semantics) |
| Equity options | FAQ states targeted production go-live **Dec 4, 2026**: `extended_hours=true` on **designated** symbols (29 at launch: 24 stocks + SPY, QQQ, IWM, GLD, XLF; list reviewed semi-annually; filter `has_options_extended_hours`) -> Early Morning 7:30-9:25am ET and (designated stocks) After Hours/curb 4:00-4:15pm (half days: 1:00-1:15pm). Orders sent 9:25-9:30 or overnight with the flag are queued. ETH orders must be DAY LIMIT (GTC not supported at launch); single-leg or option-only mleg (stock leg not supported); flag cannot be changed by replace. Non-designated -> 422 `42210000`; account not enabled -> 403 `40310000` [S9]. Note: the older Options overview page still lists `extended_hours` must be false for options (stale vs FAQ) [S1] | No option session field listed for Public -> treat as **unsupported**: refuse or trade RTH only with user consent |
| Late-close ETF options (the 5 designated ETFs **and** other late-close ETFs) | 4:00-4:15pm is part of the regular session without the flag [S9] | check Public cutoff for these |
| Index options | no extended hours; same-day PM contracts (SPXW, XSP) stop at 4:00pm ET, longer-dated PM contracts trade to 4:15pm ET [S20][S19] | - |

### 2.7 Open/close (position_intent)
- Values: `buy_to_open`, `buy_to_close`, `sell_to_open`, `sell_to_close` [S3]. Top-level `position_intent` exists for single-leg; per-leg for mleg.
- If omitted: Alpaca's server-side inference is **unconfirmed** in docs (no documented default). alpaca-py only requires side or intent per leg [S11].
- Migration rule: if the bot omits intent, derive OPEN/CLOSE from current Public positions at order time (closing = reduces an existing opposite position in that exact contract; otherwise OPEN). Never default to OPEN for a sell: a "sell" meant to close a long becomes a naked short open.
- Side/intent conflicts (e.g. side `buy` + `sell_to_close`) -> refuse; do not guess.

### 2.8 Option symbols and roots
- Alpaca uses compact OCC/OSI already: `ROOT + YYMMDD + C|P + strike*1000 (8 digits)`, no spaces, e.g. `AAPL240119C00100000` [S1]. Conversion to Public compact OSI: identity. Validate with `^[A-Z]{1,6}\d{6}[CP]\d{8}$`; strip any space padding a bot might add.
- Contract objects (`/v2/options/contracts`) carry `root_symbol`, `underlying_symbol`, `expiration_date`, `strike_price`, `type`, `style`, `size` ("100"), `id` (UUID) [S1]. Default filter `expiration_date_lte` = next weekend, `limit` default 100 (max 10000, paginated) (bots relying on defaults see a narrow chain) [S1][S3].
- Index options (documented on Broker API page; Trading API 0DTE FAQ also references SPXW/XSP): roots SPX (AM), SPXW (PM), SPXO (AM weeklies), XSP (PM), VIX/VIXW (AM), DJX (AM)/DJXW (PM). List by underlier `SPX`, `XSP`, `VIX`, `DJX`; weekly roots sit under them. European, cash-settled, no DNE/early exercise, same-expiration mleg only [S20][S19]. OSI root (SPXW) != underlying (SPX): build symbols from `root_symbol`, not `underlying_symbol`.

## 3. Order lifecycle

### 3.1 Place
- `POST /v2/orders` -> 200 with full Order object; id = `id` (UUID); `client_order_id` echoed. alpaca-py `submit_order()` returns `Order`. 403 = insufficient buying power / wash-trade / conflicting order; 422 = bad params [S3].
- mleg response: parent order with `legs[]` child orders (each with own `id`, `ratio_qty`, `position_intent`, `asset_class:"us_option"`) [S3].
- Public: place returns order id; status is asynchronous; poll or stream.

### 3.2 Status vocabulary -> Public (Public names generic; map to the SDK's enum)
| Alpaca `status` | Meaning [S3][S6] | Public concept |
|---|---|---|
| `accepted`, `pending_new`, `accepted_for_bidding`, `pending_review`, `held` | received, not yet working | pending / new |
| `new` | working at venue | open/new |
| `partially_filled` | partial | partially filled |
| `filled` | done | filled |
| `done_for_day` | no more fills today | open (will resume) / treat as working |
| `pending_cancel` | cancel in progress | pending cancel |
| `canceled` | terminal | cancelled |
| `expired` | terminal (TIF) | expired |
| `pending_replace` | replace in progress (rejects cancel) | pending replace |
| `replaced` | terminal for **this id**; successor id in `replaced_by` | REPLACED (rare at Public, which normally keeps the id) |
| `rejected` | terminal | rejected |
| `stopped`, `suspended`, `calculated` | rare | open / held / filled-pending-calc |

### 3.3 Cancel
- `DELETE /v2/orders/{id}` -> 204 accepted (asynchronous; watch for `canceled` / `order_cancel_rejected` event), 422 if not cancelable [S4][S8]. `DELETE /v2/orders` cancels all (207 multi-status; 500 per order that is no longer cancelable) [S3]. Cancel allowed until `filled`/`canceled`/`expired` [S6].
- Public cancel is also asynchronous: same polling logic.

### 3.4 Replace (PATCH /v2/orders/{id})
| Point | Alpaca | Public |
|---|---|---|
| ID | **Creates a new order with a new id**; old order -> `replaced`, `replaced_by` = new id, new has `replaces` = old id [S5][S11] | cancel-and-replace normally keeps the order's id (staging); the guard's cancel-then-place gives a new one. `GuardResult.order_id` is right in both cases |
| Fields | `qty` (whole), `limit_price`, `stop_price`, `trail`, `time_in_force`, `client_order_id` (new), `advanced_instructions` [S5] | price / qty |
| mleg | `limit_price` on replace uses same sign rule (debit +, credit -) [S5]; alpaca-py `ReplaceOrderRequest` rejects non-positive `qty`/`stop_price`/`trail` but not `limit_price`, so a negative credit replace is allowed client-side [S11] | same sign |
| Not changeable | `extended_hours` flag (options ETH) [S9]; `gtd`/`expires_at`; notional orders; OTO orders [S5][S6] | - |
| Blocked states | `accepted`, `pending_new`, `pending_cancel`, `pending_replace` [S5] | - |
| Race | 200 does not guarantee replacement; if old fills first, new is rejected (`order_replace_rejected` on stream) [S5][S8] | handle Public equivalents |
| Buying power | held at the larger of old/new during replace [S5] | - |
Migration: keep the bot's id-swap logic and store `GuardResult.order_id` after a replace. It is often the id the order already had. Alpaca's `client_order_id` maps to Public's `order_id`, so give every replacement a fresh one.

### 3.5 Queries / history
- `GET /v2/orders?status=open|closed|all&limit<=500 (default 50)&after&until&direction&nested&symbols&side&before_order_id/after_order_id` [S15]. `nested=true` puts bracket/mleg children under `legs`.
- `GET /v2/orders/{id}`, `GET /v2/orders:by_client_order_id?client_order_id=` (alpaca-py `get_order_by_client_id`) [S3 index][S11].
- Public `get_order` covers only 30 days: bots that reconcile older Alpaca orders must persist their own order log.

## 4. Things Public cannot express (and what to do)
| Alpaca feature | Public | Migrated bot should |
|---|---|---|
| `trailing_stop` (`trail_price`/`trail_percent`, `hwm`) equity [S3] | none on plain order | refuse, or monitor price stream and send STOP via cancel-replace (behaviour change -> ask user) |
| mleg `market` orders [S3] | multi-leg LIMIT only | convert to LIMIT with explicit user-approved pricing rule; never invent aggressive price silently |
| mleg with 4 legs incl. equity / >1 equity leg | <=1 equity leg | refuse if >1 equity leg |
| `ioc`, `fok`, `opg` TIF (equity) [S6] | none | refuse / ask |
| `gtc` | GTD <= 90 days | map to GTD with expiry; tell user |
| Options extended hours (7:30-9:25, 4:00-4:15) [S9] | not listed | refuse ETH-only logic or restrict to RTH with consent |
| Bracket/OCO/OTO with stop-**limit** SL (`stop_loss.limit_price`) [S6] | Public stop_loss takes stop_price + limit_price (STOP_LIMIT) | map 1:1 |
| Bracket with `gtc` / extended | Public exits: CORE session | map TIF; flag |
| Multi-leg with attached exits | not on Alpaca either (options class simple/mleg only) | n/a; Public also cannot |
| `advanced_instructions` DMA/TWAP/VWAP, destination, display_qty [S18] | none | strip only with consent; otherwise refuse |
| Fractional / `notional` equity orders [S3] | verify Public SDK | no options impact (Alpaca forbids for options) |
| `client_order_id` lookup | none | keep local client-id -> Public id map |
| `close_position` / `close_all_positions` (`DELETE /v2/positions...`, optional `qty`/`percentage`) [S11] | no single call assumed | build explicit closing orders (CLOSE intent) per position |
| `exercise_options_position` (`POST /v2/positions/{sym}/exercise`), Do-Not-Exercise endpoint [S1][S19] | not in Public order surface | refuse; tell user to handle via Public app/support |
| Auto-liquidation semantics (Alpaca sells expiring at-risk options from 3:30pm ET, 3:45 for broad ETFs) [S19] | Public policy differs | do not assume Alpaca cutoffs; re-check Public's expiration-day rules |

## 5. Market data, accounts, positions, streaming
| Bot call (alpaca-py / REST) | Purpose | Public equivalent concept |
|---|---|---|
| `TradingClient.get_account()` / `GET /v2/account` (`buying_power`, `options_buying_power`, `options_approved_level`, `options_trading_level`, `equity`, `cash`) [S11] | balances / permissions | Public account / portfolio + preflight for BPR |
| `get_account_configurations()` (`max_options_trading_level`) [S11] | level config | none (do not port) |
| `get_all_positions()`, `get_open_position(sym)` / `GET /v2/positions` (`qty`, `side` long/short, `avg_entry_price`, `qty_available`) [S11] | positions | Public portfolio positions |
| `get_orders(GetOrdersRequest)`, `get_order_by_id`, `get_order_by_client_id` | order state | Public orders (30-day window) |
| `get_option_contracts(GetOptionContractsRequest(underlying_symbols=[..], expiration_date_gte/lte, type, strike_price_gte/lte, root_symbol))` / `GET /v2/options/contracts` [S1][S11] | chain discovery | Public option expirations + option chain |
| `OptionHistoricalDataClient.get_option_chain(OptionChainRequest)` / `GET /v1beta1/options/snapshots/{underlying}` (quote, trade, IV, greeks) [S11][S21] | chain with greeks | Public option chain + greeks |
| `get_option_snapshot`, `get_option_latest_quote`, `get_option_latest_trade`, `get_option_bars`, `get_option_trades` [S11] | quotes/history (since Feb 2024) [S21] | Public quotes / price history |
| `feed=OptionsFeed.INDICATIVE` (default in alpaca-py live stream) vs `OPRA` [S16][S21] | indicative = derived quotes, trades delayed 15 min | Public quotes are real (verify); remove feed param; note strategies tuned on indicative data may behave differently |
| `StockHistoricalDataClient` / `StockDataStream` | equity data | Public quotes / price stream |
| `TradingStream(key, secret, paper=...).subscribe_trade_updates(handler)` / `wss://.../stream` `trade_updates` events `new, fill, partial_fill, canceled, expired, done_for_day, replaced, accepted, rejected, pending_new, stopped, pending_cancel, pending_replace, calculated, suspended, order_replace_rejected, order_cancel_rejected`; single-leg fill events carry `price`, `qty`, `position_qty` (negative when short); **mleg fill events instead carry `position_qtys` (map symbol -> qty) and a `legs[]` array of per-leg executions (`price`, `qty`, `order_id`, `symbol`)** [S8] | order/fill events | Public order/trade websocket |
| `OptionDataStream(...).subscribe_quotes/trades` (msgpack) [S16] | live option quotes | Public price stream |
| `get_clock()` / `GET /v2/clock`, `get_calendar()` | market hours | Public market hours / own calendar |
| Account activities `GET /v2/account/activities` (option NTAs: exercise, assignment, expiry; not on websocket; on paper posted next day) [S1] | assignment detection | Public history/activity; poll |

## 6. Pitfalls (silent order changes / money loss)
1. **Net price sign (mleg)**: Alpaca spec = Public convention (debit +, credit -) [S3]. Do NOT flip. But Alpaca's own guide examples show positive prices on credit structures (iron condor 1.80) [S2]; if the bot sends `abs(price)` and relies on Alpaca accepting it, a straight copy to Public may be wrong in either direction. Inspect the bot's sign logic, compute the natural debit/credit from leg mids, and confirm with Public preflight before placing.
2. **Reading fills**: sign of `filled_avg_price` on a credit mleg is **unconfirmed** (example only shows a debit fill 1.62 with leg prices 1.60 and 0.02 [S8]). Do not port P&L code that assumes a sign; recompute from leg fills.
3. **Ratio vs absolute**: Alpaca leg `ratio_qty` is a ratio in lowest terms (GCD 1) and top-level `qty` is units [S2][S3]. A bot that put total contracts in `ratio_qty` (e.g. 2:2 with qty 1) was rejected on Alpaca; when porting, normalise to ratio 1:1 and qty 2, never multiply qty x ratio into Public's quantity.
4. **Leg count**: Alpaca max 4 legs [S3]; fine for Public (<=6). Public rejects >1 equity leg.
5. **position_intent omitted**: no documented Alpaca default; Public needs OPEN/CLOSE. Derive from positions (2.7). Wrong choice opens a naked short or a duplicate long.
6. **Per-share vs per-contract**: Alpaca prices are per-share premium; cost = price x 100 x qty [S2]. Contract `size` is a string ("100") [S1]; adjusted/non-standard deliverables may differ: check `size` and do not hardcode 100 for sizing math.
7. **Market mleg**: allowed on Alpaca, not on Public; converting to LIMIT changes fill certainty. Ask.
8. **GTC -> GTD**: Alpaca GTC already dies at 90 days [S6]; set GTD expiry explicitly. Note Alpaca cancels **opening** orders on contracts expiring today at the 0DTE cutoff (3:15pm ET stocks, 3:30pm broad ETFs) [S19]; Public behaviour may differ.
9. **Replace always changes the id on Alpaca** (`replaced_by`) [S5], **but normally not on Public**. A bot that follows the fresh id it sent, instead of `GuardResult.order_id`, polls an order that doesn't exist (404) while the real one keeps working.
10. **Replace qty semantics**: Alpaca `qty` on PATCH is the new total order qty (whole numbers only) [S5]; confirm Public cancel-replace uses total, not remaining, and handle partially filled orders explicitly.
11. **Paper vs live defaults**: alpaca-py `TradingClient(paper=True)` and `TradingStream(paper=True)` default to **paper** [S11]; legacy `alpaca-trade-api` defaults `APCA_API_BASE_URL` to **live** `https://api.alpaca.markets` [S13]. A bot "tested" on Alpaca paper may have been unintentionally paper; confirm the user's intent before going live on Public. Paper fills are simulated (NBBO, random 10% partials, no size check, no dividends) [S7b], so backtested fill assumptions do not carry over.
12. **Indicative data**: alpaca-py `OptionDataStream` defaults to `indicative` feed (derived quotes, 15-min delayed trades) [S16][S21]. Price thresholds tuned on it may trigger differently on real quotes.
13. **Time zones**: Alpaca timestamps are RFC-3339 UTC (e.g. `...Z`); session times in docs are ET. Keep tz-aware datetimes; don't hardcode 9:30/16:00 (late-close ETFs' options, incl. SPY/QQQ/IWM/GLD/XLF, trade to 4:15pm in RTH [S9]; half days close 1:00pm).
14. **AM vs PM settlement**: SPX (AM, last trades the day before), SPXW (PM). OSI root differs from underlying; using `underlying_symbol` to build an SPXW symbol yields the wrong (AM) contract [S20].
15. **Option ETH flag**: Alpaca options with `extended_hours=true` trade 7:30-9:25am ET [S9]; Public has no such option session listed: a bot's pre-market option logic must be disabled, not silently turned into an RTH order at a stale price.
16. **Stop-limit exits**: Alpaca bracket SL may be stop-limit; Public supports that too (`stop_loss.limit_price`). Carry the limit over: dropping it turns the exit into a stop (market on trigger).
17. **Wash-trade protection**: Alpaca rejects opposite-side orders that could cross (403) and recommends brackets/OCO [S22]; bots may contain workarounds (staggered prices, cancel-then-send). Keep the logic but re-test on Public.
18. **Order limits**: Alpaca caps options at 1,000 contracts/order or $50M notional [S19]; Public limits differ.
19. **Rate limits**: Trading API ~200 requests/min per account (paper and live counted separately), HTTP 429; source is Alpaca support + staff forum posts, not the current docs page [S23]. alpaca-py and legacy SDK auto-retry 429/504 3x with 3s wait [S14b][S13]: an auto-retried POST can duplicate orders if the first actually landed; Public migration should not blindly retry order placement.
20. **Assignments/exercise not on websocket**; NTAs appear via REST, next day on paper [S1]. Bots that detect assignment by polling activities need a Public equivalent.
21. **Uncovered mleg rejection**: Alpaca rejects mlegs with uncovered shorts (e.g. some rolls/calendars) [S2]; bots may split such orders into single legs. Public may accept the combined order; combining changes execution risk, so keep the bot's structure unless asked.
22. **Misspelled request fields vanish**: alpaca-py ignores unknown fields without an error, so a wrong filter name on `GetOptionContractsRequest` returns contracts for every ticker. Compare each field with the model before you copy the behaviour.
23. **Legacy `submit_order` defaults**: `alpaca_trade_api.REST.submit_order(symbol, qty=None, side="buy", type="market", time_in_force="day", ...)` [S13]. A call that omits `side`/`type` is a **market buy**; make the defaults explicit when translating; never carry an implicit default into a Public order without checking intent.

## 7. Unconfirmed / conflicting (verify at migration time)
- Server behaviour when `position_intent` is omitted (single-leg or leg).
- Sign of `filled_avg_price` for credit mleg fills.
- Whether mleg equity legs are now allowed (L3 page says no; ETH FAQ error text implies covered-call combos).
- Positive-priced credit examples in the L3 guide vs spec (negative = credit).
- Index options availability for self-directed Trading API accounts (official page is Broker API; Trading API 0DTE FAQ mentions SPXW/XSP).
- Trading API 200 req/min: confirmed only by Alpaca support article ("200 requests per minute, per account") and staff forum posts; `docs.alpaca.markets/docs/rate-limits` now returns not found and the docs index lists only Broker API rate limits.
- Parent `side` on mleg orders/responses for spreads and credits (only documented example is two long legs).
- Options `extended_hours`: Options overview page validation list still says it must be false; ETH FAQ (newer, updatedAt 2026-12-03) allows it on designated symbols. FAQ gives a *targeted* go-live of Dec 4, 2026; live availability not independently confirmed.
- Index options on Trading API: Trading API OpenAPI `GET /v2/orders` `asset_class` filter now includes `us_index`; consistent with, but not proof of, self-directed availability.
- alpaca-py v0.45.0 `TimeInForce` docstring says options `day` only; OpenAPI `TimeInForce` and the Orders guide options table say `day, gtc` (reference treated as authoritative).
- Public per-share option pricing: Public SDK in this repo documents the mleg limit-price sign (debit positive, credit negative) but not the unit; confirm per-share premium with preflight.

## 8. Sources
- [S1] https://docs.alpaca.markets/us/docs/options-trading (updatedAt 2026-11-24): validations, contracts, exercise, NTAs, assignment not on websocket.
- [S2] https://docs.alpaca.markets/us/docs/options-level-3-trading (updatedAt 2026-11-17): mleg examples, GCD ratio rule, equity leg restriction, uncovered legs, cost basis; also https://docs.alpaca.markets/us/docs/options-orders (single-leg payloads, per-share price x 100).
- [S3] https://docs.alpaca.markets/us/reference/postorder : CreateOrderRequest, MLegOrderLeg, OrderClass, OrderType, TimeInForce, PositionIntent, OrderStatus, limit_price sign, legs <=4, hosts.
- [S4] https://docs.alpaca.markets/us/reference/deleteorderbyorderid-1 : cancel 204/422.
- [S5] https://docs.alpaca.markets/us/reference/patchorderbyorderid-1 : replace returns new order with new id; PatchOrderRequest fields; mleg sign; blocked states.
- [S6] https://docs.alpaca.markets/us/docs/orders-at-alpaca (updatedAt 2026-11-24): extended hours, TIF, aged GTC 90 days, bracket/OCO/OTO, options TIF table, lifecycle.
- [S7] https://docs.alpaca.markets/us/docs/authentication : hosts, headers, basic auth, OAuth status.
- [S7b] https://docs.alpaca.markets/us/docs/paper-trading : paper fill simulation, separate keys.
- [S8] https://docs.alpaca.markets/us/docs/websocket-streaming : trade_updates events, mleg fill example.
- [S9] https://docs.alpaca.markets/us/docs/equity-options-extended-hours-faq (updatedAt 2026-12-03): options ETH sessions, designated symbols, DAY LIMIT only, replace cannot change flag, error codes.
- [S10] https://pypi.org/pypi/alpaca-py/json : 0.45.0, 2026-11-05.
- [S11] https://github.com/alpacahq/alpaca-py (master, alpaca/trading/requests.py, enums.py, client.py, models.py, stream.py): mleg validation, OptionLegRequest, ReplaceOrderRequest, paper=True default, TradeAccount option fields.
- [S12] https://pypi.org/pypi/alpaca-trade-api/json : 3.2.0, 2024-01-12; https://github.com/alpacahq/alpaca-trade-api-python (archived).
- [S13] https://github.com/alpacahq/alpaca-trade-api-python/blob/master/alpaca_trade_api/rest.py and common.py : submit_order signature (no legs), env vars, live default base URL, retry 429/504.
- [S14] https://github.com/alpacahq/alpaca-py/blob/master/alpaca/common/enums.py : BaseURL hosts. [S14b] alpaca/common/constants.py : retry defaults 3 x 3s on [429, 504].
- [S15] https://docs.alpaca.markets/us/reference/getallorders-1 : list params, limit 500.
- [S16] https://docs.alpaca.markets/us/docs/real-time-option-data : option stream URL, msgpack, feeds; alpaca/data/live/option.py default INDICATIVE.
- [S17] https://docs.alpaca.markets/us/docs/streaming-market-data : market data websocket auth.
- [S18] https://docs.alpaca.markets/us/docs/alpaca-elite-smart-router : advanced_instructions.
- [S19] https://docs.alpaca.markets/us/docs/options-expiration-0-dte-faq-1 : cutoffs, auto-liquidation, DNE endpoint, 1,000 contracts/$50M limit, index expiry notes.
- [S20] https://docs.alpaca.markets/us/docs/index-options (Broker API): roots, AM/PM, same-expiry mleg, unsupported features.
- [S21] https://docs.alpaca.markets/us/docs/historical-option-data : indicative vs OPRA, data since Feb 2024; https://docs.alpaca.markets/us/reference/optionchain
- [S22] https://docs.alpaca.markets/us/docs/user-protection : wash trade rejection table.
- [S23] https://alpaca.markets/support/usage-limit-api-calls ; https://forum.alpaca.markets/t/is-there-a-way-to-increase-the-200-min-api-call-limit-for-the-trading-endpoint/18110 : 200 req/min.
- Index of pages: https://docs.alpaca.markets/us/llms.txt
- [S24] https://docs.alpaca.markets/openapi/trading-api.json (fetched 2026-12-18): `CreateOrderRequest`, `MLegOrderLeg` (required: symbol, ratio_qty), `PatchOrderRequest`, `TimeInForce`, `OrderType`, `OrderClass`, `OrderStatus`, `Order.replaced_by/replaces`, `DELETE /v2/orders` 207/500, `/v2/positions/{id}/do-not-exercise`, `GET /v2/orders` `asset_class` (incl. `us_index`).
- [S25] alpaca-py tag v0.45.0 raw source: https://github.com/alpacahq/alpaca-py/tree/v0.45.0 (alpaca/trading/requests.py `LimitOrderRequest` mleg sign docstring, `OptionLegRequest`, `ReplaceOrderRequest`; enums.py `TimeInForce`; client.py / stream.py `paper=True`; common/constants.py retry 3 x 3s on [429, 504]; common/rest.py retry loop applies to every HTTP method incl. POST; data/live/option.py default `OptionsFeed.INDICATIVE`).
- [S26] Public SDK (`publicdotcom-py` 0.2.2): public_api_sdk/models/option.py (mleg limit price: debit positive, credit negative; 2-6 legs, at most 1 equity leg) and models/order.py (TimeInForce DAY/GTD; GTD expiration <= 90 days).
- [S27] https://alpaca.markets/support/usage-limit-api-calls (support article, 200 req/min per account).

## Fact-check (2026-12-17)

Method: re-fetched the official doc pages (`.md` endpoints) and the Trading API OpenAPI JSON on 2026-12-18 into a separate folder and compared them with the author's saved copies (all 8 option-relevant pages byte-identical). Read alpaca-py source at tag v0.45.0 and the legacy alpaca-trade-api master source. Checked PyPI and GitHub API metadata. No sign-in, no account, no trading endpoint called.

### Verified (no change needed)
- mleg net price sign: OpenAPI `CreateOrderRequest.limit_price` and `PatchOrderRequest.limit_price` say positive = debit, negative = credit; alpaca-py v0.45.0 `LimitOrderRequest` docstring (and the matching docstring at requests.py:601) says the same. The L3 guide's cost-basis text also turns a credit into -$5. Matches the Public SDK multi-leg `limit_price` field description in models/option.py (debit positive, credit negative) [S24][S25][S26].
- L3 guide conflict is real: the short iron condor (buy 190P, sell 195P, sell 205C, buy 210C) is shown at `"limit_price": "1.80"`, and both roll examples at `"2.05"` [S2].
- Worked example math: (600-590-1.25) x 100 x 2 = $1,750; credit 1.25 x 100 x 2 = $250.
- Legs 2-4: OpenAPI `maxItems: 4`. alpaca-py checks >=2, <=4 and unique symbols. `qty` is required for mleg and means strategy units. Ratios must be in lowest terms (GCD 1). Uncovered-leg rejection [S2][S24][S25].
- `position_intent` enum values. Order types: options market/limit/stop/stop_limit; mleg market/limit only (OpenAPI `OrderType` plus alpaca-py `_validate_mleg_order_type`). Order classes: options are simple or mleg only; bracket/oco/oto are equity only.
- TIF: OpenAPI says options `day, gtc`; the Orders guide options table says GTC/DAY yes and IOC/FOK/OPG/CLS no. `gtd` + `expires_at` is listed only for event contracts (`expires_at` "Rejected for every other time in force"). GTC aged-order cancel happens 90 days after creation, at 4:15pm ET on `expires_at`.
- Equity extended hours (overnight 8pm-4am Sun-Fri, pre 4-9:30, after 4-8pm; limit + day/gtc only).
- Options ETH: sessions 7:30-9:25 and 4:00-4:15; 29 symbols (list matches); DAY LIMIT only; the flag cannot be changed on replace; 422 for non-designated symbols.
- Replace: the OpenAPI `Order` has `replaced_by` / `replaces`. The patch description confirms that a 200 does not guarantee the replace, that buying power is held at the larger of the two orders, and that `accepted`, `pending_new`, `pending_cancel` and `pending_replace` are blocked states. alpaca-py `replace_order_by_id`.
- Status enum (all 18 values) and the trade_updates event list match the docs.
- Option symbol format: compact OSI (`AAPL240119C00100000`). Contract `size` is the string "100". The contracts endpoint defaults to next weekend and limit 100.
- Index options: roots and AM/PM settlement (SPX AM, SPXW PM, SPXO AM, XSP PM, VIX/VIXW AM, DJX AM, DJXW PM), same-expiry mleg only, no ETH, no DNE. The page is Broker API.
- 0DTE FAQ: opening cutoff 3:15 / 3:30, auto-liquidation 3:30 / 3:45, 1,000 contracts or $50M per order, DNE endpoint `POST /v2/positions/{id}/do-not-exercise` (also in the OpenAPI).
- Libraries: alpaca-py 0.45.0 uploaded 2026-11-05 (GitHub release v0.45.0, 2026-11-05), requires Python >=3.10,<4. alpaca-trade-api 3.2.0 (2024-01-12), repo `archived: true`, `submit_order` has no legs or position_intent.
- Defaults: alpaca-py `TradingClient` and `TradingStream` default to `paper=True`. Legacy `APCA_API_BASE_URL` defaults to live. Retries: alpaca-py 3 tries x 3s on [429, 504], and the loop does not check the HTTP method, so a POST can be retried. Legacy `APCA_RETRY_MAX/WAIT/CODES` default to 3/3/429,504. `OptionDataStream` defaults to the INDICATIVE feed (derived quotes, trades delayed 15 min). Paper trading: random 10% partial fills, no NBBO size check, no dividends.
- Wash-trade rejection returns 403.

### Corrected (before -> after)
- Sec 2.4 parent `side`: "mleg parent shows `side: "buy"` ... even for spreads" -> the only documented example has two long legs, so parent `side` on spreads is undocumented (unconfirmed); derive direction from the legs only.
- Sec 5 trade_updates: "fill events carry `price`, `qty`, `position_qty`" -> single-leg only. mleg fills carry `position_qtys` (a map) plus `legs[]` with per-leg executions.
- Sec 2.6 late close: "5 ETFs ... 4:00-4:15 is regular session" -> the 5 designated ETFs **and other late-close ETFs** (the FAQ has an "Other Late-Close ETFs" row). The same fix is in pitfall 13.
- Sec 2.6 options ETH row: "Since late 2026" -> the FAQ gives a targeted go-live of Dec 4, 2026. Added: half-day after-hours 1:00-1:15, orders queued between 9:25 and 9:30 and overnight, GTC not supported at launch, stock leg not supported, error codes 42210000 and 40310000, and that the Options overview page still says `extended_hours` must be false.
- Sec 2.6 index options: "no extended hours" -> also, same-day PM contracts stop at 4:00 and longer-dated PM contracts trade to 4:15.
- Sec 2.4 leg side: "alpaca-py allows omitting side" -> the REST schema also makes leg `side` optional (required fields are `symbol` and `ratio_qty`). alpaca-py needs side or intent.
- Sec 2.4 equity leg: added that the ETH FAQ says "An order with a stock leg is not supported". Still unconfirmed; treat it as not supported.
- Sec 1 legacy SDK: "archived 2024" -> archived, archive date not exposed (last push 2024-12-02). Added that `submit_order` defaults to `side="buy"`, `type="market"`, `time_in_force="day"`, and added a new pitfall 22.
- Sec 3.3: `DELETE /v2/orders` "207" -> 207, plus 500 for orders that can no longer be canceled.
- Sec 3.4 mleg replace: added that alpaca-py `ReplaceOrderRequest` rejects a non-positive qty, stop_price or trail but allows a negative `limit_price`.
- Sec 2.8 contracts: "limit 100" -> default 100, max 10000.
- Sec 7 rate limit: noted that the docs `rate-limits` page now returns "Page not found" and that the docs index lists only Broker API limits.

### Remaining unconfirmed
1. Alpaca's server behaviour when `position_intent` is omitted (single-leg or per leg). Legacy SDK orders never send it.
2. The sign of `filled_avg_price` on credit mleg fills (the only example is a debit 1.62).
3. Parent `side` semantics on mleg spreads and credits.
4. Whether mleg equity legs are allowed in RTH (the L3 page and ETH FAQ say no; one FAQ error string hints at covered-call combos).
5. Positive-priced credit examples in the L3 guide vs the spec's negative = credit. The spec is authoritative; check the bot's own sign logic and Public preflight.
6. Index options for self-directed Trading API accounts. The page is Broker API only; the 0DTE FAQ mentions SPXW/XSP, and the OpenAPI `asset_class` includes `us_index`.
7. Trading API 200 req/min per account: only a support article and forum posts say so.
8. alpaca-py `TimeInForce` docstring (options "day") vs the API reference (day, gtc). The reference is treated as correct.
9. Whether options ETH is actually live (the FAQ says "targeted" Dec 4, 2026).
10. Public's option price unit (per-share premium) and Public's session handling for late-close ETF options. The Public SDK confirms only the sign, 2-6 legs with at most 1 equity leg, and GTD <= 90 days.
