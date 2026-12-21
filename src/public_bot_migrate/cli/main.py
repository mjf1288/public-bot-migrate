"""Command-line entry point: public-bot-migrate scan | verify | run."""

from __future__ import annotations

import argparse
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

from public_bot_migrate.cli.scanner import scan_path
from public_bot_migrate.cli.verifier import verify_script


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="public-bot-migrate",
        description="10-minute Schwab/TDA to Public.com API migration toolkit.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_scan = sub.add_parser(
        "scan",
        help="Scan a schwab-py / tda-api script or folder for migration coverage.",
    )
    p_scan.add_argument("path", type=Path, help="Python file or directory to scan.")

    p_verify = sub.add_parser(
        "verify",
        help="Verify a migrated script offline (mock SDK) or via live preflight-only (zero live orders).",
    )
    p_verify.add_argument("script", type=Path, help="Python script to verify.")
    p_verify.add_argument(
        "--live-preflight",
        action="store_true",
        help="Run against Public's live API with order placement hard-disabled (preflight only).",
    )
    p_verify.add_argument(
        "--timeout",
        type=float,
        default=300.0,
        help="Stop and fail a script that runs longer than this many seconds (default 300).",
    )

    p_run = sub.add_parser(
        "run",
        help="Run a migrated script (dry-run by default; set PUBLIC_LIVE=1 for live execution).",
    )
    p_run.add_argument("script", type=Path, help="Python script to execute.")
    p_run.add_argument("args", nargs=argparse.REMAINDER, help="Arguments passed to the script.")

    return parser


def _stop_on_signal(signum: int, _frame: object) -> None:
    raise SystemExit(128 + signum)


def _run_verify(args: argparse.Namespace) -> Any:
    """verify_script, with SIGTERM and SIGHUP turned into an exit, so that verify stops the
    bot's processes and cleans up on the way out (Ctrl-C already does, as KeyboardInterrupt)."""
    previous = {}
    for name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)  # no SIGHUP on Windows, where verify refuses to run
        if sig is None:
            continue
        try:
            previous[sig] = signal.signal(sig, _stop_on_signal)
        except (ValueError, OSError):  # not the main thread, or not on this platform
            pass
    try:
        return verify_script(args.script, live_preflight=args.live_preflight, timeout=args.timeout)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.command == "scan":
        report = scan_path(args.path)
        print(report.format_text())
        return 1 if report.unsupported_count > 0 else 0

    if args.command == "verify":
        res = _run_verify(args)
        no_orders = res.passed and not res.reached_an_order
        status = "NO ORDERS" if no_orders else "PASS" if res.passed else "FAIL"
        print(
            f"[{status}] {res.script} (mode={res.mode}, "
            f"preflights={res.preflight_count}, simulated_orders={res.simulated_order_count}, "
            f"broker_writes={res.broker_write_count})"
        )
        if res.error:
            print(f"  Error: {res.error}", file=sys.stderr)
        if no_orders:
            print(
                "  The bot ran cleanly but built no order, so nothing about its orders was "
                "checked. Look for a closed market, a paused strategy, a caught exception or "
                "missing data, or call its order functions from a small script and verify that.",
                file=sys.stderr,
            )
            return 3
        return 0 if res.passed else 1

    if args.command == "run":
        # Exactly `python SCRIPT ARGS...` with this interpreter: the script's folder first on
        # sys.path and sys.argv as the script expects, as under verify.
        return subprocess.call([sys.executable, str(args.script), *args.args])

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
