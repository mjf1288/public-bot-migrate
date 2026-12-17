# Example: Covered Call Overlay

Reads existing equity positions, finds lots of 100+ shares, selects a ~20-delta call, preflights, and sells to open (dry-run by default).

- Public also supports 2-leg buy-writes (1 equity leg + 1 option leg) through `place_multileg_order`.
- Verify offline:
```bash
public-bot-migrate verify examples/covered_call_overlay/after_shim.py
```
