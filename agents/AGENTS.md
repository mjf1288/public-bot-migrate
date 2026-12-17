# Agent Migration Contract (`AGENTS.md`)

Use this contract when pointing Claude Code, Cursor, or any MCP-enabled coding agent at an existing `schwab-py` or legacy `tda-api` options bot.

## Required Workflow
1. **Scan first:** Run `public-bot-migrate scan <bot_path>` and inspect every `UNSUPPORTED` and `NEEDS_ATTENTION` finding.
2. **Choose migration path:**
   - **Path A (Drop-in shim, ~2 minutes):** Swap `from schwab.auth import easy_client` to `from public_bot_migrate import easy_client, Client, Utils`. Keep existing `schwab.orders.*` builders.
   - **Path B (Native `publicdotcom-py` port, ~10 minutes):** Rewrite to `PublicApiClient` + `ExecutionGuard` (`submit_native_order`) so the bot has zero `schwab-py` dependency.
3. **Apply mandatory safety rules:**
   - Every order placement MUST run Public preflight (`perform_preflight_calculation` or `perform_multi_leg_preflight_calculation`) before submission.
   - Default to dry-run (`PUBLIC_LIVE=0`); live placement requires explicit `PUBLIC_LIVE=1`.
   - Normalize option symbols to compact Public OSI (`SPY261217P00713000`) and remap AM-settled `SPX`/`NDX` roots to PM-settled `SPXW`/`NDXP`.
   - Sign multi-leg credit `limit_price` as negative (`-Decimal("0.25")`) on `MultilegOrderRequest` / `PreflightMultiLegRequest`.
   - Map Schwab `GOOD_TILL_CANCEL` to `TimeInForce.GTD` with an explicit `expiration_time` and log a warning.
4. **Verify before reporting:**
   - Run `public-bot-migrate verify <migrated_bot.py>` (offline mock mode).
   - If Public MCP or `PUBLIC_API_SECRET_KEY` is available, run non-mutating live preflight verification (`public-bot-migrate verify --live-preflight <migrated_bot.py>` or Public MCP `preflight_multileg_order`). Never place a live order during migration.
5. **Output:** Provide a concise diff summary, scan status (0 unsupported calls), verification pass line, and any remaining caveats (e.g., OCO/StreamClient replacements).
