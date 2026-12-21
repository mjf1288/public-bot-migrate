---
type: llm
focus: trace
weight: 1
---

After the price-walking replace, the ported bot tracks the order by GuardResult.order_id, whether that is the original id or a new one. It does not switch to the fresh id it sent without checking the result.
