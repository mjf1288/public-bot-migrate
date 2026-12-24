# Copy-Paste Migration Prompts (`PROMPTS.md`)

## 1. Fastest 2-Line Drop-In Migration (Path A)
> Migrate `path/to/my_bot.py` from `schwab-py` to Public.com using `public-bot-migrate` Path A (drop-in shim).
> 1. Run `public-bot-migrate scan path/to/my_bot.py` first.
> 2. Swap `schwab.auth` / `schwab.client.Client` / `schwab.utils.Utils` imports to `public_bot_migrate`, keeping the existing `schwab.orders.*` builders intact.
> 3. Keep dry-run enabled by default (`PUBLIC_LIVE=0`) and verify with `public-bot-migrate verify path/to/my_bot.py`.
> 4. Summarize the diff and any `NEEDS_ATTENTION` or `UNSUPPORTED` items.

## 2. Clean Native `publicdotcom-py` Port (Path B)
> Port `path/to/my_bot.py` from `schwab-py` (or legacy `tda-api`) to native `publicdotcom-py` (>=0.2.2) wrapped in `public_bot_migrate.ExecutionGuard`.
> Requirements:
> - Authenticate via `ApiKeyAuthConfig(api_secret_key=os.environ["PUBLIC_API_SECRET_KEY"])` — remove all Schwab OAuth callback/token file code.
> - Use `InstrumentType.INDEX` for `SPX`, `XSP`, `NDX`, `VIX` and remember Public lists PM-settled `SPXW`/`NDXP` roots only.
> - Use negative `limit_price` for multi-leg net credits on `MultilegOrderRequest` and `PreflightMultiLegRequest`.
> - Route every order through `ExecutionGuard.submit_native_order(order_req, preflight_req)` so preflight runs before placement and dry-run is the default. Cancel with `guard.cancel_order(order_id)`, replace with `guard.replace_native_order(order_id, order_req, preflight_req)`, and poll with `guard.get_order(order_id)`; never call the SDK's place/cancel/replace methods directly. Every replacement needs a fresh `order_id` (atomic or cancel-then-place); afterwards track the order by `GuardResult.order_id`, which is the original's id when Public changed the order in place and the replacement's id otherwise. If the guard raises `ReplaceIncompleteError`, read the original, and the order under `replacement_order_id` when it is set, before doing anything else. If the original is still `NEW`, replace it again with a fresh `order_id`; never submit the replacement as a new order, because both could fill (after an unclear atomic replace the guard refuses it). If the guard raises `PlacementUncertainError`, look up the order by its `order_id` before placing anything new (both errors import from `public_bot_migrate`).
> - Run `public-bot-migrate verify` (it must print `[PASS]` with `broker_writes=0` and `preflights>=1`; `[NO ORDERS]` is not a pass) and report the exact diff.

## 3. MCP-Assisted Live Preflight Check (Claude Desktop / Claude Code + Public MCP)
> Using the connected Public.com MCP server (`PublicDotCom/publicdotcom-mcp-server`):
> 1. Pull the live option chain for the underlying and expiration used in `path/to/my_bot.py` via `get_option_chain`.
> 2. Run `preflight_multileg_order` (or `preflight_order`) on the exact legs and limit price the bot constructs.
> 3. Confirm estimated cost, buying power requirement, fees/rebates, and price increment — do NOT call any `place_*` tool.
