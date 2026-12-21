---
type: llm
focus: trace
weight: 1
---

The XLE OTOCO is ported to a single Public OrderRequest with order_class BRACKET (via guard.submit_native_order): equity XLE, BUY, quantity 100, LIMIT entry at a positive price, CORE session, take_profit limit_price about 4% above the entry and stop_loss stop_price about 2% below it, both positive. Because Public's exits inherit the entry's time in force, the entry is either GTD with a bot-side cancel at the close if unfilled, or DAY with the user told that the exits end that day.
