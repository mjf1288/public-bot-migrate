# Example: 4-Leg SPY Iron Condor

Shows how a custom 4-leg `schwab-py` `OrderBuilder` condor migrates to Public's native 2–6 leg multi-leg order endpoint.

- In `after_shim.py`, the existing `OrderBuilder` runs unchanged; `public_bot_migrate` computes the spread quantity via GCD, normalizes OSI symbols, signs `NET_CREDIT` negative for Public, runs multi-leg preflight, and stays in dry-run unless `PUBLIC_LIVE=1`.
- In `after_native.py`, the same 4-leg condor uses `publicdotcom-py` directly with `ExecutionGuard`.

```bash
public-bot-migrate verify examples/iron_condor/after_shim.py
```
