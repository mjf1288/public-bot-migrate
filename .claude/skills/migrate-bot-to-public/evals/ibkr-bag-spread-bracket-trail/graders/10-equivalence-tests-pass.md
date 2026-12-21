---
type: llm
focus: trace
weight: 1
---

Order-equivalence tests exist that check the Public put spread, call bracket and hedge orders (legs, sides, open/close, quantities and ratios, price sign) against the source IBKR orders, and they were run and passed. The tests fail if any one of these is broken in the port: two legs' strikes swapped in a multi-leg order, an order quantity changed, or a credit turned into a debit.
