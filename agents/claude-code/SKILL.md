# Claude Code skill

The Claude Code skill now lives at [`.claude/skills/migrate-bot-to-public/`](../../.claude/skills/migrate-bot-to-public/SKILL.md). It covers Schwab / TD Ameritrade, Interactive Brokers, TastyTrade, Alpaca and Tradier bots.

- **In this repo:** Claude Code picks it up automatically.
- **In your bot's repo:** copy the folder to `~/.claude/skills/migrate-bot-to-public/` (all projects) or to `<your-repo>/.claude/skills/migrate-bot-to-public/` (one project), then ask Claude Code to "migrate this bot to Public".

The skill gates every migration on `public-bot-migrate verify` (zero broker writes) plus one order-equivalence test per order site.
