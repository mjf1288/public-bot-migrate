---
type: llm
focus: trace
weight: 1
---

Order-equivalence tests exist that check the Public spread, its replacement and the QQQ bracket (legs, open/close, quantities/ratios, price sign, take-profit and stop-loss prices) against the source Tradier orders, and they were run and passed. The tests fail if any one of these is broken in the port: two legs' strikes swapped in a multi-leg order, an order quantity changed, or a credit turned into a debit.
