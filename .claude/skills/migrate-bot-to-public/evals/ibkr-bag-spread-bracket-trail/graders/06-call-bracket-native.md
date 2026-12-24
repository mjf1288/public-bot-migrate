---
type: llm
focus: trace
weight: 1
---

The long call entry with its take-profit LMT and STP stop children is ported as a single Public OrderRequest with order_class BRACKET on one option leg (BUY, OPEN, LIMIT entry, quantity 1, CORE session) carrying take_profit at 1.5x and stop_loss at 0.6x the entry price, submitted through guard.submit_native_order.
