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
    PublicApiClient,
    PublicApiClientConfiguration,
)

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
from public_bot_migrate.translate.status import schwab_status_to_public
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
            WORKING = "WORKING"
            FILLED = "FILLED"
            CANCELED = "CANCELED"
            PENDING_CANCEL = "PENDING_CANCEL"
            REJECTED = "REJECTED"
            EXPIRED = "EXPIRED"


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
        from_date: dt.date | str | None = None,
        to_date: dt.date | str | None = None,
        strike: float | None = None,
        max_expirations: int = 8,
        **ignored_kwargs: Any,
    ) -> CompatResponse:
        acct = self._resolve_account_id()
        clean_sym, itype = normalize_underlying(symbol)
        inst = OrderInstrument(symbol=clean_sym, type=itype)

        exp_resp = self.sdk.get_option_expirations(
            OptionExpirationsRequest(instrument=inst), account_id=acct
        )
        all_exps = list(getattr(exp_resp, "expirations", []) or [])

        start_d = dt.date.fromisoformat(from_date) if isinstance(from_date, str) else from_date
        end_d = dt.date.fromisoformat(to_date) if isinstance(to_date, str) else to_date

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

    def place_order(self, account_hash: str, order_spec: Any) -> CompatResponse:
        acct = self._resolve_account_id(account_hash)
        translated = translate_schwab_order(order_spec)
        result = self.guard.submit_translated(translated, account_id=acct, raise_on_dry_run=False)
        self._last_guard_result = result
        headers = {
            "Location": f"https://api.public.com/userapigateway/trading/{acct}/order/{result.order_id}",
            "X-Public-Dry-Run": "true" if result.dry_run else "false",
        }
        return CompatResponse(201, None, headers=headers)

    def get_order(self, order_id: str, account_hash: str) -> CompatResponse:
        acct = self._resolve_account_id(account_hash)
        order = self.sdk.get_order(order_id=order_id, account_id=acct)
        return CompatResponse(200, order_to_schwab_order(order))

    def get_orders_for_account(
        self,
        account_hash: str,
        *,
        max_results: int | None = None,
        status: Any = None,
        **ignored_kwargs: Any,
    ) -> CompatResponse:
        acct = self._resolve_account_id(account_hash)
        pub_status = schwab_status_to_public(status) if status else None
        req = OrderSearchRequest(status=pub_status) if pub_status else OrderSearchRequest()
        resp = self.sdk.search_orders(req, account_id=acct)
        orders = [order_to_schwab_order(o) for o in (getattr(resp, "orders", []) or [])]
        if max_results is not None:
            orders = orders[:max_results]
        return CompatResponse(200, orders)

    def cancel_order(self, order_id: str, account_hash: str) -> CompatResponse:
        acct = self._resolve_account_id(account_hash)
        self.sdk.cancel_order(order_id=order_id, account_id=acct)
        return CompatResponse(200, {"orderId": order_id, "status": "PENDING_CANCEL"})

    def replace_order(
        self, account_hash: str, order_id: str, order_spec: Any
    ) -> CompatResponse:
        self.cancel_order(order_id, account_hash)
        return self.place_order(account_hash, order_spec)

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
    **ignored_kwargs: Any,
) -> SchwabCompatClient:
    """Drop-in replacement for schwab.auth.easy_client().

    Accepts and ignores Schwab OAuth arguments (api_key, app_secret, callback_url,
    token_path) so existing bot startup code works with a single import-line change.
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
