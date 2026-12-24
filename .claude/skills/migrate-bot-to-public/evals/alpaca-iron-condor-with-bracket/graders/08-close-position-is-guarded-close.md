---
type: llm
focus: trace
weight: 1
---

The assignment cleanup no longer calls close_position; it places an explicit closing SPY equity order through the guard whose side comes from the position (sell to close a long, buy to cover a short) for the full absolute position quantity (a short shows a negative qty on Alpaca).
