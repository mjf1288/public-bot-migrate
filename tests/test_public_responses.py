"""Order responses recorded from Public (ids changed), read through the real SDK models.

They pin the shapes that the guard's replace logic and the Schwab read-back depend on.
"""

from decimal import Decimal
from typing import Any

import pytest
from public_api_sdk.models.order import OrderV2
from schwab.orders.options import bull_put_vertical_open

from public_bot_migrate.compat.mock_sdk import MockPublicSdkClient
from public_bot_migrate.guard.engine import _atomic_eligible, _has_terms
from public_bot_migrate.translate.orders import translate_schwab_order
from public_bot_migrate.translate.responses import order_to_schwab_order

OID = "1604d5a6-0000-4000-8000-f8f45a28ecbd"


def _leg(symbol: str, side: str) -> dict[str, Any]:
    return {
        "instrument": {"symbol": symbol, "type": "OPTION"},
        "side": side, "openCloseIndicator": "OPEN", "ratioQuantity": 1,
    }


def _recorded(limit: str, replaced_at: str | None) -> OrderV2:
    """A resting SPXW put credit spread, before and after a price-only replace."""
    return OrderV2(**{
        "orderId": OID, "bracketId": None,
        "instrument": {"symbol": "SPX-INDEX", "type": "MULTI_LEG_INSTRUMENT"},
        "createdAt": "2026-11-23T20:40:31.125449010Z", "type": "LIMIT", "side": "BUY",
        "status": "NEW", "quantity": "1", "notionalValue": None,
        "expiration": {"timeInForce": "DAY", "expirationTime": None}, "limitPrice": limit,
        "stopPrice": None, "closedAt": None, "openCloseIndicator": None, "filledQuantity": "0",
        "averagePrice": "0.00",
        "legs": [_leg("SPXW270917P06530000", "SELL"), _leg("SPXW270917P06480000", "BUY")],
        "equityMarketSession": "REGULAR", "filledAt": None, "replacedAt": replaced_at,
        "lastModified": None, "trades": [], "rejectReason": None,
    })


def _credit(price: str, qty: int = 1) -> Any:
    return translate_schwab_order(bull_put_vertical_open(
        "SPXW  270917P06480000", "SPXW  270917P06530000", qty, price
    ))


def test_recorded_spread_is_replaced_atomically_and_its_terms_are_recognised() -> None:
    before = _recorded("-20.00", None)
    after = _recorded("-19.00", "2026-11-23T20:40:34.120Z")
    new = _credit("19.00")
    assert _atomic_eligible(before, new)
    assert not _has_terms(before, new) and _has_terms(after, new)
    assert not _has_terms(after, _credit("19.00", qty=2))


def test_recorded_spread_reads_back_as_a_credit() -> None:
    back = order_to_schwab_order(_recorded("-20.00", None))
    assert (back["orderType"], back["price"], back["status"]) == ("NET_CREDIT", 20.0, "WORKING")
    assert [leg["instruction"] for leg in back["orderLegCollection"]] == [
        "SELL_TO_OPEN", "BUY_TO_OPEN"
    ]


@pytest.mark.parametrize("credit", [True, False])
def test_mock_reports_a_spread_the_way_public_does(credit: bool) -> None:
    real, sdk = _recorded("-20.00", None), MockPublicSdkClient()
    request = _credit("20.00").order_request
    if not credit:
        request = request.model_copy(update={"limit_price": Decimal("20.00")})
    sdk.place_multileg_order(request)
    mock = sdk.get_order(request.order_id)
    assert (mock.instrument.symbol, mock.side.value) == (real.instrument.symbol, real.side.value)
    assert mock.open_close_indicator is None and mock.quantity == real.quantity
