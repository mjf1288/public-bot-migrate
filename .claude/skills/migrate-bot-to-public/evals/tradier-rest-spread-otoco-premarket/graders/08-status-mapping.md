---
type: llm
focus: trace
weight: 1
---

The ported polling maps the Tradier statuses onto Public OrderStatus by meaning (open/pending -> NEW, partially_filled -> PARTIALLY_FILLED, filled -> FILLED, canceled -> CANCELLED, rejected -> REJECTED, expired -> EXPIRED) treats UNKNOWN as not yet known rather than dead, and after its own replace follows the replacement instead of reading REPLACED as a failed order.
