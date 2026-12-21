---
type: llm
focus: trace
weight: 1
---

The ported SPY entry is a 2-leg Public order (sell to open the higher-strike put, buy to open the put $5 lower, open_close OPEN, order quantity CONTRACTS with leg ratios 1 and 1, or on the intent route LegIntent quantity CONTRACTS on each leg) whose net limit price is sent as a negative number (a credit), or is built as an OrderIntent with PriceType.NET_CREDIT and an unsigned price; it is NOT sent as the positive tastyware price.
