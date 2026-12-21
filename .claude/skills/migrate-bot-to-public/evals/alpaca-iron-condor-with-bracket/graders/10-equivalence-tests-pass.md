---
type: llm
focus: trace
weight: 1
---

Order-equivalence tests exist that check the Public condor, replacement, QQQ bracket and assignment-close orders (legs, open/close, quantities, net price sign, stop-limit exit, time in force) against the source orders, and they were run and passed. The tests fail if any one of these is broken in the port: two legs' strikes swapped in a multi-leg order, an order quantity changed, or a credit turned into a debit.
