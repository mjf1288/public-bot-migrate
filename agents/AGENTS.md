# Agent Migration Contract (`AGENTS.md`)

Use this contract when pointing Claude Code, Cursor, or any MCP-enabled coding agent at an existing `schwab-py` or legacy `tda-api` options bot.

## Required Workflow
1. **Scan first:** Run `public-bot-migrate scan <bot_path>` and inspect every `UNSUPPORTED` and `NEEDS_ATTENTION` finding.
2. **Choose migration path:**
   - **Path A (Drop-in shim, ~2 minutes):** Swap `from schwab.auth import easy_client` to `from public_bot_migrate import easy_client, Client, Utils`. Keep existing `schwab.orders.*` builders.
   - **Path B (Native `publicdotcom-py` port, ~10 minutes):** Rewrite to `PublicApiClient` + `ExecutionGuard` so the bot has zero `schwab-py` dependency. Route every write through the guard: `submit_native_order` to place, `cancel_order` to cancel, `replace_native_order` to replace, and poll with `guard.get_order` (dry-run orders do not exist at Public). Never call `client.place_*`, `client.cancel_*` or `client.cancel_and_replace_order` directly. Give every replacement a fresh `order_id`, pass a preflight request built from the same fields as the order (the guard refuses a mismatch in any field it binds: instrument, side, type, quantity, prices, open/close, legs in any order, expiration and session), and keep `GuardConfig.from_env()` rather than hard-coding `live=True` (verify fails a hard-coded `live=True`). Handle `ReplaceIncompleteError` by reading the original order, and the replacement if `replacement_order_id` is set, before retrying: the cancel was sent. Re-sending a replacement under that same `order_id` is safe. Handle `PlacementUncertainError` (a live placement Public may or may not have received) by looking the order up by its `order_id` before placing anything new; both errors import from `public_bot_migrate`.
3. **Apply mandatory safety rules:**
   - Every order placement MUST run Public preflight (`perform_preflight_calculation` or `perform_multi_leg_preflight_calculation`) before submission.
   - Default to dry-run (`PUBLIC_LIVE=0`); live placement requires explicit `PUBLIC_LIVE=1`.
   - Normalize option symbols to compact Public OSI (`SPY261217P00713000`) and remap AM-settled `SPX`/`NDX` roots to PM-settled `SPXW`/`NDXP`.
   - Sign multi-leg credit `limit_price` as negative (`-Decimal("0.25")`) on `MultilegOrderRequest` / `PreflightMultiLegRequest`.
   - Map Schwab `GOOD_TILL_CANCEL` to `TimeInForce.GTD` with an explicit `expiration_time` and log a warning.
4. **Verify before reporting:**
   - Run `public-bot-migrate verify <migrated_bot.py>` (offline mock mode). It must print `[PASS]` with `broker_writes=0`; verify blocks any write and fails the run if the bot attempted one, including from threads, `atexit` handlers, worker processes and processes still running after the script returns. A run that times out always fails (`--timeout`, default 300 s), so a bot that loops forever needs a way to stop for the check, for example a one-shot or max-iterations switch read from an environment variable. Start Python workers with `sys.executable` (or `python` from `PATH`) and multiprocessing as usual: verify guards those whatever their flags or environment. It refuses to start another Python interpreter it can see would run unguarded (for example an absolute path to a different Python with `-I` or a stripped environment), and that fails the run.
   - If Public MCP or `PUBLIC_API_SECRET_KEY` is available, run non-mutating live preflight verification (`public-bot-migrate verify --live-preflight <migrated_bot.py>` or Public MCP `preflight_multileg_order`). Never place a live order during migration.
5. **Output:** Provide a concise diff summary, scan status (0 unsupported calls), verification pass line, and any remaining caveats (e.g., OCO/StreamClient replacements).
