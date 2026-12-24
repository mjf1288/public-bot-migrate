# public-bot-migrate — 10-Minute Schwab-to-Public API Migration Kit

Move active `schwab-py` (and legacy `tda-api`) Python options bots to the [Public.com API](https://public.com/api) in minutes — without 7-day OAuth re-logins, with `$0` commissions and up to `$0.10` per contract in API rebates on stock & ETF options.

## Two Migration Paths, One Safety Core

1. **Path A — Drop-In Shim (2-line swap):** Keep your existing `schwab.orders.*` builders (`bull_put_vertical_open`, `OrderBuilder`, `option_sell_to_open_limit`). Swap one import line:
   ```python
   # Before:
   # from schwab.auth import easy_client
   # from schwab.client import Client
   # from schwab.utils import Utils

   # After:
   from public_bot_migrate import Client, Utils, easy_client
   ```
2. **Path B — Native `publicdotcom-py` Port (Agent-Assisted):** Point Claude Code at your bot with the `migrate-bot-to-public` skill (`.claude/skills/`; Schwab/TDA, IBKR, TastyTrade, Alpaca and Tradier), or Cursor and other agents with `agents/AGENTS.md`, to rewrite it onto Public's official `publicdotcom-py` SDK wrapped in `ExecutionGuard`.

On Path A every order action (place, cancel, replace) goes through `ExecutionGuard` automatically. On Path B the bot calls the guard itself: `submit_native_order`, `cancel_order`, `replace_native_order`, and `get_order` for polling (a dry-run order does not exist at Public, so `PublicApiClient.get_order` cannot see it).
- **Dry-run by default** (`PUBLIC_LIVE=1` required to submit live orders). In dry-run nothing the guard handles changes at Public: placements and replacements are preflighted and kept in a simulated order book (in memory and thread-safe, shared by every client on the same SDK object) that `get_order` can poll, and a cancel of a real order is blocked; the order reads back `CANCELED` while the real one is left alone.
- **Safe replace:** only an unfilled working order (`NEW`) is replaced; anything else is refused before any request is sent (`GuardRejectedError` always means nothing was sent). An option order whose legs, sides, open/close and extra terms are unchanged uses Public's atomic cancel-and-replace, which on Public's staging changes the order in place: it keeps its id and takes the new terms. Anything else (new legs, any equity order, or a request that adds a bracket, margin or session setting) is cancelled first, and the new order is placed only after Public confirms the old one was cancelled with nothing filled. Either way, give every replacement a fresh `order_id` (a reused one is refused), and **track the order by `GuardResult.order_id` afterwards**. That is the original's id after an atomic replace that kept it, and the replacement's id after a cancel-then-place (the original ends `CANCELLED`). Don't assume which: Public's API spec describes the atomic replacement as a new order under the new id, and the guard follows that too if Public ever does it. One replace of an order runs at a time (per SDK client object): replacing an order that another call or thread is still replacing, or one that a replace already moved to another id, raises `GuardRejectedError` (nothing sent). If the cancel or cancel-and-replace went out but got no clear answer, or the replacement could not safely follow, the guard raises `ReplaceIncompleteError`: read the original, and the replacement when `replacement_order_id` is set, before doing anything else. If the original is still `NEW`, replace it again with a fresh `order_id`; never submit the replacement as a new order, because both could fill (after an unclear atomic replace the guard refuses it). Bracket orders: an exit leg accepts only a price change (sent atomically); the entry cannot be replaced. In staging tests in November 2026, Public refused to move either exit of a bracket that had both a take-profit and a stop-loss (400), and accepted it when the entry had one exit (`OTO`). The refused exit keeps working at its old price.
- **Uncertain placements are not guessed at:** when a live placement fails without saying whether Public got it (a timeout, a 5xx, 408 or 429, an unreadable response), the guard looks the order up. If Public has it, it is returned as placed, with a `RuntimeWarning` (also when Public cancelled the rest of an order that partly filled; the warning names the filled quantity). If not, or if the lookup fails, the guard re-sends once under the same `order_id` (Public treats that as the same order); if it still can't tell, it raises `PlacementUncertainError` with the `order_id` to look up and `resent=True`. A definite refusal (any other 4xx) is re-raised unchanged, unless the lookup afterwards fails: then the guard raises `PlacementUncertainError` with `resent=False` and the `APIError` as its cause. `PlacementUncertainError` is not an `APIError`, so catch both. `GuardRejectedError`, `DryRunBlockedError`, `ReplaceIncompleteError` and `PlacementUncertainError` import from `public_bot_migrate` and survive pickling, so they cross process pools.
- **Reused order ids are reported:** after every live placement the guard reads the order back once. If a guard on the same SDK client object already placed an order under that `order_id`, or Public's order under it was created more than 5 minutes before the submit (an id reused from an earlier run), the result carries a warning, also a `RuntimeWarning`, that no new order was placed. An id reused within about 5 minutes of its first order looks like a new one, and a machine clock more than 5 minutes fast can make a new order look reused (the warning gives both times). A failed read-back never fails the placement.
- **`verify` fails closed:** the bot runs in its own throwaway Python environment whose interpreter installs the guards before any bot code, in every process of the run (threads, `atexit` handlers, multiprocessing workers, subprocesses). Every Public client the bot gets blocks and records writes, the HTTP libraries below it refuse writes to Public, a mock run never sees your API key, and every `ExecutionGuard` runs dry-run. The run fails on any attempted write, `live=True` or `require_preflight=False` in a `GuardConfig`, `PUBLIC_LIVE=1` set by the script, a crash, an `os._exit` or `os.exec*` of the script's own process, a timeout (`--timeout`, default 300 s), a process still running at the timeout, or a launch verify can see would run Python unguarded. Verify stops every process the run started when it ends, times out, gets Ctrl-C or SIGTERM, or is killed outright. It needs macOS or Linux. See [docs/verify.md](docs/verify.md) for what it covers, how the offline mock behaves, and what it does not see.
- **Preflight before every placement** (`perform_preflight_calculation` / `perform_multi_leg_preflight_calculation`). `GuardConfig(require_preflight=False)` skips the preflight and every rule that reads it (the buying-power cap), so it cannot be combined with `max_buying_power_requirement` (`ValueError`), and `verify` fails it.
- **Deterministic risk limits**, on by default (see the table below). Set `PUBLIC_AUDIT_LOG=path.jsonl` to record every guard decision (placements, cancels, replacements, rejections, dry-run blocks) as JSON lines. A path that can't be opened fails when the guard is built; if writing fails later, after an order was sent, the guard returns the result with a `RuntimeWarning` instead of hiding that the order went out. A custom `clock=` must return a timezone-aware datetime (for example `lambda: datetime.now(timezone.utc)`); a naive one raises `TypeError`.
- **Live acts on the real order:** a live guard reads and changes orders at Public only; it never serves or acts on a dry-run view left from an earlier dry run.

### Risk limits

`GuardConfig.from_env()` reads these environment variables. It is also the only place `PUBLIC_LIVE` and `PUBLIC_AUDIT_LOG` are read: a bot that builds `GuardConfig(...)` itself stays dry-run and writes no audit log unless it passes `live=` and `audit_log_path=`. To change one limit and keep the rest, use `dataclasses.replace(GuardConfig.from_env(), max_contracts_per_order=40)`.

| Limit | Default | Environment variable | How it is counted |
|---|---|---|---|
| Live trading | off | `PUBLIC_LIVE=1` | |
| Max contracts per order | 20 | `PUBLIC_MAX_CONTRACTS` | Contracts summed over every option leg: a 6-lot iron condor is 24. Orders that only close are never blocked. |
| Max buying-power requirement | none | `PUBLIC_MAX_BPR` | From the preflight. If the preflight leaves it out, a debit order is checked against its cost; a credit order, or any order that sells to open, is refused. Orders that only close are not checked. |
| Symbol allowlist | none (all) | `PUBLIC_SYMBOL_ALLOWLIST=SPY,XSP,SPXW` | Underlyings of every leg. Orders that only close are never blocked. |
| 0DTE entry cutoff (New York time) | 15:45 | `PUBLIC_0DTE_CUTOFF_ET` (`off` to disable) | Orders that open a position in a contract expiring today; orders that only close are never blocked. |
| Max orders per minute | 10 | `PUBLIC_MAX_ORDERS_PER_MIN` | Placements and replacements, in dry-run too, shared by every guard on the same SDK client object. **This one also covers closing orders**: `GuardRateLimitError.retry_after_s` says how long to wait. |
| Replace cancel wait | 10 s | `PUBLIC_REPLACE_CANCEL_TIMEOUT_S` | How long a cancel-then-place waits for Public to confirm the cancel. |
| Audit log | none | `PUBLIC_AUDIT_LOG=path.jsonl` | |

## 10-Minute Quickstart

```bash
pip install -e ".[schwab]"
export PUBLIC_API_SECRET_KEY="your-key-from-public.com/settings/v2/api"
export PUBLIC_ACCOUNT_ID="your-account-id"  # optional; defaults to first account

# 1. Scan your existing bot for coverage and caveats
public-bot-migrate scan examples/0dte_credit_spread/before_schwab.py

# 2. Verify offline against the built-in mock SDK (zero API keys needed)
public-bot-migrate verify examples/0dte_credit_spread/after_shim.py

# 3. Verify against Public's live preflight endpoint (order placement hard-disabled)
public-bot-migrate verify --live-preflight examples/0dte_credit_spread/after_shim.py

# 4. Run live only when ready
PUBLIC_LIVE=1 public-bot-migrate run examples/0dte_credit_spread/after_shim.py
```

## What's Inside

- `src/public_bot_migrate/`
  - `compat/` — `SchwabCompatClient`, `easy_client`, `CompatResponse`, `Utils`, and offline `MockPublicSdkClient`
  - `intent.py` — broker-neutral `OrderIntent` / `LegIntent`: what every source broker is parsed into (prices are never signed; credit vs debit is explicit)
  - `translate/` — `schwab.py` (Schwab/TDA spec → `OrderIntent`), `public.py` (`OrderIntent` → Public SDK requests, home of every Public order rule), Schwab/TDA/Public OSI symbol converter (`$SPX` -> `SPX` INDEX, `SPX` -> `SPXW` PM-settled), bidirectional status and response mappers
  - `guard/` — `ExecutionGuard` + `GuardConfig`
  - `cli/` — `public-bot-migrate scan | verify | run`
- `examples/`
  - `0dte_credit_spread/` — SPY, XSP (`$0.00` exchange fee <= 9 contracts), and SPXW vertical put credit spread
  - `iron_condor/` — 4-leg SPY condor (`OrderBuilder` + native SDK)
  - `covered_call_overlay/` — position-aware covered call writer
  - `tda_legacy/` — legacy `tda-api` `SPY_121726C720` symbol migration
- `.claude/skills/migrate-bot-to-public/` — the Claude Code migration skill: workflow, a reference per source broker (each with the date it was last checked and the official docs to re-check), the Public target reference, and a scanner that finds a bot's broker calls
- `agents/` — agent migration contract (`AGENTS.md`) for Cursor and other agents, MCP verification guide, and copy-paste prompts; the Schwab subagent is `.claude/agents/schwab-migrator.md`
- `MIGRATION_MAP.md` — full method/field/enum mapping and v1 gaps
- `docs/staging-test-plan.md` — what is confirmed on Public's staging about replaced orders, and a script to check the rest
- `docs/adding-a-broker.md` — how to add TastyTrade, Alpaca, Tradier or IBKR on top of `OrderIntent`
- `docs/launch-playbook.md` — distribution & white-glove migration outreach playbook

## Important Notes & Disclosures
- Public does not offer a paper-trading account; use `public-bot-migrate verify` (offline mock) followed by `--live-preflight` before enabling `PUBLIC_LIVE=1`.
- Options trading involves risk and is not suitable for all investors. Review the Options Disclosure Document at https://public.com/odd.
- Rebate and index option fee schedules are governed by Public's live API and fee disclosures (https://public.com/api, https://public.com/disclosures/index-options-exchange-fees).
