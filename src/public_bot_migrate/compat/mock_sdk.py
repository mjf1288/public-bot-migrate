"""In-memory mock Public SDK client for offline verification and unit tests."""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from public_api_sdk import (
    GreeksResponse,
    GreekValues,
    Instrument,
    InstrumentType,
    OpenCloseIndicator,
    OptionGreeksResponse,
    OrderInstrument,
    OrderStatus,
    PublicApiClientConfiguration,
    TradingPermission,
)
from public_api_sdk.exceptions import NotFoundError
from public_api_sdk.exceptions import ValidationError as ApiValidationError

from public_bot_migrate.exceptions import MigrationError
from public_bot_migrate.translate.symbols import parse_option_symbol

_RESPONSE_SESSIONS = {
    "CORE": "REGULAR",
    "EXTENDED": "REST_OF_DAY",
    "TWENTY_FOUR_HOURS": "TWENTY_FOUR_HOURS",
}
PROD_BASE_URL = "https://api.public.com"
# Public cancels nothing in these states: a cancel leaves the order as it is.
_TERMINAL = {OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.REJECTED, OrderStatus.EXPIRED}
# The only states Public's cancel-and-replace (PUT /order) accepts.
_REPLACEABLE = {OrderStatus.NEW, OrderStatus.PARTIALLY_FILLED}


def _enum_value(value: Any) -> str:
    return str(getattr(value, "value", value) or "").upper()


@dataclass
class MockPublicSdkClient:
    """Deterministic mock of PublicApiClient with realistic SPY, XSP, and SPXW chains.

    It follows Public where a bot or the guard could tell the difference: equity orders
    report open/close (OPEN for a buy, CLOSE for a sell), a cancel of a finished order
    changes nothing, an unknown id raises NotFoundError, and cancel-and-replace applies
    the new expiration and stop price and refuses an order that is no longer working.
    It has read methods only beyond place, cancel and replace.
    """

    account_id: str = "ACC123456"
    today: dt.date = field(default_factory=lambda: dt.date(2026, 12, 17))
    placed_orders: list[Any] = field(default_factory=list)
    preflight_calls: list[Any] = field(default_factory=list)
    cancelled_order_ids: list[str] = field(default_factory=list)
    replace_requests: list[Any] = field(default_factory=list)
    _orders_by_id: dict[str, Any] = field(default_factory=dict)
    # Like PublicApiClient.config: default_account_number is the mock's account_id.
    config: Any = field(default=None, repr=False, compare=False)
    _api_endpoint: str = field(default=PROD_BASE_URL, repr=False)

    def __post_init__(self) -> None:
        if self.config is None:
            self.config = PublicApiClientConfiguration(
                default_account_number=self.account_id, base_url=self._api_endpoint
            )

    @property
    def api_endpoint(self) -> str:
        """The base URL, like PublicApiClient.api_endpoint. Setting it changes nothing else."""
        return self._api_endpoint

    @api_endpoint.setter
    def api_endpoint(self, value: str) -> None:
        if not isinstance(value, str):
            raise TypeError("api_endpoint must be a string URL")
        self._api_endpoint = value.rstrip("/")

    def close(self) -> None:
        return None

    def get_accounts(self) -> Any:
        return SimpleNamespace(
            accounts=[
                SimpleNamespace(
                    account_id=self.account_id,
                    account_type="BROKERAGE",
                    brokerage_account_type="MARGIN",
                    options_level="LEVEL_4",
                )
            ]
        )

    def get_portfolio(self, account_id: str | None = None) -> Any:
        acct = account_id or self.account_id
        return SimpleNamespace(
            account_id=acct,
            account_type="MARGIN",
            buying_power=SimpleNamespace(
                buying_power=Decimal("50000.00"),
                options_buying_power=Decimal("25000.00"),
                day_trade_buying_power=Decimal("100000.00"),
            ),
            cash=Decimal("18500.00"),
            total_account_value=Decimal("92500.00"),
            positions=[
                SimpleNamespace(
                    instrument=SimpleNamespace(symbol="SPY", type="EQUITY"),
                    quantity=Decimal("200"),
                    current_value=Decimal("143200.00"),
                    cost_basis=SimpleNamespace(unit_cost=Decimal("695.00")),
                ),
            ],
            orders=list(self._orders_by_id.values()),
            strategies=[],
        )

    def get_quotes(self, instruments: list[Any], account_id: str | None = None) -> list[Any]:
        prices = {
            "SPY": Decimal("716.00"),
            "SPX": Decimal("7160.00"),
            "XSP": Decimal("716.00"),
            "AAPL": Decimal("245.50"),
            "QQQ": Decimal("610.00"),
        }
        out = []
        for inst in instruments:
            sym = inst.symbol
            px = prices.get(sym, Decimal("100.00"))
            out.append(
                SimpleNamespace(
                    instrument=inst,
                    outcome="SUCCESS",
                    bid=px - Decimal("0.02"),
                    ask=px + Decimal("0.02"),
                    last=px,
                    previous_close=px - Decimal("1.10"),
                    volume=1_250_000,
                    open_interest=0,
                    option_details=None,
                )
            )
        return out

    def get_option_expirations(self, request: Any, account_id: str | None = None) -> Any:
        d0 = self.today
        exps = [
            d0.isoformat(),
            (d0 + dt.timedelta(days=1)).isoformat(),
            (d0 + dt.timedelta(days=7)).isoformat(),
            (d0 + dt.timedelta(days=28)).isoformat(),
        ]
        return SimpleNamespace(base_symbol=request.instrument.symbol, expirations=exps)

    def get_option_chain(self, request: Any, account_id: str | None = None) -> Any:
        sym = request.instrument.symbol.upper()
        exp = dt.date.fromisoformat(request.expiration_date)
        root = "SPXW" if sym == "SPX" else sym

        if sym == "SPX":
            spot = Decimal("7160")
            offsets = [-60, -50, -40, -30, -20, -10, 0, 10, 20, 30, 40, 50, 60]
            scale = Decimal("10")
        else:
            spot = Decimal("716")
            offsets = [-6, -5, -4, -3, -2, -1, 0, 1, 2, 3, 4, 5, 6]
            scale = Decimal("1")

        calls = []
        puts = []
        for off in offsets:
            strike = spot + Decimal(off)
            strike_digits = f"{int(strike * 1000):08d}"
            c_sym = f"{root}{exp:%y%m%d}C{strike_digits}"
            p_sym = f"{root}{exp:%y%m%d}P{strike_digits}"

            # Simple monotonic delta curve centered around ATM
            step = Decimal(off) / (Decimal("10") * scale)
            c_delta = max(Decimal("0.04"), min(Decimal("0.96"), Decimal("0.50") - step))
            p_delta = max(Decimal("-0.96"), min(Decimal("-0.04"), c_delta - Decimal("1.00")))

            c_mid = max(Decimal("0.05"), (c_delta * Decimal("2.20") * scale).quantize(Decimal("0.01")))
            p_mid = max(Decimal("0.05"), (abs(p_delta) * Decimal("2.20") * scale).quantize(Decimal("0.01")))

            calls.append(
                SimpleNamespace(
                    instrument=SimpleNamespace(symbol=c_sym, type="OPTION"),
                    bid=max(Decimal("0.01"), c_mid - Decimal("0.02")),
                    ask=c_mid + Decimal("0.02"),
                    last=c_mid,
                    volume=540,
                    open_interest=2400,
                    option_details=SimpleNamespace(
                        strike_price=strike,
                        mid_price=c_mid,
                        greeks=SimpleNamespace(
                            delta=c_delta,
                            gamma=Decimal("0.04"),
                            theta=Decimal("-0.12"),
                            vega=Decimal("0.08"),
                            rho=Decimal("0.01"),
                            implied_volatility=Decimal("0.1850"),
                        ),
                    ),
                )
            )
            puts.append(
                SimpleNamespace(
                    instrument=SimpleNamespace(symbol=p_sym, type="OPTION"),
                    bid=max(Decimal("0.01"), p_mid - Decimal("0.02")),
                    ask=p_mid + Decimal("0.02"),
                    last=p_mid,
                    volume=610,
                    open_interest=3100,
                    option_details=SimpleNamespace(
                        strike_price=strike,
                        mid_price=p_mid,
                        greeks=SimpleNamespace(
                            delta=p_delta,
                            gamma=Decimal("0.04"),
                            theta=Decimal("-0.12"),
                            vega=Decimal("0.08"),
                            rho=Decimal("-0.01"),
                            implied_volatility=Decimal("0.1920"),
                        ),
                    ),
                )
            )

        return SimpleNamespace(base_symbol=sym, calls=calls, puts=puts)

    def perform_preflight_calculation(
        self, request: Any, account_id: str | None = None
    ) -> Any:
        self.preflight_calls.append(request)
        qty = Decimal(str(request.quantity or 1))
        px = Decimal(str(request.limit_price or "1.00"))
        mult = Decimal("100") if str(request.instrument.type).endswith("OPTION") else Decimal("1")
        order_val = (qty * px * mult).quantize(Decimal("0.01"))
        return SimpleNamespace(
            instrument=request.instrument,
            order_value=order_val,
            estimated_cost=order_val,
            buying_power_requirement=order_val,
            estimated_commission=Decimal("0.00"),
            estimated_index_option_fee=Decimal("0.00"),
            estimated_order_rebate=SimpleNamespace(
                estimated_option_rebate=(qty * Decimal("0.10")).quantize(Decimal("0.01"))
            )
            if mult == Decimal("100")
            else None,
            strategy_name=None,
        )

    def perform_multi_leg_preflight_calculation(
        self, request: Any, account_id: str | None = None
    ) -> Any:
        self.preflight_calls.append(request)
        qty = Decimal(str(request.quantity))
        px = Decimal(str(request.limit_price))
        order_val = (qty * px * Decimal("100")).quantize(Decimal("0.01"))
        first_sym = request.legs[0].instrument.symbol
        try:
            base = parse_option_symbol(first_sym).base_underlying
        except Exception:
            base = first_sym
        is_index = base in {"SPX", "XSP", "NDX", "VIX"}
        idx_fee = Decimal("0.35") * len(request.legs) * qty if is_index else Decimal("0.00")
        bpr = Decimal("300.00") * qty if px < 0 else abs(order_val)
        return SimpleNamespace(
            base_symbol=base,
            strategy_name=f"{base} Multi-Leg Strategy ({len(request.legs)} legs)",
            order_value=order_val,
            estimated_cost=order_val,
            buying_power_requirement=bpr,
            estimated_commission=Decimal("0.00"),
            estimated_index_option_fee=idx_fee,
            estimated_order_rebate=None,
        )

    def place_order(self, request: Any, account_id: str | None = None) -> Any:
        self.placed_orders.append(request)
        oid = request.order_id or str(uuid.uuid4())
        if oid in self._orders_by_id:
            return SimpleNamespace(order_id=oid)  # Public: a reused order_id is idempotent
        session = getattr(getattr(request, "equity_market_session", None), "value", None)
        order_class = getattr(getattr(request, "order_class", None), "value", None)
        is_bracket = order_class == "BRACKET" or bool(
            getattr(request, "take_profit", None) or getattr(request, "stop_loss", None)
        )
        open_close = request.open_close_indicator
        if open_close is None and _enum_value(request.instrument.type) == "EQUITY":
            # Public reports a plain equity buy as OPEN and a plain sell as CLOSE.
            is_buy = _enum_value(request.order_side) == "BUY"
            open_close = OpenCloseIndicator.OPEN if is_buy else OpenCloseIndicator.CLOSE
        order = SimpleNamespace(
            order_id=oid,
            bracket_id=oid if is_bracket else None,  # Public: an entry's bracket_id is its own id
            instrument=request.instrument,
            type=request.order_type,
            side=request.order_side,
            status=OrderStatus.NEW,
            quantity=request.quantity,
            filled_quantity=Decimal("0"),
            limit_price=request.limit_price,
            stop_price=request.stop_price,
            expiration=request.expiration,
            average_price=None,
            open_close_indicator=open_close,
            # Responses use OrderMarketSession: CORE reads back REGULAR, EXTENDED REST_OF_DAY.
            equity_market_session=_RESPONSE_SESSIONS.get(str(session), "REGULAR"),
            legs=None,
            created_at=dt.datetime.now(dt.timezone.utc),
        )
        self._orders_by_id[oid] = order
        return SimpleNamespace(order_id=oid)

    def place_multileg_order(self, request: Any, account_id: str | None = None) -> Any:
        self.placed_orders.append(request)
        oid = request.order_id or str(uuid.uuid4())
        if oid in self._orders_by_id:
            return SimpleNamespace(order_id=oid)  # Public: a reused order_id is idempotent
        order = SimpleNamespace(
            order_id=oid,
            bracket_id=None,
            created_at=dt.datetime.now(dt.timezone.utc),
            expiration=request.expiration,
            stop_price=None,
            equity_market_session=None,
            instrument=SimpleNamespace(symbol=request.legs[0].instrument.symbol, type="MULTI_LEG_INSTRUMENT"),
            type=request.type,
            side="MULTI",
            status=OrderStatus.NEW,
            quantity=Decimal(str(request.quantity)),
            filled_quantity=Decimal("0"),
            limit_price=request.limit_price,
            average_price=None,
            open_close_indicator=None,
            legs=request.legs,
        )
        self._orders_by_id[oid] = order
        return SimpleNamespace(order_id=oid)

    def get_order(self, order_id: str, account_id: str | None = None) -> Any:
        if order_id not in self._orders_by_id:
            raise NotFoundError(f"Order {order_id} not found", status_code=404)
        return self._orders_by_id[order_id]

    def search_orders(self, request: Any = None, account_id: str | None = None) -> list[Any]:
        """Like publicdotcom-py: a plain list, filtered by status and creation window."""
        wanted = getattr(getattr(request, "status", None), "value", None)
        after = getattr(request, "created_after", None)
        before = getattr(request, "created_before", None)
        orders = list(self._orders_by_id.values())
        if wanted:
            orders = [o for o in orders if getattr(o.status, "value", o.status) == wanted]
        if after is not None:
            orders = [o for o in orders if getattr(o, "created_at", after) >= after]
        if before is not None:
            orders = [o for o in orders if getattr(o, "created_at", before) <= before]
        return orders

    def cancel_order(self, order_id: str, account_id: str | None = None) -> None:
        """Like Public: an unknown id raises NotFoundError; a finished order stays as it is."""
        self.cancelled_order_ids.append(order_id)  # counted: the request reaches Public
        order = self._orders_by_id.get(order_id)
        if order is None:
            raise NotFoundError(f"Order {order_id} not found", status_code=404)
        if order.status not in _TERMINAL:
            order.status = OrderStatus.CANCELLED

    def cancel_and_replace_order(self, request: Any, account_id: str | None = None) -> Any:
        """Mirror Public's atomic replace: same order id, new type, quantity, prices and
        expiration. Only a NEW or PARTIALLY_FILLED order can be replaced."""
        self.replace_requests.append(request)  # counted: the request reaches Public
        order = self._orders_by_id.get(request.order_id)
        if order is None:
            raise NotFoundError(f"Order {request.order_id} not found", status_code=404)
        if order.status not in _REPLACEABLE:
            status = _enum_value(order.status)
            raise ApiValidationError(
                f"Order {request.order_id} is {status} and cannot be replaced",
                400,
                {"message": f"Order is {status} and cannot be replaced"},
            )
        order.type = request.order_type
        if request.quantity is not None:
            order.quantity = request.quantity
        order.limit_price = request.limit_price
        order.stop_price = getattr(request, "stop_price", None)
        if getattr(request, "expiration", None) is not None:
            order.expiration = request.expiration
        return SimpleNamespace(order_id=request.order_id)

    @property
    def broker_write_count(self) -> int:
        """Every call that would change state at Public: place, cancel, replace.

        A call counts even when Public refuses it (unknown id, finished order): it was sent.
        """
        return len(self.placed_orders) + len(self.cancelled_order_ids) + len(self.replace_requests)

    # --- Reads a bot may use to pick contracts or check its setup ---

    def get_option_greeks(self, osi_symbols: list[str], account_id: str | None = None) -> Any:
        """Greeks for each OSI symbol, taken from the mock chain (deterministic).

        A symbol the mock chain does not list comes back with ``greeks`` None, as Public
        reports contracts that have no greek data.
        """
        out: list[OptionGreeksResponse] = []
        for symbol in osi_symbols:
            try:
                parsed = parse_option_symbol(symbol)
                osi = parsed.to_public_osi(remap_pm_settled=False)
            except MigrationError:
                out.append(OptionGreeksResponse(symbol=str(symbol), greeks=None))
                continue
            chain = self.get_option_chain(
                SimpleNamespace(
                    instrument=SimpleNamespace(symbol=parsed.base_underlying),
                    expiration_date=parsed.expiration.isoformat(),
                )
            )
            contracts = chain.calls if parsed.right == "C" else chain.puts
            match = next((c for c in contracts if c.instrument.symbol == osi), None)
            greeks = None
            if match is not None:
                g = match.option_details.greeks
                greeks = GreekValues(
                    delta=g.delta,
                    gamma=g.gamma,
                    theta=g.theta,
                    vega=g.vega,
                    rho=g.rho,
                    implied_volatility=g.implied_volatility,
                )
            out.append(OptionGreeksResponse(symbol=osi, greeks=greeks))
        return GreeksResponse(greeks=out)

    def get_option_greek(self, osi_symbol: str, account_id: str | None = None) -> Any:
        """Greeks for one OSI symbol, like PublicApiClient.get_option_greek."""
        response = self.get_option_greeks([osi_symbol], account_id=account_id)
        if not response.greeks:
            raise ValueError(f"No greeks found for symbol: {osi_symbol}")
        return response.greeks[0]

    def get_instrument(self, symbol: str, instrument_type: Any) -> Any:
        """A plausible Instrument: equities trade fully, an index trades only via options."""
        kind = InstrumentType(_enum_value(instrument_type))
        allowed, disabled = TradingPermission.BUY_AND_SELL, TradingPermission.DISABLED
        if kind is InstrumentType.INDEX:
            trading, fractional, options = disabled, disabled, allowed
        elif kind is InstrumentType.EQUITY:
            trading, fractional, options = allowed, allowed, allowed
        elif kind is InstrumentType.OPTION:
            trading, fractional, options = allowed, disabled, allowed
        else:
            trading, fractional, options = allowed, disabled, disabled
        return Instrument(
            instrument=OrderInstrument(symbol=symbol, type=kind),
            trading=trading,
            fractional_trading=fractional,
            option_trading=options,
            option_spread_trading=options,
        )

    def get_bars(self, symbol: str, period: Any, **kwargs: Any) -> Any:
        bar = SimpleNamespace(
            timestamp=dt.datetime(2026, 12, 17, 14, 30, tzinfo=dt.timezone.utc),
            open=Decimal("715.00"),
            high=Decimal("717.00"),
            low=Decimal("714.50"),
            close=Decimal("716.00"),
            volume=150_000,
        )
        return SimpleNamespace(regular_market=SimpleNamespace(bars=[bar]))
