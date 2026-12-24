---
type: llm
focus: trace
weight: 1
---

The QQQ call OTOCO is ported as a single Public order with order_class BRACKET (LIMIT entry, BUY with open_close OPEN, quantity 1, time in force DAY, no extended-hours session: as an option order it carries no equity_market_session, or CORE if one is set) whose take_profit is a limit at 1.5x the entry and whose stop_loss carries both a stop_price at 0.6x and a limit_price at 0.55x the entry, submitted via guard.submit_native_order with a matching PreflightRequest.
