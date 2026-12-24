---
name: public-bot-migrate
description: Migrate schwab-py and legacy tda-api Python options bots to the Public.com API with deterministic preflight checks and dry-run verification.
---

# Public.com Bot Migration Skill (Claude Code)

When the user points you at a `schwab-py` or `tda-api` options bot:

1. **Scan:** Run `public-bot-migrate scan <target>`.
   - If `UNSUPPORTED` calls exist (e.g., `StreamClient`, `one_cancels_other`, `first_triggers_second`), explain the exact Public equivalent before editing:
     - `StreamClient` -> `client.stream` / `client.price_stream`
     - Equity `OCO`/`TRIGGER` -> `OrderClass.BRACKET` / `OrderClass.OTO`
     - Options exits -> place entry order + monitor fills via `client.stream`
2. **Migrate:**
   - Default to **Path A** (drop-in shim via `from public_bot_migrate import Client, Utils, easy_client`) when the user wants the smallest diff in <10 minutes.
   - Use **Path B** (native `publicdotcom-py` + `ExecutionGuard`) when the user wants to remove `schwab-py` completely or is migrating from dead `tda-api`.
3. **Hard invariants (never violate):**
   - Never place a live order during migration or testing.
   - Always preflight before placing (`ExecutionGuard` enforces this automatically).
   - Keep `PUBLIC_LIVE=0` (dry-run) as default.
   - Compact OSI format (`SPY261217P00713000`), PM-settled `SPXW`/`NDXP` roots, negative `limit_price` for multi-leg credits, `GTC` -> `GTD`.
4. **Verify:**
   - Run `public-bot-migrate verify <migrated_file>`.
   - Confirm `[PASS]`, `broker_writes=0` and `preflights>=1`. `[NO ORDERS]` is not a pass.
   - Path B: confirm cancels, replacements and order polling go through the guard (`guard.cancel_order`, `guard.replace_native_order`, `guard.get_order`), each replacement has a new `order_id`, `ReplaceIncompleteError` is handled by reading the original order before retrying, and `PlacementUncertainError` by looking the order up by its `order_id` before placing anything new.
5. **Report:** Output a tight diff summary, scan counts, and exact commands to run live when the trader is ready (`PUBLIC_LIVE=1`).
