# Using Public's Official MCP Server During Migration

You do not need a separate MCP server for `public-bot-migrate`. Pair this kit with Public's official MCP server ([PublicDotCom/publicdotcom-mcp-server](https://github.com/PublicDotCom/publicdotcom-mcp-server)) to validate option chains, Greeks, and live multi-leg preflight numbers directly from Claude Desktop, Claude Code, or Cursor.

## Recommended Read-Only Verification Tools
- `check_setup` — confirm API key and account access
- `get_option_expirations` / `get_option_chain` — verify live OSI symbols (including `SPXW` / `XSP` index roots)
- `get_strategy_quote` — check combined bid/ask for a 2–6 leg spread
- `preflight_order` / `preflight_multileg_order` / `preflight_put_credit_spread` — confirm exact buying power requirement, commissions, index fees, and estimated options rebate without submitting an order

Every order tool in Public's MCP server preflights before submission and refuses orders that fail preflight or configured limits. During migration, restrict the agent to `get_*` and `preflight_*` tools only.
