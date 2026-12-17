"""In-memory mock Public SDK client for offline verification and unit tests."""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from public_api_sdk import OrderStatus

from public_bot_migrate.translate.symbols import parse_option_symbol


@dataclass
class MockPublicSdkClient:
    """Deterministic mock of PublicApiClient with realistic SPY, XSP, and SPXW chains."""

    account_id: str = "ACC123456"
    today: dt.date = field(default_factory=lambda: dt.date(2026, 12, 17))
    placed_orders: list[Any] = field(default_factory=list)
    preflight_calls: list[Any] = field(default_factory=list)
    cancelled_order_ids: list[str] = field(default_factory=list)
    _orders_by_id: dict[str, Any] = field(default_factory=dict)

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
        order = SimpleNamespace(
            order_id=oid,
            instrument=request.instrument,
            type=request.order_type,
            side=request.order_side,
            status=OrderStatus.NEW,
            quantity=request.quantity,
            filled_quantity=Decimal("0"),
            limit_price=request.limit_price,
            average_price=None,
            open_close_indicator=request.open_close_indicator,
            legs=None,
        )
        self._orders_by_id[oid] = order
        return SimpleNamespace(order_id=oid)

    def place_multileg_order(self, request: Any, account_id: str | None = None) -> Any:
        self.placed_orders.append(request)
        oid = request.order_id or str(uuid.uuid4())
        order = SimpleNamespace(
            order_id=oid,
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
            raise KeyError(f"Order {order_id} not found")
        return self._orders_by_id[order_id]

    def search_orders(self, request: Any = None, account_id: str | None = None) -> Any:
        return SimpleNamespace(orders=list(self._orders_by_id.values()))

    def cancel_order(self, order_id: str, account_id: str | None = None) -> None:
        self.cancelled_order_ids.append(order_id)
        if order_id in self._orders_by_id:
            self._orders_by_id[order_id].status = OrderStatus.CANCELLED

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
