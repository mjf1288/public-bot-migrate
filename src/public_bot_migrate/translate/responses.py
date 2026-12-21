"""Translate Public.com SDK response models into Schwab-shaped JSON dicts."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from public_bot_migrate.exceptions import MigrationError
from public_bot_migrate.translate.status import public_status_to_schwab
from public_bot_migrate.translate.symbols import (
    is_day_order,
    order_symbols,
    parse_option_symbol,
    to_schwab_option_symbol,
)


def _f(value: Decimal | float | int | str | None, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def portfolio_to_schwab_account(
    portfolio: Any,
    *,
    include_positions: bool = True,
) -> dict[str, Any]:
    """Convert a Public Portfolio model into Schwab's `get_account` JSON shape."""
    bp = getattr(portfolio, "buying_power", None)
    buying_power = _f(getattr(bp, "buying_power", None))
    options_bp = _f(getattr(bp, "options_buying_power", None), buying_power)
    cash = _f(getattr(portfolio, "cash", None))
    total_val = _f(getattr(portfolio, "total_account_value", None))

    account_type_raw = str(getattr(portfolio, "account_type", "MARGIN")).upper()
    schwab_type = "MARGIN" if "MARGIN" in account_type_raw else "CASH"

    sec_acct: dict[str, Any] = {
        "type": schwab_type,
        "accountNumber": getattr(portfolio, "account_id", ""),
        "currentBalances": {
            "buyingPower": buying_power,
            "availableFunds": options_bp,
            "cashBalance": cash,
            "liquidationValue": total_val,
            "equity": total_val,
        },
    }

    if include_positions:
        positions_out: list[dict[str, Any]] = []
        for pos in getattr(portfolio, "positions", []) or []:
            qty = _f(getattr(pos, "quantity", 0))
            inst = getattr(pos, "instrument", None)
            sym = getattr(inst, "symbol", "")
            inst_type = str(getattr(inst, "type", "EQUITY")).upper()
            asset_type = "OPTION" if "OPTION" in inst_type else "EQUITY"
            cost_basis = getattr(pos, "cost_basis", None)
            avg_price = _f(getattr(cost_basis, "unit_cost", None))
            mkt_val = _f(getattr(pos, "current_value", None))

            positions_out.append(
                {
                    "longQuantity": qty if qty > 0 else 0.0,
                    "shortQuantity": abs(qty) if qty < 0 else 0.0,
                    "averagePrice": avg_price,
                    "marketValue": mkt_val,
                    "instrument": {
                        "assetType": asset_type,
                        "symbol": sym,
                    },
                }
            )
        sec_acct["positions"] = positions_out

    return {"securitiesAccount": sec_acct}


def quote_to_schwab_quote(quote: Any) -> dict[str, Any]:
    """Convert a Public Quote model into Schwab's `get_quote` per-symbol entry."""
    inst = getattr(quote, "instrument", None)
    sym = getattr(inst, "symbol", "")
    bid = _f(getattr(quote, "bid", None))
    ask = _f(getattr(quote, "ask", None))
    last = _f(getattr(quote, "last", None))
    mark = round((bid + ask) / 2.0, 4) if (bid > 0 and ask > 0) else last
    prev_close = _f(getattr(quote, "previous_close", None))
    vol = int(getattr(quote, "volume", None) or 0)
    oi = int(getattr(quote, "open_interest", None) or 0)

    entry: dict[str, Any] = {
        "symbol": sym,
        "quote": {
            "bidPrice": bid,
            "askPrice": ask,
            "lastPrice": last,
            "mark": mark,
            "closePrice": prev_close,
            "totalVolume": vol,
            "openInterest": oi,
        },
    }

    opt = getattr(quote, "option_details", None)
    if opt is not None:
        greeks = getattr(opt, "greeks", None)
        entry["quote"].update(
            {
                "strikePrice": _f(getattr(opt, "strike_price", None)),
                "delta": _f(getattr(greeks, "delta", None)) if greeks else 0.0,
                "gamma": _f(getattr(greeks, "gamma", None)) if greeks else 0.0,
                "theta": _f(getattr(greeks, "theta", None)) if greeks else 0.0,
                "vega": _f(getattr(greeks, "vega", None)) if greeks else 0.0,
                "rho": _f(getattr(greeks, "rho", None)) if greeks else 0.0,
                "volatility": _f(getattr(greeks, "implied_volatility", None)) * 100.0
                if greeks and getattr(greeks, "implied_volatility", None) is not None
                else 0.0,
            }
        )

    return entry


def chains_to_schwab_option_chain(
    *,
    symbol: str,
    chains_by_expiration: dict[str, Any],
    underlying_quote: Any | None = None,
    contract_type: str = "ALL",
    strike_count: int | None = None,
    strike: float | None = None,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """Build Schwab's `get_option_chain` JSON structure from Public per-expiration chains."""
    ref_day = today or dt.date.today()
    und_price = _f(getattr(underlying_quote, "last", None)) if underlying_quote else 0.0
    if und_price == 0.0 and underlying_quote is not None:
        bid = _f(getattr(underlying_quote, "bid", None))
        ask = _f(getattr(underlying_quote, "ask", None))
        und_price = (bid + ask) / 2.0

    call_map: dict[str, dict[str, list[dict[str, Any]]]] = {}
    put_map: dict[str, dict[str, list[dict[str, Any]]]] = {}

    ctype = contract_type.upper()
    want_calls = ctype in {"ALL", "CALL"}
    want_puts = ctype in {"ALL", "PUT"}

    for exp_str, chain in sorted(chains_by_expiration.items()):
        exp_date = dt.date.fromisoformat(exp_str)
        dte = max((exp_date - ref_day).days, 0)
        exp_key = f"{exp_str}:{dte}"

        if want_calls:
            calls = _filter_contracts(
                getattr(chain, "calls", []) or [],
                und_price=und_price,
                strike_count=strike_count,
                exact_strike=strike,
            )
            if calls:
                call_map[exp_key] = _contracts_by_strike(calls, dte=dte, put_call="CALL")

        if want_puts:
            puts = _filter_contracts(
                getattr(chain, "puts", []) or [],
                und_price=und_price,
                strike_count=strike_count,
                exact_strike=strike,
            )
            if puts:
                put_map[exp_key] = _contracts_by_strike(puts, dte=dte, put_call="PUT")

    result: dict[str, Any] = {
        "symbol": symbol,
        "status": "SUCCESS",
        "underlyingPrice": und_price,
        "callExpDateMap": call_map,
        "putExpDateMap": put_map,
    }
    if underlying_quote is not None:
        result["underlying"] = quote_to_schwab_quote(underlying_quote)["quote"]
    return result


def _contract_strike(contract: Any) -> float:
    opt = getattr(contract, "option_details", None)
    if opt is not None and getattr(opt, "strike_price", None) is not None:
        return _f(opt.strike_price)
    sym = getattr(getattr(contract, "instrument", None), "symbol", "")
    try:
        return float(parse_option_symbol(sym).strike)
    except Exception:
        return 0.0


def _filter_contracts(
    contracts: list[Any],
    *,
    und_price: float,
    strike_count: int | None,
    exact_strike: float | None,
) -> list[Any]:
    if exact_strike is not None:
        return [c for c in contracts if abs(_contract_strike(c) - exact_strike) < 1e-6]
    if strike_count is None or strike_count <= 0 or not contracts:
        return list(contracts)
    if und_price > 0:
        ranked = sorted(contracts, key=lambda c: abs(_contract_strike(c) - und_price))
        return sorted(ranked[:strike_count], key=_contract_strike)
    return list(contracts[:strike_count])


def _contracts_by_strike(
    contracts: list[Any],
    *,
    dte: int,
    put_call: str,
) -> dict[str, list[dict[str, Any]]]:
    by_strike: dict[str, list[dict[str, Any]]] = {}
    for c in contracts:
        sym = getattr(getattr(c, "instrument", None), "symbol", "")
        strike_val = _contract_strike(c)
        strike_key = f"{strike_val:.1f}"
        bid = _f(getattr(c, "bid", None))
        ask = _f(getattr(c, "ask", None))
        last = _f(getattr(c, "last", None))
        opt = getattr(c, "option_details", None)
        mid = _f(getattr(opt, "mid_price", None)) if opt else 0.0
        mark = mid if mid > 0 else (round((bid + ask) / 2.0, 4) if (bid > 0 and ask > 0) else last)
        greeks = getattr(opt, "greeks", None) if opt else None
        iv_raw = getattr(greeks, "implied_volatility", None) if greeks else None

        by_strike.setdefault(strike_key, []).append(
            {
                "putCall": put_call,
                "symbol": sym,
                "bid": bid,
                "ask": ask,
                "last": last,
                "mark": mark,
                "strikePrice": strike_val,
                "daysToExpiration": dte,
                "totalVolume": int(getattr(c, "volume", None) or 0),
                "openInterest": int(getattr(c, "open_interest", None) or 0),
                "delta": _f(getattr(greeks, "delta", None)) if greeks else 0.0,
                "gamma": _f(getattr(greeks, "gamma", None)) if greeks else 0.0,
                "theta": _f(getattr(greeks, "theta", None)) if greeks else 0.0,
                "vega": _f(getattr(greeks, "vega", None)) if greeks else 0.0,
                "rho": _f(getattr(greeks, "rho", None)) if greeks else 0.0,
                "volatility": round(_f(iv_raw) * 100.0, 4) if iv_raw is not None else 0.0,
            }
        )
    return by_strike


# Orders read back from Public report REGULAR / REST_OF_DAY / TWENTY_FOUR_HOURS
# (OrderMarketSession); dry-run views carry the request's CORE / EXTENDED / TWENTY_FOUR_HOURS.
# TWENTY_FOUR_HOURS has no Schwab equivalent: it reads back as session "TWENTY_FOUR_HOURS",
# which is not a Schwab value. parse_schwab_order maps it back, so a read-back 24-hour order is
# re-placed as a 24-hour order rather than as a regular-hours one. UNKNOWN reads back with no
# session.
_SCHWAB_SESSIONS = {
    "CORE": "NORMAL",
    "REGULAR": "NORMAL",
    "EXTENDED": "SEAMLESS",
    "REST_OF_DAY": "SEAMLESS",
    "TWENTY_FOUR_HOURS": "TWENTY_FOUR_HOURS",
}


def _schwab_symbol(symbol: Any, is_option: bool) -> str:
    """Option symbols in Schwab's padded OSI, as the bot placed them (SPX reads back as SPXW)."""
    text = str(symbol or "")
    if not is_option or not text:
        return text
    try:
        return to_schwab_option_symbol(text)
    except MigrationError:
        return text


def _enum_str(value: Any) -> str:
    return str(getattr(value, "value", value) or "").upper()


def _schwab_instruction(side: Any, open_close: Any, *, is_option: bool) -> str:
    """Map Public side + open/close to Schwab's instruction vocabulary."""
    s = _enum_str(side)
    oc = _enum_str(open_close)
    if is_option:
        return f"{s}_TO_{oc}" if oc else s
    if s == "SELL" and oc == "OPEN":
        return "SELL_SHORT"
    if s == "BUY" and oc == "CLOSE":
        return "BUY_TO_COVER"
    return s


def _ny_day(at: dt.datetime) -> dt.date:
    aware = at if at.tzinfo else at.replace(tzinfo=dt.timezone.utc)
    return aware.astimezone(ZoneInfo("America/New_York")).date()


def order_to_schwab_order(order: Any) -> dict[str, Any]:
    """Convert a Public Order model into Schwab's `get_order` JSON dict.

    Multi-leg orders come back the way Schwab reports them: a positive price with
    orderType NET_CREDIT or NET_DEBIT (Public signs credits negative), and each leg's
    quantity in contracts or shares rather than as a ratio.

    Like Schwab's, the result carries orderStrategyType ("SINGLE"), complexOrderStrategyType
    ("NONE" for one leg; "CUSTOM" for several, as Public does not report a strategy) and each
    leg's orderLegType, which schwab.contrib.orders.construct_repeat_order needs.

    The result never carries a term parse_schwab_order refuses (childOrderStrategies,
    specialInstruction, price links, activationPrice, a non-standard stopType, an AM or PM
    session, an unknown key), so a bot can read an order back and replace it. A Public 24-hour
    equity order reads back with session "TWENTY_FOUR_HOURS", which is not a Schwab session
    value: parse_schwab_order accepts it, but schwab-py's Session enum (and so
    construct_repeat_order) does not.
    """
    inst = getattr(order, "instrument", None)
    legs_in = getattr(order, "legs", None) or []
    schwab_legs: list[dict[str, Any]] = []
    order_qty = _f(getattr(order, "quantity", 0))
    raw_limit = getattr(order, "limit_price", None)
    order_type = _enum_str(getattr(order, "type", "LIMIT")) or "LIMIT"
    price = _f(raw_limit)

    if legs_in:
        for leg in legs_in:
            leg_inst = getattr(leg, "instrument", None)
            ltype = _enum_str(getattr(leg_inst, "type", "OPTION"))
            is_option = "OPTION" in ltype
            ratio = _f(getattr(leg, "ratio_quantity", 1), 1.0) or 1.0
            schwab_legs.append(
                {
                    "instruction": _schwab_instruction(
                        getattr(leg, "side", ""),
                        getattr(leg, "open_close_indicator", None),
                        is_option=is_option,
                    ),
                    "quantity": ratio * order_qty,
                    "orderLegType": "OPTION" if is_option else "EQUITY",
                    "instrument": {
                        "assetType": "OPTION" if is_option else "EQUITY",
                        "symbol": _schwab_symbol(getattr(leg_inst, "symbol", ""), is_option),
                    },
                }
            )
        if raw_limit is not None and order_type == "LIMIT":
            if price < 0:
                order_type, price = "NET_CREDIT", abs(price)
            elif price > 0:
                order_type = "NET_DEBIT"
    else:
        itype = _enum_str(getattr(inst, "type", "EQUITY"))
        is_option = "OPTION" in itype
        schwab_legs.append(
            {
                "instruction": _schwab_instruction(
                    getattr(order, "side", ""),
                    getattr(order, "open_close_indicator", None),
                    is_option=is_option,
                ),
                "quantity": order_qty,
                "orderLegType": "OPTION" if is_option else "EQUITY",
                "instrument": {
                    "assetType": "OPTION" if is_option else "EQUITY",
                    "symbol": _schwab_symbol(getattr(inst, "symbol", ""), is_option),
                },
            }
        )

    filled = _f(getattr(order, "filled_quantity", 0))
    out: dict[str, Any] = {
        "orderId": getattr(order, "order_id", ""),
        "status": public_status_to_schwab(getattr(order, "status", "UNKNOWN")),
        "orderStrategyType": "SINGLE",
        # Public does not report a strategy, so a multi-leg order reads back as CUSTOM.
        "complexOrderStrategyType": "CUSTOM" if len(legs_in) > 1 else "NONE",
        "orderType": order_type,
        "quantity": order_qty,
        "filledQuantity": filled,
        "remainingQuantity": max(order_qty - filled, 0.0),
        "price": price,
        "averagePrice": _f(getattr(order, "average_price", None)),
        "orderLegCollection": schwab_legs,
    }

    created = getattr(order, "created_at", None)
    if isinstance(created, dt.datetime):  # Schwab's format, e.g. 2026-12-17T15:00:00+0000
        utc = created if created.tzinfo else created.replace(tzinfo=dt.timezone.utc)
        out["enteredTime"] = utc.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S%z")

    # Fields a bot needs to read an order back and replace it without changing its terms.
    expiration = getattr(order, "expiration", None)
    tif = _enum_str(getattr(expiration, "time_in_force", None))
    sent = created if isinstance(created, dt.datetime) else None
    if tif == "DAY" or (sent is not None and is_day_order(expiration, order_symbols(order), _ny_day(sent))):
        out["duration"] = "DAY"  # also a same-day option order, which Public reports as GTD
    elif tif == "GTD":
        # Public has no GTC; the kit sends Schwab GTC as GTD, so it reads back as GTC.
        out["duration"] = "GOOD_TILL_CANCEL"
        exp_time = getattr(expiration, "expiration_time", None)
        if exp_time is not None and hasattr(exp_time, "isoformat"):
            out["cancelTime"] = exp_time.isoformat()
    stop_price = getattr(order, "stop_price", None)
    if stop_price is not None:
        out["stopPrice"] = _f(stop_price)
    session = _SCHWAB_SESSIONS.get(_enum_str(getattr(order, "equity_market_session", None)))
    if session:
        out["session"] = session
    if getattr(order, "dry_run", False):
        out["dryRun"] = True
        if getattr(order, "replaced_by", None):
            out["replacedBy"] = order.replaced_by
    return out


def preflight_to_schwab_preview(preflight: Any) -> dict[str, Any]:
    """Convert a Public PreflightResponse / PreflightMultiLegResponse into Schwab preview JSON."""
    est_cost = _f(getattr(preflight, "estimated_cost", None))
    bpr = _f(getattr(preflight, "buying_power_requirement", None))
    commission = _f(getattr(preflight, "estimated_commission", None))
    index_fee = _f(getattr(preflight, "estimated_index_option_fee", None))
    order_val = _f(getattr(preflight, "order_value", None))
    strategy_name = getattr(preflight, "strategy_name", None)
    rebate_obj = getattr(preflight, "estimated_order_rebate", None)
    rebate = _f(getattr(rebate_obj, "estimated_option_rebate", None)) if rebate_obj else 0.0

    return {
        "orderStrategy": {
            "status": "ACCEPTED",
            "strategyName": strategy_name,
            "orderValue": order_val,
        },
        "orderBalance": {
            "orderValue": order_val,
            "projectedCommission": commission + index_fee,
            "estimatedCost": est_cost,
            "buyingPowerRequirement": bpr,
            "estimatedOptionRebate": rebate,
        },
    }
