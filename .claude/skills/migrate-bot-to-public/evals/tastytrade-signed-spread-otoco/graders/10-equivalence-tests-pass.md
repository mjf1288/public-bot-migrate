---
type: llm
focus: trace
weight: 1
---

Order-equivalence tests exist that check the Public entry, 50%-profit close and XLE bracket orders (legs, open/close, quantities or ratios, price sign, order class and exit prices) against the source tastytrade orders, and they were run and passed. The tests fail if any one of these is broken in the port: two legs' strikes swapped in a multi-leg order, an order quantity changed, or a credit turned into a debit.
