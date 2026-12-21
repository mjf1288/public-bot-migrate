# The Public side: what a migrated bot is written against

Checked against `publicdotcom-py` 0.2.2 and this repo's `public_bot_migrate`. If the installed versions differ, run `python -c "import public_api_sdk, public_bot_migrate; print(public_api_sdk.__version__, public_bot_migrate.__version__)"` and check names with `dir()` before using them.

## Contents
1. The shape of a migrated bot
2. Building orders: the intent route (default)
3. Building orders: native requests (when the intent route can't express it)
4. Cancel, replace, poll, the two uncertain-outcome errors, and keeping a working order safe
5. Reads: accounts, positions, quotes, chains, history, streams
6. What Public and the kit cannot express
7. Risk limits and configuration
8. Order-equivalence test template
9. Driver script for order sites that a normal run doesn't reach

---

## 1. The shape of a migrated bot

```python
import os
from public_api_sdk import ApiKeyAuthConfig, PublicApiClient, PublicApiClientConfiguration
from public_bot_migrate import ExecutionGuard, GuardConfig

client = PublicApiClient(
    ApiKeyAuthConfig(api_secret_key=os.environ["PUBLIC_API_SECRET_KEY"]),
    config=PublicApiClientConfiguration(default_account_number=os.environ.get("PUBLIC_ACCOUNT_ID")),
)
if not client.config.default_account_number:            # the SDK never picks an account itself
    accounts = client.get_accounts().accounts
    if len(accounts) != 1:                              # never guess which account to trade
        raise SystemExit("Set PUBLIC_ACCOUNT_ID: this login has %d accounts" % len(accounts))
    client.config.default_account_number = accounts[0].account_id
guard = ExecutionGuard(client, GuardConfig.from_env())   # dry-run unless PUBLIC_LIVE=1
```

- One client and one guard for the whole bot. Dry-run orders, the rate limit and the replace registry belong to the client object, so a second `PublicApiClient(...)` can't see orders placed through the first.
- Auth is one long-lived secret (`PUBLIC_API_SECRET_KEY`). Delete the source broker's OAuth flows, token files, refresh threads, session keep-alives and paper/live host switches. Don't port them.
- `GuardConfig.from_env()` keeps dry-run the default. Never write `live=True` or `require_preflight=False`; `verify` fails both.
- Give long-running loops a way to stop for `verify` (for example `MAX_ITERATIONS` or `RUN_ONCE` read from the environment). A run that times out fails.

## 2. Building orders: the intent route (default)

Rewrite each place where the bot builds an order so that it builds an `OrderIntent`, then let the kit build the Public request. All of Public's order rules then live in one tested place: the signed net price, leg ratios, GTC→GTD, SPX→SPXW and NDX→NDXP, cents rounding in the trader's favour, the 90-day expiry limit, and refusing what Public can't do.

```python
from decimal import Decimal
from public_bot_migrate import LegIntent, OrderIntent, build_public_order, parse_option_symbol
from public_bot_migrate.intent import AssetKind, Duration, PositionEffect, PriceType, Session, Side
from public_bot_migrate.translate.symbols import ParsedOptionSymbol

short_put = LegIntent(AssetKind.OPTION, Side.SELL, Decimal(2), PositionEffect.OPEN,
                      option=parse_option_symbol("SPY   261218P00600000"))   # OSI, padded or compact
long_put  = LegIntent(AssetKind.OPTION, Side.BUY, Decimal(2), PositionEffect.OPEN,
                      option=ParsedOptionSymbol("SPY", expiry_date, "P", Decimal("595")))  # from fields
intent = OrderIntent(legs=(short_put, long_put), price_type=PriceType.NET_CREDIT,
                     limit_price=Decimal("1.05"), source="tastytrade")
result = guard.submit_translated(build_public_order(intent))
# Public gets: quantity 2, legs ratio 1/1, limitPrice -1.05 (a credit), DAY.
```

The fields, and what to set from the source order:

| Field | Meaning | Set it from |
|---|---|---|
| `LegIntent.quantity` | **Absolute** contracts or shares for this leg, never a ratio | ratio × order quantity, if the source broker uses ratios |
| `LegIntent.side` | `BUY` / `SELL` for this leg | the leg's own action; "sell to open" is `SELL` + `OPEN` |
| `LegIntent.position_effect` | `OPEN` / `CLOSE`, required on option legs | the broker's open/close field. If the source leaves it to the broker, work it out from the bot's own logic or current positions, and ask if it's unclear. Never guess. |
| `LegIntent.option` | a `ParsedOptionSymbol(root, expiration, right, strike)` | `parse_option_symbol(osi)` for OCC/OSI strings; build it from fields for contract objects (IBKR) |
| `LegIntent.equity_symbol` | the stock symbol (equity legs only) | |
| `OrderIntent.price_type` | `MARKET`, `LIMIT`, `STOP`, `STOP_LIMIT` (single leg); `NET_CREDIT`, `NET_DEBIT`, `NET_ZERO` (multi-leg) | the broker's credit/debit indicator. Work this out for every multi-leg order site; see the broker reference. |
| `limit_price`, `stop_price` | **Never negative**: the sign comes from `price_type` | the broker's price, made unsigned *after* you've decided credit or debit |
| `duration` / `good_till` | `DAY`, `GTC` (becomes GTD at the New York close, 60 days out or on the option's expiration day if that is sooner, with a warning), `GTD` + aware `good_till` | |
| `session` | `CORE`, `EXTENDED`, `TWENTY_FOUR_HOURS`, equity only | refuse anything that covers only part of extended hours (pre-market only, post-market only) |

Rules enforced by the kit (it raises `UnsupportedOrderError` with a hint): multi-leg orders are 2–6 legs, LIMIT only (net credit, debit or even), with at most one equity leg. Option quantities are whole numbers. Equity quantities are cut, never rounded up, to 5 decimals. A price that rounds to 0 is refused. An order expiry more than 90 days ahead is refused (the option's own expiry can be further out).

To replace: `guard.replace_translated(old_order_id, build_public_order(new_intent))`.

## 3. Building orders: native requests

Use `public_api_sdk` request models directly only for something the intent route doesn't cover but the guard accepts. Today that means:

- **Exits attached to a single-leg entry** (`order_class=BRACKET`, `OTO` or `OCO` with `take_profit` and/or `stop_loss`). Public supports these for one equity or one option. The entry must be `LIMIT` or `MARKET` (`LIMIT` for `OCO`), in the `CORE` session, with a whole quantity. Multi-leg orders can't carry exits.
- **Market-on-close and limit-on-close** equity orders.

**Exits inherit the entry's time in force and expiration** (Public's API FAQ). A `DAY` entry's take-profit and stop therefore end at that day's close, leaving the position unprotected. If the source has a day entry with GTC exits, there is no exact match. Use a `GTD` entry, have the bot cancel the entry at the close if it hasn't filled, and tell the user. Order that cancel so it survives errors elsewhere in the bot (see §4). If the source's exits are also day orders, use `DAY`.

Build the preflight request from the entry's fields; the guard refuses any field that doesn't match. The guard and dry-run track the bracket. A bracket entry can't be replaced (cancel it and place a new bracket). An exit leg can only change its own limit or stop price, and the guard does that atomically. **Staging refused that change with a 400 when the bracket had both a take-profit and a stop-loss** (November 2026), and accepted it for an `OTO` with one exit. The refused exit keeps working at its old price, so catch the `APIError`, keep the exit, and tell the user. If the bot must move its stop, use an `OTO` with only the stop attached and manage the take-profit in the bot.

```python
entry = dict(instrument=OrderInstrument(symbol=osi, type=InstrumentType.OPTION), order_side=OrderSide.BUY,
             order_type=OrderType.LIMIT, limit_price=Decimal("2.00"), quantity=Decimal(1),
             open_close_indicator=OpenCloseIndicator.OPEN,
             expiration=OrderExpirationRequest(time_in_force=TimeInForce.DAY))
result = guard.submit_native_order(
    OrderRequest(order_id=str(uuid.uuid4()), order_class=OrderClass.BRACKET,
                 take_profit=TakeProfit(limit_price=Decimal("3.00")),
                 stop_loss=StopLoss(stop_price=Decimal("1.00")), **entry),
    PreflightRequest(**entry),
)
```

```python
result = guard.submit_native_order(order_request, preflight_request)
guard.replace_native_order(old_id, new_order_request, new_preflight_request)
```

On `MultilegOrderRequest` the sign is yours to get right: `limit_price` is **negative for a net credit**, positive for a debit. Leg `ratio_quantity` values are ratios, and the order's `quantity` is the number of spreads. This is why the intent route is the default.

Never call `client.place_order`, `place_multileg_order`, `place_*_spread`, `place_short_order`, `flatten_and_go_short`, `cancel_order`, `cancel_and_replace_order` or `buy_event_contract` directly. They skip preflight, dry-run and the risk limits, and `verify` fails the run.

## 4. Cancel, replace, poll

| Need | Call | Notes |
|---|---|---|
| Cancel | `guard.cancel_order(order_id)` | Public cancels asynchronously. Poll for `CANCELLED`; don't assume it. |
| Replace | `guard.replace_translated(...)` / `replace_native_order(...)` | The guard chooses. For a same-legs price or quantity change it uses Public's atomic replace; otherwise it cancels, confirms, and places. **Track the order by `result.order_id` afterwards, and never by an id you worked out yourself.** An atomic replace normally keeps the order's own id (seen on Public's staging), so the fresh id you gave the replacement never becomes an order. A cancel-then-place does create an order under that fresh id. Give every replacement a fresh `order_id` in both cases. If an order you follow reads `REPLACED`, it moved to another id and isn't dead. If the replace gets no clear answer, `ReplaceIncompleteError` is raised (see below). One replace of an order runs at a time; an order that a replace moved to another id can't be replaced again. An order that kept its id can be replaced as often as needed. |
| Poll one order | `guard.get_order(order_id)` | Serves dry-run orders too, and retries Public's brief 404 right after a placement. `client.get_order` only sees real orders from the last 30 days. |
| List orders / positions | `client.search_orders(...)`, `client.get_portfolio()` | These never show dry-run orders. In dry-run, a bot that reconciles from these sees nothing it placed, so keep its own list of order ids from `GuardResult.order_id`. |

`GuardResult`: `submitted` (sent live), `dry_run`, `order_id`, `preflight` (Public's estimate), `warnings`, `action`, `replace_mode`.

Errors to handle (import from `public_bot_migrate`):
- `GuardRejectedError`: a risk limit or check refused the order. Nothing was sent.
- `UnsupportedOrderError` (has `.hint`): Public or the kit can't express the order. Nothing was sent.
- `PlacementUncertainError` (has `.resent`): Public may or may not have the order. Look it up with `guard.get_order(order_id)` before placing anything new. Re-sending under the **same** id is safe, because Public treats a reused id as the same order.
- `ReplaceIncompleteError` (has `.replacement_order_id`): the cancel, or the atomic replace, was sent but the outcome isn't confirmed. Read the original order, and the replacement if set. If the original is still `NEW`, replace it again with a fresh `order_id`, which changes that same order. Never submit the replacement as a new order while the original may be working: both could fill. The guard refuses that after an unclear atomic replace, and after one that was applied.
- `DryRunBlockedError`: only with `raise_on_dry_run=True`.

**Same-day options:** a `DAY` order in an option that expires today reads back from Public as `GTD`, ending that afternoon. The guard and Path A treat the two as the same, but bot code that compares `time_in_force` itself must accept both.

Status vocabulary (`OrderStatus`): `NEW, PARTIALLY_FILLED, FILLED, CANCELLED, QUEUED_CANCELLED, PENDING_CANCEL, PENDING_REPLACE, REPLACED, REJECTED, EXPIRED, UNKNOWN`. Map the source broker's statuses onto these by meaning. `UNKNOWN` means "don't act yet", not "dead". `REPLACED` ends that id only: keep following the replacement.

### Keeping a working order safe

A bot that stops watching a live order is the most common way a correct-looking port loses money. Build these in wherever the bot polls, walks a price, or manages an exit:

```python
DEAD = {"CANCELLED", "REJECTED", "EXPIRED"}

def wait_for(order_id, seconds):
    """The order's final state, or None while it is still working or can't be read."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            order = guard.get_order(order_id)
        except (APIError, OSError) as exc:      # a failed read says nothing about the order
            log.warning("cannot read %s: %s", order_id, exc)
        else:
            if order.status.value == "FILLED" or order.status.value in DEAD:
                return order
        time.sleep(2)
    return None                                 # NEW, partly filled, UNKNOWN or unreadable: still ours
```

- **A failed read never ends the watch.** Retry it. One SDK read can take 30 seconds to time out, and the SDK may retry it, so a wait must allow at least one more read after a slow failure instead of only checking a deadline. One error in one job must not end the process while another order needs a cancel, an exit or a stop.
- **Repeat a cancel until the order is confirmed finished.** A cancel can fail like any other request, and the order can fill first. Keep the order's id in the bot's state until then, and give a late fill its exits.
- **After `PlacementUncertainError`, watch that `order_id`** as if it had been placed. Don't drop it, and don't place another.
- **Catch errors around the submit as well as the preflight.** The guard's own limits are checked on submit, so a `GuardRejectedError` or `APIError` there should skip that trade, not end the bot.
- **Keep both ids while a replace is in progress**: the working order's id and the fresh one you are sending. Then store `GuardResult.order_id` as the only id. If the bot crashes in between, look up both. Overwriting the working id with the fresh one before the answer can lose a live order, because an atomic replace normally keeps the original id.
- **Move a walked price only after the replace succeeds.** Otherwise the next step skips a price.
- **Give a walk an end that doesn't depend on a replace succeeding.** If Public keeps refusing the replace, the bot must still reach its time limit, cancel the order and go on to its other jobs. Wait between tries: each one counts toward the guard's orders-per-minute limit, which a protective stop may need.
- **When a stop is moved by cancel-then-place, check that the new stop is working.** If it was rejected, place the old one again or close the position. Never just drop its record, because the position then has no stop.
- **Decide what a partial fill does.** The guard refuses to replace a partly filled order. Cancel it, confirm, and re-place only the unfilled remainder, or let the rest stand. Say which. Filled contracts need their exits either way.
- **Don't start a new entry while the previous one is unresolved**, and don't overwrite its saved id.
- **Track positions by the bot's own fills, not by net account position**, when several spreads can share a strike or expiry: one spread's long leg can cancel out another's short leg, and an exit gated on the net never goes out.
- **An exit managed by the bot needs its own order type to work.** Send a triggered stop-out as `DAY`, so it doesn't depend on the same longer expiration as the resting take-profit.
- **A kill switch must work on the worst day.** It has to run when the account value is zero, negative or unreadable, and one failed read must not stop the rest: retry it, carry on with the other positions, and send an alert that names what is still open. Cancel first, then buy back shorts, and sell the longs that cover a short only after its buy-back has **filled**. "Accepted" isn't closed, and an accepted order can still be rejected.
- **Closing orders pass the contract, symbol and buying-power limits, but not the orders-per-minute limit.** On `GuardRateLimitError`, wait `retry_after_s` and submit again. An order that also opens (a roll) gets every limit.
- **Tell someone when an exit can't go out.** A refused or rejected close, or a missing quote on an open position, needs an alert, not only a log line.
- **Every end of a watched order needs a next step**, including `REPLACED` (someone changed it outside the bot) and a `DAY` order whose day is over. A record that stays "working" forever switches the stop off.
- **A failed order undoes only its own step.** When a covered call is rejected, the shares are still there: go back to "holds shares", not to the start of the cycle.
- **Two copies of the bot double every order.** If the source relied on the broker to prevent that (IBKR's client id, for example), add a lock file.

## 5. Reads

| Concept | Public SDK |
|---|---|
| Accounts | `client.get_accounts().accounts[i].account_id`. There are no account hashes; use the raw id. |
| Balances, positions, open orders | `client.get_portfolio()` (`account_id=` optional when a default is set). Option position symbols are compact OSI. |
| Quotes | `client.get_quotes([OrderInstrument(symbol=..., type=InstrumentType.EQUITY / OPTION / INDEX)])` |
| Option expirations / chain | `client.get_option_expirations(OptionExpirationsRequest(instrument=...))`, `client.get_option_chain(OptionChainRequest(instrument=..., expiration_date=...))`. **One expiration per call**: loop for more. Index roots: `normalize_underlying("SPX")` gives the PM-settled root and `InstrumentType.INDEX`. |
| Missing quotes | An option's bid or ask can be null when nobody is quoting. When pricing an entry, treat that as no trade. When valuing a position to close, a null bid is worth 0, so a worthless long leg doesn't block taking profit. |
| Greeks | in the chain (`option_details.greeks`) or `client.get_option_greeks(...)` |
| Spread quote | `client.get_strategy_quote(...)` |
| Price history | `client.get_bars(symbol, BarPeriod.YEAR, aggregation=BarAggregation.ONE_DAY).regular_market.bars`, oldest first; `timestamp` is text. **Unconfirmed:** the timestamp format, whether today's unfinished bar is included, and split adjustment. An indicator depends on all three, so check them with a read-only call before going live. |
| Fill price | `order.average_price`. **Unconfirmed:** whether a multi-leg credit reads back negative. Decide credit or debit from the order you sent, use the absolute value, and say so in the report. |
| Order and trade events | `client.stream(accounts=..., on_order=..., on_trade=...)` returns an `AccountStream` |
| Market hours | Public has no clock or calendar call. Use the bot's own calendar or a maintained one, with half days, and say when it runs out. |
| Day-trade count | The SDK has no equivalent of a broker's day-trade counter. A count of the bot's own round trips misses trades made elsewhere in the account: report it. |
| Price stream | `PriceStream(PriceSubscriptionManager(...))`; check the SDK README for the current call before writing it |
| Symbols | Chains, quotes and positions use compact OSI (`SPY261218P00600000`). Order read-backs through the Schwab shim use padded OSI. `to_public_option_symbol` / `to_schwab_option_symbol` convert. |

Market data isn't charged per call. Still keep polling loops modest: a bot that polled the source broker every 100 ms needs a reason to keep doing that.

## 6. What Public and the kit cannot express

| Source feature | Do this instead |
|---|---|
| Exits attached to a **single** equity or option entry (bracket, OTO, OCO, OTOCO) | Supported: native `OrderRequest` with `order_class` plus `take_profit` / `stop_loss` (§3). Check the entry fits Public's rules (LIMIT or MARKET entry, CORE session, whole quantity). |
| Exits attached to a **multi-leg** order, or chains Public has no class for (e.g. OCO between two unrelated working orders, more than one take-profit) | Place the entry through the guard. Watch fills on `client.stream(on_order=...)` or by polling `guard.get_order`. Then place each exit through the guard, and cancel the other exit when one fills. Say in the report that these exits are now bot-managed, not held at the broker, so nothing protects the position while the bot is down. |
| Trailing stops | The SDK refuses `TRAILING_STOP` / `TRAILING_STOP_LIMIT` on a plain order request (the API takes them only as a bracket's stop-loss leg, and 0.2.2's `StopLoss` has no trail field). Public's API has taken `stopLoss.trailingStop` on a BRACKET or OTO since 2026-10-27, so check whether the installed SDK has it first: `StopLoss.model_fields`. Don't subclass the SDK's models to add it: the guard can't check or simulate a field it doesn't know. If it's missing, the bot tracks the high-water mark and moves a STOP with `guard.replace_native_order` (a standalone stop or the only exit of an `OTO`; see §3 for why not one of two bracket exits). Take the mark from a fresh price: outside regular hours `last` can be stale, so cap it at the current ask, and never send a sell stop at or above the bid. Only ever raise a sell stop. Flag it to the user, because nothing trails while the bot is down. |
| Conditional / price-triggered / algo orders, routing destinations, all-or-none, iceberg, discretionary amounts | Refuse. Explain, and propose the nearest plain order. Ask before changing the strategy. |
| Options outside regular hours, pre-market-only or post-market-only sessions | Refuse the session (`UnsupportedOrderError`). Don't widen it to `EXTENDED`. |
| More than 6 legs, or 2+ equity legs | Split into separate orders only if the user agrees (they fill independently). |
| GTC | Becomes GTD 60 days out, or the option's expiration day if sooner (a warning). Public's limit is 90 days. A longer-lived order must be placed again. Say so in the report. On a native request, set the expiration yourself with the same rule. |
| Notional or dollar-amount orders on options | Refuse. Dollar amounts work for equities only via native `OrderRequest(amount=...)`. |
| Futures, futures options, FX, crypto through this kit | Out of scope. Stop and tell the user. |
| AM-settled SPX / NDX | Public lists the PM-settled SPXW / NDXP. The builder remaps them with a warning. Tell the user: settlement changes. |

## 7. Risk limits (environment variables read by `GuardConfig.from_env()`)

`PUBLIC_LIVE=1` (off by default), `PUBLIC_MAX_CONTRACTS` (20, summed over legs), `PUBLIC_MAX_BPR`, `PUBLIC_SYMBOL_ALLOWLIST`, `PUBLIC_0DTE_CUTOFF_ET` (15:45), `PUBLIC_MAX_ORDERS_PER_MIN` (10, placements and replaces), `PUBLIC_REPLACE_CANCEL_TIMEOUT_S` (10), `PUBLIC_AUDIT_LOG`. If the source bot had its own limits (max size, symbol list), carry them over as these settings; don't weaken them. If the source limits only dollars, keep that limit in the bot, and tell the user if the 20-contract default would refuse its usual size. Don't suggest a fixed symbol list for a bot that picks symbols from a screener. To change one limit in code: `dataclasses.replace(GuardConfig.from_env(), max_contracts_per_order=40)`.

## 8. Order-equivalence test template

`verify` proves the bot runs without writing to the broker. It doesn't prove that each order means the same thing as before. For every order site, write a test like this. The expected values come from reading the **source** code and the broker reference, not from running the new code.

```python
# tests/test_order_equivalence.py
from decimal import Decimal
from public_bot_migrate import build_public_order
from my_bot import build_entry_intent   # the migrated bot's own order builder

def test_put_credit_spread_matches_the_source_order():
    # Source (tastytrade): price_effect=Credit, price=1.05, legs STO 2x 600P / BTO 2x 595P
    t = build_public_order(build_entry_intent(short_strike=600, long_strike=595, qty=2, credit=Decimal("1.05")))
    req = t.order_request
    assert req.limit_price == Decimal("-1.05")       # credit → negative at Public
    assert req.quantity == 2
    assert req.expiration.time_in_force.value == "DAY"
    legs = {(l.instrument.symbol, l.side.value, l.open_close_indicator.value, l.ratio_quantity) for l in req.legs}
    assert legs == {("SPY261218P00600000", "SELL", "OPEN", 1), ("SPY261218P00595000", "BUY", "OPEN", 1)}
```

Check on **every** order site, including closes and replacements: the full symbol of each leg, side, open/close, ratio, order quantity, price and its sign, exit prices, time in force and session. Checking only sides misses a close with its strikes swapped. Then:

- Run the bot's own functions against `MockPublicSdkClient` and check the requests it captured (`placed_orders`, `replace_requests`), not only the builders. A builder can be right while the bot passes it the wrong quantity.
- Break the port on purpose once per order (swap two strikes, change the quantity, flip the price type) and see a test fail. If none does, the test isn't checking that term.
- Repeat those breaks on the **replacement** order alone (legs, quantity, sign). Builders are often tested and replacements not.
- Test the failures too: a timed-out read, a failed cancel, an uncertain placement, and a null bid on a leg being closed.
- Test live-only behaviour with `GuardConfig(live=True)` on the mock client. Never set `PUBLIC_LIVE=1` to do it, even with a made-up key.

Factor the bot so each order is built by a function the test can call without a network. That's also what makes the port readable.

## 9. Driver script for order sites that a normal run doesn't reach

Exits, rolls and reprices need an open position, and paused or scheduled entries need the right moment. Call the bot's own functions from a script and run `public-bot-migrate verify verify_orders.py`. It must use the bot's real builders and submit path, not copies.

```python
# verify_orders.py
import my_bot_public as bot

SITES = {                                   # one entry per row of the inventory
    "entry": lambda: bot.open_spread("SPY", qty=2),
    "profit target": lambda: bot.close_position(FAKE_POSITION, reason="target"),
    "kill switch": lambda: bot.close_all(),
}
for name, run in SITES.items():
    before = len(bot.guard.simulated_order_ids())
    run()
    if len(bot.guard.simulated_order_ids()) == before:
        raise SystemExit(f"{name}: no order was built")
```

The mock account holds $300,000 in cash and 200 shares of SPY, and its price history is made up, so a signal may not fire by itself: pass the bot the signal instead of changing the strategy. Dry-run orders stay `NEW`. To test what happens after a fill, change the order's status on `MockPublicSdkClient` in a normal test.

