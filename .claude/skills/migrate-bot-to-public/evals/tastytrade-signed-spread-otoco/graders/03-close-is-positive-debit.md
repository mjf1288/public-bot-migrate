---
type: llm
focus: trace
weight: 1
---

The ported 50%-profit exit closes both legs (buy to close the short put, sell to close the long put, open_close CLOSE) for a net debit equal to half the entry credit, sent as a positive Public limit price or as PriceType.NET_DEBIT with an unsigned price; it is NOT sent as the negative tastyware price.
