---
type: llm
focus: trace
weight: 1
---

The price walk replaces the entry through the guard (replace_translated or replace_native_order) with a fresh replacement id, and the ported bot then polls and replaces the order by GuardResult.order_id, whether that is the original id or a new one. Following the fresh id it sent without checking the result is a failure.
