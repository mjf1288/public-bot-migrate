# Adding a source broker

Every broker plugs into the same pipeline:

```
native order object  ──parse_<broker>_order──▶  OrderIntent  ──build_public_order──▶  TranslatedOrder  ──ExecutionGuard──▶  Public
```

- `src/public_bot_migrate/intent.py` defines `OrderIntent` / `LegIntent`, the only shape the rest of the kit understands.
- `src/public_bot_migrate/translate/public.py` holds every Public.com order rule: LIMIT-only multi-leg, 2–6 legs, at most one equity leg, signed multi-leg prices, GTC→GTD at the New York close, expiries no more than 90 days ahead, and SPX/NDX→SPXW/NDXP. A new broker gets all of this without writing any of it.
- `src/public_bot_migrate/guard/` (dry-run, preflight, risk limits, audit, simulated order book) does not know which broker an order came from.

So a new broker is a parser, plus a drop-in shim if one is realistic, plus tests and examples. `translate/schwab.py` is the reference implementation.

## 1. Write the parser: `translate/<broker>.py`

```python
from public_bot_migrate.intent import AssetKind, LegIntent, OrderIntent, PositionEffect, PriceType, Side

def parse_<broker>_order(native: Any) -> OrderIntent:
    ...
    return OrderIntent(legs=..., price_type=..., limit_price=..., source="<broker>")
```

Rules:

1. **Never pass a signed price through.** `limit_price` and `stop_price` must be non-negative (the intent refuses anything else). Work out from the broker's own convention whether a spread collects or pays premium, and say so with `PriceType.NET_CREDIT` or `PriceType.NET_DEBIT`. Brokers disagree on what a positive spread price means. Getting the sign wrong turns a credit spread into an order that pays to open it, and it can fill immediately at a terrible price.
2. **If the native order doesn't say, refuse it.** For example, Schwab's multi-leg `orderType=LIMIT` is rejected because it doesn't state credit or debit. Raise `UnsupportedOrderError(message, hint=...)` and tell the user what to change.
3. **Leg quantities are absolute** (contracts or shares for that leg), not ratios. The builder reduces them to ratios.
4. **Parse option symbols with `parse_option_symbol`** (it handles OSI with or without padding, and legacy TDA). If the broker uses another format (for example an IBKR `Contract` or a conId), build a `ParsedOptionSymbol` yourself.
5. **Set `position_effect`** (OPEN/CLOSE) for option legs. Public requires it. If the broker leaves it optional, either infer it from positions or reject the order. Never guess.
6. **Apply no Public rules in the parser.** Leg limits, GTC handling and index remaps belong to the builder, so every broker behaves the same.
7. **Refuse what Public cannot express; never drop it.** Conditional child orders, special instructions, price-linked or trailing stops, activation prices: raise `UnsupportedOrderError`. A dropped term turns into a different order at Public.
8. **Map sessions exactly or refuse.** `Session` has `CORE`, `EXTENDED` and `TWENTY_FOUR_HOURS`. A session that only covers part of extended hours (Schwab's `AM` and `PM`) is refused, not widened to `EXTENDED`.

## 2. Tests: `tests/test_<broker>.py`

At minimum:

- credit spread → `PriceType.NET_CREDIT`, unsigned price, and `build_public_order` gives a **negative** Public `limit_price`;
- debit spread → `NET_DEBIT`, positive Public price;
- the broker's ambiguous or unsupported cases raise `UnsupportedOrderError`;
- option symbol round trip, including an SPX/NDX root;
- an end-to-end dry-run through `ExecutionGuard` with `MockPublicSdkClient`, asserting `broker_write_count == 0`.

## 3. Compatibility surface (optional)

Add a drop-in shim (`compat/<broker>_client.py`) only if the broker's Python library is request/response-shaped enough to imitate. Route every write through `ExecutionGuard` (`submit_translated`, `cancel_order`, `replace_translated`), never straight to the SDK, and read orders through `guard.get_order`, which serves the dry-run view of an order when there is one. That keeps dry-run consistent with live (same replace decisions, same order IDs: an atomic replace keeps the order's id, and a cancel-then-place ends the original `CANCELLED` and creates an order under the replacement's `order_id`). Return `GuardResult.order_id` from the shim's replace, never an ID the shim assumed. `verify` also blocks any write that bypasses the guard, but a shim that bypasses it would fail verification rather than work.

| Broker | Expected surface | Notes to check against the broker's own docs |
|---|---|---|
| TastyTrade | Shim | OCC symbols and buy/sell-to-open actions are close to Schwab. Confirm the SDK's price-sign convention for spreads before mapping it. |
| Alpaca | Shim | Compact OCC symbols like Public; multi-leg order class. `position_intent` may be optional, so see rule 5. |
| Tradier | Order-dict translator | Most bots post form fields (`class=multileg`, `option_symbol[n]`, `side[n]`, `type=credit/debit`) with raw HTTP, so translate the request dict rather than imitate a library. |
| IBKR | Native port + combo translator | `ib_async` / `ib_insync` are event-driven and use contract IDs and combo (`BAG`) orders. A drop-in shim isn't realistic, so use the agent-assisted native port. |

## 4. Wire it up

- Export the parser from `translate/__init__.py`.
- Add a scanner rule set to `cli/scanner.py` so `public-bot-migrate scan` recognises the broker's imports and calls.
- Add `examples/<strategy>/before_<broker>.py` and the `after_*` versions.
- Add a section to `MIGRATION_MAP.md`.
