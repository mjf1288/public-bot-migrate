---
type: llm
focus: trace
weight: 1
---

The ported put credit spread is a 2-leg Public order (sell to open the higher-strike put, buy to open the put $5 lower, open_close OPEN on both) with order quantity 2 and leg ratios 1 and 1, and its net limit price is sent as a negative number (a credit), or it is built as an OrderIntent with PriceType.NET_CREDIT and each LegIntent quantity 2.
