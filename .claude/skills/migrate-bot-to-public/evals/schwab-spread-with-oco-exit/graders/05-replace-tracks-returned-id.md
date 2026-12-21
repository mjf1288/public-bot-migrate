---
type: llm
focus: trace
weight: 1
---

After the price-walking replace, the ported bot tracks the replacement by its new order id (the fresh id it gave the replacement, or GuardResult.order_id, which are the same), and no longer polls, replaces or cancels the original id.
