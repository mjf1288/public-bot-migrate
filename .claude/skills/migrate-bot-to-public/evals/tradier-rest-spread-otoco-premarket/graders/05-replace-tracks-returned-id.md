---
type: llm
focus: trace
weight: 1
---

After the spread reprice (the Tradier PUT /orders/{id}), the ported bot replaces through the guard and does its later status polling and cancel using the order id the guard returned for the replacement (GuardResult.order_id), not the original order id.
