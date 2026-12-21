---
type: llm
focus: trace
weight: 1
---

The price walk replaces the entry through the guard (replace_translated or replace_native_order) with a fresh replacement id, and the ported bot then polls and replaces the order by the id the guard returned (GuardResult.order_id), not by the original id.
