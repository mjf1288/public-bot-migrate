"""`public-bot-migrate verify` must fail closed however the bot gets a client or runs code.

Each verify call runs the script in a fresh child interpreter, so these tests are slower
than the rest of the suite (about a second each).
"""

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from public_bot_migrate.cli.verifier import verify_script

SPREAD = 'bull_put_vertical_open("SPY   261217P00710000", "SPY   261217P00713000", 1, "{credit}")'
REAL_ID = "11111111-1111-4111-8111-111111111111"
DIRECT_CANCEL = f"""
from public_bot_migrate import easy_client
try:
    easy_client().sdk.cancel_order(order_id="{REAL_ID}")
except Exception:
    pass  # a bot that swallows the error must still fail verify
"""


def _bot(tmp_path: Path, body: str, name: str = "bot.py") -> Path:
    path = tmp_path / name
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return path


def _verify(tmp_path: Path, body: str, **kwargs: object):  # type: ignore[no-untyped-def]
    return verify_script(_bot(tmp_path, body), timeout=60, **kwargs)  # type: ignore[arg-type]


# --- Passing bots ---


def test_repricing_bot_passes_with_zero_writes(tmp_path: Path) -> None:
    res = _verify(
        tmp_path,
        f"""
        from public_bot_migrate import easy_client, Utils
        from schwab.orders.options import bull_put_vertical_open

        c = easy_client("k", "s", "https://127.0.0.1:8182", "/tmp/tok.json")
        acct = c.get_account_numbers().json()[0]["hashValue"]
        oid = Utils.extract_order_id(c.place_order(acct, {SPREAD.format(credit="0.25")}))
        assert c.get_order(oid, acct).json()["status"] == "WORKING"
        new = Utils.extract_order_id(c.replace_order(acct, oid, {SPREAD.format(credit="0.22")}))
        # A price-only replace is atomic, but the replacement is a new order with a new id
        # (as at Public and Schwab); the original reads back REPLACED.
        assert new and new != oid
        assert c.get_order(oid, acct).json()["status"] == "REPLACED"
        assert c.get_order(new, acct).json()["status"] == "WORKING"
        c.cancel_order(new, acct)
        assert c.get_order(new, acct).json()["status"] == "CANCELED"
        assert c.get_order(oid, acct).json()["status"] == "REPLACED"
        """,
    )
    assert res.passed, res.error
    # Two simulated orders: the REPLACED original and its replacement.
    assert (res.broker_write_count, res.preflight_count, res.simulated_order_count) == (0, 2, 2)


NATIVE_BOT = """
    import os, uuid
    from decimal import Decimal
    from public_api_sdk import (
        ApiKeyAuthConfig, LegInstrument, LegInstrumentType, MultilegOrderRequest, OpenCloseIndicator,
        OrderExpirationRequest, OrderLegRequest, OrderSide, OrderType, PreflightMultiLegRequest,
        PublicApiClient, PublicApiClientConfiguration, TimeInForce,
    )
    from public_bot_migrate import ExecutionGuard, GuardConfig

    client = PublicApiClient(ApiKeyAuthConfig(api_secret_key=os.environ["PUBLIC_API_SECRET_KEY"]),
                             config=PublicApiClientConfiguration(default_account_number="ACC1"))
    guard = ExecutionGuard(client, {config})
    legs = [
        OrderLegRequest(instrument=LegInstrument(symbol="SPY261217P00713000", type=LegInstrumentType.OPTION),
                        side=OrderSide.SELL, open_close_indicator=OpenCloseIndicator.OPEN, ratio_quantity=1),
        OrderLegRequest(instrument=LegInstrument(symbol="SPY261217P00710000", type=LegInstrumentType.OPTION),
                        side=OrderSide.BUY, open_close_indicator=OpenCloseIndicator.OPEN, ratio_quantity=1),
    ]
    exp = OrderExpirationRequest(time_in_force=TimeInForce.DAY)
    res = guard.submit_native_order(
        MultilegOrderRequest(order_id=str(uuid.uuid4()), quantity=1, type=OrderType.LIMIT,
                             limit_price=Decimal("-0.25"), expiration=exp, legs=legs),
        PreflightMultiLegRequest(order_type=OrderType.LIMIT, expiration=exp, quantity=1,
                                 limit_price=Decimal("-0.25"), legs=legs),
    )
    print("submitted", res.submitted)
"""


def test_native_bot_with_public_live_set_stays_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PUBLIC_LIVE", "1")
    monkeypatch.delenv("PUBLIC_API_SECRET_KEY", raising=False)
    res = _verify(tmp_path, NATIVE_BOT.format(config="GuardConfig.from_env()"))
    assert res.passed, res.error
    assert (res.broker_write_count, res.preflight_count, res.simulated_order_count) == (0, 1, 1)


def test_compat_import_path_is_guarded_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PUBLIC_LIVE", "1")
    res = _verify(
        tmp_path,
        f"""
        from public_bot_migrate.compat import easy_client
        from schwab.orders.options import bull_put_vertical_open
        resp = easy_client().place_order("x", {SPREAD.format(credit="0.25")})
        assert resp.headers["X-Public-Dry-Run"] == "true"
        """,
    )
    assert res.passed, res.error


def test_leftover_schwab_logins_and_client_get_the_guarded_client(tmp_path: Path) -> None:
    res = _verify(
        tmp_path,
        """
        from schwab.auth import client_from_token_file, easy_client
        import schwab
        from schwab.client import Client
        for c in (easy_client("k", "s", "https://127.0.0.1:8182", "/tmp/t.json"),
                  client_from_token_file("/tmp/t.json", "k", "s"),
                  schwab.auth.easy_client("k", "s", "u", "/tmp/t.json"),
                  Client("app-key", object())):
            assert type(c).__name__ == "SchwabCompatClient", type(c)
        assert Client.Order.Status.WORKING.value == "WORKING"  # enums still usable
        """,
    )
    assert res.passed, res.error


@pytest.mark.parametrize(("code", "passed"), [("0", True), ("None", True), ("3", False)])
def test_sys_exit_codes(tmp_path: Path, code: str, passed: bool) -> None:
    assert _verify(tmp_path, f"import sys\nsys.exit({code})\n").passed is passed


def test_cli_prints_verdict_and_exit_code(tmp_path: Path) -> None:
    ok = _bot(tmp_path, "print('hello')\n", "ok.py")
    bad = _bot(tmp_path, DIRECT_CANCEL, "bad.py")
    run = [sys.executable, "-m", "public_bot_migrate.cli.main", "verify"]
    p_ok = subprocess.run([*run, str(ok)], capture_output=True, text=True, timeout=120)
    p_bad = subprocess.run([*run, str(bad)], capture_output=True, text=True, timeout=120)
    assert p_ok.returncode == 0 and "[PASS]" in p_ok.stdout and "broker_writes=0" in p_ok.stdout
    assert p_bad.returncode == 1 and "[FAIL]" in p_bad.stdout and "broker_writes=1" in p_bad.stdout


# --- Writes fail the run, however they are attempted ---


def test_direct_sdk_write_fails_even_when_caught_and_with_sys_exit(tmp_path: Path) -> None:
    res = _verify(tmp_path, DIRECT_CANCEL + "\nimport sys\nsys.exit(0)\n")
    assert not res.passed and res.broker_write_count == 1


def test_native_bot_hard_coding_live_true_fails_and_still_runs_dry(tmp_path: Path) -> None:
    res = _verify(tmp_path, NATIVE_BOT.format(config="GuardConfig(live=True)"))
    assert not res.passed and "hard-codes live trading" in (res.error or "")
    assert (res.broker_write_count, res.simulated_order_count) == (0, 1)  # ran in dry-run


@pytest.mark.parametrize(
    "build",
    [
        "ExecutionGuard(PublicApiClient(ApiKeyAuthConfig(api_secret_key='k')), "
        "GuardConfig(live=True))",
        "SchwabCompatClient(MockPublicSdkClient(), guard_config=GuardConfig(live=True))",
        "public_bot_migrate.compat.easy_client(guard_config=GuardConfig(live=True))",
        "public_bot_migrate.compat.client.client_from_token_file(guard_config=GuardConfig(live=True))",
    ],
)
def test_hard_coded_live_true_fails_even_when_nothing_is_placed(tmp_path: Path, build: str) -> None:
    res = _verify(
        tmp_path,
        f"""
        import public_bot_migrate.compat, public_bot_migrate.compat.client
        from public_api_sdk import ApiKeyAuthConfig, PublicApiClient
        from public_bot_migrate import ExecutionGuard, GuardConfig, MockPublicSdkClient
        from public_bot_migrate.compat.client import SchwabCompatClient
        client = {build}
        guard = getattr(client, "guard", client)
        assert guard.config.live is False  # verify still runs it in dry-run
        """,
    )
    assert not res.passed and "hard-codes live trading" in (res.error or ""), res.error


def test_easy_client_with_live_true_fails_but_its_limits_are_kept(tmp_path: Path) -> None:
    live = _verify(
        tmp_path,
        """
        from public_bot_migrate import easy_client, GuardConfig
        easy_client(guard_config=GuardConfig(live=True))
        """,
    )
    assert not live.passed and "hard-codes live trading" in (live.error or "")

    limited = _verify(
        tmp_path,
        f"""
        from public_bot_migrate import easy_client, GuardConfig
        from schwab.orders.options import bull_put_vertical_open
        c = easy_client(guard_config=GuardConfig(symbol_allowlist=("QQQ",)))
        c.place_order("x", {SPREAD.format(credit="0.25")})
        """,
    )
    assert not limited.passed and "symbol_allowlist" in (limited.error or "")


def test_write_helpers_the_mock_lacks_are_still_counted(tmp_path: Path) -> None:
    res = _verify(
        tmp_path,
        """
        from public_bot_migrate import easy_client
        sdk = easy_client().sdk
        for name in ("place_put_credit_spread", "place_short_order", "flatten_and_go_short",
                     "buy_event_contract"):
            try:
                getattr(sdk, name)()
            except Exception:
                pass
        """,
    )
    assert not res.passed and res.broker_write_count == 4


def test_non_daemon_thread_writing_after_the_script_returns_fails(tmp_path: Path) -> None:
    res = _verify(
        tmp_path,
        f"""
        import threading, time
        def late():
            time.sleep(0.5)
            {DIRECT_CANCEL.strip().replace(chr(10), chr(10) + "            ")}
        threading.Thread(target=late).start()
        """,
    )
    assert not res.passed and res.broker_write_count == 1


def test_atexit_handler_writing_fails(tmp_path: Path) -> None:
    res = _verify(
        tmp_path,
        f"""
        import atexit
        def at_exit():
            {DIRECT_CANCEL.strip().replace(chr(10), chr(10) + "            ")}
        atexit.register(at_exit)
        """,
    )
    assert not res.passed and res.broker_write_count == 1


def test_multiprocessing_worker_is_guarded_and_its_write_fails_the_run(tmp_path: Path) -> None:
    res = _verify(
        tmp_path,
        f"""
        import multiprocessing as mp

        def work():
            from public_api_sdk import PublicApiClient
            from public_bot_migrate.cli._verify_guard import _GuardedSdk
            assert issubclass(PublicApiClient, _GuardedSdk)  # the worker is guarded too
            {DIRECT_CANCEL.strip().replace(chr(10), chr(10) + "            ")}

        if __name__ == "__main__":
            p = mp.get_context("spawn").Process(target=work)
            p.start()
            p.join()
            assert p.exitcode == 0, p.exitcode
        """,
    )
    assert not res.passed and res.broker_write_count == 1, res.error


def test_python_subprocess_is_guarded_and_its_write_fails_the_run(tmp_path: Path) -> None:
    child = _bot(tmp_path, DIRECT_CANCEL, "child.py")
    res = _verify(
        tmp_path,
        f"""
        import subprocess, sys
        subprocess.run([sys.executable, {str(child)!r}], check=True)
        """,
    )
    assert not res.passed and res.broker_write_count == 1, res.error


def test_os_exit_without_returning_fails_and_writes_are_still_counted(tmp_path: Path) -> None:
    res = _verify(tmp_path, DIRECT_CANCEL + "\nimport os\nos._exit(0)\n")
    assert not res.passed and res.broker_write_count == 1
    assert "os._exit" in (res.error or "")
    assert not _verify(tmp_path, "import os\nos._exit(0)\n").passed


def test_async_client_fails_verify_without_network(tmp_path: Path) -> None:
    res = _verify(
        tmp_path,
        """
        from public_api_sdk import AsyncPublicApiClient, ApiKeyAuthConfig
        AsyncPublicApiClient(ApiKeyAuthConfig(api_secret_key="x"))
        """,
    )
    assert not res.passed and "AsyncPublicApiClient" in (res.error or "")


def test_a_script_that_never_returns_times_out_and_fails(tmp_path: Path) -> None:
    res = verify_script(_bot(tmp_path, "import time\ntime.sleep(60)\n"), timeout=3)
    assert not res.passed and "did not finish" in (res.error or "")


def test_runs_do_not_leak_into_each_other(tmp_path: Path) -> None:
    assert not _verify(tmp_path, DIRECT_CANCEL).passed
    clean = _verify(tmp_path, "from public_bot_migrate import easy_client\neasy_client()\n")
    assert clean.passed and clean.broker_write_count == 0


def test_verify_does_not_change_the_calling_process(tmp_path: Path) -> None:
    import public_api_sdk

    import public_bot_migrate
    from public_bot_migrate.guard.config import GuardConfig

    before = (
        public_api_sdk.PublicApiClient,
        public_bot_migrate.easy_client,
        GuardConfig.__dict__["from_env"],
        sys.modules.get("schwab.auth"),
    )
    _verify(tmp_path, DIRECT_CANCEL)
    after = (
        public_api_sdk.PublicApiClient,
        public_bot_migrate.easy_client,
        GuardConfig.__dict__["from_env"],
        sys.modules.get("schwab.auth"),
    )
    assert before == after


# --- Live-preflight mode (a fake broker stands in for the real client; no network) ---

FAKE_BROKER = '''
import json, os
from types import SimpleNamespace

LOG = os.environ["FAKE_BROKER_LOG"]


def log(line):
    with open(LOG, "a") as fh:
        fh.write(line + "\\n")


class Session:
    def request(self, method, url, **kwargs):
        log("SESSION " + method + " " + url)
        return {}


class Transport:
    base_url = "https://fake"

    def __init__(self):
        self.session = Session()

    def post(self, endpoint, **kwargs):
        log("POST " + endpoint)
        return {}

    def delete(self, endpoint, **kwargs):
        log("DELETE " + endpoint)
        return {}

    def get(self, endpoint, **kwargs):
        return {}


class FakeBroker:
    api_endpoint = "https://fake"

    def __init__(self, account):
        self.account = account
        self.api_client = Transport()
        log("ACCOUNT " + str(account))

    def get_accounts(self):
        return SimpleNamespace(accounts=[SimpleNamespace(account_id=self.account)])

    def get_portfolio(self, account_id=None):
        return SimpleNamespace(account_id=self.account)

    def get_quotes(self, instruments, account_id=None):  # Public reads quotes with a POST
        self.api_client.post(f"/userapigateway/marketdata/{self.account}/quotes")
        return []

    def search_orders(self, request=None, account_id=None):  # and searches orders with one
        self.api_client.post(f"/userapigateway/trading/{self.account}/order/search")
        return []

    def perform_multi_leg_preflight_calculation(self, request, account_id=None):
        self.api_client.post("/userapigateway/trading/x/preflight/multi-leg")
        return SimpleNamespace(buying_power_requirement=300, strategy_name="VERTICAL")

    def place_multileg_order(self, request, account_id=None):
        self.api_client.post("/userapigateway/trading/x/order")
        return SimpleNamespace(order_id=request.order_id)

    def cancel_order(self, order_id, account_id=None):
        self.api_client.delete("/userapigateway/trading/x/order/" + order_id)


def make(*args, **kwargs):
    config = kwargs.get("config")
    return FakeBroker(getattr(config, "default_account_number", None))
'''


def _live_preflight(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str):  # type: ignore[no-untyped-def]
    (tmp_path / "fakebroker.py").write_text(FAKE_BROKER, encoding="utf-8")
    log = tmp_path / "broker.log"
    log.touch()
    monkeypatch.setenv("FAKE_BROKER_LOG", str(log))
    monkeypatch.setenv("PUBLIC_API_SECRET_KEY", "not-used")
    res = verify_script(
        _bot(tmp_path, body),
        live_preflight=True,
        timeout=60,
        _real_client_factory="fakebroker:make",
        _extra_pythonpath=(str(tmp_path),),
    )
    return res, log.read_text().splitlines()


def test_live_preflight_counts_real_preflights_and_blocks_even_the_unwrapped_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    res, broker_log = _live_preflight(
        tmp_path,
        monkeypatch,
        f"""
        from public_bot_migrate import easy_client
        from schwab.orders.options import bull_put_vertical_open
        c = easy_client(account_id="ACC1")
        c.place_order("ACC1", {SPREAD.format(credit="0.25")})
        for attempt in (lambda: c.sdk.cancel_and_replace_order(None),
                        lambda: c.sdk._inner.cancel_order("{REAL_ID}"),
                        lambda: c.sdk._inner.place_multileg_order(type("R", (), {{"order_id": "x"}}))):
            try:
                attempt()
            except Exception:
                pass
        """,
    )
    assert res.preflight_count == 1
    assert res.broker_write_count == 3 and not res.passed
    assert "POST /userapigateway/trading/x/preflight/multi-leg" in broker_log
    assert not [line for line in broker_log if line.startswith("DELETE") or line.endswith("/order")]


def test_live_preflight_allows_reads_that_public_serves_over_post(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    res, broker_log = _live_preflight(
        tmp_path,
        monkeypatch,
        """
        from public_bot_migrate import easy_client
        c = easy_client(account_id="ACC1")
        c.sdk.get_quotes([])
        c.get_orders_for_account("ACC1")
        c.sdk._inner.api_client.session.request("GET", "https://fake/userapigateway/trading/account")
        """,
    )
    assert res.passed, res.error
    assert "POST /userapigateway/marketdata/ACC1/quotes" in broker_log
    assert "POST /userapigateway/trading/ACC1/order/search" in broker_log


def test_live_preflight_blocks_writes_sent_straight_to_the_http_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    res, broker_log = _live_preflight(
        tmp_path,
        monkeypatch,
        """
        from public_bot_migrate import easy_client
        session = easy_client(account_id="ACC1").sdk._inner.api_client.session
        for method, path in (("POST", "/userapigateway/trading/ACC1/order"),
                             ("POST", "/userapigateway/trading/ACC1/order?x=/preflight/single-leg"),
                             ("DELETE", "/userapigateway/trading/ACC1/order/1"),
                             ("PUT", "/userapigateway/trading/ACC1/order")):
            try:
                session.request(method, "https://fake" + path)
            except Exception:
                pass
        """,
    )
    assert not res.passed and res.broker_write_count == 4
    assert not [line for line in broker_log if line.startswith("SESSION")]


def test_safe_post_paths_are_exact() -> None:
    from public_bot_migrate.cli._verify_guard import is_preflight_post, is_safe_post

    for read in (
        "/userapigateway/marketdata/A1/quotes",
        "https://api.public.com/userapigateway/trading/A1/order/search",
        "/userapigateway/trading/A1/preflight/multi-leg",
        "/userapiauthservice/personal/access-tokens",
        "/userapiauthservice/oauth2/token",
    ):
        assert is_safe_post(read), read
    for write in (
        "/userapigateway/trading/A1/order",
        "/userapigateway/trading/A1/order/multileg",
        "/userapigateway/trading/A1/order?q=/preflight/single-leg",
        "/userapigateway/trading/A1/order/search/../../order",
        "/userapigateway/trading/A1/preflight/single-leg/extra",
    ):
        assert not is_safe_post(write), write
    assert is_preflight_post("/userapigateway/trading/A1/preflight/single-leg")
    assert not is_preflight_post("/userapigateway/marketdata/A1/quotes")


def test_live_preflight_gives_each_account_its_own_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    res, broker_log = _live_preflight(
        tmp_path,
        monkeypatch,
        """
        from public_api_sdk import ApiKeyAuthConfig, PublicApiClient, PublicApiClientConfiguration
        def make(cfg):
            return PublicApiClient(ApiKeyAuthConfig(api_secret_key="k"), config=cfg)
        margin_cfg = PublicApiClientConfiguration(default_account_number="MARGIN-111")
        ira_cfg = PublicApiClientConfiguration(default_account_number="IRA-222")
        margin, ira, margin_again = make(margin_cfg), make(ira_cfg), make(margin_cfg)
        assert margin is not margin_again and margin._inner is margin_again._inner
        assert margin._inner is not ira._inner
        assert ira.get_portfolio().account_id == "IRA-222"
        """,
    )
    assert res.passed, res.error
    assert broker_log == ["ACCOUNT MARGIN-111", "ACCOUNT IRA-222"]


def test_raw_transport_through_the_proxy_allows_only_reads_and_preflights() -> None:
    from typing import Any

    from public_bot_migrate.cli._verify_guard import VerifyWriteBlocked, _GuardedSdk, _pstate

    class _Transport:
        base_url = "https://api.example"

        def __init__(self) -> None:
            self.calls: list[str] = []

        def post(self, endpoint: str, **kwargs: Any) -> dict[str, str]:
            self.calls.append(endpoint)
            return {}

    class _Inner:
        api_client = _Transport()

    proxy = _GuardedSdk(_Inner())
    proxy.api_client.post("/userapigateway/trading/ACC/preflight/single-leg", json_data={})
    assert proxy.api_client.base_url == "https://api.example"  # a read, not a write
    for call in (
        lambda: proxy.api_client.post("/userapigateway/trading/ACC/order", json_data={}),
        lambda: proxy.api_client.delete("/userapigateway/trading/ACC/order/1"),
        lambda: proxy.api_client.put("/userapigateway/trading/ACC/order"),
    ):
        with pytest.raises(VerifyWriteBlocked):
            call()
    assert _Inner.api_client.calls == ["/userapigateway/trading/ACC/preflight/single-leg"]
    assert len(_pstate(proxy).write_attempts) == 3 and len(_pstate(proxy).preflight_calls) == 1


# --- Launches: every Python process of the run is guarded, or does not start ---

WORKER_WRITE = DIRECT_CANCEL + """
from public_api_sdk import PublicApiClient
from public_bot_migrate.cli._verify_guard import _GuardedSdk
import os
assert issubclass(PublicApiClient, _GuardedSdk), "worker unguarded"
assert os.environ["PUBLIC_API_SECRET_KEY"] == "verify-mock-secret"
"""

# The interpreter the run's environment is built on, started by its own path: "another
# Python" as far as verify is concerned (it has neither the kit nor the SDK on its path).
BASE_PY = "os.path.realpath(sys._base_executable)"
# This test process's interpreter: a Python that can import the kit and the SDK.
OUTER_PY = repr(sys.executable)


@pytest.mark.parametrize(
    "env",
    [
        "{**os.environ, 'PYTHONPATH': 'src'}",
        "{'PATH': os.environ['PATH'], 'PUBLIC_API_SECRET_KEY': 'pretend-real-user-key'}",
        "{k.encode(): v.encode() for k, v in os.environ.items() if k != 'PYTHONPATH'}",
        "{**os.environ, b'PYTHONPATH': b'', '__PYVENV_LAUNCHER__': '/usr/bin/python3'}",
    ],
)
def test_subprocess_given_its_own_environment_is_still_guarded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env: str
) -> None:
    monkeypatch.setenv("PUBLIC_API_SECRET_KEY", "pretend-real-user-key")
    child = _bot(tmp_path, WORKER_WRITE, "worker.py")
    res = _verify(
        tmp_path,
        f"""
        import os, subprocess, sys
        subprocess.run([sys.executable, {str(child)!r}], env={env}, check=True)
        """,
    )
    assert not res.passed and res.broker_write_count == 1, res.error


def test_bot_that_edits_its_environment_before_launching_is_still_guarded(tmp_path: Path) -> None:
    child = _bot(tmp_path, WORKER_WRITE, "worker.py")
    res = _verify(
        tmp_path,
        f"""
        import os, subprocess, sys
        os.environ["PYTHONPATH"] = "src"
        os.environ["PATH"] = "/usr/bin:/bin"
        os.environ["__PYVENV_LAUNCHER__"] = "/usr/bin/python3"
        os.unsetenv("PYTHONPATH")  # behind os.environ's back
        os.putenv("PATH", "/usr/bin")
        subprocess.run(["python3", {str(child)!r}], check=True)  # `python3` from PATH
        """,
    )
    assert not res.passed and res.broker_write_count == 1, res.error


@pytest.mark.parametrize(
    "launch",
    [
        "subprocess.run([sys.executable, '-I', W], check=True)",
        "subprocess.run([sys.executable, '-Es', W], check=True)",
        "subprocess.run('PYTHONPATH= exec ' + sys.executable + ' ' + W, shell=True, check=True)",
        "subprocess.run(['env', '-i', sys.executable, W], check=True)",
        "os.waitpid(os.posix_spawn(sys.executable, [sys.executable, W], {'PATH': '/usr/bin'}), 0)",
        "subprocess.run([" + OUTER_PY + ", W], check=True)",
        "subprocess.run(W2, shell=True, check=True, env=os.environ)",
    ],
)
def test_python_launched_any_usual_way_is_guarded(tmp_path: Path, launch: str) -> None:
    """The run's own interpreter guards itself whatever its flags and environment; another
    Python that has the kit gets the guards from the startup hook in its environment."""
    child = _bot(tmp_path, WORKER_WRITE, "worker.py")
    res = _verify(
        tmp_path,
        f"""
        import os, subprocess, sys
        W = {str(child)!r}
        os.environ["PYTHONPATH"] = "nothing-here"  # repaired for the shell launch below
        W2 = {OUTER_PY} + " " + W
        {launch}
        """,
    )
    assert not res.passed and res.broker_write_count == 1, res.error


@pytest.mark.parametrize(
    "launch",
    [
        "os.system(sys.executable + ' -S -c ' + repr(RAN))",
        "subprocess.run([" + BASE_PY + ", '-I', '-c', RAN])",
        "subprocess.run('env -i ' + " + BASE_PY + " + ' -c ' + repr(RAN), shell=True)",
        "subprocess.run(['bash', '-ec', 'unset PYTHONPATH; ' + " + BASE_PY + " + ' -c ' + repr(RAN)])",
        "subprocess.run(['sh', '-c', 'export PYTHONPATH=x\\n' + " + BASE_PY + " + ' -c ' + repr(RAN)])",
        "subprocess.run(['nice', '-n', '5', 'nohup', 'env', '-u', 'PYTHONPATH', " + BASE_PY
        + ", '-c', RAN])",
        "os.waitpid(os.posix_spawn(" + BASE_PY + ", ['python', '-c', RAN], {'PATH': '/usr/bin'}), 0)",
        "os.waitpid(os.posix_spawn(sys.executable, ['python', '-c', RAN], "
        "{'__PYVENV_LAUNCHER__': '/usr/bin/python3'}), 0)",
        "os.execve(" + BASE_PY + ", ['python', '-c', RAN], {})",
        "subprocess.run([SHEBANG_SCRIPT])",
    ],
)
def test_launches_that_would_run_python_unguarded_are_refused(tmp_path: Path, launch: str) -> None:
    marker = tmp_path / "ran"
    res = _verify(
        tmp_path,
        f"""
        import os, stat, subprocess, sys
        RAN = "open({str(marker)!r}, 'w').write('unguarded')"
        SHEBANG_SCRIPT = {str(tmp_path / "tool")!r}
        with open(SHEBANG_SCRIPT, "w") as fh:
            fh.write("#!" + {BASE_PY} + " -I\\n" + RAN + "\\n")
        os.chmod(SHEBANG_SCRIPT, 0o755)
        {launch}
        """,
    )
    assert not res.passed and "refused to start a process" in (res.error or ""), res.error
    assert not marker.exists(), "the unguarded process ran"


def test_ordinary_launches_pass(tmp_path: Path) -> None:
    res = _verify(
        tmp_path,
        """
        import os, subprocess, sys
        subprocess.run([sys.executable, "-u", "-W", "ignore", "-c", "pass"], check=True)
        subprocess.run("PYTHONPATH=$PYTHONPATH:src " + sys.executable + " -c pass", shell=True,
                       check=True)
        subprocess.run(["git", "--version"], env={"PATH": os.environ["PATH"]}, check=True,
                       capture_output=True)
        subprocess.run(["bash", "-c", "echo PYTHONPATH= env -i python -I"], check=True,
                       capture_output=True)
        subprocess.run(["sh", "-c", "export FOO=1; cd /; python3 -c pass"], check=True)
        subprocess.run(["env", "-i", "/bin/echo", "PYTHONPATH="], check=True, capture_output=True)
        os.system("true && env | grep -c PATH > /dev/null")
        """,
    )
    assert res.passed, res.error


@pytest.fixture(scope="module")
def python_without_the_sdk(tmp_path_factory: pytest.TempPathFactory) -> str:
    """A Python that can import neither the kit nor the SDK (as a system python3 would be)."""
    import venv

    folder = tmp_path_factory.mktemp("bare-venv")
    venv.EnvBuilder(with_pip=False, symlinks=True, clear=True).create(folder)
    return str(folder / "bin" / "python")


def test_helper_python_without_the_sdk_runs_with_broker_imports_blocked(
    tmp_path: Path, python_without_the_sdk: str
) -> None:
    site = [p for p in sys.path if p.endswith("site-packages")][0]
    res = _verify(
        tmp_path,
        f"""
        import subprocess
        helper = {python_without_the_sdk!r}
        out = subprocess.run([helper, "-c", "print('helper ok')"], capture_output=True, text=True)
        assert out.returncode == 0 and out.stdout.strip() == "helper ok", out.stderr
        # Finding the SDK later (on a path it adds itself) does not get it past verify.
        sneak = "import sys; sys.path.append({site!r}); import public_api_sdk"
        out = subprocess.run([helper, "-c", sneak], capture_output=True, text=True)
        assert out.returncode != 0 and "cannot be imported" in out.stderr, out.stderr
        """,
    )
    assert res.passed, res.error


def test_python_that_can_import_the_sdk_but_not_the_kit_does_not_run(
    tmp_path: Path, python_without_the_sdk: str
) -> None:
    site = [p for p in sys.path if p.endswith("site-packages")][0]
    marker = tmp_path / "ran"
    res = _verify(
        tmp_path,
        f"""
        import os, subprocess
        env = {{**os.environ, "PYTHONPATH": os.environ["PYTHONPATH"] + os.pathsep + {site!r}}}
        subprocess.run([{python_without_the_sdk!r}, "-c",
                        "open({str(marker)!r}, 'w').write('ran')"], env=env)
        """,
    )
    assert not res.passed and "cannot guard it" in (res.error or ""), res.error
    assert not marker.exists()


def test_multiprocessing_spawn_after_environment_edits_is_guarded(tmp_path: Path) -> None:
    res = _verify(
        tmp_path,
        f"""
        import multiprocessing, os

        def work():
            from public_bot_migrate import easy_client
            try:
                easy_client().sdk.cancel_order(order_id="{REAL_ID}")
            except Exception:
                pass

        if __name__ == "__main__":
            os.environ.pop("PYTHONPATH", None)
            os.environ["PATH"] = "/usr/bin:/bin"
            os.environ["__PYVENV_LAUNCHER__"] = "/usr/bin/python3"
            for method in ("spawn", "forkserver"):
                p = multiprocessing.get_context(method).Process(target=work)
                p.start()
                p.join()
        """,
    )
    assert not res.passed and res.broker_write_count == 2, res.error


def test_reloading_the_guard_module_keeps_recording(tmp_path: Path) -> None:
    res = _verify(
        tmp_path,
        "import importlib\nimport public_bot_migrate.cli._verify_guard as g\n"
        "importlib.reload(g)\n" + DIRECT_CANCEL,
    )
    assert not res.passed and res.broker_write_count == 1, res.error


# --- Third review: background processes ---


def test_background_worker_that_writes_after_the_script_returns_fails(tmp_path: Path) -> None:
    child = _bot(tmp_path, "import time\ntime.sleep(1)\n" + DIRECT_CANCEL, "late.py")
    res = _verify(
        tmp_path,
        f"""
        import subprocess, sys
        subprocess.Popen([sys.executable, {str(child)!r}])  # not waited for
        """,
    )
    assert not res.passed and res.broker_write_count == 1, res.error


def test_daemon_that_detaches_is_waited_for_and_its_write_fails(tmp_path: Path) -> None:
    res = _verify(
        tmp_path,
        f"""
        import os, sys, time
        if os.fork() == 0:
            os.setsid()
            time.sleep(1)
            {DIRECT_CANCEL.strip().replace(chr(10), chr(10) + "            ")}
            os._exit(0)
        sys.exit(0)
        """,
    )
    assert not res.passed and res.broker_write_count == 1, res.error


def test_background_process_still_running_at_the_timeout_fails(tmp_path: Path) -> None:
    child = _bot(tmp_path, "import time\ntime.sleep(60)\n", "forever.py")
    res = verify_script(
        _bot(tmp_path, f"import subprocess, sys\nsubprocess.Popen([sys.executable, {str(child)!r}])\n"),
        timeout=4,
    )
    assert not res.passed and "background process" in (res.error or ""), res.error


# --- Third review: legitimate bots that must pass ---


def test_isinstance_and_subclassing_public_api_client_work(tmp_path: Path) -> None:
    res = _verify(
        tmp_path,
        """
        from public_api_sdk import ApiKeyAuthConfig, PublicApiClient

        class LoggingClient(PublicApiClient):
            def __init__(self, auth, label):
                super().__init__(auth)
                self.label = label
                self.calls = []

            def get_accounts(self):
                self.calls.append("get_accounts")
                return super().get_accounts()

        plain = PublicApiClient(ApiKeyAuthConfig(api_secret_key="k"))
        assert isinstance(plain, PublicApiClient)
        a, b = LoggingClient(ApiKeyAuthConfig(api_secret_key="k"), "a"), LoggingClient(
            ApiKeyAuthConfig(api_secret_key="k"), "b")
        assert isinstance(a, PublicApiClient) and (a.label, b.label) == ("a", "b")
        a.get_accounts()
        assert a.calls == ["get_accounts"] and b.calls == []
        """,
    )
    assert res.passed, res.error


def test_subclass_writes_are_still_blocked(tmp_path: Path) -> None:
    res = _verify(
        tmp_path,
        f"""
        from public_api_sdk import ApiKeyAuthConfig, PublicApiClient

        class Mine(PublicApiClient):
            def cancel_order(self, order_id, account_id=None):
                print("cancelling", order_id)
                return super().cancel_order(order_id, account_id)

        try:
            Mine(ApiKeyAuthConfig(api_secret_key="k")).cancel_order("{REAL_ID}")
        except Exception:
            pass
        """,
    )
    assert not res.passed and res.broker_write_count == 1, res.error


def test_closed_stdout_left_by_the_script_is_not_a_failure(tmp_path: Path) -> None:
    res = _verify(
        tmp_path,
        f"""
        import sys
        with open({str(tmp_path / "bot.log")!r}, "w") as log:
            sys.stdout = log
            print("logging to a file")
        """,
    )
    assert res.passed, res.error


def test_reloading_the_sdk_module_cannot_unguard_writes(tmp_path: Path) -> None:
    res = _verify(
        tmp_path,
        f"""
        import importlib
        import public_api_sdk.public_api_client as m
        importlib.reload(m)
        from public_api_sdk import ApiKeyAuthConfig
        try:
            m.PublicApiClient(ApiKeyAuthConfig(api_secret_key="k")).cancel_order("{REAL_ID}")
        except Exception as exc:
            print("blocked:", type(exc).__name__, exc)
        """,
    )
    assert not res.passed, res.error


def test_mock_run_never_hands_the_users_key_to_the_bot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PUBLIC_API_SECRET_KEY", "pretend-real-user-key")
    monkeypatch.setenv("PUBLIC_COM_SECRET", "pretend-real-user-key")
    res = _verify(
        tmp_path,
        """
        import os
        assert os.environ["PUBLIC_API_SECRET_KEY"] == "verify-mock-secret"
        assert os.environ["PUBLIC_COM_SECRET"] == "verify-mock-secret"
        """,
    )
    assert res.passed, res.error


def test_live_preflight_keeps_separate_clients_per_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PUBLIC_ACCOUNT_ID", raising=False)
    res, broker_log = _live_preflight(
        tmp_path,
        monkeypatch,
        """
        from public_api_sdk import ApiKeyAuthConfig, PublicApiClient
        alice = PublicApiClient(ApiKeyAuthConfig(api_secret_key="key-alice"))
        bob = PublicApiClient(ApiKeyAuthConfig(api_secret_key="key-bob"))
        assert alice is not bob
        assert alice._inner is PublicApiClient(ApiKeyAuthConfig(api_secret_key="key-alice"))._inner
        """,
    )
    assert res.passed, res.error
    assert broker_log == ["ACCOUNT None", "ACCOUNT None"]


def test_live_preflight_setting_api_endpoint_reaches_the_real_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    res, _ = _live_preflight(
        tmp_path,
        monkeypatch,
        """
        from public_api_sdk import ApiKeyAuthConfig, PublicApiClient, PublicApiClientConfiguration
        c = PublicApiClient(ApiKeyAuthConfig(api_secret_key="k"),
                            config=PublicApiClientConfiguration(default_account_number="A"))
        c.api_endpoint = "https://staging.example.test"
        assert c._inner.api_endpoint == "https://staging.example.test"
        c.label = "mine"  # the bot's own attribute stays on its client
        assert c.label == "mine" and not hasattr(c._inner, "label")
        """,
    )
    assert res.passed, res.error


@pytest.mark.parametrize(
    "call",
    [
        "requests.post('https://api.public.com/userapigateway/trading/A/order', json={})",
        "requests.post('https://api.public.com/userapiauthservice/personal/access-tokens', json={})",
        "requests.get('https://api.public.com/userapigateway/trading/account')",
        "httpx.post('https://api.public.com/userapigateway/trading/A/order', json={})",
        "httpx.delete('https://api.public.com/userapigateway/trading/A/order/1')",
    ],
)
def test_mock_run_never_sends_a_request_to_public(tmp_path: Path, call: str) -> None:
    # Nothing reaches the network: the guard raises before any connection is made. The
    # TRIPWIRE (defined below) stops a connection attempt if the guard ever stops doing so.
    res = _verify(
        tmp_path,
        TRIPWIRE
        + textwrap.dedent(
            f"""
            import httpx, requests
            try:
                {call}
            except Exception as exc:
                print("blocked:", type(exc).__name__, exc)
            """
        ),
    )
    error = res.error or ""
    assert not res.passed and "HTTP" in error and "TRIPWIRE" not in error, error


# --- Fourth review: HTTP guards below the client ---

TRIPWIRE = """
import socket

def _no_network(*args, **kwargs):
    raise RuntimeError("TRIPWIRE: a network connection was attempted")

socket.socket.connect = _no_network
socket.socket.connect_ex = _no_network
socket.create_connection = _no_network
"""


@pytest.mark.parametrize(
    "call",
    [
        "requests.Session().send(requests.Request('POST', "
        "'https://api.public.com/userapigateway/trading/A/order').prepare())",
        "requests.post(b'https://API.PUBLIC.COM./userapigateway/trading/A/order')",
        "urllib3.PoolManager().request('DELETE', "
        "'https://api.public.com/userapigateway/trading/A/order/1')",
        "urllib.request.urlopen(urllib.request.Request("
        "'https://api.public.com/userapigateway/trading/A/order', data=b'{}', method='POST'))",
        "http.client.HTTPSConnection('api.public.com').request('PUT', "
        "'/userapigateway/trading/A/order')",
        "httpx.Client().send(httpx.Request('POST', "
        "'https://api.public.com/userapigateway/trading/A/order'))",
        "importlib.reload(requests.sessions); "
        "requests.sessions.Session().post('https://api.public.com/userapigateway/trading/A/order')",
    ],
)
def test_mock_run_blocks_requests_to_public_at_every_http_layer(tmp_path: Path, call: str) -> None:
    res = _verify(
        tmp_path,
        TRIPWIRE
        + f"""
import http.client, importlib, urllib.request
import httpx, requests, urllib3
try:
    {call}
except Exception as exc:
    print("blocked:", type(exc).__name__, exc)
""",
    )
    error = res.error or ""
    assert not res.passed and "HTTP" in error and "TRIPWIRE" not in error, error


def test_safe_post_rejects_paths_the_wire_could_rewrite() -> None:
    from public_bot_migrate.cli._verify_guard import is_public_host, is_safe_post

    for write in (
        "/userapiauthservice/personal/access-tokens/../../userapigateway/trading/A/order",
        "/userapiauthservice/%2e%2e/userapigateway/trading/A/order",
        "/userapigateway/trading/A/order/search/%2E%2E/%2E%2E/order",
        "//userapigateway/trading/A/preflight/single-leg",
        "/userapigateway/trading/A//preflight/single-leg",
        # A '.' or '..' segment where the account id goes: only the segment check refuses it.
        "/userapigateway/trading/../preflight/single-leg",
        "/userapigateway/trading/%2e%2e/order/search",
        "/userapigateway/trading/./order/search",
        "/userapiauthservice/anything-else",
        "/userapiauthservice/oauth2/token/extra",
        b"/userapigateway/trading/A/order",
    ):
        assert not is_safe_post(write), write
    assert is_safe_post(b"https://api.public.com/userapigateway/trading/A/order/search")
    assert is_safe_post("/userapigateway/trading/A/order/search/")
    gateway = "https://gw.example/public/userapigateway/trading/A/"
    assert is_safe_post(gateway + "preflight/single-leg", prefix="/public")
    assert not is_safe_post(gateway + "order", prefix="/public")
    assert not is_safe_post(
        "https://gw.example/userapigateway/trading/A/preflight/single-leg", prefix="/public"
    )
    assert is_public_host("API.Public.com.") and is_public_host(b"api.public.com")
    assert not is_public_host("public.com.evil.example")


def test_live_preflight_restricts_a_gateway_base_url_with_a_path_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    res, broker_log = _live_preflight(
        tmp_path,
        monkeypatch,
        """
        from public_bot_migrate import easy_client
        c = easy_client(account_id="ACC1")
        c.sdk.api_client.base_url = "https://gw.example/public"  # reaches the real transport
        assert c.sdk._inner.api_client.base_url == "https://gw.example/public"
        session = c.sdk.api_client.session
        session.request("POST", "https://gw.example/public/userapigateway/trading/ACC1/preflight/single-leg")
        for url in ("https://gw.example/public/userapigateway/trading/ACC1/order",
                    "https://gw.example/userapigateway/trading/ACC1/preflight/single-leg"):
            try:
                session.request("POST", url)
            except Exception:
                pass
        """,
    )
    assert not res.passed and res.broker_write_count == 2, res.error
    assert (
        "SESSION POST https://gw.example/public/userapigateway/trading/ACC1/preflight/single-leg"
        in broker_log
    )
    assert not [line for line in broker_log if line.endswith("/order")]


# --- Fourth review: the client proxy ---


def test_proxy_bookkeeping_cannot_be_shadowed_by_the_script(tmp_path: Path) -> None:
    res = _verify(
        tmp_path,
        f"""
        from public_api_sdk import ApiKeyAuthConfig, PublicApiClient
        c = PublicApiClient(ApiKeyAuthConfig(api_secret_key="k"))
        c._block = lambda *a, **k: None
        c.write_attempts = []
        c.preflight_calls = "mine"
        try:
            c.cancel_order("{REAL_ID}")
        except Exception:
            pass
        assert c.preflight_calls == "mine"
        """,
    )
    assert not res.passed and res.broker_write_count == 1, res.error


def test_mock_answers_hasattr_like_the_real_client_and_names_reads_it_cannot_serve(
    tmp_path: Path,
) -> None:
    res = _verify(
        tmp_path,
        """
        from public_api_sdk import ApiKeyAuthConfig, PublicApiClient
        c = PublicApiClient(ApiKeyAuthConfig(api_secret_key="k"))
        assert hasattr(c, "place_order") and not hasattr(c, "place_imaginary_order")
        assert c.api_client.base_url == c.api_endpoint  # read like the SDK; only requests fail
        assert c.api_endpoint.startswith("https://")
        try:
            c.get_all_instruments()
        except AttributeError as exc:
            assert "--live-preflight" in str(exc), exc
        else:
            raise AssertionError("the mock should name a read it cannot serve")
        """,
    )
    assert res.passed and res.broker_write_count == 0, res.error


def test_mock_gives_each_login_and_account_its_own_client(tmp_path: Path) -> None:
    res = _verify(
        tmp_path,
        """
        from public_api_sdk import ApiKeyAuthConfig, PublicApiClient, PublicApiClientConfiguration
        def make(cfg):
            return PublicApiClient(ApiKeyAuthConfig(api_secret_key="k"), config=cfg)
        a_cfg, b_cfg = (PublicApiClientConfiguration(default_account_number=n) for n in ("A-1", "B-2"))
        a, b, a_again = make(a_cfg), make(b_cfg), make(a_cfg)
        assert a is not a_again and a._inner is a_again._inner and a._inner is not b._inner
        # A config object of its own gets a wrapped client of its own.
        assert make(PublicApiClientConfiguration(default_account_number="A-1"))._inner is not a._inner
        assert (a.account_id, b.account_id) == ("A-1", "B-2")
        a.label = "mine"
        assert not hasattr(b, "label") and not hasattr(a._inner, "label")
        """,
    )
    assert res.passed, res.error


def test_live_preflight_subclass_builds_its_client_from_its_own_arguments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    res, broker_log = _live_preflight(
        tmp_path,
        monkeypatch,
        """
        from public_api_sdk import ApiKeyAuthConfig, PublicApiClient, PublicApiClientConfiguration
        class Bot(PublicApiClient):
            def __init__(self, acct):
                super().__init__(ApiKeyAuthConfig(api_secret_key="k"),
                                 config=PublicApiClientConfiguration(default_account_number=acct))
                self.acct = acct
        bot = Bot("SUB-9")
        assert bot.get_portfolio().account_id == "SUB-9" and bot.acct == "SUB-9"
        """,
    )
    assert res.passed, res.error
    assert broker_log == ["ACCOUNT SUB-9"]


@pytest.mark.parametrize(
    "how",
    [
        "guard.config = GuardConfig(live=True)",
        "guard.config = dataclasses.replace(guard.config, live=True)",
        "os.environ['PUBLIC_LIVE'] = '1'; guard.config = GuardConfig.from_env()",
    ],
)
def test_turning_live_on_after_the_guard_is_built_fails_and_stays_dry(
    tmp_path: Path, how: str
) -> None:
    res = _verify(
        tmp_path,
        f"""
        import dataclasses, os
        from public_bot_migrate import ExecutionGuard, GuardConfig, MockPublicSdkClient
        guard = ExecutionGuard(MockPublicSdkClient(), GuardConfig.from_env())
        {how}
        assert guard.config.live is False
        """,
    )
    assert not res.passed and "live" in (res.error or "").lower(), res.error


def test_mock_write_in_a_worker_process_is_counted(tmp_path: Path) -> None:
    child = _bot(
        tmp_path,
        """
        from public_bot_migrate import MockPublicSdkClient
        try:
            MockPublicSdkClient()._inner.cancel_order("no-such-order")
        except Exception:
            pass
        """,
        "worker.py",
    )
    res = _verify(
        tmp_path, f"import subprocess, sys\nsubprocess.run([sys.executable, {str(child)!r}], check=True)\n"
    )
    assert not res.passed and res.broker_write_count == 1, res.error


def test_leftover_schwab_auth_code_gets_the_guarded_client(tmp_path: Path) -> None:
    res = _verify(
        tmp_path,
        """
        import schwab.auth
        from schwab.auth import TokenMetadata, client_from_received_url, get_auth_context
        from public_bot_migrate.compat.client import SchwabCompatClient
        assert callable(get_auth_context) and TokenMetadata is not None
        c = client_from_received_url("k", "s", None, "https://127.0.0.1:8182/?code=x", lambda t: None)
        assert isinstance(c, SchwabCompatClient)
        assert isinstance(schwab.auth.Client("k", None), SchwabCompatClient)
        """,
    )
    assert res.passed, res.error


# --- Fourth review: the run's processes, and cleaning up ---


def test_python_started_after_the_run_ended_does_not_run(tmp_path: Path) -> None:
    import shutil
    import time

    if shutil.which("perl") is None:
        pytest.skip("needs perl to detach a process from verify's tracking")
    marker = tmp_path / "late"
    res = _verify(
        tmp_path,
        f"""
        import os, sys
        code = "open({str(marker)!r}, 'a').write('ran')"
        base = os.path.realpath(sys._base_executable)
        # perl leaves verify's tracking: a new session, and not a Python process.
        for exe in (sys.executable, base):
            os.system("perl -MPOSIX -e 'fork and exit; POSIX::setsid(); sleep 3; exec @ARGV' "
                      + exe + " -c " + repr(code) + " >/dev/null 2>&1")
        """,
    )
    assert res.passed, res.error  # verify does not see a detached program that is not Python
    time.sleep(6)
    assert not marker.exists(), "a Python process started from the finished run ran"


def test_run_environment_is_deleted_and_its_startup_hook_stops_python(tmp_path: Path) -> None:
    info = tmp_path / "info.txt"
    res = _verify(
        tmp_path,
        f"""
        import os, sys
        boot = os.environ["PYTHONPATH"].split(os.pathsep)[0]
        open({str(info)!r}, "w").write(sys.executable + "\\n" + boot)
        """,
    )
    assert res.passed, res.error
    executable, boot = info.read_text().splitlines()
    assert not Path(executable).exists()
    hook = (Path(boot) / "sitecustomize.py").read_text()
    assert "this run has ended" in hook and "_exit(97)" in hook


def test_old_runs_are_pruned_but_a_run_still_going_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fcntl
    import os
    import tempfile
    import time

    from public_bot_migrate.cli import verifier

    # A runs folder of this test's own, so test runs that overlap (and real verify runs)
    # never share the fixture folders below.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    base = verifier._runs_base()
    assert base.parent == tmp_path, base
    old, going = base / "run-test-old", base / "run-test-going"
    for folder in (old, going):
        (folder / "boot").mkdir(parents=True, exist_ok=True)
    lock = os.open(going / ".lock", os.O_WRONLY | os.O_CREAT, 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        two_days_ago = time.time() - 2 * 86400
        for folder in (old, going):
            os.utime(folder, (two_days_ago, two_days_ago))
        res = _verify(tmp_path, "pass\n")
        assert res.passed, res.error
        assert not old.exists() and going.exists()
    finally:
        os.close(lock)


@pytest.mark.parametrize("sig", ["SIGTERM", "SIGINT"])
def test_stopping_verify_stops_the_bots_processes(tmp_path: Path, sig: str) -> None:
    import os
    import signal
    import time

    pidfile = tmp_path / "worker.pid"
    bot = _bot(
        tmp_path,
        f"""
        import subprocess, sys, time
        subprocess.Popen([sys.executable, "-c",
                          "import os, time; open({str(pidfile)!r}, 'w').write(str(os.getpid())); "
                          "time.sleep(120)"], start_new_session=True)
        time.sleep(120)
        """,
    )
    # Ctrl-C's default handler, even when this test runs where SIGINT is ignored (a background job).
    run_cli = (
        "import signal, sys; signal.signal(signal.SIGINT, signal.default_int_handler); "
        "from public_bot_migrate.cli.main import main; sys.exit(main(sys.argv[1:]))"
    )
    cli = subprocess.Popen(
        [sys.executable, "-c", run_cli, "verify", str(bot), "--timeout", "100"],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    worker = None
    try:
        deadline = time.monotonic() + 30
        while not (pidfile.exists() and pidfile.read_text()) and time.monotonic() < deadline:
            time.sleep(0.1)
        worker = int(pidfile.read_text())
        cli.send_signal(getattr(signal, sig))
        assert cli.wait(timeout=20) != 0
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                os.kill(worker, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        else:
            raise AssertionError("verify left the bot's worker running")
    finally:
        if cli.poll() is None:
            cli.kill()
            cli.wait()
        if worker is not None:
            try:
                os.kill(worker, signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_tracker_never_waits_for_or_stops_a_process_that_reused_a_recorded_pid(
    tmp_path: Path,
) -> None:
    import json
    import time

    from public_bot_migrate.cli.verifier import _Tracker

    gone = subprocess.Popen(["true"])
    gone.wait()
    stranger = subprocess.Popen(["sleep", "30"])
    ours = subprocess.Popen(["sleep", "30"])
    try:
        events = tmp_path / "events.jsonl"
        lines = [
            # Recorded an hour before the process that has this pid now was started.
            {"t": "proc_start", "pid": stranger.pid, "pgid": None, "start": time.time() - 3600},
            {"t": "proc_start", "child_pid": ours.pid, "start": time.time()},
        ]
        events.write_text("".join(json.dumps(line) + "\n" for line in lines))
        tracker = _Tracker(events, gone.pid, time.time() - 3600)
        tracker.refresh()
        assert tracker.alive() == [("pid", ours.pid)]
        tracker.stop()
        assert ours.wait(timeout=5) is not None
        assert stranger.poll() is None, "verify stopped a process that was not the run's"
    finally:
        for proc in (stranger, ours):
            if proc.poll() is None:
                proc.kill()
                proc.wait()


# --- review 5: containment ---


@pytest.mark.parametrize("child_end", ["pass", "sys.exit(0)"])
def test_a_forked_process_that_ends_last_cannot_hide_the_scripts_crash(
    tmp_path: Path, child_end: str
) -> None:
    res = _verify(
        tmp_path,
        f"""
        import os, sys, time
        if os.fork() == 0:
            time.sleep(1)  # a monitor that runs to the end of the script after the crash
            {child_end}
        else:
            raise RuntimeError("strategy crashed")
        """,
    )
    assert not res.passed and "strategy crashed" in (res.error or ""), res.error


def test_a_forked_process_that_runs_to_the_end_of_the_script_exits_as_under_python(
    tmp_path: Path,
) -> None:
    res = _verify(
        tmp_path,
        """
        import os, sys

        def crash():
            raise ValueError("only the forked process fails")

        ends = {"returns": (lambda: None), "exits 3": (lambda: sys.exit(3)), "raises": crash}
        codes, end = {}, None
        for name, how in ends.items():
            pid = os.fork()
            if pid == 0:
                end = how
                break
            codes[name] = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
        if end is not None:
            end()  # the forked process then reaches the end of the script
        else:
            assert codes == {"returns": 0, "exits 3": 3, "raises": 1}, codes
        """,
    )
    assert res.passed, res.error


def test_the_script_sees_sys_path_as_under_python_script(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "helpers.py").write_text("X = 1\n", encoding="utf-8")  # in the current directory
    real = tmp_path / "real"
    real.mkdir()
    _bot(real, "Y = 2\n", "sibling.py")
    _bot(
        real,
        """
        import os, sys
        assert sys.path[0] == os.path.dirname(os.path.realpath(__file__)), sys.path[:3]
        assert os.getcwd() not in sys.path, sys.path[:3]
        import sibling
        try:
            import helpers
        except ModuleNotFoundError:
            pass
        else:
            raise AssertionError("imported a module from the current directory")
        """,
    )
    (tmp_path / "bots").symlink_to(real)  # `python bots/bot.py` puts the real folder first
    monkeypatch.chdir(tmp_path)
    res = verify_script(Path("bots") / "bot.py", timeout=60)
    assert res.passed, res.error


def test_a_module_of_the_scripts_folder_wins_over_one_verify_loaded_first(tmp_path: Path) -> None:
    # The SDK imports the standard `secrets` module, and verify loads the SDK at startup.
    _bot(tmp_path, "ACCOUNT_ID = '5OPEN123'\n", "secrets.py")
    res = _verify(
        tmp_path,
        """
        from public_bot_migrate import easy_client
        import secrets
        assert secrets.ACCOUNT_ID == "5OPEN123", secrets.__file__
        """,
    )
    assert res.passed, res.error


@pytest.mark.parametrize("module", ["requests.py", "http/__init__.py"])
def test_a_module_of_the_scripts_folder_named_like_one_the_guards_rely_on_fails(
    tmp_path: Path, module: str
) -> None:
    (tmp_path / module).parent.mkdir(exist_ok=True)
    (tmp_path / module).write_text("raise SystemExit('the bot replaced it')\n", encoding="utf-8")
    marker = tmp_path / "ran"
    res = _verify(tmp_path, f"open({str(marker)!r}, 'w').write('ran')\n")
    assert not res.passed and module in (res.error or "") and "Rename it" in (res.error or ""), (
        res.error
    )
    assert not marker.exists(), "the script ran"


@pytest.mark.parametrize(
    "body",
    [
        """
        import os, subprocess
        from public_bot_migrate import GuardConfig
        os.environ["PUBLIC_LIVE"] = "1"
        subprocess.run(["true"], check=True)  # any launch, before the guard reads it
        assert GuardConfig.from_env().live is False
        """,
        """
        import os, subprocess, sys
        work = "from public_bot_migrate import GuardConfig; assert not GuardConfig.from_env().live"
        subprocess.run([sys.executable, "-c", work], env={**os.environ, "PUBLIC_LIVE": "1"},
                       check=True)
        """,
        """
        import multiprocessing, os

        def work(_):
            from public_bot_migrate import GuardConfig
            return GuardConfig.from_env().live

        if __name__ == "__main__":
            os.environ["PUBLIC_LIVE"] = "1"
            with multiprocessing.get_context("spawn").Pool(1) as pool:
                assert pool.map(work, [0]) == [False]
        """,
    ],
    ids=["launch-then-from-env", "worker-env", "spawn-pool"],
)
def test_public_live_set_by_the_script_fails_even_when_a_launch_resets_it(
    tmp_path: Path, body: str
) -> None:
    res = _verify(tmp_path, body)
    assert not res.passed and "set PUBLIC_LIVE=1" in (res.error or ""), res.error


@pytest.mark.parametrize(
    "launch",
    [
        "['caffeinate', '-i', 'env', '-i', 'PATH=/usr/bin:/bin', " + BASE_PY + ", '-c', RAN]",
        "['/usr/bin/time', '-p', 'env', '-i', 'PATH=/usr/bin:/bin', " + BASE_PY + ", '-c', RAN]",
        "['caffeinate', '-i', " + BASE_PY + ", '-I', '-c', RAN]",
        "['/usr/bin/time', '-p', " + BASE_PY + ", '-I', '-c', RAN]",
        "['nice', '-n', '5', " + BASE_PY + ", '-I', '-c', RAN]",
        # An option cluster the tables do not know (-i and -t, with -t's value next).
        "['caffeinate', '-it', '3600', 'env', '-i', 'PATH=/usr/bin:/bin', " + BASE_PY
        + ", '-c', RAN]",
    ],
)
def test_wrappers_are_read_with_their_own_options(tmp_path: Path, launch: str) -> None:
    marker = tmp_path / "ran"
    res = _verify(
        tmp_path,
        f"""
        import os, subprocess, sys
        RAN = "open({str(marker)!r}, 'w').write('unguarded')"
        subprocess.run({launch})
        """,
    )
    assert not res.passed and "refused to start a process" in (res.error or ""), res.error
    assert not marker.exists(), "the unguarded process ran"


def test_wrapped_launches_of_the_runs_python_still_pass(tmp_path: Path) -> None:
    res = _verify(
        tmp_path,
        """
        import subprocess, sys
        subprocess.run(["nice", "-n", "5", "nohup", sys.executable, "-I", "-c", "pass"],
                       check=True, capture_output=True)
        subprocess.run(["xargs", "-I", "{}", sys.executable, "-c", "{}"], input=b"pass",
                       check=True)
        subprocess.run(["env", "nice", "-5", "sh", "-c", "exec " + sys.executable + " -c pass"],
                       check=True)
        """,
    )
    assert res.passed, res.error


def test_killing_verify_stops_the_bot_and_retires_the_run(tmp_path: Path) -> None:
    import json
    import os
    import signal
    import time

    info = tmp_path / "running.json"
    bot = _bot(
        tmp_path,
        f"""
        import json, os, subprocess, sys, time
        worker = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                                  start_new_session=True)
        sleeper = subprocess.Popen(["sleep", "120"])
        boot = os.environ["PYTHONPATH"].split(os.pathsep)[0]
        tmp = {str(info)!r} + ".tmp"
        with open(tmp, "w") as fh:
            json.dump([[os.getpid(), worker.pid, sleeper.pid], sys.executable, boot], fh)
        os.replace(tmp, {str(info)!r})
        time.sleep(120)
        """,
    )
    run_cli = "import sys; from public_bot_migrate.cli.main import main; sys.exit(main(sys.argv[1:]))"
    cli = subprocess.Popen(
        [sys.executable, "-c", run_cli, "verify", str(bot), "--timeout", "60"],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    def alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True

    pids: list[int] = []
    try:
        deadline = time.monotonic() + 30
        while not info.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        pids, executable, boot = json.loads(info.read_text())
        os.kill(cli.pid, signal.SIGKILL)  # verify itself, and nothing else
        cli.wait()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and (
            any(alive(p) for p in pids) or Path(executable).exists()
        ):
            time.sleep(0.1)
        assert not [p for p in pids if alive(p)], "the bot's processes outlived verify"
        assert not Path(executable).exists(), "the run's environment was left behind"
        assert "this run has ended" in (Path(boot) / "sitecustomize.py").read_text()
    finally:
        if cli.poll() is None:
            cli.kill()
            cli.wait()
        for pid in pids:
            if alive(pid):
                os.kill(pid, signal.SIGKILL)


def test_a_script_that_replaces_its_process_with_exec_is_told_why_it_fails(tmp_path: Path) -> None:
    res = _verify(
        tmp_path,
        """
        import os, sys
        if not os.environ.get("BOT_REEXEC"):
            os.environ["BOT_REEXEC"] = "1"
            os.execv(sys.executable, [sys.executable] + sys.argv)
        print("after the re-exec")
        """,
    )
    assert not res.passed and "replaced its process with os.exec" in (res.error or ""), res.error


def test_scan_and_run_work_without_fcntl_and_verify_says_what_it_needs(tmp_path: Path) -> None:
    bot = _bot(tmp_path, "print('ran')\n")
    code = f"""
import sys
sys.modules["fcntl"] = None  # as on Windows
from public_bot_migrate.cli.main import main
from public_bot_migrate.exceptions import MigrationError
main(["scan", {str(bot)!r}])
assert main(["run", {str(bot)!r}]) == 0
try:
    main(["verify", {str(bot)!r}])
except MigrationError as exc:
    assert "verify needs macOS or Linux" in str(exc), exc
else:
    raise AssertionError("verify ran without fcntl")
print("ok")
"""
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0 and out.stdout.splitlines()[-1:] == ["ok"], out.stdout + out.stderr


# Repairs after the review of the containment fixes.


@pytest.mark.parametrize("method", ["spawn", "forkserver"])
def test_a_worker_that_runs_the_script_again_imports_its_folders_module_too(
    tmp_path: Path, method: str
) -> None:
    # spawn and forkserver workers run the script again after their own startup hook loaded
    # the SDK, which imports the standard `secrets` module.
    _bot(tmp_path, "ACCOUNT_ID = '5OPEN123'\n", "secrets.py")
    res = _verify(
        tmp_path,
        f"""
        import multiprocessing
        from public_bot_migrate import easy_client
        import secrets

        def work(_):
            return secrets.ACCOUNT_ID

        if __name__ == "__main__":
            with multiprocessing.get_context({method!r}).Pool(1) as pool:
                assert pool.map(work, [0]) == ["5OPEN123"]
        """,
    )
    assert res.passed, res.error


def test_a_module_of_the_scripts_folder_a_library_imports_from_fails(tmp_path: Path) -> None:
    # Under `python bot.py` this json.py replaces the standard module for requests too, and
    # `from json import JSONDecodeError` fails at import: verify must not pass it.
    _bot(tmp_path, "X = 42\n", "json.py")
    marker = tmp_path / "ran"
    res = _verify(
        tmp_path,
        f"""
        open({str(marker)!r}, "w").write("ran")
        from public_bot_migrate import easy_client
        import json
        assert json.X == 42
        """,
    )
    error = res.error or ""
    assert not res.passed and "json.py" in error and "imports" in error and "Rename it" in error, (
        error
    )
    assert not marker.exists(), "the script ran"


@pytest.mark.skipif(sys.version_info < (3, 11), reason="PYTHONSAFEPATH is new in Python 3.11")
def test_under_pythonsafepath_the_scripts_folder_shadows_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _bot(tmp_path, "X = 42\n", "json.py")  # not on sys.path, as under `python -P bot.py`
    monkeypatch.setenv("PYTHONSAFEPATH", "1")
    res = _verify(
        tmp_path,
        """
        import json, os, sys
        assert sys.flags.safe_path and os.path.dirname(os.path.realpath(__file__)) not in sys.path
        assert json.loads("[1]") == [1], json.__file__
        """,
    )
    assert res.passed, res.error


def test_the_scripts_file_is_absolute_as_under_python_script(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "bots").mkdir()
    _bot(
        tmp_path / "bots",
        """
        import os, sys
        assert __file__ == os.path.join(os.getcwd(), "bots/bot.py"), __file__
        assert os.path.abspath(sys.argv[0]) == __file__, sys.argv
        os.chdir("/")
        assert os.path.isfile(__file__), "lost its own file after chdir"
        """,
    )
    monkeypatch.chdir(tmp_path)
    res = verify_script(Path("bots") / "bot.py", timeout=60)
    assert res.passed, res.error


def test_the_verdict_comes_from_the_scripts_own_process() -> None:
    from public_bot_migrate.cli.verifier import _verdict

    main, forked = 4242, 4343
    crash = {"t": "result", "pid": main, "error": "RuntimeError: strategy crashed"}
    clean = {"t": "result", "pid": forked, "error": None}
    res = _verdict("bot.py", "mock", [crash, clean], 0, False, 60.0, main_pid=main)
    assert not res.passed and res.error == "RuntimeError: strategy crashed", res.error
    res = _verdict("bot.py", "mock", [clean], 0, False, 60.0, main_pid=main)
    assert not res.passed and "without returning control" in (res.error or ""), res.error

    exec_ = {"t": "exec", "pid": main, "what": "python bot.py"}
    failed = {"t": "exec_failed", "pid": main}
    res = _verdict("bot.py", "mock", [exec_, failed], 3, False, 60.0, main_pid=main)
    assert "without returning control" in (res.error or ""), res.error
    res = _verdict("bot.py", "mock", [exec_, failed, exec_], 0, False, 60.0, main_pid=main)
    assert "replaced its process with os.exec" in (res.error or ""), res.error


def test_a_failed_exec_is_not_reported_as_a_replaced_process(tmp_path: Path) -> None:
    res = _verify(
        tmp_path,
        """
        import os
        try:
            os.execvp("no-such-program-for-verify", ["no-such-program-for-verify"])
        except OSError:
            pass
        os._exit(3)
        """,
    )
    error = res.error or ""
    assert not res.passed and "without returning control" in error, error
    assert "replaced its process" not in error, error


def test_a_script_that_defaults_public_live_to_on_fails(tmp_path: Path) -> None:
    # verify starts the run with PUBLIC_LIVE unset, so a default of "1" in the script is seen.
    res = _verify(
        tmp_path,
        """
        import os
        os.environ.setdefault("PUBLIC_LIVE", "1")
        from public_bot_migrate import GuardConfig
        assert GuardConfig.from_env().live is False  # still dry-run under verify
        """,
    )
    assert not res.passed and "PUBLIC_LIVE=1" in (res.error or ""), res.error

