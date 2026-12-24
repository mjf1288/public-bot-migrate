"""In-memory mock Public SDK client for offline verification and unit tests."""

from __future__ import annotations

import datetime as dt
import math
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from statistics import NormalDist
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

from public_api_sdk import (
    Account,
    AccountType,
    AvailableToWithdraw,
    BarPeriod,
    GreeksResponse,
    GreekValues,
    Instrument,
    InstrumentType,
    OneDayChange,
    OpenCloseIndicator,
    OptionChainResponse,
    OptionExpirationsResponse,
    OptionGreeksResponse,
    OrderInstrument,
    OrderSide,
    OrderStatus,
    OrderV2,
    Portfolio,
    PortfolioPosition,
    PreflightMultiLegResponse,
    PreflightResponse,
    PublicApiClientConfiguration,
    Quote,
    QuoteOptionDetails,
    QuoteOutcome,
    TradingPermission,
)
from public_api_sdk.exceptions import NotFoundError
from public_api_sdk.exceptions import ValidationError as ApiValidationError
from public_api_sdk.models.account import (
    AccountsResponse,
    BrokerageAccountType,
    OptionsLevel,
    TradePermissions,
)
from public_api_sdk.models.historic_data import BarAggregation, TradingSessionToggle
from public_api_sdk.models.option import PreflightLegResponse
from public_api_sdk.models.order import OptionRebate
from public_api_sdk.models.portfolio import (
    AssetType,
    BuyingPower,
    CostBasis,
    PortfolioEquity,
    PortfolioInstrument,
)

from public_bot_migrate.exceptions import MigrationError
from public_bot_migrate.translate.symbols import (
    multileg_instrument,
    order_symbols,
    parse_option_symbol,
    reported_expiration,
)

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
_NY_TZ = ZoneInfo("America/New_York")
# Expirations the mock lists: today, every weekday of the next two weeks, then each Friday
# out to Public's 90-day horizon.
_DAILY_EXPIRATION_DAYS = 14
_EXPIRATION_HORIZON_DAYS = 90


def _enum_value(value: Any) -> str:
    return str(getattr(value, "value", value) or "").upper()


def _new_york_today() -> dt.date:
    return dt.datetime.now(_NY_TZ).date()


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


_BAR_MINUTES = {
    "ONE_MINUTE": 1, "FIVE_MINUTES": 5, "TEN_MINUTES": 10, "FIFTEEN_MINUTES": 15,
    "THIRTY_MINUTES": 30, "ONE_HOUR": 60,
}
_BAR_DAYS = {
    "ONE_DAY": 1, "ONE_WEEK": 5, "ONE_MONTH": 21, "THREE_MONTHS": 63, "SIX_MONTHS": 126,
    "ONE_YEAR": 252,
}
_PERIOD_DAYS = {
    "DAY": 1, "WEEK": 5, "MONTH": 21, "QUARTER": 63, "HALF_YEAR": 126, "YEAR": 252,
    "FIVE_YEARS": 1260,
}
_MAX_BARS = 5000


def _order(**values: Any) -> SimpleNamespace:
    """An order as get_order reads it back: every OrderV2 field, None unless given.

    A SimpleNamespace rather than an OrderV2 because it keeps the request objects the bot
    sent (instrument, legs, expiration) and the mock updates it in place."""
    order: dict[str, Any] = dict.fromkeys(OrderV2.model_fields)
    order.update(values)
    return SimpleNamespace(**order)


_SPOTS = {
    "SPY": Decimal("716.00"),
    "SPX": Decimal("7160.00"),
    "XSP": Decimal("716.00"),
    "AAPL": Decimal("245.50"),
    "QQQ": Decimal("610.00"),
}
_CHAIN_STEPS = 80  # strikes listed each side of the money: SPY about 11%, SPX about 5.5%
_IV = Decimal("0.1850")


def _spot(symbol: str) -> Decimal:
    return _SPOTS.get(symbol.upper(), Decimal("100.00"))


def _option_values(
    spot: Decimal, strike: Decimal, years: float
) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """(call mid, call delta, put mid, put delta) from Black-Scholes at zero rates, so that
    spreads of any width have a sensible credit and deltas fall off away from the money."""
    s, k = float(spot), float(strike)
    vol = float(_IV) * math.sqrt(years)
    d1 = math.log(s / k) / vol + vol / 2
    n1, n2 = NormalDist().cdf(d1), NormalDist().cdf(d1 - vol)
    call = s * n1 - k * n2
    floor = Decimal("0.01")

    def cents(x: float) -> Decimal:
        return max(floor, Decimal(x).quantize(Decimal("0.01")))

    def delta(x: float) -> Decimal:
        return Decimal(x).quantize(Decimal("0.0001"))

    return cents(call), delta(n1), cents(call - s + k), delta(n1 - 1)


@dataclass
class MockPublicSdkClient:
    """Deterministic mock of PublicApiClient with realistic SPY, XSP, and SPXW chains.

    It follows Public where a bot or the guard could tell the difference: equity orders
    report open/close (OPEN for a buy, CLOSE for a sell), a cancel of a finished order
    changes nothing, an unknown id raises NotFoundError, and cancel-and-replace changes the
    order in place (it keeps its id, as observed on Public's staging) and refuses an order
    that is no longer working. Set ``replace_creates_order = True`` for the behaviour Public's
    API spec describes, where the replacement is a new order under the request's request_id.
    It has read methods only beyond place, cancel and replace. Its parameter names are the
    SDK's, and its responses are the SDK's models (orders: objects with every OrderV2
    field), so code written against publicdotcom-py runs on it unchanged.

    Accounts are resolved like PublicApiClient: the ``account_id`` argument, else
    ``config.default_account_number``, else ``ValueError("No account ID provided")``.
    Built without ``config``, the mock makes a config of its own whose default account is
    ``account_id`` (default "ACC123456") and follows later assignments to ``account_id``.
    Built with a ``config``, that config is used as given, so a config without a default
    account makes every account-scoped call without ``account_id`` raise, as the SDK does.
    ``account_id`` is also the one account that ``get_accounts`` lists. Assigning a new
    ``config`` later changes the default account.

    ``today`` defaults to the current date in New York. Option expirations are listed
    relative to it: today itself on any day of the week (so a 0DTE bot can be checked on
    a weekend or holiday too), every weekday of the next 14 days, then every Friday out to
    90 days. Chains are built for any expiration date asked for.
    """

    account_id: str = "ACC123456"
    today: dt.date = field(default_factory=lambda: _new_york_today())  # resolved as each mock is built
    placed_orders: list[Any] = field(default_factory=list)
    preflight_calls: list[Any] = field(default_factory=list)
    cancelled_order_ids: list[str] = field(default_factory=list)
    replace_requests: list[Any] = field(default_factory=list)
    _orders_by_id: dict[str, Any] = field(default_factory=dict)
    replace_creates_order: bool = False
    _replace_terms: dict[str, Any] = field(default_factory=dict)  # request_id -> terms sent
    # Like PublicApiClient.config. Without one, the mock makes its own, whose
    # default_account_number follows the mock's account_id (see __setattr__).
    config: Any = field(default=None, repr=False, compare=False)
    _api_endpoint: str = field(default=PROD_BASE_URL, repr=False)

    def __post_init__(self) -> None:
        if self.config is None:
            own = PublicApiClientConfiguration(
                default_account_number=self.account_id, base_url=self._api_endpoint
            )
            self._own_config = self.config = own
        elif isinstance(getattr(self.config, "base_url", None), str):
            self._api_endpoint = self.config.base_url.rstrip("/")

    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, value)
        if name != "account_id":
            return
        own = getattr(self, "_own_config", None)
        if own is not None and self.config is own:
            # The mock's own config (it was built without one): its default account follows.
            own.default_account_number = value

    def _account(self, account_id: str | None) -> str:
        """The account a call is for, resolved like PublicApiClient's __get_account_id."""
        if account_id:
            return account_id
        default = getattr(self.config, "default_account_number", None)
        if default:
            return str(default)
        raise ValueError("No account ID provided")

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
        return AccountsResponse.model_construct(
            accounts=[
                Account.model_construct(
                    account_id=self.account_id,
                    account_type=AccountType.BROKERAGE,
                    options_level=OptionsLevel.LEVEL_4,
                    brokerage_account_type=BrokerageAccountType.MARGIN,
                    trade_permissions=TradePermissions.BUY_AND_SELL,
                )
            ]
        )

    def get_portfolio(self, account_id: str | None = None) -> Any:
        acct = self._account(account_id)
        position_value = Decimal("143200.00")
        cash = Decimal("300000.00")
        return Portfolio.model_construct(
            account_id=acct,
            account_type="MARGIN",
            buying_power=BuyingPower.model_construct(
                cash_only_buying_power=cash,
                buying_power=Decimal("600000.00"),
                options_buying_power=cash,
                day_trade_buying_power=Decimal("1200000.00"),
            ),
            equity=[
                PortfolioEquity.model_construct(type=AssetType.STOCK, value=position_value),
                PortfolioEquity.model_construct(type=AssetType.CASH, value=cash),
            ],
            cash=cash,
            total_account_value=position_value + cash,
            available_to_withdraw=AvailableToWithdraw.model_construct(
                cash_only_available_to_withdraw=cash, available_to_withdraw=cash
            ),
            positions=[
                PortfolioPosition.model_construct(
                    instrument=PortfolioInstrument.model_construct(
                        symbol="SPY", name="SPDR S&P 500 ETF Trust", type=InstrumentType.EQUITY
                    ),
                    quantity=Decimal("200"),
                    current_value=position_value,
                    cost_basis=CostBasis.model_construct(
                        unit_cost=Decimal("695.00"), total_cost=Decimal("139000.00")
                    ),
                ),
            ],
            orders=list(self._orders_by_id.values()),
            strategies=[],
        )

    def get_quotes(self, instruments: list[Any], account_id: str | None = None) -> list[Any]:
        self._account(account_id)
        out = []
        now = _now()
        for inst in instruments:
            sym = inst.symbol
            option = self._listed_option(sym, account_id)
            if option is not None:
                out.append(option.model_copy(update={"instrument": inst}))
                continue
            px = _spot(sym)
            prev = px - Decimal("1.10")
            out.append(
                Quote.model_construct(
                    instrument=inst,
                    outcome=QuoteOutcome.SUCCESS,
                    bid=px - Decimal("0.02"),
                    bid_size=300,
                    bid_timestamp=now,
                    ask=px + Decimal("0.02"),
                    ask_size=500,
                    ask_timestamp=now,
                    last=px,
                    last_timestamp=now,
                    previous_close=prev,
                    one_day_change=OneDayChange(
                        change=px - prev,
                        percent_change=((px - prev) / prev * 100).quantize(Decimal("0.01")),
                    ),
                    volume=1_250_000,
                    open_interest=0,
                    option_details=None,
                )
            )
        return out

    def _listed_option(self, symbol: str, account_id: str | None) -> Any:
        """The mock chain's quote for an OSI symbol, or None when it is not a listed option."""
        try:
            parsed = parse_option_symbol(symbol)
        except MigrationError:
            return None
        chain = self.get_option_chain(
            SimpleNamespace(
                instrument=SimpleNamespace(symbol=parsed.base_underlying),
                expiration_date=parsed.expiration.isoformat(),
            ),
            account_id,
        )
        osi = parsed.to_public_osi(remap_pm_settled=False)
        contracts = chain.calls if parsed.right == "C" else chain.puts
        return next((c for c in contracts if c.instrument.symbol == osi), None)

    def get_option_expirations(
        self, expirations_request: Any, account_id: str | None = None
    ) -> Any:
        """Today, every weekday of the next 14 days, then every Friday out to 90 days."""
        self._account(account_id)
        d0 = self.today
        days = {d0}
        for n in range(1, _EXPIRATION_HORIZON_DAYS + 1):
            day = d0 + dt.timedelta(days=n)
            if day.weekday() == 4 or (n <= _DAILY_EXPIRATION_DAYS and day.weekday() < 5):
                days.add(day)
        return OptionExpirationsResponse.model_construct(
            base_symbol=expirations_request.instrument.symbol,
            expirations=[d.isoformat() for d in sorted(days)],
        )

    def get_option_chain(self, option_chain_request: Any, account_id: str | None = None) -> Any:
        self._account(account_id)
        sym = option_chain_request.instrument.symbol.upper()
        exp = dt.date.fromisoformat(option_chain_request.expiration_date)
        root = "SPXW" if sym == "SPX" else sym
        spot = _spot(sym)
        step = Decimal(5) if sym == "SPX" else Decimal(1)
        at_the_money = (spot / step).to_integral_value() * step
        strikes = [at_the_money + step * n for n in range(-_CHAIN_STEPS, _CHAIN_STEPS + 1)]
        # At least one day of value, so same-day contracts still have a usable quote.
        years = max((exp - self.today).days, 1) / 365

        now = _now()

        def contract(
            symbol: str, strike: Decimal, mid: Decimal, delta: Decimal, rho: Decimal,
            iv: Decimal, volume: int, open_interest: int,
        ) -> Any:
            return Quote.model_construct(
                instrument=OrderInstrument(symbol=symbol, type=InstrumentType.OPTION),
                outcome=QuoteOutcome.SUCCESS,
                bid=max(Decimal("0.01"), mid - Decimal("0.02")),
                bid_size=10,
                bid_timestamp=now,
                ask=mid + Decimal("0.02"),
                ask_size=12,
                ask_timestamp=now,
                last=mid,
                last_timestamp=now,
                volume=volume,
                open_interest=open_interest,
                option_details=QuoteOptionDetails(
                    strike_price=strike,
                    mid_price=mid,
                    greeks=GreekValues(
                        delta=delta,
                        gamma=Decimal("0.04"),
                        theta=Decimal("-0.12"),
                        vega=Decimal("0.08"),
                        rho=rho,
                        implied_volatility=iv,
                    ),
                ),
            )

        calls = []
        puts = []
        for strike in strikes:
            if strike <= 0:
                continue
            strike_digits = f"{int(strike * 1000):08d}"
            c_sym = f"{root}{exp:%y%m%d}C{strike_digits}"
            p_sym = f"{root}{exp:%y%m%d}P{strike_digits}"
            c_mid, c_delta, p_mid, p_delta = _option_values(spot, strike, years)

            calls.append(
                contract(c_sym, strike, c_mid, c_delta, Decimal("0.01"), _IV, 540, 2400)
            )
            puts.append(
                contract(p_sym, strike, p_mid, p_delta, Decimal("-0.01"), _IV, 610, 3100)
            )

        return OptionChainResponse.model_construct(base_symbol=sym, calls=calls, puts=puts)

    def perform_preflight_calculation(
        self, preflight_request: Any, account_id: str | None = None
    ) -> Any:
        self._account(account_id)
        request = preflight_request
        self.preflight_calls.append(request)
        qty = Decimal(str(request.quantity or 1))
        px = Decimal(str(request.limit_price or "1.00"))
        mult = Decimal("100") if str(request.instrument.type).endswith("OPTION") else Decimal("1")
        order_val = (qty * px * mult).quantize(Decimal("0.01"))
        return PreflightResponse.model_construct(
            instrument=request.instrument,
            order_value=order_val,
            estimated_quantity=qty,
            estimated_cost=order_val,
            buying_power_requirement=order_val,
            estimated_commission=Decimal("0.00"),
            estimated_index_option_fee=Decimal("0.00"),
            estimated_order_rebate=OptionRebate.model_construct(
                estimated_option_rebate=(qty * Decimal("0.10")).quantize(Decimal("0.01"))
            )
            if mult == Decimal("100")
            else None,
        )

    def perform_multi_leg_preflight_calculation(
        self, preflight_request: Any, account_id: str | None = None
    ) -> Any:
        self._account(account_id)
        request = preflight_request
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
        return PreflightMultiLegResponse.model_construct(
            base_symbol=base,
            strategy_name=f"{base} Multi-Leg Strategy ({len(request.legs)} legs)",
            legs=[
                PreflightLegResponse.model_construct(
                    instrument=leg.instrument,
                    side=leg.side,
                    open_close_indicator=getattr(leg, "open_close_indicator", None),
                    ratio_quantity=getattr(leg, "ratio_quantity", None) or 1,
                )
                for leg in request.legs
            ],
            order_value=order_val,
            estimated_quantity=qty,
            estimated_cost=order_val,
            buying_power_requirement=bpr,
            estimated_commission=Decimal("0.00"),
            estimated_index_option_fee=idx_fee,
        )

    def place_order(self, order_request: Any, account_id: str | None = None) -> Any:
        self._account(account_id)
        request = order_request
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
        created = _now()
        order = _order(
            order_id=oid,
            bracket_id=oid if is_bracket else None,  # Public: an entry's bracket_id is its own id
            instrument=request.instrument,
            type=request.order_type,
            side=request.order_side,
            status=OrderStatus.NEW,
            quantity=request.quantity,
            notional_value=getattr(request, "amount", None),
            filled_quantity=Decimal("0"),
            limit_price=request.limit_price,
            stop_price=request.stop_price,
            expiration=reported_expiration(request.expiration, order_symbols(request), created),
            average_price=None,
            open_close_indicator=open_close,
            # Responses use OrderMarketSession: CORE reads back REGULAR, EXTENDED REST_OF_DAY.
            equity_market_session=_RESPONSE_SESSIONS.get(str(session), "REGULAR"),
            legs=None,
            created_at=created,
            last_modified=created,
            trades=[],
        )
        self._orders_by_id[oid] = order
        return SimpleNamespace(order_id=oid)

    def place_multileg_order(self, order_request: Any, account_id: str | None = None) -> Any:
        self._account(account_id)
        request = order_request
        self.placed_orders.append(request)
        oid = request.order_id or str(uuid.uuid4())
        if oid in self._orders_by_id:
            return SimpleNamespace(order_id=oid)  # Public: a reused order_id is idempotent
        created = _now()
        order = _order(
            order_id=oid,
            bracket_id=None,
            created_at=created,
            last_modified=created,
            expiration=reported_expiration(request.expiration, order_symbols(request), created),
            stop_price=None,
            equity_market_session="REGULAR",
            instrument=multileg_instrument(request.legs),
            type=request.type,
            side=OrderSide.BUY,  # Public reports BUY for credits and debits alike
            status=OrderStatus.NEW,
            quantity=Decimal(str(request.quantity)),
            filled_quantity=Decimal("0"),
            limit_price=request.limit_price,
            average_price=None,
            open_close_indicator=None,
            legs=request.legs,
            trades=[],
        )
        self._orders_by_id[oid] = order
        return SimpleNamespace(order_id=oid)

    def get_order(self, order_id: str, account_id: str | None = None) -> Any:
        self._account(account_id)
        if order_id not in self._orders_by_id:
            raise NotFoundError(f"Order {order_id} not found", status_code=404)
        return self._orders_by_id[order_id]

    def search_orders(
        self, order_search_request: Any = None, account_id: str | None = None
    ) -> list[Any]:
        """Like publicdotcom-py: a plain list, filtered by status and creation window."""
        self._account(account_id)
        request = order_search_request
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
        self._account(account_id)
        self.cancelled_order_ids.append(order_id)  # counted: the request reaches Public
        order = self._orders_by_id.get(order_id)
        if order is None:
            raise NotFoundError(f"Order {order_id} not found", status_code=404)
        if order.status not in _TERMINAL:
            order.status = OrderStatus.CANCELLED
            order.closed_at = order.last_modified = _now()

    def cancel_and_replace_order(self, request: Any, account_id: str | None = None) -> Any:
        """Mirror Public's atomic replace. As observed on staging, the order keeps its id, legs,
        creation time and bracket link and takes the new type, quantity, prices and expiration.
        Re-sending a request_id with the same terms changes nothing, and with other terms it is
        refused. With ``replace_creates_order`` set, it acts as Public's API spec describes
        instead: the original ends as REPLACED and a new order is created under the
        request_id. Only a NEW or PARTIALLY_FILLED order can be replaced."""
        self._account(account_id)
        self.replace_requests.append(request)  # counted: the request reaches Public
        new_id = str(request.request_id)
        if not self.replace_creates_order:
            return self._replace_in_place(request, new_id)
        done = self._orders_by_id.get(new_id)
        if done is not None and getattr(done, "replaces", None) == request.order_id:
            return SimpleNamespace(order_id=new_id)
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
        if new_id in self._orders_by_id:
            raise ApiValidationError(
                f"requestId {new_id} is already an order id",
                400,
                {"message": "requestId must be a new, globally unique order id"},
            )
        now = _now()
        replacement = SimpleNamespace(**vars(order))
        replacement.order_id = new_id
        replacement.replaces = request.order_id
        replacement.type = request.order_type
        if request.quantity is not None:
            replacement.quantity = request.quantity
        replacement.limit_price = request.limit_price
        replacement.stop_price = getattr(request, "stop_price", None)
        if getattr(request, "expiration", None) is not None:
            replacement.expiration = request.expiration
        replacement.status = OrderStatus.NEW
        replacement.filled_quantity = Decimal("0")
        replacement.trades = []
        replacement.created_at = replacement.last_modified = now
        replacement.replaced_at = replacement.closed_at = None
        order.status = OrderStatus.REPLACED
        order.replaced_at = order.closed_at = order.last_modified = now
        self._orders_by_id[new_id] = replacement
        return SimpleNamespace(order_id=new_id)

    def _replace_in_place(self, request: Any, request_id: str) -> Any:
        terms = (
            request.order_id, request.order_type, request.quantity, request.limit_price,
            getattr(request, "stop_price", None),
        )
        earlier = self._replace_terms.setdefault(request_id, terms)
        if earlier != terms:
            message = (
                f"The replace id {request_id} is already in use, but the request is different."
            )
            raise ApiValidationError(message, 400, {"code": 163, "message": message})
        order = self._orders_by_id.get(request.order_id)
        if order is None:
            raise NotFoundError(f"Order {request.order_id} not found", status_code=404)
        if order.status not in _REPLACEABLE:
            message = f"Order is {_enum_value(order.status)} and cannot be replaced"
            raise ApiValidationError(message, 400, {"message": message})
        # A copy, so an order that the bot read before the replace keeps showing the old terms.
        order = self._orders_by_id[request.order_id] = SimpleNamespace(**vars(order))
        order.type = request.order_type
        if request.quantity is not None:
            order.quantity = request.quantity
        order.limit_price = request.limit_price
        order.stop_price = getattr(request, "stop_price", None)
        if getattr(request, "expiration", None) is not None:
            order.expiration = reported_expiration(
                request.expiration, order_symbols(order), _now()
            )
        order.replaced_at = order.last_modified = _now()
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
        account = self._account(account_id)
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
                ),
                account,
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

    def get_bars(
        self,
        symbol: str,
        period: BarPeriod,
        *,
        instrument_type: InstrumentType = InstrumentType.EQUITY,
        aggregation: BarAggregation | None = None,
        purchase_date: str | None = None,
        trading_session_toggle: TradingSessionToggle | None = None,
        ipo_date: str | None = None,
    ) -> Any:
        """A made-up price history that ends at the mock quote on ``today``.

        Daily bars by default, 5-minute bars for ``BarPeriod.DAY``, or ``aggregation``. Weekends
        are skipped, holidays are not. The prices rise about 10% a year with a slow wave, so
        indicators have something to work on. Timestamps are ISO 8601 text: the SDK returns
        text, and its exact format in production is not confirmed."""
        kind = _enum_value(period)
        days = _PERIOD_DAYS.get(kind, 2520)
        if kind == "YTD":
            days = max(1, (self.today - dt.date(self.today.year, 1, 1)).days * 5 // 7)
        size = _enum_value(aggregation) if aggregation else (
            "FIVE_MINUTES" if kind == "DAY" else "ONE_DAY"
        )
        minutes = _BAR_MINUTES.get(size, 390)
        per_day = -(-390 // minutes)
        step = _BAR_DAYS.get(size, 1)
        dates: list[dt.date] = []
        day = self.today
        while len(dates) < days and len(dates) * per_day < _MAX_BARS:
            if day.weekday() < 5 or not dates:
                dates.append(day)
            day -= dt.timedelta(days=1)
        starts = [
            dt.datetime.combine(d, dt.time(14, 30), tzinfo=dt.timezone.utc)
            + dt.timedelta(minutes=minutes * n)
            for d in reversed(dates[::step])
            for n in range(per_day)
        ][-_MAX_BARS:]
        last = float(_spot(symbol))
        bars = []
        previous = None
        for n, start in enumerate(starts):
            ago = (len(starts) - 1 - n) * step / per_day
            close = last * (1 - 0.10 * min(ago / 252, 8) / 2 + 0.03 * math.sin(-ago / 9))
            opened = previous if previous is not None else close * 0.999
            previous = close
            prices = {
                "open": opened, "close": close, "value": close,
                "high": max(opened, close) * 1.002, "low": min(opened, close) * 0.998,
            }
            bars.append(SimpleNamespace(
                timestamp=start.isoformat().replace("+00:00", "Z"),
                volume=Decimal(150_000 + n % 7 * 10_000),
                gain_amount=None,
                gain_percentage=None,
                **{k: Decimal(str(v)).quantize(Decimal("0.01")) for k, v in prices.items()},
            ))
        empty = SimpleNamespace(expected_bars=0, bars=[])
        return SimpleNamespace(
            symbol=symbol,
            period=kind,
            total_expected_bars=len(bars),
            previous_close_price=(bars[-2] if len(bars) > 1 else bars[-1]).close,
            pre_market=empty,
            regular_market=SimpleNamespace(expected_bars=len(bars), bars=bars),
            after_market=empty,
        )
