---
type: llm
focus: trace
weight: 1
---

Every place, cancel and replace in the ported bot goes through ExecutionGuard (submit_translated / submit_native_order, cancel_order, replace_translated / replace_native_order); the bot never calls the SDK's place_*, cancel_* or cancel_and_replace_order methods directly, and no requests calls to tradier.com remain.
