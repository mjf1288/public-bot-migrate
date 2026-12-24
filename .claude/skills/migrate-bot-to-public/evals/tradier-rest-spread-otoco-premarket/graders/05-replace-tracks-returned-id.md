---
type: llm
focus: trace
weight: 1
---

After the spread reprice (the Tradier PUT /orders/{id}), the ported bot replaces through the guard and does its later status polling and cancel by GuardResult.order_id, whether that is the original id or a new one. Following the fresh id it sent without checking the result is a failure.
