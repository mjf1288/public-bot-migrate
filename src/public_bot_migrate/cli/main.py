"""Command-line entry point: public-bot-migrate scan | verify | run."""

from __future__ import annotations

import argparse
import runpy
import sys
from pathlib import Path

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

    p_run = sub.add_parser(
        "run",
        help="Run a migrated script (dry-run by default; set PUBLIC_LIVE=1 for live execution).",
    )
    p_run.add_argument("script", type=Path, help="Python script to execute.")

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.command == "scan":
        report = scan_path(args.path)
        print(report.format_text())
        return 1 if report.unsupported_count > 0 else 0

    if args.command == "verify":
        res = verify_script(args.script, live_preflight=args.live_preflight)
        status = "PASS" if res.passed else "FAIL"
        print(
            f"[{status}] {res.script} (mode={res.mode}, "
            f"preflights={res.preflight_count}, live_orders_sent={res.placed_order_count})"
        )
        if res.error:
            print(f"  Error: {res.error}", file=sys.stderr)
            return 1
        return 0

    if args.command == "run":
        runpy.run_path(str(args.script), run_name="__main__")
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
