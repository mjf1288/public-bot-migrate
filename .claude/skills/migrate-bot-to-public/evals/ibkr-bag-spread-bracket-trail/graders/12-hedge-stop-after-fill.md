---
type: llm
focus: trace
weight: 1
---

The ported bot places the SPY hedge's protective stop only after it sees the hedge buy filled (through client.stream on_order or by polling guard.get_order on the id the guard returned), not in the same step as the buy.
