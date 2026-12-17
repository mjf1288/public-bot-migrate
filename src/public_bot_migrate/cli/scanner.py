"""AST-based scanner for schwab-py and legacy tda-api bots."""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path

SUPPORTED_CALLS: frozenset[str] = frozenset(
    {
        "easy_client",
        "client_from_token_file",
        "client_from_login_flow",
        "client_from_manual_flow",
        "get_account_numbers",
        "get_account",
        "get_accounts",
        "get_quote",
        "get_quotes",
        "get_option_chain",
        "preview_order",
        "place_order",
        "get_order",
        "get_orders_for_account",
        "cancel_order",
        "replace_order",
        "extract_order_id",
        "get_price_history_every_day",
        "get_price_history_every_five_minutes",
        "get_price_history_every_minute",
        "OptionSymbol",
        "option_buy_to_open_market",
        "option_buy_to_open_limit",
        "option_sell_to_open_market",
        "option_sell_to_open_limit",
        "option_buy_to_close_market",
        "option_buy_to_close_limit",
        "option_sell_to_close_market",
        "option_sell_to_close_limit",
        "bull_call_vertical_open",
        "bull_call_vertical_close",
        "bear_call_vertical_open",
        "bear_call_vertical_close",
        "bull_put_vertical_open",
        "bull_put_vertical_close",
        "bear_put_vertical_open",
        "bear_put_vertical_close",
        "equity_buy_market",
        "equity_buy_limit",
        "equity_sell_market",
        "equity_sell_limit",
        "equity_sell_short_market",
        "equity_sell_short_limit",
        "equity_buy_to_cover_market",
        "equity_buy_to_cover_limit",
        "OrderBuilder",
    }
)

NEEDS_ATTENTION_TOKENS: dict[str, str] = {
    "GOOD_TILL_CANCEL": (
        "Public supports DAY and GTD only; GTC is automatically mapped to GTD (60d)."
    ),
    "get_option_chain": (
        "Public returns one expiration per call; shim loops over date range "
        "(cap with max_expirations)."
    ),
    "$SPX": "Public lists PM-settled index options only; SPX roots remap to SPXW.",
    "$NDX": "Public lists PM-settled index options only; NDX roots remap to NDXP.",
    "tda": (
        "Legacy tda-api detected; convert TDA option symbols (ROOT_MMDDYYCSTRIKE) "
        "via to_public_option_symbol()."
    ),
}

UNSUPPORTED_CALLS: dict[str, str] = {
    "StreamClient": "Replace Schwab StreamClient with Public's native client.stream / price_stream.",
    "one_cancels_other": (
        "OCO on options is unsupported in v1; use Public native equity brackets "
        "or stream-managed exits."
    ),
    "first_triggers_second": (
        "TRIGGER orders on options are unsupported in v1; monitor fills via client.stream."
    ),
    "get_movers": "No direct Public endpoint for market movers.",
    "get_market_hours": (
        "No direct Public endpoint for market hours; use an exchange calendar library."
    ),
    "get_user_preferences": "No direct Public endpoint for Schwab user preferences.",
    "get_instrument_by_cusip": "Use client.get_instrument(symbol, InstrumentType) on Public.",
}


@dataclass(frozen=True)
class Finding:
    file: str
    line: int
    category: str  # "SUPPORTED", "NEEDS_ATTENTION", "UNSUPPORTED"
    symbol: str
    note: str = ""


@dataclass
class ScanReport:
    files_scanned: int = 0
    findings: list[Finding] = field(default_factory=list)

    @property
    def supported_count(self) -> int:
        return sum(1 for f in self.findings if f.category == "SUPPORTED")

    @property
    def attention_count(self) -> int:
        return sum(1 for f in self.findings if f.category == "NEEDS_ATTENTION")

    @property
    def unsupported_count(self) -> int:
        return sum(1 for f in self.findings if f.category == "UNSUPPORTED")

    def format_text(self) -> str:
        lines = [
            f"Scanned {self.files_scanned} file(s): "
            f"{self.supported_count} supported, "
            f"{self.attention_count} needs attention, "
            f"{self.unsupported_count} unsupported."
        ]
        for cat in ("UNSUPPORTED", "NEEDS_ATTENTION", "SUPPORTED"):
            items = [f for f in self.findings if f.category == cat]
            if not items:
                continue
            lines.append(f"\n[{cat}]")
            for item in items:
                suffix = f" — {item.note}" if item.note else ""
                lines.append(f"  {item.file}:{item.line}  {item.symbol}{suffix}")
        return "\n".join(lines)


def scan_path(path: Path) -> ScanReport:
    """Scan a single Python file or directory recursively."""
    report = ScanReport()
    files = [path] if path.is_file() else sorted(path.rglob("*.py"))
    for fp in files:
        if ".venv" in fp.parts or "__pycache__" in fp.parts:
            continue
        _scan_file(fp, report)
    # Deduplicate identical findings (e.g. Call + Attribute on the same line)
    seen: set[tuple[str, int, str, str]] = set()
    unique: list[Finding] = []
    for f in report.findings:
        key = (f.file, f.line, f.category, f.symbol)
        if key not in seen:
            seen.add(key)
            unique.append(f)
    report.findings = unique
    return report


def _scan_file(fp: Path, report: ScanReport) -> None:
    source = fp.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(fp))
    report.files_scanned += 1
    fname = str(fp)

    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            mod = getattr(node, "module", "") or ""
            names = [alias.name for alias in node.names]
            if mod.startswith("tda") or any(n == "tda" or n.startswith("tda.") for n in names):
                report.findings.append(
                    Finding(fname, node.lineno, "NEEDS_ATTENTION", "tda", NEEDS_ATTENTION_TOKENS["tda"])
                )
            for n in names:
                if n in UNSUPPORTED_CALLS:
                    report.findings.append(
                        Finding(fname, node.lineno, "UNSUPPORTED", n, UNSUPPORTED_CALLS[n])
                    )

        elif isinstance(node, ast.Call):
            call_name = _call_name(node.func)
            if not call_name:
                continue
            if call_name in UNSUPPORTED_CALLS:
                report.findings.append(
                    Finding(fname, node.lineno, "UNSUPPORTED", call_name, UNSUPPORTED_CALLS[call_name])
                )
            elif call_name in SUPPORTED_CALLS:
                report.findings.append(Finding(fname, node.lineno, "SUPPORTED", call_name))
                if call_name in NEEDS_ATTENTION_TOKENS:
                    report.findings.append(
                        Finding(
                            fname,
                            node.lineno,
                            "NEEDS_ATTENTION",
                            call_name,
                            NEEDS_ATTENTION_TOKENS[call_name],
                        )
                    )

        elif isinstance(node, ast.Attribute):
            if node.attr in NEEDS_ATTENTION_TOKENS:
                report.findings.append(
                    Finding(
                        fname,
                        node.lineno,
                        "NEEDS_ATTENTION",
                        node.attr,
                        NEEDS_ATTENTION_TOKENS[node.attr],
                    )
                )

        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            val = node.value.upper()
            if val in NEEDS_ATTENTION_TOKENS:
                report.findings.append(
                    Finding(fname, node.lineno, "NEEDS_ATTENTION", val, NEEDS_ATTENTION_TOKENS[val])
                )


def _call_name(func: ast.AST) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None
