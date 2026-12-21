---
type: llm
focus: trace
weight: 1
---

Each price-walking replace of the condor goes through the guard with a new replacement order (a fresh order id, e.g. from a new build_public_order call or uuid4), and after each replace the ported bot polls, replaces again and finally cancels by GuardResult.order_id, whether that is the original id or a new one. Following the fresh id it sent without checking the result is a failure.
