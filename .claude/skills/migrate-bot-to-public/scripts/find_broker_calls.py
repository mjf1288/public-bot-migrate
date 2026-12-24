#!/usr/bin/env python3
"""List a trading bot's broker touchpoints: which broker, which library, and where it
authenticates, reads, places, cancels, replaces and streams.

    python find_broker_calls.py path/to/bot_or_folder [--json]

It reads files as text and never imports or runs the bot. The output is a starting point
for the migration inventory, not the inventory itself: bots wrap broker calls in their own
helpers, so read the code around every hit, and search for callers of those helpers.
Standard library only (Python 3.8+).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

# Each broker: patterns that identify it (imports, hosts, signature classes), and patterns
# per category. Patterns are regexes matched per line, case-sensitive unless (?i).
BROKERS: dict[str, dict[str, list[str]]] = {
    "schwab": {
        "identify": [
            r"^\s*(from|import)\s+(schwab|tda)\b",
            r"api\.schwabapi\.com",
            r"api\.tdameritrade\.com",
        ],
        "auth": [
            r"\b(easy_client|client_from_token_file|client_from_login_flow|client_from_manual_flow)\b",
            r"token_path|token\.json",
        ],
        "order_build": [
            r"\b(option_(buy|sell)_to_(open|close)_(market|limit)|equity_(buy|sell|sell_short|buy_to_cover)_(market|limit))\b",
            r"\b(bull|bear)_(put|call)_vertical_(open|close)\b",
            r"\bOrderBuilder\b",
            r"\borderStrategyType\b",
            r"\b(one_cancels_other|first_triggers_second)\b",
            r"\bcomplexOrderStrategyType\b",
        ],
        "place": [r"\.place_order\("],
        "cancel": [r"\.cancel_order\("],
        "replace": [r"\.replace_order\("],
        "orders_read": [
            r"\.get_orders?_for_(account|all_linked_accounts)\(",
            r"\.get_order\(",
            r"Utils\(.*\)\.extract_order_id",
        ],
        "reads": [
            r"\.get_(account|accounts|account_numbers|quote|quotes|option_chain|price_history\w*|option_expiration_chain)\("
        ],
        "stream": [r"\bStreamClient\b"],
    },
    "ibkr": {
        "identify": [
            r"^\s*(from|import)\s+(ibapi|ib_insync|ib_async|ibind)\b",
            r"^\s*from\s+lumibot\.brokers\s+import\s+.*\bInteractiveBrokers",
            r"/v1/api/iserver/",
            r"api\.ibkr\.com|localhost:5000/v1/api|127\.0\.0\.1:5000/v1/api",
        ],
        "auth": [
            r"\.connect\(\s*['\"]?(127\.0\.0\.1|localhost)",
            r"\b(EClient|EWrapper)\b",
            r"/iserver/auth/|/tickle\b|/sso/validate",
        ],
        "order_build": [
            r"\b(Contract|Option|Stock|Index|ComboLeg|Bag)\s*\(",
            r"secType\s*=\s*['\"]BAG['\"]",
            r"\b(LimitOrder|MarketOrder|StopOrder|StopLimitOrder|Order)\s*\(",
            r"\b(openClose|comboLegs|smartComboRoutingParams|ocaGroup|parentId|transmit|trailingPercent|auxPrice|outsideRth)\b",
            r"\bconId\b",
        ],
        "place": [r"\.placeOrder\(", r"/iserver/account/[^\"']*/orders?\b"],
        "cancel": [r"\.cancelOrder\(", r"\breqGlobalCancel\b", r"method\s*=\s*['\"]DELETE['\"]"],
        "replace": [r"/iserver/account/[^\"']*/order/", r"modif(y|ied)\s+order"],
        "orders_read": [
            r"\.(openTrades|openOrders|trades|reqOpenOrders|reqAllOpenOrders|reqCompletedOrders|fills|executions)\(",
            r"/iserver/account/orders",
        ],
        "reads": [
            r"\.(reqMktData|reqTickers|reqSecDefOptParams|reqContractDetails|qualifyContracts|reqHistoricalData|positions|portfolio|accountSummary|accountValues|reqPositions)\(",
            r"/iserver/secdef/|/iserver/marketdata/|/portfolio/",
        ],
        "stream": [
            r"\b(pendingTickersEvent|orderStatusEvent|execDetailsEvent|updateEvent|newOrderEvent|errorEvent)\b",
            r"\b(orderStatus|openOrder|execDetails)\s*\(self",
        ],
    },
    "tastytrade": {
        "identify": [
            r"^\s*(from|import)\s+(tastytrade|tastytrade_sdk|tastyworks)\b",
            r"api\.(cert\.)?(tastyworks|tastytrade)\.com",
        ],
        "auth": [
            r"\bSession\s*\(",
            r"/sessions\b",
            r"remember[-_]token|refresh_token|client_secret|provider_secret",
        ],
        "order_build": [
            r"\b(NewOrder|NewComplexOrder|Leg|build_leg)\b",
            r"\b(OrderAction|PriceEffect|OrderTimeInForce|OrderType)\.",
            r"price[-_]effect|\"Buy to Open\"|\"Sell to Open\"|\"Buy to Close\"|\"Sell to Close\"",
            r"\b(OTOCO|OCO|OTO)\b",
        ],
        "place": [
            r"\.(a_)?place_order\(",
            r"\.(a_)?place_complex_order\(",
            r"/accounts/[^\"']*/orders(/dry-run)?\b",
            r"/complex-orders",
        ],
        "cancel": [r"\.delete_order\(", r"\.delete_complex_order\(", r"\.cancel_order\("],
        "replace": [r"\.replace_order\(", r"method\s*=\s*['\"](PUT|PATCH)['\"]"],
        "orders_read": [
            r"\.(get_live_orders|get_order_history|get_order|get_live_complex_orders|get_complex_order)\("
        ],
        "reads": [
            r"\.(get_balances|get_positions|get_option_chain|get_market_data\w*|get_quote\w*)\(",
            r"\b(NestedOptionChain|get_option_chain|Option\.get|Equity\.get)\b",
        ],
        "stream": [r"\b(DXLinkStreamer|AlertStreamer|AccountStreamer)\b"],
    },
    "alpaca": {
        "identify": [
            r"^\s*(from|import)\s+(alpaca|alpaca_trade_api)\b",
            r"^\s*from\s+lumibot\.brokers\s+import\s+.*\bAlpaca\b",
            r"(paper-)?api\.alpaca\.markets|data\.alpaca\.markets",
        ],
        "auth": [
            r"\b(TradingClient|REST|OptionHistoricalDataClient|StockHistoricalDataClient)\s*\(",
            r"APCA[-_]API[-_](KEY|SECRET)",
            r"paper\s*=\s*(True|False)",
        ],
        "order_build": [
            r"\b(MarketOrderRequest|LimitOrderRequest|StopOrderRequest|StopLimitOrderRequest|TrailingStopOrderRequest|OptionLegRequest)\b",
            r"\bOrderClass\.(MLEG|BRACKET|OCO|OTO)\b",
            r"order_class\s*=\s*['\"](mleg|bracket|oco|oto)['\"]",
            r"\b(PositionIntent|position_intent|ratio_qty)\b",
        ],
        "place": [r"\.submit_order\("],
        "cancel": [r"\.cancel_order(_by_id)?\(", r"\.cancel_orders\(", r"\.close_(position|all_positions)\("],
        "replace": [r"\.replace_order(_by_id)?\(", r"\bReplaceOrderRequest\b"],
        "orders_read": [r"\.get_orders?\(", r"\.get_order_by_(id|client_id)\(", r"\.list_orders\("],
        "reads": [
            r"\.get_(account|all_positions|open_position|option_chain|option_contracts|stock_latest_(quote|bar|trade)|option_latest_(quote|trade)|option_snapshot|stock_snapshot|stock_bars|option_bars|clock|calendar)\(",
            r"\bGetOptionContractsRequest\b",
            r"\.get\(\s*['\"]/(v2/)?(account|positions|orders|clock|calendar)",
        ],
        "stream": [
            r"\b(TradingStream|StockDataStream|OptionDataStream|Stream)\s*\(",
            r"\.subscribe_trade_updates\(",
        ],
    },
    "tradier": {
        "identify": [
            r"(sandbox|api|stream|ws)\.tradier\.com",
            r"^\s*from\s+lumibot\.brokers\s+import\s+.*\bTradier\b",
            r"^\s*(from|import)\s+(uvatradier|tradier\w*|lumiwealth_tradier)\b",
        ],
        "auth": [r"Bearer\s|Authorization", r"TRADIER_(ACCESS_)?TOKEN|TRADIER_API_KEY"],
        "order_build": [
            r"['\"]class['\"]\s*:\s*['\"](equity|option|multileg|combo|oto|oco|otoco)['\"]",
            r"option_symbol\[\d*\]|side\[\d*\]|quantity\[\d*\]",
            r"['\"]type['\"]\s*:\s*['\"](market|limit|stop|stop_limit|credit|debit|even)['\"]",
            r"['\"]duration['\"]\s*:\s*['\"](day|gtc|pre|post)['\"]",
            r"\b(buy_to_open|sell_to_open|buy_to_close|sell_to_close|sell_short|buy_to_cover)\b",
        ],
        "place": [
            r"(/v1)?/accounts/[^\"']*/orders['\"]?\s*,?\s*$",
            r"[._]post\([^)]*orders",
            r"preview['\"]?\s*:\s*['\"]?true",
        ],
        "cancel": [r"[._]delete\([^)]*orders/"],
        "replace": [r"[._]put\([^)]*orders/"],
        "orders_read": [r"[._]get\([^)]*orders"],
        "reads": [
            r"(/v1)?/markets/(quotes|options/chains|options/expirations|options/strikes|history|timesales)",
            r"(/v1)?/accounts/[^\"']*/(balances|positions|gainloss|history)",
        ],
        "stream": [r"/v1/(markets|accounts)/events/session|stream\.tradier\.com|ws\.tradier\.com"],
    },
}

CATEGORIES = ["auth", "order_build", "place", "cancel", "replace", "orders_read", "reads", "stream"]
SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "env",
    "node_modules",
    "__pycache__",
    "site-packages",
    ".tox",
    "build",
    "dist",
}


def iter_files(root: Path):
    if root.is_file():
        yield root
        return
    for path in sorted(root.rglob("*")):
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if path.is_file() and path.suffix in {".py", ".ipynb", ".pyw"}:
            yield path


def lines_of(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix == ".ipynb":
        try:
            cells = json.loads(text).get("cells", [])
        except ValueError:
            return text.splitlines()
        out: list[str] = []
        for cell in cells:
            if cell.get("cell_type") == "code":
                src = cell.get("source", [])
                out.extend("".join(src).splitlines() if isinstance(src, list) else str(src).splitlines())
        return out
    return text.splitlines()


def scan(root: Path) -> dict:
    compiled = {
        b: {k: [re.compile(p) for p in pats] for k, pats in spec.items()} for b, spec in BROKERS.items()
    }
    result: dict = {"root": str(root), "brokers": {}, "files": 0}
    for path in iter_files(root):
        result["files"] += 1
        rel = str(path.relative_to(root)) if root.is_dir() else path.name
        for lineno, line in enumerate(lines_of(path), 1):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            for broker, cats in compiled.items():
                for cat, pats in cats.items():
                    if any(p.search(line) for p in pats):
                        entry = result["brokers"].setdefault(
                            broker, {c: [] for c in ["identify", *CATEGORIES]}
                        )
                        entry[cat].append({"file": rel, "line": lineno, "code": stripped[:160]})
    # A broker counts as present only if something identifies it (an import or its host).
    result["detected"] = sorted(b for b, e in result["brokers"].items() if e["identify"])
    return result


def print_text(res: dict) -> None:
    print(f"Scanned {res['files']} file(s) under {res['root']}")
    if not res["detected"]:
        print("No supported broker identified (Schwab/TDA, IBKR, TastyTrade, Alpaca, Tradier).")
        print("Look for a home-grown HTTP client: search for 'requests.', 'httpx.', 'aiohttp', 'websocket'.")
        return
    print("Detected: " + ", ".join(res["detected"]))
    for broker in res["detected"]:
        entry = res["brokers"][broker]
        print(f"\n=== {broker} ===")
        for cat in ["identify", *CATEGORIES]:
            hits = entry[cat]
            if not hits:
                continue
            print(f"-- {cat} ({len(hits)})")
            for h in hits[:200]:
                print(f"   {h['file']}:{h['line']}: {h['code']}")
            if len(hits) > 200:
                print(f"   ... {len(hits) - 200} more")
        missing = [c for c in ("place", "cancel", "orders_read") if not entry[c]]
        if missing:
            print(f"-- no direct hits for: {', '.join(missing)} (check the bot's own wrappers)")
    print("\nThis is a text search and it misses calls: raw requests, renamed imports, own wrappers.")
    print("Next: read the code around each hit and write the inventory table (SKILL.md step 2).")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("path", type=Path)
    ap.add_argument("--json", action="store_true", help="print JSON instead of text")
    args = ap.parse_args(argv)
    if not args.path.exists():
        print(f"{args.path} does not exist", file=sys.stderr)
        return 2
    res = scan(args.path.resolve())
    if args.json:
        json.dump(res, sys.stdout, indent=2)
        print()
    else:
        print_text(res)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
