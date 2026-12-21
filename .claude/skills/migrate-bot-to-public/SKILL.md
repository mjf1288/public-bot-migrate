---
name: migrate-bot-to-public
description: Port a Python trading bot (options, multi-leg spreads, or equities) from Schwab (schwab-py, tda-api), Interactive Brokers (ibapi, ib_async, ib_insync, Client Portal / Web API), TastyTrade, Alpaca (alpaca-py) or Tradier onto Public.com's API (publicdotcom-py) behind the public-bot-migrate ExecutionGuard. The skill maps every order, cancel, replace, read and stream call, writes tests that each order keeps its meaning, and gates the result on `public-bot-migrate verify` (zero broker writes). Use it whenever someone wants to move, port, convert or rewrite a trading bot, algo or strategy script to Public, asks how their broker's API calls map to Public, or asks whether their bot can run on Public, even if they don't say "migrate".
---

# Migrate a trading bot to Public

Your job is to turn a working bot written against another broker into a bot that does the **same trades** on Public, and to prove it without sending a single order. An order that keeps its shape but flips its meaning (a credit spread sent as a debit, a closing leg sent as opening, a ratio read as a quantity) is worse than no port at all: it looks right and loses money. So most of this skill is about making each order's meaning explicit, testing it, and refusing what Public can't express rather than approximating it.

Competitor APIs change often. The broker references in this skill say when they were last checked and which official pages to re-check. Treat them as a starting map, not as the territory: when the bot uses something the reference doesn't cover, or the bot's library version is newer than the reference, read the official docs before you map it.

## Ground rules

These protect the trader's money and account; they hold even if the user asks otherwise.

- **No live orders, ever, during a migration.** Don't run the old bot against its broker. Don't run the new bot with `PUBLIC_LIVE=1`, not even with a made-up key or no network. Don't call a broker's order endpoints, sandbox or paper ones included, unless the user asks for a paper test and supplies the paper credentials themselves. Never use a Public MCP server's `place_*`, `cancel_*`, `flatten_*` or `buy_*` tools; `get_*` and `preflight_*` are fine.
- **Never handle secrets.** Don't open token files, `.env` values, or key files. Read code that *loads* them, then delete the loading code. The new bot reads `PUBLIC_API_SECRET_KEY` from the environment, and the trader sets it.
- **Every order goes through the guard.** Place with `guard.submit_translated` / `guard.submit_native_order`, cancel with `guard.cancel_order`, replace with `guard.replace_translated` / `guard.replace_native_order`, poll with `guard.get_order`. Never call the SDK's `place_*`, `cancel_*` or `cancel_and_replace_order` directly.
- **Refuse, don't approximate.** If Public can't express an order term (exits attached to a multi-leg order, a trailing stop, a partial extended-hours session, a routing hint, a 7-leg combo), stop and tell the user. Propose the nearest honest alternative, and change strategy behaviour only with their agreement.
- **Never guess a sign or an open/close.** If the source code doesn't make a spread's credit/debit or a leg's open/close clear, ask the user or derive it from the bot's own logic, and write down how you decided.

## Workflow

### 1. Set up and identify

Install the kit into the bot's environment if `public-bot-migrate --help` doesn't work:

```bash
pip install "public-bot-migrate @ git+https://github.com/mjf1288/public-bot-migrate"
```

Pin the kit to a commit in the new bot's requirements file (`...public-bot-migrate@<commit>`), the one you verified with. An unpinned line can install a version the bot can't import.

Find out which broker and which library surface the bot uses:

```bash
python <this-skill>/scripts/find_broker_calls.py path/to/bot   # imports, hosts, order/cancel/replace/stream call sites
```

Then read **`references/public-target.md`** (always) and the broker's reference (only the one you need):

| Broker | Reference | Notes |
|---|---|---|
| Schwab, TD Ameritrade (`schwab-py`, `tda-api`) | `references/schwab.md` | The kit also has a drop-in shim and `public-bot-migrate scan` for this broker |
| Interactive Brokers | `references/ibkr.md` | Event-driven. Plan the port around callbacks and `conId`s |
| TastyTrade | `references/tastytrade.md` | |
| Alpaca | `references/alpaca.md` | |
| Tradier | `references/tradier.md` | Often raw HTTP form fields, not a library |

Note the library name and version the bot pins (requirements file, lock file, imports). If it's newer than the reference's "Last verified" line, or the bot uses a call the reference doesn't list, check the reference's official doc links for that call before mapping it.

For Schwab bots, also run `public-bot-migrate scan path/to/bot`. Offer the drop-in shim (Path A: two import lines) when the user wants the smallest diff. The rest of this skill describes the native port, which works for every broker.

### 2. Inventory every broker touchpoint

Before editing anything, write an inventory, one row per call site. The script's output is a starting point and it does miss calls: read every module that touches the broker, and trace who calls the bot's own wrappers.

| # | File:line | Source call | What it does here | Public mapping | Risk / decision |
|---|---|---|---|---|---|

Cover: auth and session handling, accounts, positions and balances, quotes, chains and greeks, history, **every order construction**, placement, cancel, replace/modify, order status polling, fills/streams, and any order type or flag Public can't express. For each order site, write the source order's meaning in words ("sell to open 2 SPY 600P, buy to open 2 595P, net credit 1.05, DAY"), because that sentence is what you'll test against.

Also write down, because real bots have all of these:

- **What switches each order site on or off**: feature flags, a pause date, time windows, a size that always works out to 0. A bot whose entries are paused until 2099, or whose spreads never filled, is news to its owner. Say which sites have really been trading. Keep every switch as it is.
- **Faults in the source that change an order**: a credit sent as a debit, combo legs that end up reversed, an emergency close that buys the stock instead of the option. Don't copy the fault and don't fix it silently. Build the order the strategy clearly means, keep that site from going live until the trader confirms it in a setting, and put it first in the report. An order that never filled before may start filling now.
- **Faults that lose money but don't change an order** (profit and loss booked at the last quote, exits that can never trigger, a calendar that has run out): leave them and report them.

Show the user the inventory. If any row needs a strategy decision (unsupported order types, exits becoming bot-managed, SPX remapped to SPXW, a session Public lacks, GTC becoming GTD), get their decision before writing code. A migration that quietly changes how a position exits is a surprise the trader finds out about with real money. If the user can't answer, take the option that trades less, record the question and what you assumed, and go on.

### 3. Port

Write the new bot against `public_api_sdk` plus `ExecutionGuard`, following `references/public-target.md`:

- **Orders: use the intent route.** Each order site builds an `OrderIntent` (absolute leg quantities, explicit `position_effect`, `NET_CREDIT`/`NET_DEBIT` for spreads, unsigned prices), and `build_public_order` turns it into Public's request. Factor each order into a small function that takes plain values and returns the intent, so it can be tested without a network.
- **Replace and cancel** through the guard. Give every replacement a fresh `order_id`, then track the order by `GuardResult.order_id`. It is the original id when Public changes the order in place (the usual case) and the fresh id when the guard cancelled and placed again, so never assume either. Source brokers differ here (IBKR and Tradier modify in place under the same id; Schwab, TastyTrade and Alpaca hand back a new id), so check how the bot follows an order after a modify.
- **Keep watching what is working.** Follow "Keeping a working order safe" in `references/public-target.md` §4 wherever the bot polls, walks a price or manages an exit. A read error, a partial fill or a crash in one job must not leave a live order unattended.
- **Uncertain outcomes**: handle `PlacementUncertainError` (look the order up by id before placing anything new) and `ReplaceIncompleteError` (read the original and the replacement first; if the original is still working, replace it again with a fresh id, and never submit the replacement as a new order). These replace the source broker's retry loops, which are often wrong for Public: a blind retry under a new id can double the position.
- **Reads and streams**: map them to the Public concept, not the source's call shape. Delete auth refresh, token, keep-alive and paper/live host code.
- **Follow fills, even if the source didn't.** Many bots check an order once and then book it as filled. Keep the signals, sizes and prices, but record a position only for what filled, at the average fill price, and clear it only when the close has filled. Report it as a behaviour change.
- **Several files:** port the modules that touch the broker as `<name>_public.py`, import the rest unchanged, and give the port its own entry point.
- **Keep the strategy logic untouched.** Don't refactor signals, sizing or scheduling beyond what the port needs, so the diff is reviewable.
- **Keep the source's own risk limits** by mapping them onto `GuardConfig` (max contracts, symbol list). Never loosen the guard's defaults to make something pass.
- Add a stop switch (for example `MAX_ITERATIONS` or `RUN_ONCE` from the environment) if the bot loops forever, so `verify` can finish. Let the environment shorten long waits too.
- **Start with clean state.** The port must not load the old broker's open positions or paper results, and dry-run and live need separate state files and databases. Otherwise a dry-run position gets a real closing order.

Keep the old file next to the new one (for example `bot_public.py`) unless the user wants an in-place change. That makes the before/after review easy.

### 4. Prove each order keeps its meaning

Write `tests/test_order_equivalence.py`, with one test per order site, using the template in `references/public-target.md` §8. Take the expected Public values from the source code and the broker reference: side and open/close per leg, ratios and order quantity, the **sign** of the net price, order type, time in force and session, and the option symbol. Never copy them from the new code's output. Include at least one credit spread and one closing order if the bot has them. Check every leg's full symbol, not only its side, and break the port on purpose once per order to see a test fail. Run the tests offline.

### 5. Gate: verify

```bash
public-bot-migrate verify path/to/bot_public.py
```

It must print `[PASS]`, with `broker_writes=0` and `preflights>=1` for a bot that places orders. `[NO ORDERS]` is not a pass: the run never reached an order. When a run fails, read https://github.com/mjf1288/public-bot-migrate/blob/main/docs/verify.md. Point the bot's state files at a temporary folder for these runs. A pass only covers the orders the run reached: compare the run's output with your inventory. If an order site didn't run, because of a schedule, a missing strike or a caught exception, make the stop switch run it once, or drive the bot's own functions from a small script and verify that too (template in `references/public-target.md` §9). Exits nearly always need this, because dry-run orders never fill. The error says what to change, and common causes are an unbounded loop, a missing account, a direct SDK write, or launching another Python unguarded. Fix the bot, not the check. Never edit the kit or the guard to get a pass.

If the user has a Public API key and wants a check against live data, offer `public-bot-migrate verify --live-preflight path/to/bot_public.py`. It reads real data and runs real preflights, and order placement is hard-disabled. Run it only with their OK, and with the key already in their environment.

### 6. Report

End with this report, in this order, so the trader can review it quickly:

```markdown
## Migration report: <bot> (<broker> → Public)
**Verify:** `<exact command, with its environment variables>` → [PASS] … (paste the line; name any order site it didn't reach) · **Equivalence tests:** N passed
**Reference used:** references/<broker>.md, last verified <date>; extra docs checked: <links or "none">

### Read this first
(faults in the old bot that change an order, sites that never traded, anything paused or blocked until confirmed)
### Order sites
| # | Source order (in words) | Public order | Test |
### Behaviour changes the trader must accept
(each with why: GTC→GTD with the actual end date, SPX→SPXW, exits now bot-managed, …)
(if the bot ran on a paper account: Public has no paper account. Dry-run is the only safe mode, and PUBLIC_LIVE=1 trades real money.)
### Refused / not migrated
### Questions, and what was assumed
### How to go live
1. Set PUBLIC_API_SECRET_KEY (and PUBLIC_ACCOUNT_ID) in the environment.
2. Test that alerts arrive, if the port relies on them. Move the start command (Procfile, service file) to the new bot, and stop the old one: two copies can answer the same chat command.
3. Run dry-run for a session: `public-bot-migrate run bot_public.py`, and compare its intended orders with the old bot's.
4. Only then: PUBLIC_LIVE=1, with PUBLIC_MAX_CONTRACTS / PUBLIC_SYMBOL_ALLOWLIST set.
```

Don't say the bot is ready for live trading. Say what was verified, and that going live is the trader's call after a dry-run session.

## When the reference and reality disagree

If the bot's code, the installed library, or the broker's current docs contradict a broker reference, trust the primary source, note the difference in the report ("reference says X, docs at <url> say Y as of <date>"), and suggest the user update the reference file. If you can't tell which is right and the difference changes an order, stop and ask.
