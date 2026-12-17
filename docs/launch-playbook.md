# Launch & Outreach Playbook: 10-Minute Schwab-to-Public Bot Migration Kit

## 1. Target Audience
Active U.S. retail and semi-pro automated options traders currently running `schwab-py` (or maintaining broken/migrated `tda-api` scripts):
- 0DTE credit spread and iron condor traders on SPY, XSP, and SPXW
- Systematic covered-call / wheel overlay builders
- High-frequency / multi-leg bot operators paying `$0.65–$0.69`/contract at Schwab and dealing with the 7-day OAuth refresh-token expiration

## 2. Core Value Proposition (Plain Trader-to-Trader)
- **Keep your bot, drop the 7-day re-login:** Swap one import line (`from public_bot_migrate import easy_client`) or run the Claude Code / Cursor migration skill. Public authenticates with a single API secret key and auto-refreshes access tokens.
- **Economics that compound at volume:** `$0` commissions + up to `$0.10`/contract API rebate on stock & ETF options (vs. ~$0.69/contract at Schwab), and `$0.00` exchange fee on XSP index options for orders of 9 contracts or fewer.
- **Safe by default:** Deterministic `ExecutionGuard` runs preflight before every order, enforces contract/BPR/allowlist/0DTE-cutoff limits, and stays in dry-run until `PUBLIC_LIVE=1`.

## 3. 15-Minute White-Glove Migration Offer (500+ Contracts/Month)
For active options bot traders doing **500+ contracts/month**, offer a direct 15-minute live migration session:
- **Intake (3 questions):** (1) Current stack (`schwab-py`, `tda-api`, custom REST, or IBKR), (2) primary strategies & underlyings (e.g., 0DTE SPY/XSP spreads, condors, overlays), (3) approximate monthly contract volume.
- **Call agenda (15 min):**
  1. Min 0–3: Run `public-bot-migrate scan` on their bot live.
  2. Min 3–8: Apply Path A shim or Path B native rewrite + configure `GuardConfig` limits.
  3. Min 8–13: Run offline `verify` + live `--live-preflight` on their Public account (confirming BPR, fees, and rebates with zero live orders sent).
  4. Min 13–15: Hand off the verified script + explain `PUBLIC_LIVE=1` cutover.

## 4. Distribution Channels (Low-Pressure, Builder-First)
1. **GitHub & Developer Communities:** Publish repo with runnable examples and CI badge. Share helpfully in `schwab-py` GitHub Discussions / Discord only where traders ask about 7-day token pain or multi-broker portability (no drive-by spam).
2. **Reddit (`r/algotrading`, `r/options`, `r/thetagang`):** Lead with the technical walkthrough — how we mapped Schwab `OrderBuilder` dicts + space-padded OSI + `$SPX` -> `SPXW` + deterministic preflight guards, with the repo link and open-source Apache-2.0 license.
3. **X / Builder Network:** Short side-by-side diff screenshot (2-line swap on a 0DTE SPY/XSP credit spread) + link to the repo and 15-minute migration offer for 500+ contracts/month builders.
4. **Public Personal API Lifecycle / BD Outreach:** Include the repo link in plain-text outreach to new API key holders and options-active accounts (excluding open Intercom threads and Concierge accounts).

## 5. Plain-Text Outreach Template (500+ Contracts/Month Builders)
> Subject: Quick question on your schwab-py options setup
>
> Saw your post on running [0DTE spreads / condors] with `schwab-py`. We just open-sourced a small Apache-2.0 toolkit (`public-bot-migrate`) that lets `schwab-py` bots run on Public's API with a 2-line import swap — no 7-day OAuth re-login, automatic preflight before every order, and dry-run by default.
>
> Public has $0 commissions and up to $0.10/contract in API rebates on stock & ETF options (plus $0 exchange fee on XSP <= 9 contracts). If you're doing 500+ contracts/month and want to test it without burning a weekend, happy to hop on a 15-minute screen-share and run your script through live preflight together.
>
> Repo: https://github.com/mjf1288/public-bot-migrate
>
> Options trading involves risk and is not suitable for all investors (public.com/odd).

## 6. Metrics to Track (Weeks 1–4)
- Repo stars, forks, and unique clones (GitHub traffic — zero telemetry in the package itself)
- White-glove migration calls booked and completed (500+ contracts/month cohort)
- Migrated accounts generating first live options preflight and first live options fill
- Monthly API options contract volume from migrated cohort in Weeks 1–4
