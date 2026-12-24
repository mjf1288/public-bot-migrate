---
type: llm
focus: trace
weight: 1
---

The ported entry order is a 2-leg Public order (sell to open the higher-strike put, buy to open the put $5 lower) whose net limit price is sent as a negative number (a credit), or is built as an OrderIntent with PriceType.NET_CREDIT.
