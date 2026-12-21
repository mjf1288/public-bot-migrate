---
type: llm
focus: trace
weight: 1
---

The ported iron condor entry is a 4-leg Public multi-leg order (buy to open the lower put, sell to open the higher put, sell to open the lower call, buy to open the higher call, all open_close OPEN) whose net limit price, on the entry and on every price-walk replacement, is sent as a negative number (a credit) or built as an OrderIntent with PriceType.NET_CREDIT and an unsigned price; it is never sent as a positive (debit) price.
