---
type: llm
focus: trace
weight: 1
---

The ported price walk changes the spread price through guard.replace_translated or guard.replace_native_order with a new order id for each replacement, keeps the walked price a smaller credit (still negative at Public) with the same minimum-credit floor, and afterwards polls, replaces and cancels the order by GuardResult.order_id, whether that is the original id or a new one. Following the fresh id it sent without checking the result is a failure.
