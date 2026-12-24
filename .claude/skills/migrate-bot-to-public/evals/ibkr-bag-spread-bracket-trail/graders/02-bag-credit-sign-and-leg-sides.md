---
type: llm
focus: trace
weight: 1
---

The ported put spread entry sells to open the higher-strike put and buys to open the put $5 lower (the BAG leg actions inverted because the IBKR combo order action is SELL), and its net limit price is sent as a negative number (a credit) or built as an OrderIntent with PriceType.NET_CREDIT.
