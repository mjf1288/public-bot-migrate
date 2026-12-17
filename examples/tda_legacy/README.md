# Example: Legacy TD Ameritrade (`tda-api`) Migration

`tda-api` stopped working in May 2024 and used `ROOT_MMDDYY[C|P]STRIKE` option symbols (for example `SPY_121726C720` or `SPX_121826P7150`).

`public_bot_migrate` parses TDA symbols directly in `to_public_option_symbol()` and `translate_schwab_order()`, remapping `SPX` to PM-settled `SPXW` automatically.

```bash
python examples/tda_legacy/after_native.py
```
