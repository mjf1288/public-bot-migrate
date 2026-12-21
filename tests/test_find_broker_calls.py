"""The migration skill's call finder must see orders sent through a bot's own HTTP wrapper."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

SKILL = Path(__file__).parents[1] / ".claude/skills/migrate-bot-to-public"
BOT = """
BASE_URL = "https://api.tradier.com/v1"
class Api:
    def status(self, oid):
        return self._get(f"/accounts/{ACCOUNT}/orders/{oid}")
    def cash(self):
        return self._get(f"/accounts/{ACCOUNT}/balances")
    def buy(self):
        return self._post(f"/accounts/{ACCOUNT}/orders", {"class": "option"})
    def reprice(self, oid):
        return self._put(f"/accounts/{ACCOUNT}/orders/{oid}", {"price": "1.00"})
    def cancel(self, oid):
        return self._delete(f"/accounts/{ACCOUNT}/orders/{oid}")
"""


def test_tradier_orders_behind_a_wrapper_are_found(tmp_path: Path) -> None:
    (tmp_path / "bot.py").write_text(BOT)
    command = [sys.executable, str(SKILL / "scripts/find_broker_calls.py"), str(tmp_path)]
    out = subprocess.run(command, capture_output=True, text=True, check=True).stdout
    for kind in ("place", "cancel", "replace", "orders_read", "reads"):
        assert f"-- {kind} (" in out, out
