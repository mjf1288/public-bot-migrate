"""Translate schwab-py / tda-api order specs into Public.com SDK request models.

Kept for backward compatibility. The work is split into two steps that new brokers
reuse: :func:`parse_schwab_order` (Schwab -> OrderIntent) and
:func:`build_public_order` (OrderIntent -> Public requests).
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from public_bot_migrate.translate.public import TranslatedOrder, build_public_order
from public_bot_migrate.translate.schwab import parse_schwab_order

__all__ = ["TranslatedOrder", "translate_schwab_order"]


def translate_schwab_order(
    order_spec: Any,
    *,
    order_id: str | None = None,
    gtc_horizon_days: int = 60,
    remap_pm_settled: bool = True,
    now_utc: dt.datetime | None = None,
) -> TranslatedOrder:
    """Translate a Schwab OrderBuilder or dict into Public order + preflight requests."""
    return build_public_order(
        parse_schwab_order(order_spec),
        order_id=order_id,
        gtc_horizon_days=gtc_horizon_days,
        remap_pm_settled=remap_pm_settled,
        now_utc=now_utc,
    )
