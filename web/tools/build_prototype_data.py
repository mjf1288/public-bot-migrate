#!/usr/bin/env python3
# ruff: noqa: E501
"""Regenerate the prototype's data files.

    python web/tools/build_prototype_data.py --ports DIR --checks DIR

patterns.js comes from the skill's find_broker_calls.py, so the browser scan and the
Python scan stay the same. samples.js comes from recorded sample migrations: --ports has one
folder per eval case (original bot, *_public.py, REPORT.md), --checks has one text file per
case with the `verify` and pytest output. Without --ports only patterns.js is written.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SKILL = ROOT / ".claude/skills/migrate-bot-to-public"
OUT = ROOT / "web/prototype"

CASES = [
    ("schwab", "schwab-spread-with-oco-exit", "SPY put spread with a hedge", "spy_put_spread_bot.py"),
    ("ibkr", "ibkr-bag-spread-bracket-trail", "SPY spread, call and share hedge", "spy_combo_bot.py"),
    (
        "tastytrade",
        "tastytrade-signed-spread-otoco",
        "SPY credit spread and XLE swing",
        "spy_credit_spread_bot.py",
    ),
    ("alpaca", "alpaca-iron-condor-with-bracket", "SPY iron condor and QQQ bracket", "spy_condor_bot.py"),
    ("tradier", "tradier-rest-spread-otoco-premarket", "SPY spread and QQQ call", "tradier_spy_bot.py"),
]


def load_finder():
    path = SKILL / "scripts/find_broker_calls.py"
    spec = importlib.util.spec_from_file_location("find_broker_calls", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def section(text: str, *names: str) -> str:
    """The body of the first heading that starts with one of names."""
    for name in names:
        m = re.search(rf"^#{{2,3}} {re.escape(name)}[^\n]*\n(.*?)(?=^#{{2,3}} |\Z)", text, re.S | re.M)
        if m:
            return m.group(1).strip()
    return ""


def items(body: str) -> list[str]:
    """Top-level list items, with their continuation lines joined on."""
    out: list[str] = []
    for line in body.splitlines():
        if re.match(r"(-|\d+\.) ", line):
            out.append(re.sub(r"^(-|\d+\.) ", "", line))
        elif out and line.startswith("   ") and line.strip():
            out[-1] += "\n" + line.strip()
        elif line.strip() and out:
            break  # a new paragraph ends the list
    return out


def after_list(body: str) -> list[str]:
    """What follows the changes list: risks the old bot already had and the new one keeps."""
    lines = body.splitlines()
    seen = False
    for i, line in enumerate(lines):
        if re.match(r"(-|\d+\.) ", line):
            seen = True
        elif seen and line.strip() and not line.startswith("   "):
            rest = "\n".join(lines[i:])
            return items(rest) or [p.strip() for p in rest.split("\n\n") if p.strip()]
    return []


# Which orders the recorded verify runs did not reach, from each report's Verify paragraph.
NOT_REACHED = {
    "schwab": ["Reached only the entry order.", "Reached every order listed, with made-up prices and fills."],
    "ibkr": ["Reached only the put spread and the call.", "Reached every order listed."],
    "tastytrade": [
        "Didn't reach the 50% close or the stop for a part-filled XLE entry.",
        "Reached every order listed.",
    ],
    "alpaca": [
        "Didn't reach buying back a short SPY position or a partly filled condor. Only the order tests cover those."
    ],
    "tradier": ["Didn't reach a partly filled spread. Only the order tests cover that."],
}
RECORDED = "21 December 2026"


def table(body: str) -> list[dict]:
    rows = [r for r in body.splitlines() if r.startswith("|")][2:]
    out = []
    for row in rows:
        cells = [c.strip() for c in row.strip("|").split("|")]
        if len(cells) != 4:
            raise SystemExit(f"unexpected order row: {row}")
        out.append({"n": cells[0], "from": cells[1], "to": cells[2], "test": cells[3]})
    return out


def read_first(report: str) -> list[str]:
    """What the report puts ahead of everything else: a list, or the paragraph with the bold claim."""
    intro = re.split(
        r"^#{2,3} (?:Your decisions|Order sites)|^\*\*Verify", report, maxsplit=1, flags=re.S | re.M
    )[0]
    found = [m for block in re.split(r"\n\s*\n", intro) for m in items(block)]
    return found or [p.strip() for p in intro.split("\n\n") if "**" in p and not p.startswith("#")][:1]


def sample(broker, case, title, source, ports: Path, checks: Path) -> dict:
    folder = ports / case
    report = (folder / "REPORT.md").read_text()
    port = next(p for p in folder.glob("*_public.py"))
    log = (checks / f"{case}.txt").read_text()
    verify = re.findall(
        r"^\[(PASS)\] (\S+) \(mode=mock, preflights=(\d+), simulated_orders=(\d+), broker_writes=(\d+)\)",
        log,
        re.M,
    )
    passed = re.search(r"(\d+) passed", log)
    if not verify or not passed or "failed" in log:
        raise SystemExit(f"{case}: verify or tests did not pass")
    data = {
        "id": broker,
        "title": title,
        "file": source,
        "source": (folder / source).read_text(),
        "portFile": port.name,
        "port": port.read_text(),
        "first": read_first(report),
        "orders": table(section(report, "Order sites")),
        "changes": items(section(report, "Behaviour changes")),
        "kept": after_list(section(report, "Behaviour changes")),
        "recorded": RECORDED,
        "refused": items(section(report, "Refused")),
        "questions": items(section(report, "Questions for you", "Your decisions")),
        "golive": items(section(report, "How to go live")),
        "verify": [
            {
                "script": v[1],
                "preflights": int(v[2]),
                "orders": int(v[3]),
                "writes": int(v[4]),
                "reach": NOT_REACHED[broker][i],
            }
            for i, v in enumerate(verify)
        ],
        "tests": int(passed.group(1)),
    }
    for key in ("first", "orders", "changes", "questions", "golive"):
        if not data[key]:
            raise SystemExit(f"{case}: nothing found for {key}")
    if re.search(r"/private/|/Users/|scratchpad", json.dumps(data)):
        raise SystemExit(f"{case}: a local path leaked into the data")
    return data


def write(name: str, var: str, value) -> None:
    text = json.dumps(value, indent=1, ensure_ascii=False)
    (OUT / name).write_text(
        f"// Generated by web/tools/build_prototype_data.py. Do not edit.\nconst {var} = {text};\n"
    )


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--ports", type=Path)
    ap.add_argument("--checks", type=Path)
    args = ap.parse_args()
    finder = load_finder()
    write("patterns.js", "BROKER_PATTERNS", finder.BROKERS)
    if args.ports:
        write("samples.js", "SAMPLES", [sample(*c, args.ports, args.checks) for c in CASES])


if __name__ == "__main__":
    main()
