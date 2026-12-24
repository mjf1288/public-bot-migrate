# Interactive Brokers (IBKR) -> Public migration reference

> **Public side:** the Public columns here are summaries. Where they disagree with `public-target.md` (the kit's own, code-checked description of Public, the SDK and the guard), `public-target.md` wins. Settled facts: after a replace, `GuardResult.order_id` is the working order (an atomic replace normally keeps the original id, a cancel-then-place uses the fresh one); single-leg equity/option entries can carry BRACKET/OTO/OCO exits (take-profit limit, stop-loss stop or stop-limit); multi-leg orders cannot carry exits; trailing stops are not available through the kit. GTC becomes GTD: the kit uses 60 days out, or the option's expiration day if sooner, and Public's cap is 90 days. Bracket exits inherit the entry's time in force and expiration. Refuse a pre-market-only or post-market-only session; don't widen it to EXTENDED.

- Broker: Interactive Brokers (TWS API / IB Gateway socket API, and the Web API, formerly called Client Portal Web API / CPAPI)
- Last verified: 2026-12-17
- Tags used below: **[ORDER-CHANGING]** marks a fact where a wrong mapping changes side, net price sign, quantity, open/close, expiry or session. `[S#]` = source number in section 8.

Official docs to re-check at migration time (IBKR serves clean Markdown if you append `.md` to any docs URL; the index is `/docs/llms.txt`):

| Topic | URL |
|---|---|
| Docs index (all APIs) | https://www.interactivebrokers.com/docs/llms.txt |
| TWS API changelog (check first: 2026 had big changes) | https://www.interactivebrokers.com/docs/tws-api/changelog/llms.txt |
| Web API changelog | https://www.interactivebrokers.com/docs/web-api/changelog/llms.txt |
| TWS Place Order (combos, EARLY/OVERNIGHT session) | https://www.interactivebrokers.com/docs/tws-api/doc/orders/place-order.md |
| TWS Order / Contract / OrderState reference | https://www.interactivebrokers.com/docs/tws-api/ref/order.md, .../ref/contract.md, .../ref/order-state.md, .../ref/contract-details.md (`realExpirationDate`). Note: `.../ref/combo-leg.md` only documents the per-leg *price* object (`OrderComboLeg.price`); the `ComboLeg` fields (conId, ratio, action, exchange) are on the Combos & Spreads page below |
| TWS Combos & Spreads (BAG) | https://www.interactivebrokers.com/docs/tws-api/contracts/combos-spreads.md |
| TWS order types list (MKT, LMT, STP, ...) | https://www.interactivebrokers.com/docs/tws-api/order-types/llms.txt |
| TWS order status vocabulary | https://www.interactivebrokers.com/docs/tws-api/doc/order-management/order-status.md |
| TWS modify / cancel | https://www.interactivebrokers.com/docs/tws-api/doc/orders/modify-order.md, .../doc/orders/cancel-order.md |
| TIF matrices (which TIF per product/order type) | https://www.interactivebrokers.com/lib/cstools/faq/content/1687427595 |
| Web API orders guide (new / modify / cancel / combos / reply messages) | https://www.interactivebrokers.com/docs/web-api/trading/orders/llms.txt |
| Web API Submit New Order schema | https://www.interactivebrokers.com/docs/web-api/api-reference/trading/trading-orders/submit-new-order.md |
| Web API pacing | https://www.interactivebrokers.com/docs/web-api/trading/usage-and-availability/pacing-limitations.md |
| Web API websocket topics | https://www.interactivebrokers.com/docs/web-api/ws/llms.txt |
| Combo price sign (TWS user guide) | https://www.ibkrguides.com/traderworkstation/notes-on-combination-orders.htm |
| ib_async changelog / upgrade guide | https://github.com/ib-api-reloaded/ib_async/blob/main/docs/changelog.rst |

Changes in late 2026 to know about: the US equity overnight venue `OVERNIGHT` and TIFs `OVT`/`OND` were deprecated after 2026-12-06 02:00 ET. They were replaced by the `EARLY` session (20:00-21:00 ET) and `Order.includeEarly` / Web API TIFs `ERL` and `EPD` [S5][S12]. ib_async 3.x (Dec 2026) changed prices and quantities to `Decimal` and moved to the protobuf wire protocol [S20].

---


## Contents
- 2. Python surfaces bots use
- 3. Order model mapping
- 4. Order lifecycle
- 5. Things Public cannot express
- 6. Market data, accounts, positions, streaming
- 7. Pitfalls (silent order changes or losses)
- 8. Sources
- Fact-check (2026-12-17)

## 2. Python surfaces bots use

| Surface | Package / import | Current version (2026-12-17) | Maintainer / status | Notes |
|---|---|---|---|---|
| Official TWS API Python client | `from ibapi.client import EClient`, `from ibapi.wrapper import EWrapper`, `from ibapi.contract import Contract, ComboLeg`, `from ibapi.order import Order` | Shipped in IBKR's TWS API installer (stable/latest channels) [S23]. Docs reference 10.52.01 / 10.53.01 behaviour [S5]. Exact current build: **unconfirmed** | IBG LLC, active. Uses protobuf since 10.51 [S20][S6] | PyPI `ibapi` is **9.81.1.post1 (2020-12-06)**, which is stale and not the current API [S21]. A bot pinned to it is very old |
| ib_async (successor of ib_insync) | `from ib_async import IB, Stock, Option, Index, Bag, ComboLeg, Contract, LimitOrder, MarketOrder, StopOrder, StopLimitOrder, Order, Trade, util` | **3.1.0 (PyPI, 2026-12-07)**; 3.0.0/2.2.0 2026-12-02; 2.1.0 2025-12-08 on PyPI (changelog says 2025-12-06) [S21][S20]. Requires Python >=3.11 | ib-api-reloaded org, active (GitHub pushed 2026-12-15) [S22] | 3.x: order/position/execution prices and quantities are `Decimal | None`, but market data (`Ticker` bid/ask/last, ticks) stays `float` [S20]. Connects only to TWS/Gateway API server version >=226 (the TWS API 10.51 protocol; per the 3.2 changelog, 10.51/10.53 are API release numbers, not TWS builds) [S20]. 2.x used floats; 2.x is unsupported after Dec 2026. 3.1 adds `modifiedOrder(trade.order, lmtPrice=...)` and `IB.placeOrderEvent` [S20] |
| ib_insync (legacy) | `from ib_insync import *`, `IB()`, `util.startLoop()` | 0.9.86 (2023-07-02), final [S21] | Repo `erdewit/ib_insync` **archived** (last push 2024-03-14) [S22] | Same object model as ib_async (`IB`, `Trade`, `LimitOrder`...), float prices. Treat as ib_async 1.x |
| IBKR Web API (REST + websocket) | raw `requests` / `httpx` / `websockets` against `/v1/api/...` | n/a. OpenAPI 3.1 spec at https://interactivebrokers.com/docs/openapi.json [S10] | IBKR, active | Base hosts: `https://localhost:5000` (Client Portal Gateway), `https://api.ibkr.com` (prod), `https://qa.interactivebrokers.com` (sandbox) [S10] |
| ibind (Web API wrapper) | `from ibind import IbkrClient, IbkrWsClient, OrderRequest, QuestionType` | 0.2.3 (2026-11-08) [S21] | Voyz, active [S22] | `place_order(order_request, answers, account_id)` auto-answers order reply questions via `answers` [S24] |

### How a bot authenticates (recognise it, then remove it; Public auth replaces all of it)

| Surface | What you'll see in code/config |
|---|---|
| TWS API / ib_async / ib_insync | No credentials in the API call. `ib.connect("127.0.0.1", 7497, clientId=1)` / `app.connect(host, port, clientId)` to a locally running TWS or IB Gateway [S6][S19]. Default ports: TWS **7496 live / 7497 paper**, IB Gateway **4001 live / 4002 paper** (IBKR Campus [S25]; the API reference itself only shows `7497` in its connect examples [S6], and ib_async defaults to `7497` [S19]). Ports are configurable, so a port does not prove paper vs live. Login automation: `IBC` / `ib_async.IBC`, `Watchdog`, IBC `config.ini` (`IbLoginId`, `IbPassword`, `TradingMode`), docker images with `TWS_USERID`/`TWS_PASSWORD` env vars (last two: common practice, **unconfirmed** as an IBKR standard). Daily/weekly re-auth with 2FA is required [S6] |
| Web API via Client Portal Gateway | Java gateway at `https://localhost:5000`, browser login, then keepalive `GET /v1/api/tickle` and/or `POST /iserver/auth/ssodh/init`, `GET /iserver/auth/status`. Brokerage session dies after 5 min idle [S11]. `verify=False` on requests (self-signed cert) is typical |
| Web API OAuth 1.0a | consumer key, access token + secret, Diffie-Hellman "live session token" (LST), RSA signing/encryption PEM files [S11] |
| Web API OAuth 2.0 | `Authorization: Bearer ...` (SSO bearer token). Websocket `wss://api.ibkr.com/v1/api/ws?bearer_token=...` or `?oauth_token=...` [S10][S13] |
| ibind | `IbkrClient(...)`, env vars prefixed `IBIND_`, confirmed in `ibind/var.py`: `IBIND_USE_OAUTH`, `IBIND_ACCOUNT_ID`, `IBIND_REST_URL`, `IBIND_WS_URL`, `IBIND_CACERT`, `IBIND_INIT_BROKERAGE_SESSION`, `IBIND_TICKLER_INTERVAL`, `IBIND_OAUTH1A_CONSUMER_KEY`, `IBIND_OAUTH1A_ACCESS_TOKEN`, `IBIND_OAUTH1A_ACCESS_TOKEN_SECRET`, `IBIND_OAUTH1A_ENCRYPTION_KEY_FP`, `IBIND_OAUTH1A_SIGNATURE_KEY_FP`, `IBIND_OAUTH1A_DH_PRIME`, also `.env` via `IBIND_ENV_FILE` [S29] |

### Recognise IBKR in code

- Imports: `ibapi.*`, `ib_async`, `ib_insync`, `ibind`. Classes: `EClient`, `EWrapper`, `IB`, `Contract`, `ComboLeg`, `Bag`, `Order`, `Trade`, `OrderStatus`, `TagValue`.
- Callbacks: `nextValidId`, `orderStatus`, `openOrder`, `execDetails`, `error(reqId, errorCode, errorString...)`, `tickPrice`, `tickOptionComputation`, `position`, `updatePortfolio`, `accountSummary`.
- Vocabulary: `secType` `STK/OPT/IND/BAG/FUT/FOP`, `conId`/`conid`, `lastTradeDateOrContractMonth`, `right` `C/P`, `exchange="SMART"`, `lmtPrice`, `auxPrice`, `totalQuantity`, `tif`, `outsideRth`, `transmit`, `parentId`, `ocaGroup`, `whatIf`.
- Web API paths: `/v1/api/iserver/account/{acct}/orders`, `/iserver/reply/{id}`, `/iserver/secdef/search|strikes|info`, `/iserver/marketdata/snapshot`, `/portfolio/{acct}/positions/...`, `conidex` strings like `28812380;;;123/1,456/-1`.
- Hosts: `localhost:5000`, `api.ibkr.com`, `qa.interactivebrokers.com`, ports 7496/7497/4001/4002. Paper account IDs conventionally start with `DU` (IBKR Web API examples use `DU123456`, FA examples `DUN...`, live-style examples `U1234567` [S8][S10]; not documented as a rule, treat as a convention only).

---

## 3. Order model mapping

### 3.1 Core field mapping (TWS API / ib_async; Web API in brackets)

| IBKR | Values | Public equivalent | Notes |
|---|---|---|---|
| `Order.action` [`side`] | `BUY`, `SELL` (`SSHORT`/`SLONG` institutional) [S2] | side BUY / SELL | **[ORDER-CHANGING]** for BAG orders `action` applies to the *whole combo*. See 3.4 |
| `Order.totalQuantity` [`quantity`] | shares or contracts (Decimal in ib_async 3.x) | order quantity | For BAG: number of combo units; each leg trades `ratio * totalQuantity` [S3] |
| `Order.orderType` [`orderType`] | `MKT`, `LMT`, `STP`, `STP LMT`, `MOC`, `LOC`, `TRAIL`, `TRAIL LIMIT`, `MIT`, `LIT`, `MTL`, `REL`, `PEG*`, `VOL`... [S4] | MARKET, LIMIT, STOP, STOP_LIMIT, MARKET_ON_CLOSE, LIMIT_ON_CLOSE | Anything else: see section 5 |
| `Order.lmtPrice` [`price`] | limit price, per share | limit price | |
| `Order.auxPrice` [`auxPrice`] | **stop price** for `STP` and `STP LMT`, trailing amount for `TRAIL` [S2][S4d] | stop price | **[ORDER-CHANGING]** in TWS `STP` puts the stop in `auxPrice`, not `lmtPrice` (Stop page: `order.auxPrice = stopPrice`); TWS `STP LMT`: `lmtPrice` = limit, `auxPrice` = stop [S4d]. **Web API differs:** `STP` puts the stop in `price` (no `auxPrice`); `STP LMT` uses `price` = limit and `auxPrice` = stop; `TRAIL` uses `price` = stop price plus `trailingAmt`/`trailingType` (`"amt"` or `"%"`) [S9][S30] |
| `Order.tif` [`tif`] | TWS: `DAY`, `GTC`, `IOC`, `GTD`, `OPG`, `FOK`, `DTC` [S2][S2b]. Web API enum: `DAY`, `IOC`, `GTC`, `OPG`, `PAX` [S10], plus `ERL`, `EPD` (EARLY) [S12] | DAY / GTD | See 3.5 |
| `Order.goodTillDate` | `"yyyyMMdd HH:mm:ss [TZ]"` or UTC `"yyyyMMdd-HH:mm:ss"`, only with `tif="GTD"`. Alternative: `duration` in seconds [S2][S2b] | GTD expiry | **[ORDER-CHANGING]** a date without a timezone is read in the TWS login timezone (**unconfirmed** default). Convert explicitly |
| `Order.outsideRth` [`outsideRTH`] | bool. Lets the order trigger/fill outside RTH [S2] | session EXTENDED (equity) | See 3.6 |
| `Order.includeEarly` (10.53.01+), deprecated `includeOvernight` | bool [S2][S5] | TWENTY_FOUR_HOURS (closest) | See 3.6 |
| `Order.openClose` | `"O"`/`"C"`, **institutional only** [S2]. ib_async default `"O"` [S19] | leg open/close | **[ORDER-CHANGING]** See 3.7 |
| `ComboLeg.openClose` | int `0` SAME (only value for retail), `1` OPEN, `2` CLOSE, `3` UNKNOWN [S3b] | leg OPEN/CLOSE | Retail bots never set this meaningfully |
| `Order.transmit`, `parentId`, `ocaGroup`/`ocaType` | bracket/OCA plumbing [S2][S16] | order_class BRACKET/OTO/OCO (single-leg only) | Section 5 |
| `Order.whatIf=True` / `ib.whatIfOrder()` [`/iserver/account/{acct}/orders/whatif`] | margin/commission preview in `OrderState` [S7][S19] | preflight | |
| `Order.orderRef` [`cOID`] | client tag; `cOID` must be unique for 24h, <=64 chars [S10] | client order id, if the safety layer supports one | |
| `Contract.exchange` [`listingExchange`, `conidex=conid@EXCH`] | `SMART` or a directed venue (`BOX`, `CBOE`...) | none (Public routes) | Drop directed routing and log it |

### 3.2 Single-leg equity

| IBKR (ib_async) | Public |
|---|---|
| `ib.placeOrder(Stock("AAPL","SMART","USD"), LimitOrder("BUY", 100, 165.00))` | equity LIMIT BUY 100 @165.00, DAY, session CORE |
| Web API `{"conid":265598,"side":"BUY","orderType":"LMT","price":165,"quantity":100,"tif":"DAY"}` [S8] | same |
| `SELL` with no long position | IBKR sells short (no separate sell-short side for retail). Public: **[ORDER-CHANGING]** check that the account has a long position, and route intentional shorts through Public's short path. Never let a "sell" silently open a short |

### 3.3 Single-leg option

| IBKR | Public |
|---|---|
| `Option("SPY","20261218",600,"P","SMART",multiplier="100",currency="USD")` then `ib.qualifyContracts(opt)` to fill `conId` [S19] | option symbol `SPY261218P00600000` |
| `LimitOrder("SELL", 2, 1.25)` | option LIMIT SELL 2 @1.25, leg open/close = derived (3.7) |
| Web API: `conid` from `/iserver/secdef/search` -> `/iserver/secdef/strikes` -> `/iserver/secdef/info` (month like `DEC26`, strike, right) [S14] | resolve via Public option chain/expirations |

`lmtPrice` for options is the per-share premium (1.25 means $125 per contract at multiplier 100). Public takes the same per-share price. **[ORDER-CHANGING]** never multiply by 100.

### 3.4 Multi-leg option (BAG / combo): legs, ratios, NET PRICE SIGN

TWS: `Contract(secType="BAG", symbol=<underlying>, currency="USD", exchange="SMART")` with `comboLegs=[ComboLeg(conId, ratio, action, exchange)]`. Legs require `conId` because symbols cannot be used. `ratio` is an integer multiplied by `Order.totalQuantity`. The leg `action` is `BUY`/`SELL` [S3]. Then an `Order` with `action`, `orderType` (`LMT`/`MKT`/`REL + MKT`...), `totalQuantity` and `lmtPrice` [S3][S4].

Web API: same order endpoint with `conidex` instead of `conid`: `"{spread_conid};;;{leg_conid}/{ratio},{leg_conid}/{ratio}"`. USD `spread_conid` = **28812380**. **Ratio sign = leg side: positive = BUY, negative = SELL.** The magnitude is the ratio. The number of legs allowed varies by exchange [S9].

**Price sign (the critical rule)** [S9][S15]:
- Combo price = sum(leg_price x signed_ratio), where BUY legs count + and SELL legs count -. IBKR: "Combo orders are priced by summing the per-leg prices, taking into account the side of each leg" [S9].
- TWS user guide: buying a spread you pay for takes a positive limit. Buying a spread that pays you (a credit) takes a **negative** limit. Selling a spread that pays you takes a positive limit. Selling a spread you pay for takes a negative limit [S15].
- So the same economic trade has two IBKR encodings: (A) `BUY` the combo defined from your point of view, with negative price = credit, or (B) `SELL` the combo defined with inverted legs, with positive price = credit.

**[ORDER-CHANGING] Conversion to Public (positive = debit, negative = credit):**
```
s = +1 if order.action == "BUY" else -1
for each leg: public_leg.side = leg.action if s == +1 else invert(leg.action)   # Web API: leg.action = BUY if ratio>0 else SELL
              public_leg.ratio = abs(leg.ratio)
public.quantity  = order.totalQuantity
public.net_price = s * order.lmtPrice      # >0 debit you pay, <0 credit you receive
```
Sanity check after converting: recompute sum(side_sign x ratio x mid) from live quotes. Its sign must match `public.net_price`. If not, stop.

Worked example: SPY bull put credit spread, 2026-12-18 expiry, sell 600P / buy 595P, 3 spreads, collect $1.50 credit.

| Encoding | Definition | Order |
|---|---|---|
| TWS (A) | BAG legs: `ComboLeg(conId=<600P>, ratio=1, action="SELL", exchange="SMART")`, `ComboLeg(conId=<595P>, ratio=1, action="BUY", exchange="SMART")` | `Order(action="BUY", orderType="LMT", totalQuantity=3, lmtPrice=-1.50, tif="DAY")` |
| TWS (B) | legs: 600P `BUY`, 595P `SELL` | `Order(action="SELL", orderType="LMT", totalQuantity=3, lmtPrice=1.50)` |
| Web API (A) | `"conidex": "28812380;;;<600P_conid>/-1,<595P_conid>/1"` | `{"side":"BUY","orderType":"LMT","price":-1.50,"quantity":3,"tif":"DAY"}` |
| **Public** (both) | legs: `SPY261218P00600000` SELL OPEN ratio 1, `SPY261218P00595000` BUY OPEN ratio 1 | multi-leg LIMIT, quantity 3, net price **-1.50**, DAY |

Other combo rules:
- **A common bug:** `SELL` of a combo whose legs are already the trade the bot wants (short leg `SELL`, long leg `BUY`), with a positive price. IBKR reverses it into the opposite spread, which rarely fills. The conversion above reproduces that reversed order. If the strategy clearly means a credit spread, treat it as a fault in the source (SKILL.md step 2).
- Per-leg pricing (`Order.orderComboLegs[i].price`) is only allowed for 2-leg NonGuaranteed combos. Combos with more than 2 legs must be priced as a whole and must not be NonGuaranteed [S5]. Public has only a net price, so sum the per-leg prices with signs as above and warn.
- `smartComboRoutingParams=[TagValue("NonGuaranteed","1")]`: SMART may execute legs separately (legging risk) [S4]. Public has no such flag. Drop it and note it.
- Stock+option combos (covered call / buy-write): allowed on Public if <=1 equity leg. The equity leg ratio is in shares per combo unit, e.g. 100 shares : 1 call. **[ORDER-CHANGING]** keep IBKR's ratios as-is (IBKR uses e.g. 100:1 for a buy-write; **unconfirmed** for every product, so verify with `comboLegsDescrip`).
- Public limits: 2-6 legs, LIMIT only. Combo `MKT`, `REL + MKT`, `LMT + MKT` etc. -> convert to LIMIT with an explicit price, or refuse.

### 3.5 Time in force

| IBKR tif | Public | Note |
|---|---|---|
| `DAY` | DAY | |
| `GTC` | GTD, expiry <=90 days | IBKR GTC is auto-cancelled at the end of the calendar quarter after the current one, on certain corporate actions, and if the user does not log in for 90 days [S2b]. Pick an explicit expiry and log it. Web API `tif` enum has no `GTD` (`DAY`, `IOC`, `GTC`, `OPG`, `PAX` + `ERL`/`EPD`) [S10][S8] |
| `GTD` + `goodTillDate`/`duration` | GTD | **[ORDER-CHANGING]** refuse if >90 days out. Convert the timezone explicitly |
| `IOC`, `FOK` | none | Refuse, or emulate with DAY + cancel after N seconds. **[ORDER-CHANGING]** the emulation can partially fill (not FOK) and can rest briefly |
| `OPG` (MOO = `MKT`+`OPG`, LOO = `LMT`+`OPG`) [S4] | none | Refuse |
| `DTC` | DAY (closest) | |
| Web API `PAX` | none | Refuse (semantics **unconfirmed** here) |
| `ERL` / `EPD` (Web API), `OVT`/`OND` (deprecated after 2026-12-06) | see 3.6 | |

### 3.6 Sessions / extended hours (US equities)

| IBKR | Hours (ET) per IBKR, from 2026-12-06 [S5][S12] | Public |
|---|---|---|
| default (no flags) | RTH 09:30-16:00 | CORE |
| `outsideRth=True` | outside RTH window 21:00 (previous day)-20:00 ET; **not** active in the 20:00-21:00 EARLY session [S5][S31]. **[ORDER-CHANGING]** for US stocks only `LMT` and `STP LMT` work outside RTH; `MKT` and `STP` orders only work 09:30-16:00 even with `outsideRth=True` [S32] | EXTENDED. Public's exact extended window: check Public's docs |
| `Contract.exchange="EARLY"` (TWS) / `tif:"ERL"` (Web) | 20:00-21:00 only; **limit orders only**; unfilled orders expire at 21:00 [S5][S31] | no exact equivalent. TWENTY_FOUR_HOURS is closest, otherwise refuse |
| `exchange="SMART"` + `includeEarly=True` / `tif:"EPD"` | 20:00-20:00 (T+1); limit orders only [S5][S31] | TWENTY_FOUR_HOURS |
| `exchange="OVERNIGHT"` / `includeOvernight=True` / `OVT`, `OND` | deprecated. TWS API <=10.52.01 redirects to EARLY. On >=10.53.01 it is rejected [S5] | TWENTY_FOUR_HOURS (if the bot really meant the overnight session) |

Do not set `outsideRth` together with EARLY [S5]. Options: `outsideRth` has no effect on option trading hours (**unconfirmed**); Public sessions apply to equity only. Note: Public exits (BRACKET/OTO/OCO) require CORE.

### 3.7 Open/close (position effect)

- **[ORDER-CHANGING]** IBKR retail orders do not carry open/close. `Order.openClose` is institutional only, and `ComboLeg.openClose` = 0 ("same as parent") is the only retail value [S2][S3b]. IBKR infers it from the current position: SELL with no position = sell-to-open, SELL against a long = sell-to-close.
- Public requires OPEN/CLOSE on every option leg. Derive it per leg at order time from Public positions: BUY with existing short in that symbol -> CLOSE, else OPEN; SELL with existing long -> CLOSE, else OPEN. If qty > existing position, split or refuse (do not let one leg both close and open). The bot's own intent (e.g. `exit_position()`) should win over inference. Mismatch = stop.

### 3.8 Option symbols -> compact OSI

- IBKR option identity = `conId` (int) or (`symbol`, `lastTradeDateOrContractMonth` `YYYYMMDD`, `strike`, `right` `C|P|CALL|PUT`, `multiplier`, `tradingClass`) [S1]. `lastTradeDateOrContractMonth="YYYYMM"` means a contract *month*, which is ambiguous with weeklies [S1][S1b]. **[ORDER-CHANGING]** always resolve to the exact date.
- **[ORDER-CHANGING]** IBKR's Contract reference says a `YYYYMMDD` value "will be interpreted as Last Trading Day" [S1]. For AM-settled options (e.g. monthly SPX) the last trading day is usually the Thursday before the Friday expiration that the OCC/OSI symbol carries [S18]. So do not build the OSI date from `lastTradeDateOrContractMonth` blindly: prefer `localSymbol`, or `ContractDetails.realExpirationDate` [S1c]. (What IBKR actually returns in `lastTradeDateOrContractMonth` for SPX AM monthlies is **unconfirmed**.)
- `Contract.localSymbol` for options is the OCC symbol [S1]; the OCC format pads the root to 6 characters with spaces, e.g. `"SPY   261218P00600000"` (padding is the OCC convention, not stated on the IBKR page). Compact OSI = remove the spaces -> `SPY261218P00600000`.
- Build from fields: `root + YYMMDD + C|P + strike*1000 as 8 digits` (600 -> `00600000`; 172.5 -> `00172500`). `root` = `tradingClass`, **not** `symbol` (see SPX). `YYMMDD` = expiration date (see above), not last trading day.
- Web API: the order carries only a `conid`. Map conid -> fields with `/iserver/secdef/info` (returns symbol, maturityDate, strike, right) [S14], or keep the bot's own definition.
- Index options: underlying `Index("SPX","CBOE")` (`secType="IND"`). Options use `symbol="SPX"` with `tradingClass="SPX"` (monthly, AM-settled) or `"SPXW"` (weeklies/dailies, PM-settled) [S17][S18]. **[ORDER-CHANGING]** the OSI root is `SPX` vs `SPXW`: 3rd-Friday SPX (AM) and SPXW (PM) share the same date and strike. Same pattern applies to NDX/NDXP, RUT/RUTW (**unconfirmed** for IBKR trading class names; resolve via `reqContractDetails`). XSP is the mini (1/10). Multipliers: read `multiplier` and do not assume 100.

---

## 4. Order lifecycle

| Step | TWS API / ib_async | Web API | Public |
|---|---|---|---|
| Order id | Client-assigned int, strictly increasing. Initial value from `nextValidId` / `reqIds()` [S6b]. ib_async assigns it in `placeOrder` and returns a live `Trade` (`trade.order.orderId`, `trade.orderStatus`) [S19]. `permId` = IBKR's account-unique id [S2] | `POST /iserver/account/{acct}/orders` -> `[{"order_id":"987654","order_status":"Submitted"}]`, or a reply message `{"id":..., "message":[...], "messageIds":["o163"]}` that must be confirmed via `POST /iserver/reply/{id}` `{"confirmed":true}` before the order exists [S8][S9c] | Public order id from place; map `permId`/`order_id` to Public id in bot state |
| Precaution prompts | TWS precautionary settings can block API orders until acknowledged in TWS [S5] | reply messages / `/iserver/questions/suppress` [S9c] | Preflight replaces this. **Remove auto-confirm loops** (ibind `answers`) |
| Cancel | `cancelOrder(orderId, OrderCancel())`, same clientId only. `reqGlobalCancel()` cancels all, incl. TWS-entered orders [S7b] | `DELETE /iserver/account/{acct}/order/{id}`: "Request was submitted", **not** confirmation [S9b] | async cancel. Wait for CANCELLED. Global cancel = loop over open orders |
| Modify | Call `placeOrder` again with the **same orderId**, same clientId, all fields equal except those changed. IBKR recommends changing only price, size, and tif (DAY->IOC). For other fields cancel + new [S7c]. Keeps orderId/permId | `POST /iserver/account/{acct}/order/{orderId}` with the full original body (single object, not array) and only changed fields differing. Keeps order_id [S9d] | cancel-and-replace keeps id for price/qty. **[ORDER-CHANGING]** a bot that "modifies" side, contract or type must become cancel + new |
| Open orders | `reqOpenOrders` (this client; binds), `reqAllOpenOrders` (all, does not bind), `reqAutoOpenOrders` [S7c]. ib_async `ib.openTrades()`, `ib.trades()` | `GET /iserver/account/orders` (current session; 1 req/5 s) [S9e][S11b] | list open orders |
| History | `reqCompletedOrders(apiOnly)` = today's non-modifiable orders [S7d]. `reqExecutions` / `ib.fills()` | `/iserver/account/order/status/{id}` (current session only, else 503). `/iserver/account/trades?days=N` (<=7 days) [S10b] | get_order covers 30 days. Keep a local journal |

### Status vocabulary -> Public

| IBKR status (TWS `orderStatus`, Web API `status`) [S7e][S10c] | Meaning | Public |
|---|---|---|
| `PendingSubmit`, `ApiPending` (an IBKR status, rarely seen: not yet sent to the IB server, e.g. waiting for the security definition [S7f]) | sent, not yet acknowledged | NEW (pending) |
| `PreSubmitted` | accepted, not yet elected/working (e.g. untriggered stop, simulated order) | NEW |
| `Submitted` | working | NEW, or PARTIALLY_FILLED if `filled > 0` |
| `Filled` | completely filled | FILLED |
| `PendingCancel`, `PreCancelled` | cancel requested, fills still possible | PENDING_CANCEL |
| `Cancelled` | cancelled (also used for some rejects and for DAY/GTD expiry, which completed-orders shows as `"Expired (N)"`) [S20] | CANCELLED / EXPIRED / REJECTED (check `error` code / `rejectReason`) |
| `ApiCancelled` (an IBKR status [S7f]; also in ib_async) | API client cancelled the order after submission, before IBKR acknowledged it | CANCELLED |
| `Inactive` | not working. Current docs: created but not yet activated/transmitted [S7e]. Legacy docs list more reasons: invalid/errored (with an `error()` code), short sale held while shares are located, entered in TWS while the exchange is closed, or blocked by a TWS precaution and left untransmitted [S7f]. ib_async puts it in `DoneStates` as a terminal rejection [S19] | REJECTED only when an error code came with it. **[ORDER-CHANGING]** a held (locate/precaution) order can still go live, so do not treat a bare `Inactive` as dead: reconcile, and never re-submit while it might work |
| `WarnState` | warning attached (e.g. basket orders) [S7e] | NEW + log |
| `ValidationError`, `ApiUpdate`, `Disconnected` (ib_async-only) | modify rejected / local update / transport lost, so state unknown [S19] | keep previous status. `Disconnected` -> reconcile via Public get_order |

The Web API uses the same names (`Inactive`, `PendingSubmit`, `PreSubmitted`, `Submitted`, `Filled`, `PendingCancel`, `Cancelled`, `WarnState`) in `status`, and lower-snake-case forms (`pending_submit`, ...) in the `filters` query parameter [S10c].

IBKR has no "partially filled" status string. Use `filled`/`remaining`. Duplicate `orderStatus` callbacks are normal [S7e].

---

## 5. Things Public cannot express

| IBKR feature | Recognise | Migrated bot should |
|---|---|---|
| Bracket on a single-leg entry (`parentId` + `transmit=False` children, `ib.bracketOrder()`, Web API `cOID`/`parentId`) [S16][S19][S9] | parent LMT/MKT + child LMT (TP) + child STP (SL) | Map to Public BRACKET (TP limit + SL stop) if the entry is LIMIT/MARKET, CORE session and whole quantity. A STP LMT or TRAIL child, extended hours, or a partial-exit child is not expressible: refuse, or monitor the stream and place exits on fill |
| Bracket / exits on a BAG combo | `parentId` pointing at a BAG order | Not supported (multi-leg cannot carry exits). Monitor fills + quotes and send a closing multi-leg LIMIT |
| OCA groups (`ocaGroup`, `ocaType`, `ib.oneCancelsAll`, Web API `isSingleGroup`) [S16b] | 2+ orders sharing a group string | Single-leg TP+SL pair on an existing position -> Public OCO. Anything else (3+ orders, multi-leg, entries racing) -> bot-side: on fill event cancel siblings (cancel is async, so overfill risk) |
| Preset attached exits `ptOrderType="PRESET"`/`slOrderType` [S5] | `ptOrderId`, `slOrderId` | Values live in TWS presets, so they cannot be read from code. Ask the user for the TP/SL and use BRACKET |
| Trailing stops `TRAIL`, `TRAIL LIMIT` (`auxPrice` amount / `trailingPercent` as a true percent, `trailStopPrice`) [S4b]; Web API `trailingAmt`/`trailingType` | orderType contains TRAIL | Only as a bracket's stop-loss leg, and not through SDK 0.2.2 (public-target.md §6). Emulate: STOP order + price stream + cancel-and-replace as the high-water mark moves (rate-limit it). Note that gaps between updates widen the risk |
| Conditional orders (`PriceCondition`, `TimeCondition`, `MarginCondition`, `ExecutionCondition`, `VolumeCondition`, `PercentChangeCondition`) [S19] | `order.conditions` | Evaluate in the bot from the stream, then place a plain order |
| IB algos (`algoStrategy` Adaptive/TWAP/VWAP/ArrivalPx/DarkIce...), Web API `strategy`, `useAdaptive` [S2][S10] | `algoStrategy`, `algoParams`, `Adaptive(...)` | Drop the algo and send a LIMIT at the bot's price. Tell the user |
| REL, PEG*, MIT, LIT, MTL, VOL, scale, hedge/delta-neutral, box-top, auction, `sweepToFill`, `allOrNone`, `minQty`, `hidden`, `displaySize` | orderType or attribute | Refuse or downgrade to LIMIT/STOP only with explicit user approval. MIT/LIT can sometimes be emulated via stream |
| IOC/FOK/OPG/MOO/LOO | tif | See 3.5 |
| Directed routing (`exchange="BOX"` etc.), `NonGuaranteed` combos, per-leg combo prices | Contract/Order fields | Drop and log. Net price only |
| `transmit=False` staged orders, `deactivate` | flags | No staging. Keep orders in bot memory until send |
| Futures, FOP, forex/`CASH`, crypto, bonds, CFDs, non-USD/non-US listings | `secType` | Refuse (out of scope for Public options/equity migration) |
| Combos with >6 legs, >1 stock leg, futures legs | BAG legs | Refuse |
| Fractional / cash-quantity (`cashQty`, Web API `cashQty`) | TWS API does not support fractional [S4c] | Public equity notional support: check Public SDK. Otherwise refuse |
| FA allocations (`faGroup`, `faMethod`, Web API `jsonPayload.allocation_profile`) [S8] | | Refuse |
| Option exercise (`exerciseOptions`, Web API ws exercise topic) [S13] | | Not a Public order call (**unconfirmed**). Refuse and alert the user |
| `reqGlobalCancel` | | Loop cancel over open orders and confirm each |

---

## 6. Market data, accounts, positions, streaming

| Bot need | TWS API / ib_async | Web API | Public concept |
|---|---|---|---|
| Resolve contract | `reqContractDetails`, `ib.qualifyContracts()` (fills `conId`) [S19] | `/iserver/secdef/search`, `/trsrv/...` | instrument lookup / OSI symbol |
| Option chain | `reqSecDefOptParams(underlying, "", "STK", conId)` -> expirations & strikes per exchange/tradingClass; then qualify each `Option` [S19] | `/iserver/secdef/strikes`, `/iserver/secdef/info` [S14] | option expirations + option chain |
| Quote snapshot / stream | `reqMktData(reqId, contract, genericTicks, snapshot, ...)`, `ib.reqTickers()`. Set `reqMarketDataType(1 live, 2 frozen, 3 delayed, 4 delayed-frozen)` [S26] | `GET /iserver/marketdata/snapshot?conids=..&fields=31,84,86` (31 last, 84 bid, 86 ask), ws `smd+{conid}+{"fields":[...]}` [S13] | quotes / price stream |
| Greeks / IV | `tickOptionComputation` (model greeks via `reqMktData`), `calculateImpliedVolatility` [S27] | snapshot fields `7308` delta, `7309` gamma, `7310` theta, `7311` vega, `7633` implied vol % for the strike, `7283` option implied vol % of the underlying [S14b] | option greeks |
| Bars | `reqHistoricalData`. Pacing: no identical request within 15 s, <=60 requests / 10 min for small bars [S26b] | `/iserver/marketdata/history` (10 req/s or 50/min) [S11b] | price history |
| Positions | `reqPositions` / `ib.positions()`, `ib.portfolio()` (with market value, PnL) [S19] | `/portfolio/{acct}/positions/{page}`, combination positions endpoint [S10d] | portfolio positions |
| Balances / buying power | `reqAccountSummary` / `ib.accountSummary()`, `ib.accountValues()` (tags such as `NetLiquidation`, `BuyingPower`, `AvailableFunds`) | `/portfolio/{acct}/summary`, `/portfolio/{acct}/ledger` | account / portfolio buying power |
| Order & fill events | `orderStatus`, `openOrder`, `execDetails`, `commissionAndFeesReport`. ib_async events `trade.statusEvent`, `trade.fillEvent`, `ib.orderStatusEvent`, `ib.execDetailsEvent` | ws `sor+{}` (orders), `str+{}` (trades) on `wss://localhost:5000/v1/api/ws` or `wss://api.ibkr.com/v1/api/ws` [S13] | order/trade websocket |
| PnL | `reqPnL`, `reqPnLSingle` | ws `spl`, `/iserver/account/pnl/partitioned` | compute from positions |
| Margin preview | `whatIfOrder` -> `OrderState.initMarginChange`, `commissionAndFees` [S7][S2c] | `/iserver/account/{acct}/orders/whatif` [S10] | preflight (cost/BPR) |

---

## 7. Pitfalls (silent order changes or losses)

1. **[ORDER-CHANGING] Combo net price sign.** IBKR uses negative = credit when you BUY the combo, and the meaning flips when you SELL the combo [S15]. Public uses positive = debit, negative = credit, with legs carrying their own sides. Use the conversion in 3.4. Passing `abs(lmtPrice)`, or copying the sign without accounting for `order.action`, turns a credit spread into a debit order (or a marketable order that fills at a terrible price).
2. **[ORDER-CHANGING] Leg side inversion on SELL combos.** In encoding (B) the leg `action`s are the opposite of the economic trade. If you copy them literally while also using `side=SELL`, both are wrong.
3. **[ORDER-CHANGING] Web API ratio sign is the side** (`/-1` = SELL) [S9]. Public ratio must be positive with an explicit side.
4. **[ORDER-CHANGING] Ratio vs quantity.** Leg fills = `ratio x totalQuantity` [S3]. Public is the same model, so keep ratios reduced (2:4 -> 1:2 and double the quantity is not equivalent for price, because the net price is per combo unit). Do not put total contracts in ratios.
5. **[ORDER-CHANGING] Open/close inference.** IBKR infers it while Public requires it (3.7). A "SELL" meant to close a long that runs after the long was already closed would be sell-to-open (naked short) on Public if the bot hard-codes OPEN. Derive it from live positions every time.
6. **[ORDER-CHANGING] `auxPrice` vs `lmtPrice`.** TWS STP puts the stop in `auxPrice`. TRAIL `auxPrice` is an amount, and `trailingPercent=0.5` means 0.5% [S4b]. Web API is different: `STP` stop goes in `price`, `STP LMT` is `price` = limit + `auxPrice` = stop, `TRAIL` is `price` = stop + `trailingAmt`/`trailingType` [S9][S30].
7. **[ORDER-CHANGING] SPX vs SPXW / tradingClass.** The same date and strike can be AM-settled SPX or PM-settled SPXW. The OSI root must be the trading class [S17][S18]. Also `YYYYMM` expiries are month-only and ambiguous [S1].
8. **[ORDER-CHANGING] GTC -> GTD.** Public max 90 days. IBKR GTC also auto-expires at quarter-end+1 [S2b]. Pick an explicit date and do not silently use DAY.
9. **[ORDER-CHANGING] Session flags changed in Dec 2026.** `includeOvernight`/`OVERNIGHT`/`OVT`/`OND` are deprecated and rejected on TWS API >=10.53.01 [S5]. Map by intent (3.6). `outsideRth=True` does **not** make a US-stock `STP` or `MKT` order work outside RTH (only `LMT`/`STP LMT` do), and outside-RTH orders are not active in the 20:00-21:00 EARLY session, which takes limit orders only [S32][S31]. Do not widen a bot's STP to EXTENDED on Public just because `outsideRth=True` was set.
10. **Per-share vs per-contract.** All IBKR option/combo prices are per share. Multiplier comes from the contract (`multiplier`), and P&L/notional = price x multiplier x qty. XSP and mini/adjusted options are not 100.
11. **Modify semantics.** IBKR modify = re-`placeOrder` with the same id and *all* fields [S7c][S9d]. Bots often mutate `trade.order.lmtPrice` and re-place (ib_async 3.1 adds `modifiedOrder(trade.order, lmtPrice=...)`, and leaves `trade.order` on the last TWS-acknowledged terms until TWS echoes the change [S20]). On Public use cancel-and-replace for price/qty only. Anything else is cancel + new, and that is not atomic (can double-fill or end with nothing working).
12. **Cancel is not confirmation** (Web API returns "Request was submitted"). `PendingCancel` can still fill [S9b][S7e]. Public cancel is async too, so wait for terminal status before re-entering.
13. **Order reply auto-confirm.** Web API bots (ibind `answers`, loops over `/iserver/reply`) blindly confirm price-deviation warnings [S9c][S24]. Do not port that pattern. Use Public preflight and the safety layer.
14. **Status gaps.** No partial-fill status string. `Cancelled` covers rejects and expiries. `Inactive` = not working: rejected, held for a locate, or blocked by a precaution [S7e][S7f][S19]. Use filled qty and Public's explicit statuses.
15. **Paper vs live.** TWS ports 7497/4002 are paper by default but configurable [S25]. Web API paper = separate paper username, same hosts [S11]. Paper accounts commonly `DU...`. Map to Public's own environment config, not to port numbers.
16. **Time zones.** `goodTillDate` without a TZ, historical bar timestamps, and `lastTradeDateOrContractMonth` (exchange-local date) are all timezone traps. ib_async 3.x reprs datetimes as ISO 8601 with offset [S20]. Normalise to US/Eastern for session logic and UTC for storage.
17. **Unset-value sentinels.** Raw ibapi uses `UNSET_DOUBLE` (sys.float_info.max) / `-1` for "no price". ib_async 2.x passed `-1`/`nan`, and 3.x uses `None` by default (configurable via `IBDefaults`) [S20]. A combo/spread quote can legitimately be negative, so `-1` is not always "no price" [S20]. A bot that treats `-1` bid as a price will compute a wrong combo limit.
18. **Decimal vs float (ib_async 3.x).** Order, position and execution prices/quantities are `Decimal | None`; `Ticker` market data stays `float` [S20]. Convert carefully into Public SDK types and keep tick rounding (option tick $0.05/$0.01 rules apply; IBKR's `minTick` came from contract details).
19. **Rate limits differ.** TWS: 50 msgs/s, then error 100 and likely disconnect [S28]. Web API: 10 req/s per session, 429 + 10-min IP penalty box, `/iserver/account/orders` 1 req/5 s [S11b]. Public has its own limits. Remove IBKR-specific throttles and sleeps and apply Public's.
20. **Client id scoping.** IBKR modify/cancel works only from the same clientId (or 0 with binding) [S7b][S7c]. Bots with multiple processes may rely on this isolation. On Public every process sees all account orders, so tag orders and filter.
21. **Order Efficiency Ratio.** IBKR penalises many cancels/modifies without fills [S4c]. A bot's aggressive reprice loop may have been tuned around it. Keep or relax deliberately.
22. **Short-sale implication.** IBKR equity `SELL` with no position = short sale (`whyHeld="locate"` while borrowing) [S7e]. Guard on Public.

---

## 8. Sources

1. TWS API Contract reference (YYYYMMDD = last trading day; localSymbol = OCC symbol): https://www.interactivebrokers.com/docs/tws-api/ref/contract.md ; [1b] Options contract page: https://www.interactivebrokers.com/docs/tws-api/contracts/options.md ; [1c] ContractDetails reference (`realExpirationDate`): https://www.interactivebrokers.com/docs/tws-api/ref/contract-details.md
2. TWS API Order reference: https://www.interactivebrokers.com/docs/tws-api/ref/order.md ; [2b] legacy Order class reference (full tif list, goodTillDate format; deprecated but most detailed): https://interactivebrokers.github.io/tws-api/classIBApi_1_1Order.html ; [2c] OrderState: https://www.interactivebrokers.com/docs/tws-api/ref/order-state.md
3. TWS Combos & Spreads: https://www.interactivebrokers.com/docs/tws-api/contracts/combos-spreads.md ; [3b] legacy ComboLeg class (openClose values): https://interactivebrokers.github.io/tws-api/classIBApi_1_1ComboLeg.html
4. TWS order types index + pages (MKT, LMT, STP, STP LMT, MOC, LOC, TRAIL LIMIT, MOO/LOO via OPG, Combo Limit/Market): https://www.interactivebrokers.com/docs/tws-api/order-types/llms.txt ; [4b] Trailing Stop: https://www.interactivebrokers.com/docs/tws-api/order-types/trailing-stop.md ; [4c] Limitations of TWS API orders (no fractional, OER, TIF matrices): https://www.interactivebrokers.com/docs/tws-api/order-types/limitations.md ; [4d] TWS Stop / Stop Limit pages (`auxPrice` = stop): https://www.interactivebrokers.com/docs/tws-api/order-types/stop.md , https://www.interactivebrokers.com/docs/tws-api/order-types/stop-limit.md
5. TWS Place Order (combo pricing rules, PRESET exits, OVERNIGHT deprecation, EARLY, includeEarly): https://www.interactivebrokers.com/docs/tws-api/doc/orders/place-order.md
6. TWS connection / limitations: https://www.interactivebrokers.com/docs/tws-api/doc/connectivity/establishing-an-api-connection.md , https://www.interactivebrokers.com/docs/tws-api/doc/notes-limitations/tws-api-limitations.md , daily/weekly reauth: https://www.interactivebrokers.com/docs/tws-api/doc/tws-settings/daily-weekly-reauthentication.md ; [6b] OrderId: https://www.interactivebrokers.com/docs/tws-api/doc/quick-start/order-id.md
7. TWS WhatIf: https://www.interactivebrokers.com/docs/tws-api/doc/orders/whatif.md ; [7b] Cancel: https://www.interactivebrokers.com/docs/tws-api/doc/orders/cancel-order.md ; [7c] Modify: https://www.interactivebrokers.com/docs/tws-api/doc/orders/modify-order.md ; [7d] Completed orders: https://www.interactivebrokers.com/docs/tws-api/doc/order-management/completed-orders.md ; [7e] Order status: https://www.interactivebrokers.com/docs/tws-api/doc/order-management/order-status.md ; [7f] legacy (deprecated) order status list incl. ApiPending, ApiCancelled, Inactive reasons: https://interactivebrokers.github.io/tws-api/order_submission.html
8. Web API New Order Example (response shape, EARLY ERL/EPD, FA allocation): https://www.interactivebrokers.com/docs/web-api/trading/orders/new-order-example.md
9. Web API Orders for Combos/Spreads (conidex, ratio sign, price formula): https://www.interactivebrokers.com/docs/web-api/trading/orders/orders-for-combos-spreads.md ; also https://www.interactivebrokers.com/docs/web-api/v1/endpoints/orders/combo-spread-orders.md ; bracket: https://www.interactivebrokers.com/docs/web-api/trading/orders/submitting-bracket-orders.md ; [9b] Canceling: https://www.interactivebrokers.com/docs/web-api/trading/orders/canceling-orders.md ; [9c] Order reply messages: https://www.interactivebrokers.com/docs/web-api/trading/orders/order-reply-messages.md ; [9d] Modifying: https://www.interactivebrokers.com/docs/web-api/trading/orders/modifying-orders.md ; [9e] Monitoring live orders: https://www.interactivebrokers.com/docs/web-api/trading/orders/monitoring-live-orders.md
10. Web API Submit New Order schema (tif enum, servers, fields): https://www.interactivebrokers.com/docs/web-api/api-reference/trading/trading-orders/submit-new-order.md ; [10b] Trade history / order status: https://www.interactivebrokers.com/docs/web-api/api-reference/trading/trading-orders/get-trade-history.md , .../get-order-status.md ; [10c] List open orders (status enum): .../get-open-orders.md ; [10d] Portfolio index: https://www.interactivebrokers.com/docs/web-api/api-reference/trading/trading-portfolio/llms.txt
11. Web API authentication / trading session (5-min idle, tickle, ssodh/init, OAuth 1.0a / 2.0, paper): https://www.interactivebrokers.com/docs/web-api/authentication/llms.txt , https://www.interactivebrokers.com/docs/web-api/authentication/trading.md ; [11b] Pacing: https://www.interactivebrokers.com/docs/web-api/trading/usage-and-availability/pacing-limitations.md
12. Web API / TWS API changelogs (Dec 2026 EARLY/OVERNIGHT, includeEarly): https://www.interactivebrokers.com/docs/tws-api/changelog/llms.txt , https://www.interactivebrokers.com/docs/web-api/changelog/llms.txt
13. Web API websocket (URLs, smd/sor/str topics): https://www.interactivebrokers.com/docs/web-api/ws/connection-guide.md , .../ws/order-updates.md , .../ws/streaming-data.md , .../ws/trades.md
14. Web API Finding Options Chains: https://www.interactivebrokers.com/docs/web-api/trading/instrument-discovery/finding-options-chains.md ; [14b] Web API Market Data Fields (31/84/86, greeks 7308-7311, IV 7633/7283): https://interactivebrokers.com/docs/web-api/v1/endpoints/market-data/market-data-fields.md
15. TWS user guide, Notes on Combination Orders (negative limit = credit when buying): https://www.ibkrguides.com/traderworkstation/notes-on-combination-orders.htm
16. TWS Bracket Orders: https://www.interactivebrokers.com/docs/tws-api/order-types/bracket-orders.md ; [16b] One Cancels All: https://www.interactivebrokers.com/docs/tws-api/order-types/one-cancels-all.md
17. IBKR Campus, Defining contracts in the TWS API (SPX vs SPXW trading class): https://www.interactivebrokers.com/campus/trading-lessons/defining-contracts-in-the-tws-api/
18. Cboe SPX options specifications (SPX AM-settled standard, SPXW PM-settled): https://ww2.cboe.com/tradable_products/sp_500/spx_options/specifications
19. ib_async source (ib.py placeOrder/bracketOrder/whatIfOrder/connect default port 7497; order.py OrderStatus sets, Order defaults incl. openClose="O"; contract.py ComboLeg/Option/Bag): https://github.com/ib-api-reloaded/ib_async/tree/main/ib_async
20. ib_async changelog (3.0 protobuf + Decimal, server version 226 minimum, 3.1 breaking changes, "Expired (N)" -> Cancelled): https://github.com/ib-api-reloaded/ib_async/blob/main/docs/changelog.rst
21. PyPI JSON: https://pypi.org/pypi/ib_async/json , https://pypi.org/pypi/ib_insync/json , https://pypi.org/pypi/ibapi/json , https://pypi.org/pypi/ibind/json
22. GitHub repos: https://github.com/erdewit/ib_insync (archived), https://github.com/ib-api-reloaded/ib_async , https://github.com/Voyz/ibind
23. TWS API download (stable/latest installers): https://interactivebrokers.github.io/ -> https://download2.interactivebrokers.com/installers/tws-api/index.html
24. ibind order client (place_order with answers, modify_order, whatif_order): https://github.com/Voyz/ibind/blob/master/ibind/client/ibkr_client_mixins/order_mixin.py
25. IBKR Campus, Installing & configuring TWS for the API (ports 7496/7497, Gateway 4001/4002): https://www.interactivebrokers.com/campus/trading-lessons/installing-configuring-tws-for-the-api/
26. TWS Delayed market data / market data types: https://www.interactivebrokers.com/docs/tws-api/doc/md/delayed-data.md ; [26b] Market data limitations (historical pacing): https://www.interactivebrokers.com/docs/tws-api/doc/md/market-data-limitations.md
27. TWS Options & Greeks: https://www.interactivebrokers.com/docs/tws-api/doc/md/option-greeks.md
28. TWS error codes (100 = >50 msgs/s): https://www.interactivebrokers.com/docs/tws-api/doc/error/codes.md
29. ibind environment variables: https://github.com/Voyz/ibind/blob/master/ibind/var.py
30. Web API order types (Stop: stop in `price`; Stop Limit: `price` = limit, `auxPrice` = stop; Trailing Stop: `price` = stop, `trailingAmt`/`trailingType`): https://www.interactivebrokers.com/docs/web-api/order-types/stop.md , .../order-types/stop-limit.md , .../order-types/trailing-stop.md
31. IBKR FAQ, outside-RTH orders are not active in the US early session; only Early / Early+Day limit orders allowed (expire 21:00 ET): https://www.interactivebrokers.com/support/faq/content/will-order-that-set-work-377201231
32. IBKR FAQ, US-stock Market and Stop orders work only in RTH; only Limit and Stop Limit can work outside RTH: https://www.interactivebrokers.com/support/faq/content/did-market-stop-order-u-35803691

---

## Fact-check (2026-12-17)

Checked against IBKR's official docs (the `.md` versions), the legacy TWS API reference, IBKR FAQ pages, Cboe, PyPI JSON, the GitHub API and library source (ib_async `order.py`/`ib.py`/`__init__.py`/`ticker.py`/`docs/changelog.rst`; ibind `var.py`, `__init__.py`, `order_mixin.py`). No sign-ins, no accounts, no trading endpoints.

### Verified (no change needed)
- Combo price sign: TWS user guide says buying a debit spread takes a positive limit, buying a credit spread a negative limit, selling a spread for cash a positive limit, and selling a spread you pay for a negative limit [S15]. The Web API formula sums leg price x signed ratio [S9]. The conversion `public.net_price = s * lmtPrice` with legs inverted when `action == SELL` agrees with both. Worked example re-derived: all three IBKR encodings and the Public order are consistent, and 2026-12-18 is a Friday, so `SPY261218P00600000` is a valid OSI.
- Web API `conidex` format, USD spread conid `28812380`, positive ratio = BUY / negative = SELL, ratio magnitude multiplies quantity, leg count varies by exchange [S9].
- TWS `ComboLeg` needs conId (symbols not allowed), integer ratio multiplied by `totalQuantity`, leg action BUY/SELL [S3]. `ComboLeg.openClose` 0 SAME is the only retail value; 1/2 are institutional only [S3b]. `Order.openClose` is institutional only [S2]. ib_async `Order.openClose` default `"O"` [S19].
- Per-leg combo prices only for 2-leg NonGuaranteed combos; >2 legs must be priced as a whole and not NonGuaranteed [S5].
- TWS `STP` stop in `auxPrice`; `STP LMT` `lmtPrice` = limit, `auxPrice` = stop [S4d]. TRAIL: `auxPrice` = amount, `trailingPercent` is a true percent [S4b]. MOO = MKT+OPG, LOO = LMT+OPG [S4].
- TIF list, GTC auto-cancel at end of the following calendar quarter, `goodTillDate` format `yyyyMMdd HH:mm:ss (optional TZ)` or UTC `yyyyMMdd-HH:mm:ss`, `duration` alternative [S2][S2b]. Web API tif enum `DAY, IOC, GTC, OPG, PAX` [S10], plus `ERL`/`EPD` [S8].
- OVERNIGHT deprecation after 2026-12-06 02:00 ET; resting OVERNIGHT orders cancelled; TWS API <=10.52.01 redirects to EARLY; >=10.53.01 rejects `includeOvernight`/OVERNIGHT; EARLY 20:00-21:00, Outside RTH 21:00-20:00 (T+1), EARLY+DAY 20:00-20:00 (T+1); `includeEarly`; no `outsideRth` with EARLY [S5][S8][S12]. `includeOvernight` marked deprecated in the Order reference [S2].
- Order lifecycle: placeOrder with the same id to modify; IBKR advises changing only price, size and tif (DAY->IOC) [S7c]; cancel only from the same clientId, `reqGlobalCancel` cancels everything incl. TWS orders [S7b]; Web API cancel returns "Request was submitted" (not confirmation) [S9b]; Web API modify = single JSON object with all original fields [S9d]; reply messages confirmed via `POST /iserver/reply/{id}` `{"confirmed":true}` [S9c]; order status only for the current session (else 503); trades <=7 days [S10b].
- Status names and meanings in the current TWS docs (Inactive, PendingSubmit, PreSubmitted, Submitted, Filled, PendingCancel, PreCancelled, Cancelled, WarnState); duplicate `orderStatus` callbacks; `whyHeld="locate"` [S7e]. Web API status enum [S10c]. ib_async `OrderStatus` sets [S19]. "Expired (N)" -> Cancelled [S20].
- Rate limits: TWS error 100 at 50 messages/s, likely disconnect [S28]; Web API 10 req/s per session, 429, 10-minute IP penalty box, `/iserver/marketdata/history` 10 req/s or 50/min, orders/trades 1 req/5 s [S11b]. Brokerage session ends after 5 minutes idle [S11].
- Hosts (`localhost:5000`, `api.ibkr.com`, `qa.interactivebrokers.com`) [S10]; websocket URLs and `?oauth_token=` / `?bearer_token=` [S13].
- Library versions: ib_async 3.1.0 (PyPI 2026-12-07, Python >=3.11), 3.0.0 and 2.2.0 2026-12-02; ib_insync 0.9.86 (2023-07-02), repo archived, last push 2024-03-14; PyPI `ibapi` 9.81.1.post1 (2020-12-06); ibind 0.2.3 (2026-11-08) [S21][S22]. ib_async `connect` default port 7497; `LimitOrder`/`MarketOrder`/`StopOrder`/`StopLimitOrder`/`Bag`/`ComboLeg`/`IBC`/`Watchdog` still exported in 3.x [S19]. ib_async 3.0: protobuf, Decimal, server version 226-228 [S20]. ibind `place_order(order_request, answers, account_id)`, `IbkrClient`, `IbkrWsClient`, `OrderRequest`, `QuestionType` exports [S24].
- SPX (AM, third Friday) vs SPXW (PM) [S18].

### Corrected (before -> after)
1. Section 3.6 / pitfall 9, `outsideRth` on stops: "`outsideRth=True` on an IBKR stop lets it trigger outside RTH" -> for US stocks, `MKT` and `STP` orders only work 09:30-16:00 even with `outsideRth`; only `LMT`/`STP LMT` work outside RTH [S32]. Also: outside-RTH orders are not active in the 20:00-21:00 EARLY session, and EARLY / EARLY+DAY take limit orders only, expiring at 21:00 [S31].
2. Section 3.1 `auxPrice`, Web API stop layout: "`STP LMT` `price` = limit, `auxPrice` = stop (**unconfirmed**)" -> confirmed by the Web API Stop Limit page; added that Web API `STP` uses `price` for the stop and `TRAIL` uses `price` = stop + `trailingAmt`/`trailingType` [S30]. Pitfall 6 updated to match.
3. Section 3.8, OSI date: added a new **[ORDER-CHANGING]** rule. IBKR defines `YYYYMMDD` in `lastTradeDateOrContractMonth` as the *last trading day*, which for AM-settled options (SPX monthlies) is usually the Thursday before the Friday OSI expiration [S1][S18]. Before: "Build from fields: root + YYMMDD..." with no warning -> after: prefer `localSymbol` or `ContractDetails.realExpirationDate` [S1c].
4. Status table, `ApiPending`/`ApiCancelled`: "(ib_async local)" / "(ib_async)" -> these are IBKR statuses in the legacy TWS docs [S7f] (ib_async also defines them).
5. Status table, `Inactive`: "rejected, held, or not transmitted -> REJECTED" -> REJECTED only with an accompanying error code; a held order (short-sale locate, TWS precaution) can still go live, so reconcile it and do not resubmit [S7e][S7f]. Pitfall 14 updated.
6. Section 6, greeks: "field ids **unconfirmed**" -> `7308` delta, `7309` gamma, `7310` theta, `7311` vega, `7633` strike IV %, `7283` underlying option IV % [S14b].
7. Section 2, ibind env vars: "exact names **unconfirmed**" -> confirmed list from `ibind/var.py` [S29].
8. Section 2, ib_async 3.x: "prices/qty are `Decimal | None` ... server version >=226 (10.51)" -> order/position/execution values are Decimal, but `Ticker` market data stays `float`; 10.51 is the TWS API release (server version 226), not a TWS build; noted 3.1 `modifiedOrder()` and `placeOrderEvent` [S20]. Pitfalls 11, 17 and 18 updated (also: negative combo quotes are real prices, so `-1` is not always "no price").
9. Header docs table: `.../ref/combo-leg.md` was listed as the ComboLeg reference -> it only documents the per-leg price object (`OrderComboLeg.price`); `ComboLeg` fields are on the Combos & Spreads page. Added `ref/contract-details.md`.
10. TIF table, GTC: added the 90-days-without-login auto-cancel [S2b], and that the Web API tif enum has no `GTD` [S10].
11. ib_async 2.1.0 date: PyPI upload is 2025-12-08; the changelog says 2025-12-06 (both noted).
12. Ports / DU: said that the API reference only shows `7497` in examples (ports come from IBKR Campus); paper `DU` prefix noted as an example convention (`DU123456`, `DUN...` FA, `U1234567`).
13. Sources: added [1c], [4d], [7f], [14b], 29-32.

### Still unconfirmed
- The current official TWS API build: the download page fills it in with JavaScript; docs mention only 10.52.01/10.53.01. The minimum TWS/Gateway 10.50.1 stable from 2026-12-15 comes only from the ib_async changelog quoting IBKR.
- That a TWS API `BUY` BAG accepts a negative `lmtPrice` exactly as the TWS user guide describes. It follows from the user guide [S15], the Web API formula [S9] and IBKR's rule that the TWS API supports what TWS supports [S4c], but no TWS-API page says it.
- The value IBKR returns in `lastTradeDateOrContractMonth` for AM-settled SPX monthlies (Thursday vs Friday).
- Buy-write ratios (e.g. 100:1) for every product.
- The timezone TWS uses for a `goodTillDate` without one (docs say only "optional time zone").
- Whether `outsideRth` affects US option orders.
- What Web API `PAX` TIF means (only listed in the enum; no definition found).
- IBKR trading-class names beyond SPX/SPXW (NDXP, RUTW).
- Docker login variables (`TWS_USERID`/`TWS_PASSWORD`) as anything more than common practice.
- Paper accounts starting with `DU` as a rule.
- Default ports 7496/7497/4001/4002: IBKR Campus pages return 403 to automated fetches, so this check could not re-read them. Only `7497` was re-confirmed (API docs examples, ib_async default).
- That Public has no option-exercise call (Public-side; not researched here).
