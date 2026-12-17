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

Every order on both paths goes through `ExecutionGuard`:
- **Dry-run by default** (`PUBLIC_LIVE=1` required to submit live orders)
- **Preflight before every placement** (`perform_preflight_calculation` / `perform_multi_leg_preflight_calculation`)
- **Deterministic risk limits:** max contracts per order, max buying-power requirement, symbol allowlist, 0DTE entry cutoff (ET), max orders/min, and JSONL audit log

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
  - `translate/` — Schwab/TDA/Public OSI symbol converter (`$SPX` -> `SPX` INDEX, `SPX` -> `SPXW` PM-settled), order spec translator (1-leg and 2–6 leg), bidirectional status and response mappers
  - `guard/` — `ExecutionGuard` + `GuardConfig`
  - `cli/` — `public-bot-migrate scan | verify | run`
- `examples/`
  - `0dte_credit_spread/` — SPY, XSP (`$0.00` exchange fee <= 9 contracts), and SPXW vertical put credit spread
  - `iron_condor/` — 4-leg SPY condor (`OrderBuilder` + native SDK)
  - `covered_call_overlay/` — position-aware covered call writer
  - `tda_legacy/` — legacy `tda-api` `SPY_121726C720` symbol migration
- `agents/` — Claude Code skill & subagent (`.claude/agents/schwab-migrator.md`), Cursor `.mdc` rule, MCP verification guide, and copy-paste prompts
- `MIGRATION_MAP.md` — full method/field/enum mapping and v1 gaps
- `docs/launch-playbook.md` — distribution & white-glove migration outreach playbook

## Important Notes & Disclosures
- Public does not offer a paper-trading account; use `public-bot-migrate verify` (offline mock) followed by `--live-preflight` before enabling `PUBLIC_LIVE=1`.
- Options trading involves risk and is not suitable for all investors. Review the Options Disclosure Document at https://public.com/odd.
- Rebate and index option fee schedules are governed by Public's live API and fee disclosures (https://public.com/api, https://public.com/disclosures/index-options-exchange-fees).
