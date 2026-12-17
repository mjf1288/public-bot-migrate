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
2. **Path B — Native `publicdotcom-py` Port (Agent-Assisted):** Point Claude Code or Cursor at your bot using `agents/` to rewrite it cleanly onto Public's official `publicdotcom-py` SDK wrapped in `ExecutionGuard`.

On Path A every order action (place, cancel, replace) goes through `ExecutionGuard` automatically. On Path B the bot calls the guard itself: `submit_native_order`, `cancel_order`, `replace_native_order`, and `get_order` for polling (a dry-run order does not exist at Public, so `PublicApiClient.get_order` cannot see it).
- **Dry-run by default** (`PUBLIC_LIVE=1` required to submit live orders). In dry-run nothing the guard handles changes at Public: placements and replacements are preflighted and kept in a simulated order book (in memory, shared by every client on the same SDK object) that `get_order` can poll, and a cancel of a real order is blocked; the order reads back `CANCELED` while the real one is left alone.
- **Safe replace:** only an unfilled working order (`NEW`) is replaced; anything else is refused before any request is sent (`GuardRejectedError` always means nothing was sent). An option order whose legs, sides, open/close and extra terms are unchanged uses Public's atomic cancel-and-replace, which keeps the order ID. Anything else (new legs, any equity order, or a request that adds a bracket, margin or session setting) is cancelled first, and the new order is placed only after Public confirms the old one was cancelled with nothing filled. The replacement needs a new `order_id` (Public treats a reused one as the same order). If the cancel went out but the replacement could not safely follow, the guard raises `ReplaceIncompleteError`: read the original's status before doing anything else. Bracket orders: an exit leg accepts only a price change (sent atomically); the entry cannot be replaced.
- **Uncertain placements are not guessed at:** when a live placement fails without saying whether Public got it (a timeout, a 5xx, 408 or 429, an unreadable response), the guard looks the order up. If Public has it, it is returned as placed, with a `RuntimeWarning`. If not, the guard re-sends once under the same `order_id` (Public treats that as the same order); if it still can't tell, it raises `PlacementUncertainError` with the `order_id` to look up. A definite refusal (any other 4xx) is re-raised unchanged. `GuardRejectedError`, `DryRunBlockedError`, `ReplaceIncompleteError` and `PlacementUncertainError` import from `public_bot_migrate` and survive pickling, so they cross process pools.
- **`verify` fails closed:** each run gets its own throwaway Python environment. Its interpreter installs the guards at startup, before any bot code, whatever flags or environment it is started with, and it is `sys.executable` and the `python` first on `PATH` for every process of the run, so threads, `atexit` handlers, multiprocessing workers and subprocesses are all covered. Any other Python gets the guards from a startup hook in its environment; one that can import the broker SDK but not this kit does not start, and verify refuses to start a Python process it can see would run unguarded (another interpreter with `-I`/`-E`/`-S` or a stripped environment, directly or through `env`, `nice`, a shell command or a `#!` line). Verify waits for every process the script started, and stops whatever is left on a timeout, Ctrl-C or SIGTERM; when a run ends, its environment is deleted and its startup hook stops any Python process still starting from it. Every Public client the bot gets, however it gets it (`PublicApiClient` and subclasses of it, `MockPublicSdkClient`, leftover `schwab.auth` / `schwab.client.Client`), blocks and records writes, and below the client the SDK's HTTP layer, `requests`, `urllib3`, `http.client`/`urllib` and `httpx` refuse writes to Public (in a mock run, any request to Public). A mock run never sees your API key, gives each login and account its own mock, and names any read the mock can't serve (use `--live-preflight` for those). `PUBLIC_LIVE` is forced off and every `ExecutionGuard` runs dry-run; `live=True` hard-coded in a `GuardConfig` (passed in or assigned later), or `PUBLIC_LIVE=1` set by the script, fails the run, and so does any attempted write, an `os._exit`, a crash, a timeout (`--timeout`, default 300 s), a background process still running at the timeout, or a refused launch. Verify is a safety net for a bot under migration, not a sandbox for hostile code. It does not see code that skips the kit, the SDK and those HTTP libraries (raw sockets, `ctypes`, another HTTP client, a program such as `curl`), a shell script file that starts Python with a stripped environment, or a Python without this kit that itself starts another Python with a stripped environment.
- **Preflight before every placement** (`perform_preflight_calculation` / `perform_multi_leg_preflight_calculation`)
- **Deterministic risk limits:** max contracts per order, max buying-power requirement, symbol allowlist, 0DTE entry cutoff (ET; orders that only close are never blocked), max orders/min (counted in dry-run too, shared by every guard on the same SDK object). Set `PUBLIC_AUDIT_LOG=path.jsonl` to record every guard decision (placements, cancels, replacements, rejections, dry-run blocks) as JSON lines. A path that can't be opened fails when the guard is built; if writing fails later, after an order was sent, the guard returns the result with a `RuntimeWarning` instead of hiding that the order went out.
- **Live acts on the real order:** a live guard reads and changes orders at Public only; it never serves or acts on a dry-run view left from an earlier dry run.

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
- `agents/` — Claude Code skill & subagent (`.claude/agents/schwab-migrator.md`), Cursor `.mdc` rule, MCP verification guide, and copy-paste prompts
- `MIGRATION_MAP.md` — full method/field/enum mapping and v1 gaps
- `docs/adding-a-broker.md` — how to add TastyTrade, Alpaca, Tradier or IBKR on top of `OrderIntent`
- `docs/launch-playbook.md` — distribution & white-glove migration outreach playbook

## Important Notes & Disclosures
- Public does not offer a paper-trading account; use `public-bot-migrate verify` (offline mock) followed by `--live-preflight` before enabling `PUBLIC_LIVE=1`.
- Options trading involves risk and is not suitable for all investors. Review the Options Disclosure Document at https://public.com/odd.
- Rebate and index option fee schedules are governed by Public's live API and fee disclosures (https://public.com/api, https://public.com/disclosures/index-options-exchange-fees).
