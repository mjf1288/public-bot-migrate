"""Drop-in schwab-py compatibility client backed by Public.com's official Python SDK."""

from __future__ import annotations

import datetime as dt
import os
import time
from collections.abc import Iterable
from enum import Enum
from typing import Any

from public_api_sdk import (
    ApiKeyAuthConfig,
    BarAggregation,
    BarPeriod,
    OptionChainRequest,
    OptionExpirationsRequest,
    OrderInstrument,
    OrderSearchRequest,
    OrderStatus,
    PublicApiClient,
    PublicApiClientConfiguration,
)
from public_api_sdk.exceptions import NotFoundError

from public_bot_migrate.compat.response import CompatResponse
from public_bot_migrate.exceptions import MigrationError
from public_bot_migrate.guard.config import GuardConfig
from public_bot_migrate.guard.engine import ExecutionGuard
from public_bot_migrate.translate.orders import translate_schwab_order
from public_bot_migrate.translate.responses import (
    chains_to_schwab_option_chain,
    order_to_schwab_order,
    portfolio_to_schwab_account,
    preflight_to_schwab_preview,
    quote_to_schwab_quote,
)
from public_bot_migrate.translate.status import public_statuses_for_schwab
from public_bot_migrate.translate.symbols import normalize_underlying


class Client:
    """Drop-in enum namespace mirroring schwab.client.Client."""

    class Account:
        class Fields(str, Enum):
            POSITIONS = "positions"

    class Options:
        class ContractType(str, Enum):
            CALL = "CALL"
            PUT = "PUT"
            ALL = "ALL"

    class Order:
        class Status(str, Enum):
            """Every schwab-py order status. Public reports only WORKING, FILLED, CANCELED,
            PENDING_CANCEL, PENDING_REPLACE, REPLACED, REJECTED, EXPIRED and UNKNOWN; a
            filter on any other status matches nothing."""

            AWAITING_PARENT_ORDER = "AWAITING_PARENT_ORDER"
            AWAITING_CONDITION = "AWAITING_CONDITION"
            AWAITING_STOP_CONDITION = "AWAITING_STOP_CONDITION"
            AWAITING_MANUAL_REVIEW = "AWAITING_MANUAL_REVIEW"
            ACCEPTED = "ACCEPTED"
            AWAITING_UR_OUT = "AWAITING_UR_OUT"
            PENDING_ACTIVATION = "PENDING_ACTIVATION"
            QUEUED = "QUEUED"
            WORKING = "WORKING"
            REJECTED = "REJECTED"
            PENDING_CANCEL = "PENDING_CANCEL"
            CANCELED = "CANCELED"
            PENDING_REPLACE = "PENDING_REPLACE"
            REPLACED = "REPLACED"
            FILLED = "FILLED"
            EXPIRED = "EXPIRED"
            NEW = "NEW"
            AWAITING_RELEASE_TIME = "AWAITING_RELEASE_TIME"
            PENDING_ACKNOWLEDGEMENT = "PENDING_ACKNOWLEDGEMENT"
            PENDING_RECALL = "PENDING_RECALL"
            UNKNOWN = "UNKNOWN"


class Utils:
    """Drop-in replacement for schwab.utils.Utils."""

    def __init__(self, client: Any, account_hash: str) -> None:
        self.client = client
        self.account_hash = account_hash

    @staticmethod
    def extract_order_id(order_response: CompatResponse) -> str | None:
        loc = order_response.headers.get("Location") or order_response.headers.get("location")
        if not loc:
            return None
        return loc.rstrip("/").split("/")[-1]


class SchwabCompatClient:
    """Schwab-shaped HTTP client that delegates to publicdotcom-py + ExecutionGuard."""

    Account = Client.Account
    Options = Client.Options
    Order = Client.Order

    def __init__(
        self,
        sdk_client: Any,
        *,
        default_account_id: str | None = None,
        guard_config: GuardConfig | None = None,
        clock: Any | None = None,
    ) -> None:
        self.sdk = sdk_client
        self.default_account_id = default_account_id
        self.guard = ExecutionGuard(sdk_client, config=guard_config, clock=clock)
        self._last_guard_result: Any = None

    def close(self) -> None:
        if hasattr(self.sdk, "close"):
            self.sdk.close()

    def token_age(self) -> float:
        """Public mints and auto-refreshes tokens via API key — no 7-day OAuth expiry."""
        return 0.0

    def _resolve_account_id(self, account_hash: str | None = None) -> str:
        if account_hash:
            return account_hash
        if self.default_account_id:
            return self.default_account_id
        accts = self.sdk.get_accounts().accounts
        if not accts:
            raise MigrationError("No Public.com accounts found for this API key.")
        self.default_account_id = accts[0].account_id
        return self.default_account_id

    # --- Accounts & Portfolio ---

    def get_account_numbers(self) -> CompatResponse:
        accts = self.sdk.get_accounts().accounts
        payload = [
            {"accountNumber": a.account_id, "hashValue": a.account_id} for a in accts
        ]
        return CompatResponse(200, payload)

    def get_account(
        self,
        account_hash: str,
        *,
        fields: Any = None,
    ) -> CompatResponse:
        acct = self._resolve_account_id(account_hash)
        include_positions = True
        if fields is not None:
            field_vals = {
                str(f.value if hasattr(f, "value") else f).lower()
                for f in (fields if isinstance(fields, (list, tuple, set)) else [fields])
            }
            include_positions = "positions" in field_vals
        portfolio = self.sdk.get_portfolio(account_id=acct)
        return CompatResponse(
            200, portfolio_to_schwab_account(portfolio, include_positions=include_positions)
        )

    def get_accounts(self, *, fields: Any = None) -> CompatResponse:
        accts = self.sdk.get_accounts().accounts
        out = [self.get_account(a.account_id, fields=fields).json() for a in accts]
        return CompatResponse(200, out)

    # --- Quotes & Price History ---

    def get_quote(self, symbol: str, *, fields: Any = None) -> CompatResponse:
        return self.get_quotes([symbol], fields=fields)

    def get_quotes(
        self,
        symbols: Iterable[str],
        *,
        fields: Any = None,
        indicative: bool | None = None,
    ) -> CompatResponse:
        acct = self._resolve_account_id()
        sym_list = [symbols] if isinstance(symbols, str) else list(symbols)
        instruments = []
        original_by_pub: dict[str, str] = {}
        for raw in sym_list:
            clean, itype = normalize_underlying(raw)
            instruments.append(OrderInstrument(symbol=clean, type=itype))
            original_by_pub[clean] = raw

        quotes = self.sdk.get_quotes(instruments, account_id=acct)
        payload: dict[str, Any] = {}
        for q in quotes:
            pub_sym = q.instrument.symbol
            key = original_by_pub.get(pub_sym, pub_sym)
            payload[key] = quote_to_schwab_quote(q)
        return CompatResponse(200, payload)

    def get_price_history_every_day(self, symbol: str, **kwargs: Any) -> CompatResponse:
        return self._get_bars_as_candles(symbol, BarPeriod.YEAR, BarAggregation.ONE_DAY)

    def get_price_history_every_five_minutes(self, symbol: str, **kwargs: Any) -> CompatResponse:
        return self._get_bars_as_candles(symbol, BarPeriod.DAY, BarAggregation.FIVE_MINUTES)

    def get_price_history_every_minute(self, symbol: str, **kwargs: Any) -> CompatResponse:
        return self._get_bars_as_candles(symbol, BarPeriod.DAY, BarAggregation.ONE_MINUTE)

    def _get_bars_as_candles(
        self,
        symbol: str,
        period: BarPeriod,
        aggregation: BarAggregation,
    ) -> CompatResponse:
        clean, itype = normalize_underlying(symbol)
        bars_resp = self.sdk.get_bars(
            clean, period, instrument_type=itype, aggregation=aggregation
        )
        reg = getattr(bars_resp, "regular_market", None)
        candles = []
        for b in getattr(reg, "bars", None) or []:
            ts = getattr(b, "timestamp", None)
            ms = int(ts.timestamp() * 1000) if ts is not None and hasattr(ts, "timestamp") else 0
            candles.append(
                {
                    "datetime": ms,
                    "open": float(b.open),
                    "high": float(b.high),
                    "low": float(b.low),
                    "close": float(b.close),
                    "volume": int(b.volume),
                }
            )
        return CompatResponse(200, {"symbol": symbol, "candles": candles, "empty": not candles})

    # --- Option Chains ---

    def get_option_chain(
        self,
        symbol: str,
        *,
        contract_type: Any = "ALL",
        strike_count: int | None = None,
        include_underlying_quote: bool | None = True,
        from_date: dt.date | dt.datetime | str | None = None,
        to_date: dt.date | dt.datetime | str | None = None,
        strike: float | None = None,
        max_expirations: int = 8,
        **ignored_kwargs: Any,
    ) -> CompatResponse:
        """Schwab's option chain JSON for up to ``max_expirations`` expirations.

        ``from_date`` and ``to_date`` bound the expirations, both days included. Like
        schwab-py, they take a date or a datetime (only its date counts); the shim also
        accepts an ISO date string, which schwab-py refuses.
        """
        acct = self._resolve_account_id()
        clean_sym, itype = normalize_underlying(symbol)
        inst = OrderInstrument(symbol=clean_sym, type=itype)

        exp_resp = self.sdk.get_option_expirations(
            OptionExpirationsRequest(instrument=inst), account_id=acct
        )
        all_exps = list(getattr(exp_resp, "expirations", []) or [])

        start_d = _as_day(from_date)
        end_d = _as_day(to_date)

        selected_exps: list[str] = []
        for e in all_exps:
            ed = dt.date.fromisoformat(e)
            if start_d and ed < start_d:
                continue
            if end_d and ed > end_d:
                continue
            selected_exps.append(e)
            if len(selected_exps) >= max_expirations:
                break

        und_quote = None
        if include_underlying_quote:
            quotes = self.sdk.get_quotes([inst], account_id=acct)
            und_quote = quotes[0] if quotes else None

        chains_by_exp: dict[str, Any] = {}
        for exp_str in selected_exps:
            chains_by_exp[exp_str] = self._call_with_retry(
                lambda e=exp_str: self.sdk.get_option_chain(
                    OptionChainRequest(instrument=inst, expiration_date=e),
                    account_id=acct,
                )
            )

        ctype_str = (
            contract_type.value if hasattr(contract_type, "value") else str(contract_type or "ALL")
        )
        today = getattr(self.sdk, "today", None) or dt.date.today()
        payload = chains_to_schwab_option_chain(
            symbol=symbol,
            chains_by_expiration=chains_by_exp,
            underlying_quote=und_quote,
            contract_type=ctype_str,
            strike_count=strike_count,
            strike=strike,
            today=today,
        )
        return CompatResponse(200, payload)

    # --- Orders ---

    def preview_order(self, account_hash: str, order_spec: Any) -> CompatResponse:
        acct = self._resolve_account_id(account_hash)
        translated = translate_schwab_order(order_spec)
        preflight = self.guard.preflight_translated(translated, account_id=acct)
        return CompatResponse(200, preflight_to_schwab_preview(preflight))

    @staticmethod
    def _order_headers(acct: str, result: Any) -> dict[str, str]:
        return {
            "Location": f"https://api.public.com/userapigateway/trading/{acct}/order/{result.order_id}",
            "X-Public-Dry-Run": "true" if result.dry_run else "false",
        }

    def place_order(self, account_hash: str, order_spec: Any) -> CompatResponse:
        acct = self._resolve_account_id(account_hash)
        translated = translate_schwab_order(order_spec)
        result = self.guard.submit_translated(translated, account_id=acct, raise_on_dry_run=False)
        self._last_guard_result = result
        return CompatResponse(201, None, headers=self._order_headers(acct, result))

    def get_order(self, order_id: str, account_hash: str) -> CompatResponse:
        """Read one order. An unknown id returns a 404 response, as schwab-py does."""
        acct = self._resolve_account_id(account_hash)
        try:
            order = self.guard.get_order(order_id, account_id=acct)
        except NotFoundError as exc:
            return CompatResponse(
                404,
                {"error": f"Order {order_id} not found: {exc}"},
                url=f"https://api.public.com/userapigateway/trading/{acct}/order/{order_id}",
            )
        return CompatResponse(200, order_to_schwab_order(order))

    def get_orders_for_account(
        self,
        account_hash: str,
        *,
        max_results: int | None = None,
        from_entered_datetime: dt.datetime | dt.date | None = None,
        to_entered_datetime: dt.datetime | dt.date | None = None,
        status: Any = None,
    ) -> CompatResponse:
        """List orders like schwab-py: entered in the last 60 days unless a window is given.

        ``status`` returns exactly the orders that get_order reports with that status
        (WORKING includes partially filled orders). A status Public never reports, such as
        AWAITING_STOP_CONDITION, matches nothing. Dry-run orders come first, then real
        orders, each newest first. Like schwab-py, ``max_results`` of 0 or None means no limit.
        """
        if max_results is not None and max_results < 0:
            raise ValueError(f"max_results must be 0 or more, got {max_results}.")
        acct = self._resolve_account_id(account_hash)
        # The guard's clock, which also stamps dry-run orders, so both agree on the window.
        now = _as_utc(self.guard.now())
        start = _as_utc(from_entered_datetime) if from_entered_datetime else now - dt.timedelta(days=60)
        # No upper bound unless asked: nothing is entered in the future.
        end = _as_utc(to_entered_datetime) if to_entered_datetime else None
        wanted = str(getattr(status, "value", status)).upper() if status else None
        pub_statuses: list[Any] = public_statuses_for_schwab(wanted) if wanted else [None]
        if OrderStatus.UNKNOWN in pub_statuses:
            # Public cannot search for UNKNOWN (the SDK's name for any status it does not
            # know): list everything and keep what reads back as UNKNOWN below.
            pub_statuses = [None]

        real: dict[str, Any] = {}
        for pub in pub_statuses:
            req = OrderSearchRequest(status=pub, created_after=start, created_before=end)
            resp = self.sdk.search_orders(req, account_id=acct)
            # publicdotcom-py returns a list of OrderV2; accept an object with .orders as well.
            found = resp if isinstance(resp, list) else (getattr(resp, "orders", None) or [])
            for order in found:
                real.setdefault(str(getattr(order, "order_id", id(order))), order)

        sim_ids = self.guard.simulated_order_ids(acct)
        orders: list[dict[str, Any]] = []
        for order_id in sim_ids:
            view = self.guard.get_order(order_id, account_id=acct)
            if _in_window(getattr(view, "created_at", None), start, end):
                orders.append(order_to_schwab_order(view))
        # A real order with a dry-run view (cancelled or replaced in dry-run) shows as the view.
        # Several status searches are merged, so sort them again: newest first, like Schwab.
        real_orders = sorted(
            (o for oid, o in real.items() if oid not in sim_ids), key=_created_sort_key, reverse=True
        )
        orders += [order_to_schwab_order(o) for o in real_orders]
        if wanted:
            orders = [o for o in orders if o["status"] == wanted]
        if max_results:
            orders = orders[:max_results]
        return CompatResponse(200, orders)

    def cancel_order(self, order_id: str, account_hash: str) -> CompatResponse:
        """Cancel an order. In dry-run mode a real order is left untouched at Public."""
        acct = self._resolve_account_id(account_hash)
        result = self.guard.cancel_order(order_id, account_id=acct)
        self._last_guard_result = result
        return CompatResponse(
            200,
            {"orderId": order_id, "status": "PENDING_CANCEL"},
            headers={"X-Public-Dry-Run": "true" if result.dry_run else "false"},
        )

    def replace_order(
        self, account_hash: str, order_id: str, order_spec: Any
    ) -> CompatResponse:
        """Replace an open order. See ExecutionGuard.replace_translated for the live behaviour.

        The Location header carries the id of the order that is working now, so keep using
        Utils.extract_order_id(resp) after every replace. Unlike at Schwab, that can be the
        same id: an atomic replace normally keeps the order's id. A cancel-then-place gives
        a new id, and the original reads back CANCELED and cannot be replaced again.
        """
        acct = self._resolve_account_id(account_hash)
        translated = translate_schwab_order(order_spec)
        result = self.guard.replace_translated(order_id, translated, account_id=acct)
        self._last_guard_result = result
        return CompatResponse(201, None, headers=self._order_headers(acct, result))

    @staticmethod
    def _call_with_retry(fn: Any, *, max_attempts: int = 3) -> Any:
        for attempt in range(max_attempts):
            try:
                return fn()
            except Exception as exc:
                retry_after = getattr(exc, "retry_after", None)
                if retry_after is not None and attempt < max_attempts - 1:
                    time.sleep(min(float(retry_after), 5.0))
                    continue
                raise


def _as_day(value: dt.date | dt.datetime | str | None) -> dt.date | None:
    """A chain date bound as a date. schwab-py sends a datetime's own date (no time zone change)."""
    if isinstance(value, str):
        return dt.date.fromisoformat(value)
    if isinstance(value, dt.datetime):
        return value.date()
    return value


def _as_utc(value: dt.datetime | dt.date) -> dt.datetime:
    """Like schwab-py: a date means midnight, and a naive datetime is taken as UTC."""
    if not isinstance(value, dt.datetime):
        return dt.datetime(value.year, value.month, value.day, tzinfo=dt.timezone.utc)
    return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)


def _created_sort_key(order: Any) -> dt.datetime:
    created = getattr(order, "created_at", None)
    if isinstance(created, dt.datetime):
        return _as_utc(created)
    return dt.datetime.min.replace(tzinfo=dt.timezone.utc)  # undated orders go last


def _in_window(created: Any, start: dt.datetime, end: dt.datetime | None) -> bool:
    if not isinstance(created, dt.datetime):
        return True
    created = _as_utc(created)
    return start <= created and (end is None or created <= end)


def _resolve_secret_key(explicit_key: str | None = None) -> str:
    key = (
        explicit_key
        or os.environ.get("PUBLIC_API_SECRET_KEY")
        or os.environ.get("PUBLIC_COM_SECRET")
    )
    if not key:
        raise MigrationError(
            "Missing Public.com API secret key. Set PUBLIC_API_SECRET_KEY (or PUBLIC_COM_SECRET). "
            "Generate a key at https://public.com/settings/v2/api."
        )
    return key


def easy_client(
    api_key: str | None = None,
    app_secret: str | None = None,
    callback_url: str | None = None,
    token_path: str | None = None,
    *,
    public_api_secret_key: str | None = None,
    account_id: str | None = None,
    guard_config: GuardConfig | None = None,
    validity_minutes: int = 60,
    sdk_client: Any | None = None,
    clock: Any | None = None,
    **ignored_kwargs: Any,
) -> SchwabCompatClient:
    """Drop-in replacement for schwab.auth.easy_client().

    Accepts and ignores Schwab OAuth arguments (api_key, app_secret, callback_url,
    token_path) so existing bot startup code works with a single import-line change.
    ``clock`` is passed to the guard: a callable returning a timezone-aware datetime
    (a naive one raises TypeError).
    """
    acct = account_id or os.environ.get("PUBLIC_ACCOUNT_ID") or os.environ.get("PUBLIC_COM_ACCOUNT_ID")
    if sdk_client is None:
        secret = _resolve_secret_key(public_api_secret_key)
        cfg = PublicApiClientConfiguration(default_account_number=acct)
        sdk_client = PublicApiClient(
            ApiKeyAuthConfig(api_secret_key=secret, validity_minutes=validity_minutes),
            config=cfg,
        )
    return SchwabCompatClient(
        sdk_client,
        default_account_id=acct,
        guard_config=guard_config,
        clock=clock,
    )


def client_from_token_file(
    token_path: str,
    api_key: str | None = None,
    app_secret: str | None = None,
    **kwargs: Any,
) -> SchwabCompatClient:
    """Drop-in replacement for schwab.auth.client_from_token_file()."""
    return easy_client(api_key=api_key, app_secret=app_secret, token_path=token_path, **kwargs)


def client_from_login_flow(
    api_key: str | None = None,
    app_secret: str | None = None,
    callback_url: str | None = None,
    token_path: str | None = None,
    **kwargs: Any,
) -> SchwabCompatClient:
    """Drop-in replacement for schwab.auth.client_from_login_flow()."""
    return easy_client(
        api_key=api_key,
        app_secret=app_secret,
        callback_url=callback_url,
        token_path=token_path,
        **kwargs,
    )


def client_from_manual_flow(
    api_key: str | None = None,
    app_secret: str | None = None,
    callback_url: str | None = None,
    token_path: str | None = None,
    **kwargs: Any,
) -> SchwabCompatClient:
    """Drop-in replacement for schwab.auth.client_from_manual_flow()."""
    return easy_client(
        api_key=api_key,
        app_secret=app_secret,
        callback_url=callback_url,
        token_path=token_path,
        **kwargs,
    )
