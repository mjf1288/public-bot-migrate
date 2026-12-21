"""End-to-end tests for SchwabCompatClient and CLI scan/verify."""

import datetime as dt
from pathlib import Path

from schwab.orders.options import bull_put_vertical_open

from public_bot_migrate.cli.scanner import scan_path
from public_bot_migrate.cli.verifier import verify_script
from public_bot_migrate.compat.client import Client, SchwabCompatClient, Utils
from public_bot_migrate.compat.mock_sdk import MockPublicSdkClient
from public_bot_migrate.guard.config import GuardConfig


def test_compat_client_full_options_workflow() -> None:
    sdk = MockPublicSdkClient(today=dt.date(2026, 12, 17))  # the day the clock and orders use
    c = SchwabCompatClient(
        sdk,
        default_account_id=sdk.account_id,
        guard_config=GuardConfig(live=False),
        clock=lambda: dt.datetime(2026, 12, 17, 15, 0, tzinfo=dt.timezone.utc),
    )

    acct_resp = c.get_account_numbers()
    assert acct_resp.status_code == 200
    acct_hash = acct_resp.json()[0]["hashValue"]
    assert acct_hash == "ACC123456"

    bal = c.get_account(acct_hash, fields=[Client.Account.Fields.POSITIONS]).json()
    assert bal["securitiesAccount"]["currentBalances"]["buyingPower"] == 600000.0
    assert bal["securitiesAccount"]["positions"][0]["instrument"]["symbol"] == "SPY"

    chain = c.get_option_chain(
        "$SPX",
        contract_type=Client.Options.ContractType.PUT,
        strike_count=5,
        from_date=dt.date(2026, 12, 17),
        to_date=dt.date(2026, 12, 18),
    ).json()
    assert chain["status"] == "SUCCESS"
    assert "2026-12-17:0" in chain["putExpDateMap"]
    first_contract = next(iter(chain["putExpDateMap"]["2026-12-17:0"].values()))[0]
    assert first_contract["symbol"].startswith("SPXW")

    order = bull_put_vertical_open(
        "SPY   261217P00710000", "SPY   261217P00713000", 1, "0.25"
    )
    prev = c.preview_order(acct_hash, order)
    assert prev.status_code == 200
    assert prev.json()["orderStrategy"]["status"] == "ACCEPTED"

    placed = c.place_order(acct_hash, order)
    assert placed.status_code == 201
    assert placed.headers["X-Public-Dry-Run"] == "true"
    assert Utils.extract_order_id(placed) is not None
    assert len(sdk.placed_orders) == 0


def test_scanner_and_verifier(tmp_path: Path) -> None:
    bot = tmp_path / "sample_bot.py"
    bot.write_text(
        """
from public_bot_migrate import easy_client, Utils
from schwab.orders.options import bull_put_vertical_open

c = easy_client("k", "s", "https://127.0.0.1:8182", "/tmp/tok.json")
acct = c.get_account_numbers().json()[0]["hashValue"]
chain = c.get_option_chain("SPY", strike_count=4).json()
assert chain["status"] == "SUCCESS"
spec = bull_put_vertical_open("SPY   261217P00710000", "SPY   261217P00713000", 1, "0.25")
resp = c.place_order(acct, spec)
assert resp.status_code == 201
assert Utils.extract_order_id(resp)
""",
        encoding="utf-8",
    )

    report = scan_path(bot)
    assert report.unsupported_count == 0
    assert report.supported_count >= 4

    vres = verify_script(bot, live_preflight=False)
    assert vres.passed is True
    assert vres.preflight_count == 1
    assert vres.placed_order_count == 0


def test_run_starts_the_script_like_python_does(tmp_path: Path) -> None:
    import subprocess
    import sys

    (tmp_path / "helper_mod_for_run.py").write_text("VALUE = 7\n")
    bot = tmp_path / "bot.py"
    bot.write_text(
        "import sys, helper_mod_for_run\n"
        "assert helper_mod_for_run.VALUE == 7\n"
        "assert sys.argv[1:] == ['--once', 'x'], sys.argv\n"
        "sys.exit(3)\n"
    )
    env = {k: v for k, v in __import__("os").environ.items() if not k.startswith("PUBLIC_")}
    r = subprocess.run(
        [sys.executable, "-m", "public_bot_migrate.cli.main", "run", str(bot), "--once", "x"],
        cwd="/", env=env, capture_output=True, text=True, timeout=60,
    )
    assert r.returncode == 3, r.stderr
