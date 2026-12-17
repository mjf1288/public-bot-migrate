"""verify's client stand-ins, raw HTTP client and offline mock behave like publicdotcom-py.

Most tests run a bot through verify in a child interpreter (about a second each); the mock
tests at the end run in this process.
"""

import datetime as dt
import inspect
import textwrap
import warnings
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from public_api_sdk import (
    Account,
    InstrumentType,
    LegInstrument,
    LegInstrumentType,
    MultilegOrderRequest,
    OpenCloseIndicator,
    OptionChainRequest,
    OptionChainResponse,
    OptionExpirationsRequest,
    OptionExpirationsResponse,
    OrderExpirationRequest,
    OrderInstrument,
    OrderLegRequest,
    OrderRequest,
    OrderSide,
    OrderType,
    OrderV2,
    Portfolio,
    PortfolioPosition,
    PreflightMultiLegRequest,
    PreflightMultiLegResponse,
    PreflightRequest,
    PreflightResponse,
    PublicApiClient,
    PublicApiClientConfiguration,
    Quote,
    QuoteOptionDetails,
    TimeInForce,
)
from public_api_sdk.models.account import AccountsResponse
from public_api_sdk.models.option import PreflightLegResponse
from public_api_sdk.models.portfolio import BuyingPower
from pydantic import BaseModel

from public_bot_migrate.cli.verifier import verify_script
from public_bot_migrate.compat.client import SchwabCompatClient
from public_bot_migrate.compat.mock_sdk import MockPublicSdkClient
from public_bot_migrate.guard.config import GuardConfig

NY = ZoneInfo("America/New_York")

# Prepended to bot bodies: a credit spread a week out, as (order, preflight) requests.
SPREAD = """
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo
from public_api_sdk import (
    LegInstrument, LegInstrumentType, MultilegOrderRequest, OpenCloseIndicator,
    OrderExpirationRequest, OrderLegRequest, OrderSide, OrderType, PreflightMultiLegRequest,
    TimeInForce,
)


def spread():
    day = datetime.now(ZoneInfo("America/New_York")).date() + timedelta(days=7)
    legs = [
        OrderLegRequest(instrument=LegInstrument(symbol=f"SPY{day:%y%m%d}P{strike:08d}",
                                                 type=LegInstrumentType.OPTION),
                        side=side, open_close_indicator=OpenCloseIndicator.OPEN, ratio_quantity=1)
        for strike, side in ((713000, OrderSide.SELL), (710000, OrderSide.BUY))
    ]
    exp = OrderExpirationRequest(time_in_force=TimeInForce.DAY)
    return (
        MultilegOrderRequest(order_id=str(uuid.uuid4()), quantity=1, type=OrderType.LIMIT,
                             limit_price=Decimal("-0.25"), expiration=exp, legs=legs),
        PreflightMultiLegRequest(order_type=OrderType.LIMIT, expiration=exp, quantity=1,
                                 limit_price=Decimal("-0.25"), legs=legs),
    )
"""

# Stands in for the real PublicApiClient in live-preflight runs: shaped like the SDK
# (positional or keyword auth_config/config, strategy_preflight bound to its own method).
FAKE_BROKER = '''
import os
from types import SimpleNamespace

LOG = os.environ["FAKE_BROKER_LOG"]


def log(line):
    with open(LOG, "a") as fh:
        fh.write(line + "\\n")


class Transport:
    base_url = "https://fake"
    timeout = 30
    session = None

    def post(self, endpoint, **kwargs):
        log("POST " + endpoint)
        return {}

    def get(self, endpoint, **kwargs):
        return {}


class StrategyPreflight:
    def __init__(self, preflight_func):
        self.preflight_func = preflight_func

    def credit_spread(self, *args, **kwargs):
        return self.preflight_func(SimpleNamespace(), None)


class FakeBroker:
    def __init__(self, auth_config, config=None):
        self.config = config
        self.api_client = Transport()
        self.strategy_preflight = StrategyPreflight(self.perform_multi_leg_preflight_calculation)
        key = getattr(auth_config, "api_secret_key", None)
        log(f"BUILD key={key} account={getattr(config, 'default_account_number', None)}")

    @property
    def api_endpoint(self):
        return self.api_client.base_url

    @api_endpoint.setter
    def api_endpoint(self, value):
        self.api_client.base_url = value.rstrip("/")

    def get_portfolio(self, account_id=None):
        return SimpleNamespace(account_id=account_id or self.config.default_account_number)

    def perform_preflight_calculation(self, preflight_request, account_id=None):
        self.api_client.post("/userapigateway/trading/x/preflight/single-leg")
        return SimpleNamespace(buying_power_requirement=100)

    def perform_multi_leg_preflight_calculation(self, preflight_request, account_id=None):
        self.api_client.post("/userapigateway/trading/x/preflight/multi-leg")
        return SimpleNamespace(buying_power_requirement=300)


def make(*args, **kwargs):
    return FakeBroker(*args, **kwargs)
'''


def _run(tmp_path: Path, body: str, *, spread: bool = False, **kwargs: object):  # type: ignore[no-untyped-def]
    script = tmp_path / "bot.py"
    script.write_text((SPREAD if spread else "") + textwrap.dedent(body), encoding="utf-8")
    return verify_script(script, timeout=60, **kwargs)  # type: ignore[arg-type]


def _live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str):  # type: ignore[no-untyped-def]
    (tmp_path / "fakebroker.py").write_text(FAKE_BROKER, encoding="utf-8")
    log = tmp_path / "broker.log"
    log.touch()
    monkeypatch.setenv("FAKE_BROKER_LOG", str(log))
    monkeypatch.setenv("PUBLIC_API_SECRET_KEY", "not-used")
    res = _run(
        tmp_path,
        body,
        live_preflight=True,
        _real_client_factory="fakebroker:make",
        _extra_pythonpath=(str(tmp_path),),
    )
    return res, log.read_text().splitlines()


# --- verify-clients-http-1: no made-up account ---


def test_client_without_an_account_gets_none_and_fails_like_the_sdk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PUBLIC_ACCOUNT_ID", "ENV-ACCT-1")  # the SDK never reads it
    res = _run(
        tmp_path,
        """
        from public_api_sdk import ApiKeyAuthConfig, PublicApiClient
        from public_bot_migrate import ExecutionGuard, GuardConfig

        client = PublicApiClient(ApiKeyAuthConfig(api_secret_key="k"))
        assert client.config.default_account_number is None, client.config.default_account_number
        for call in (client.get_portfolio,
                     lambda: ExecutionGuard(client, GuardConfig.from_env()).submit_native_order(*spread())):
            try:
                call()
            except Exception as exc:
                assert "No account ID provided" in str(exc), repr(exc)
            else:
                raise AssertionError("verify made up an account")
        assert client.get_portfolio(account_id="A-1").account_id == "A-1"
        assert [a.account_id for a in client.get_accounts().accounts] == ["ACC123456"]
        """,
        spread=True,
    )
    assert res.passed, res.error
    assert (res.preflight_count, res.simulated_order_count) == (0, 0)


# --- verify-clients-http-2: AsyncPublicApiClient stays a type ---


def test_async_client_is_a_type_that_cannot_be_built(tmp_path: Path) -> None:
    res = _run(
        tmp_path,
        """
        from public_api_sdk import ApiKeyAuthConfig, AsyncPublicApiClient, PublicApiClient
        from public_api_sdk.async_public_api_client import AsyncPublicApiClient as FromModule
        from public_bot_migrate.exceptions import MigrationError

        AnyClient = PublicApiClient | AsyncPublicApiClient

        class AsyncBot(AsyncPublicApiClient):
            pass

        client = PublicApiClient(ApiKeyAuthConfig(api_secret_key="k"))
        assert isinstance(client, AnyClient) and not isinstance(client, AsyncPublicApiClient)
        assert FromModule is AsyncPublicApiClient and issubclass(AsyncBot, AsyncPublicApiClient)
        for build in (AsyncPublicApiClient, AsyncBot):
            try:
                build(ApiKeyAuthConfig(api_secret_key="k"))
            except MigrationError as exc:
                assert "AsyncPublicApiClient" in str(exc), exc
            else:
                raise AssertionError("verify built an async client")
        """,
    )
    assert res.passed, res.error


# --- verify-clients-http-3: a subclass before super().__init__ ---

SUBCLASS_SETS_CONFIG_FIRST = """
from public_api_sdk import ApiKeyAuthConfig, PublicApiClient, PublicApiClientConfiguration


class Bot(PublicApiClient):
    def __init__(self, key, acct):
        assert not hasattr(self, "config") and not hasattr(self, "api_client")
        cfg = PublicApiClientConfiguration(default_account_number=acct)
        self.config = cfg
        assert self.config is cfg
        self.label = "mine"
        super().__init__(ApiKeyAuthConfig(api_secret_key=key), config=self.config)


bot = Bot("key-sub", "IRA-777")
assert bot.get_portfolio().account_id == "IRA-777", bot.get_portfolio().account_id
assert bot.config.default_account_number == "IRA-777" and bot.label == "mine"
"""


def test_subclass_that_sets_config_before_super_init_is_built_from_its_arguments(
    tmp_path: Path,
) -> None:
    res = _run(
        tmp_path,
        SUBCLASS_SETS_CONFIG_FIRST
        + """
class Forgets(PublicApiClient):
    def __init__(self):
        self.config = PublicApiClientConfiguration(default_account_number="LOST")
        super().__init__(ApiKeyAuthConfig(api_secret_key="k2"))  # sets the default config


assert Forgets().config.default_account_number is None  # as on the real class
""",
    )
    assert res.passed, res.error


def test_live_preflight_subclass_that_sets_config_first_uses_its_own_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    res, broker_log = _live(tmp_path, monkeypatch, SUBCLASS_SETS_CONFIG_FIRST)
    assert res.passed, res.error
    assert broker_log == ["BUILD key=key-sub account=IRA-777"]


SUBCLASSES_OF_ONE_LOGIN = """
from public_api_sdk import ApiKeyAuthConfig, PublicApiClient, PublicApiClientConfiguration as C


class IRA(PublicApiClient):
    def __init__(self):
        super().__init__(ApiKeyAuthConfig(api_secret_key="k"))
        self.config = C(default_account_number="IRA-1")


class Margin(PublicApiClient):
    def __init__(self):
        super().__init__(ApiKeyAuthConfig(api_secret_key="k"))
        self.config = C(default_account_number="MARGIN-2")


ira, margin = IRA(), Margin()
reads = (ira.get_portfolio().account_id, margin.get_portfolio().account_id)
assert reads == ("IRA-1", "MARGIN-2"), reads
"""


@pytest.mark.parametrize("live", [False, True], ids=["mock", "live-preflight"])
def test_each_subclass_instance_wraps_a_client_of_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, live: bool
) -> None:
    if live:
        res, broker_log = _live(tmp_path, monkeypatch, SUBCLASSES_OF_ONE_LOGIN)
        assert broker_log == ["BUILD key=k account=None"] * 2
    else:
        res = _run(tmp_path, SUBCLASSES_OF_ONE_LOGIN)
    assert res.passed, res.error


# --- verify-clients-http-4: assignments the mock reads reach it ---


def test_assignments_the_wrapped_mock_reads_reach_it(tmp_path: Path) -> None:
    res = _run(
        tmp_path,
        """
        import datetime as dt
        from public_api_sdk import (
            ApiKeyAuthConfig, InstrumentType, OptionExpirationsRequest, OrderInstrument,
            PublicApiClient, PublicApiClientConfiguration,
        )
        from public_bot_migrate import MockPublicSdkClient

        client = PublicApiClient(ApiKeyAuthConfig(api_secret_key="k"))
        client.config = PublicApiClientConfiguration(default_account_number="IRA-9")
        assert client.get_portfolio().account_id == "IRA-9"
        client.label = "mine"
        assert client.label == "mine" and not hasattr(client._inner, "label")

        mock = MockPublicSdkClient()
        mock.today = dt.date(2027, 3, 1)
        mock.account_id = "ACC-2"
        spy = OrderInstrument(symbol="SPY", type=InstrumentType.EQUITY)
        listed = mock.get_option_expirations(OptionExpirationsRequest(instrument=spy)).expirations
        assert listed[0] == "2027-03-01", listed[0]
        assert mock._inner.today == dt.date(2027, 3, 1)
        assert [a.account_id for a in mock.get_accounts().accounts] == ["ACC-2"]
        assert mock.get_portfolio().account_id == "ACC-2"  # the default account follows
        """,
    )
    assert res.passed, res.error


# --- verify-clients-http-5: one object per client call ---


def test_each_client_call_is_its_own_object_sharing_only_the_broker(tmp_path: Path) -> None:
    res = _run(
        tmp_path,
        """
        from public_api_sdk import ApiKeyAuthConfig, PublicApiClient, PublicApiClientConfiguration
        from public_bot_migrate import ExecutionGuard, GuardConfig, easy_client


        CFG = PublicApiClientConfiguration(default_account_number="A-1")


        def make():
            return PublicApiClient(ApiKeyAuthConfig(api_secret_key="k"), config=CFG)


        first, second = make(), make()
        assert first is not second and first._inner is second._inner  # one broker account
        first.name = "hedger"
        assert not hasattr(second, "name")
        for client in (first, second):  # two strategies, each with its own rate limit
            guard = ExecutionGuard(client, GuardConfig(max_orders_per_minute=3))
            for _ in range(3):
                guard.submit_native_order(*spread())
        a, b = easy_client(account_id="A-1"), easy_client(account_id="A-1")
        assert a.sdk is not b.sdk and a.sdk._inner is not b.sdk._inner  # each built its own config
        """,
        spread=True,
    )
    assert res.passed, res.error
    assert (res.preflight_count, res.simulated_order_count) == (6, 6)


SETTINGS_STAY_PER_CLIENT = """
from public_api_sdk import ApiKeyAuthConfig, PublicApiClient, PublicApiClientConfiguration as C


def login():
    return ApiKeyAuthConfig(api_secret_key="k")


ira, margin = PublicApiClient(login()), PublicApiClient(login())
ira.config = C(default_account_number="IRA-1")
margin.config = C(default_account_number="MARGIN-2")
reads = (ira.get_portfolio().account_id, margin.get_portfolio().account_id)
assert reads == ("IRA-1", "MARGIN-2"), reads


def client_a():
    return PublicApiClient(login(), config=C(default_account_number="A"))


first, second = client_a(), client_a()
endpoint = second.api_endpoint
first.config = C(default_account_number="B")
assert second.get_portfolio().account_id == "A"
assert client_a().config.default_account_number == "A"  # built later with A
first.api_endpoint = "https://gateway.example.test"
first.api_client.timeout = 5
assert first.api_endpoint == first.api_client.base_url == "https://gateway.example.test"
assert (second.api_endpoint, second.api_client.timeout) == (endpoint, 30)
assert (client_a().api_endpoint, client_a().api_client.timeout) == (endpoint, 30)
second.api_client.timeout = 7  # changed on the raw client of a client sharing its wrapped one
assert (client_a().api_client.timeout, first.api_client.timeout) == (30, 5)
assert second.api_client.timeout == 7 and second.get_portfolio().account_id == "A"
"""


@pytest.mark.parametrize("live", [False, True], ids=["mock", "live-preflight"])
def test_a_setting_changed_on_one_client_stays_on_that_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, live: bool
) -> None:
    if live:
        res, _ = _live(tmp_path, monkeypatch, SETTINGS_STAY_PER_CLIENT)
    else:
        res = _run(tmp_path, SETTINGS_STAY_PER_CLIENT)
    assert res.passed, res.error


def test_each_client_keeps_its_own_dry_run_orders_as_in_a_real_dry_run(tmp_path: Path) -> None:
    # Outside verify a dry-run order lives in the book of the SDK client object it was placed
    # through; Public never sees it. verify must not let another client find it either.
    res = _run(
        tmp_path,
        """
        from public_api_sdk import ApiKeyAuthConfig, PublicApiClient, PublicApiClientConfiguration as C
        from public_api_sdk.exceptions import NotFoundError
        from public_bot_migrate import ExecutionGuard, GuardConfig


        def client(account="A-1"):
            cfg = C(default_account_number=account)
            return PublicApiClient(ApiKeyAuthConfig(api_secret_key="k"), config=cfg)


        shared = client()
        trader = ExecutionGuard(shared, GuardConfig(max_orders_per_minute=1))
        order, preflight = spread()
        trader.submit_native_order(order, preflight)
        same_client = ExecutionGuard(shared, GuardConfig())  # guards on one client share its book
        status = same_client.get_order(order.order_id).status
        assert getattr(status, "value", status) == "NEW", status
        for other in (client(), client("B-2")):
            try:
                ExecutionGuard(other, GuardConfig()).get_order(order.order_id)
            except NotFoundError:
                pass
            else:
                raise AssertionError("another client object saw a dry-run order")
        monitor = ExecutionGuard(client(), GuardConfig(max_orders_per_minute=1))
        monitor.submit_native_order(*spread())  # each client keeps its own rate limit
        """,
        spread=True,
    )
    assert res.passed, res.error
    assert res.simulated_order_count == 2


# --- verify-clients-http-6: no client cache keyed on a dead object's id() ---


def test_logins_without_an_api_key_never_get_another_logins_client(tmp_path: Path) -> None:
    res = _run(
        tmp_path,
        """
        import gc
        from public_api_sdk import OAuthAuthConfig, PublicApiClient

        seen = {}
        for user in ("alice", "bob", "carol", "dave", "erin", "frank"):
            client = PublicApiClient(OAuthAuthConfig(client_id="shared-app",
                                                     redirect_uri="https://localhost/cb"))
            inner = client._inner
            assert not hasattr(inner, "owner"), (user, "got the client of", inner.owner)
            inner.owner = user
            seen[user] = id(inner)
            del client, inner
            gc.collect()
        assert len(set(seen.values())) == len(seen)
        """,
    )
    assert res.passed, res.error


# --- verify-clients-http-7: the SDK's parameter names ---


def test_sdk_keyword_arguments_work_on_the_mock_under_verify(tmp_path: Path) -> None:
    res = _run(
        tmp_path,
        """
        from public_api_sdk import (
            ApiKeyAuthConfig, BarPeriod, InstrumentType, OptionChainRequest,
            OptionExpirationsRequest, OrderInstrument, OrderSearchRequest, PublicApiClient,
            PublicApiClientConfiguration,
        )

        c = PublicApiClient(ApiKeyAuthConfig(api_secret_key="k"),
                            config=PublicApiClientConfiguration(default_account_number="A-1"))
        spy = OrderInstrument(symbol="SPY", type=InstrumentType.EQUITY)
        exps = c.get_option_expirations(expirations_request=OptionExpirationsRequest(instrument=spy))
        chain = c.get_option_chain(
            option_chain_request=OptionChainRequest(instrument=spy, expiration_date=exps.expirations[0]))
        assert chain.calls and c.search_orders(order_search_request=OrderSearchRequest()) == []
        c.get_bars(symbol="SPY", period=BarPeriod.DAY, instrument_type=InstrumentType.EQUITY)
        c.perform_multi_leg_preflight_calculation(preflight_request=spread()[1], account_id="A-1")
        try:
            c.perform_multi_leg_preflight_calculation(request=spread()[1])  # not the SDK's name
        except TypeError:
            pass
        else:
            raise AssertionError("the mock accepted a keyword the SDK does not")
        """,
        spread=True,
    )
    assert res.passed, res.error
    assert res.preflight_count == 1  # the call that raised sent no preflight


# --- verify-clients-http-8: the offline mock's raw HTTP client ---


def test_mock_raw_http_client_keeps_settings_and_refuses_only_requests(tmp_path: Path) -> None:
    res = _run(
        tmp_path,
        """
        from public_api_sdk import ApiKeyAuthConfig, PublicApiClient

        c = PublicApiClient(ApiKeyAuthConfig(api_secret_key="k"))
        # What the SDK's ApiClient always has reads as there (no request is made).
        assert (c.api_client.base_url, c.api_client.timeout) == ("https://api.public.com", 30)
        c.api_client.timeout = max(c.api_client.timeout, 60)
        c.api_endpoint = "https://gateway.example.test/"
        assert c.api_client.base_url == "https://gateway.example.test"  # as in the SDK
        c.api_client.session.headers["X-Bot"] = "mine"
        assert c.api_client.timeout == 60 and c.api_client.session.headers["X-Bot"] == "mine"
        for request in (lambda: c.api_client.session.request("GET", "https://api.public.com/x"),
                        lambda: c.api_client.session.get("https://api.public.com/x"),
                        lambda: c.api_client.get("/userapigateway/trading/account")):
            try:
                request()
            except AttributeError as exc:  # VerifyMockMissing
                assert "--live-preflight" in str(exc), exc
            else:
                raise AssertionError("the offline mock sent a request")
        """,
    )
    assert res.passed and res.broker_write_count == 0, res.error


# --- verify-clients-http-10: the mock's date ---


def test_verify_mock_lists_expirations_from_today_in_new_york(tmp_path: Path) -> None:
    res = _run(
        tmp_path,
        """
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from public_api_sdk import (
            ApiKeyAuthConfig, InstrumentType, OptionExpirationsRequest, OrderInstrument,
            PublicApiClient,
        )

        c = PublicApiClient(ApiKeyAuthConfig(api_secret_key="k"))
        spy = OrderInstrument(symbol="SPY", type=InstrumentType.EQUITY)
        first = c.get_option_expirations(OptionExpirationsRequest(instrument=spy), "A-1").expirations[0]
        assert first == c.today.isoformat() == datetime.now(ZoneInfo("America/New_York")).date().isoformat()
        """,
    )
    assert res.passed, res.error


# --- verify-clients-http-11: each live preflight counted once ---


def test_live_preflight_counts_each_preflight_once_however_it_is_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    res, broker_log = _live(
        tmp_path,
        monkeypatch,
        """
        from public_api_sdk import ApiKeyAuthConfig, PublicApiClient, PublicApiClientConfiguration

        c = PublicApiClient(ApiKeyAuthConfig(api_secret_key="k"),
                            config=PublicApiClientConfiguration(default_account_number="A-1"))
        c.strategy_preflight.credit_spread()
        c.perform_multi_leg_preflight_calculation(None)
        c.api_client.post("/userapigateway/trading/A-1/preflight/single-leg")
        """,
    )
    assert res.passed, res.error
    assert len([line for line in broker_log if "/preflight/" in line]) == 3
    assert res.preflight_count == 3


# --- require_preflight=False under verify ---


@pytest.mark.parametrize(
    "build",
    [
        "guard = ExecutionGuard(client, GuardConfig(require_preflight=False))",
        "guard = ExecutionGuard(client, GuardConfig.from_env())\n"
        "guard.config = dataclasses.replace(guard.config, require_preflight=False)",
    ],
    ids=["passed-in", "assigned-later"],
)
def test_turning_preflight_off_fails_and_the_guard_still_preflights(
    tmp_path: Path, build: str
) -> None:
    res = _run(
        tmp_path,
        f"""
import dataclasses
from public_api_sdk import ApiKeyAuthConfig, PublicApiClient, PublicApiClientConfiguration
from public_bot_migrate import ExecutionGuard, GuardConfig

client = PublicApiClient(ApiKeyAuthConfig(api_secret_key="k"),
                         config=PublicApiClientConfiguration(default_account_number="A-1"))
{build}
assert guard.config.require_preflight is True
guard.submit_native_order(*spread())
""",
        spread=True,
    )
    assert not res.passed
    assert "remove require_preflight=False" in (res.error or ""), res.error
    assert (res.preflight_count, res.simulated_order_count) == (1, 1)


# --- The mock itself (in this process) ---


def _spread_requests(day: dt.date) -> tuple[MultilegOrderRequest, PreflightMultiLegRequest]:
    legs = [
        OrderLegRequest(
            instrument=LegInstrument(symbol=f"SPY{day:%y%m%d}P{strike:08d}", type=LegInstrumentType.OPTION),
            side=side,
            open_close_indicator=OpenCloseIndicator.OPEN,
            ratio_quantity=1,
        )
        for strike, side in ((713000, OrderSide.SELL), (710000, OrderSide.BUY))
    ]
    exp = OrderExpirationRequest(time_in_force=TimeInForce.DAY)
    return (
        MultilegOrderRequest(
            order_id="22222222-2222-4222-8222-222222222222", quantity=1, type=OrderType.LIMIT,
            limit_price=Decimal("-0.25"), expiration=exp, legs=legs,
        ),
        PreflightMultiLegRequest(
            order_type=OrderType.LIMIT, expiration=exp, quantity=1, limit_price=Decimal("-0.25"),
            legs=legs,
        ),
    )


SPY = OrderInstrument(symbol="SPY", type=InstrumentType.EQUITY)
EQUITY_ORDER = OrderRequest(
    order_id="33333333-3333-4333-8333-333333333333",
    instrument=SPY,
    order_side=OrderSide.BUY,
    order_type=OrderType.LIMIT,
    expiration=OrderExpirationRequest(time_in_force=TimeInForce.DAY),
    quantity=Decimal("1"),
    limit_price=Decimal("700"),
)


def test_mock_resolves_the_account_like_the_sdk() -> None:
    mock = MockPublicSdkClient(config=PublicApiClientConfiguration())
    order, preflight = _spread_requests(mock.today)
    calls = {
        "get_portfolio": lambda: mock.get_portfolio(),
        "get_quotes": lambda: mock.get_quotes([SPY]),
        "get_option_expirations": lambda: mock.get_option_expirations(
            OptionExpirationsRequest(instrument=SPY)
        ),
        "get_option_chain": lambda: mock.get_option_chain(
            OptionChainRequest(instrument=SPY, expiration_date=mock.today.isoformat())
        ),
        "get_option_greeks": lambda: mock.get_option_greeks(["SPY261218P00716000"]),
        "perform_multi_leg_preflight_calculation": lambda: (
            mock.perform_multi_leg_preflight_calculation(preflight)
        ),
        "place_multileg_order": lambda: mock.place_multileg_order(order),
        "place_order": lambda: mock.place_order(EQUITY_ORDER),
        "get_order": lambda: mock.get_order("x"),
        "search_orders": lambda: mock.search_orders(),
        "cancel_order": lambda: mock.cancel_order("x"),
    }
    for name, call in calls.items():
        with pytest.raises(ValueError, match="No account ID provided"):
            call()
        assert mock.broker_write_count == 0, name  # nothing reached Public
    assert mock.get_portfolio(account_id="A-1").account_id == "A-1"
    mock.config = PublicApiClientConfiguration(default_account_number="IRA-9")
    assert mock.get_portfolio().account_id == "IRA-9"
    # Built directly without a config, the mock keeps its documented default account, and
    # its own config follows later assignments to account_id.
    assert MockPublicSdkClient().get_portfolio().account_id == "ACC123456"
    assert MockPublicSdkClient(account_id="ACC-7").get_portfolio().account_id == "ACC-7"
    own = MockPublicSdkClient()
    own.account_id = "MY-ACCT"
    assert own.get_portfolio().account_id == own.config.default_account_number == "MY-ACCT"
    given = MockPublicSdkClient(config=PublicApiClientConfiguration(default_account_number="CFG-1"))
    given.account_id = "OTHER"  # a config the caller passed stays as given
    assert given.get_portfolio().account_id == given.config.default_account_number == "CFG-1"


def test_mock_parameters_match_the_sdk() -> None:
    def params(fn: object) -> list[tuple[str, object, bool]]:
        return [
            (p.name, p.kind, p.default is inspect.Parameter.empty)
            for p in inspect.signature(fn).parameters.values()  # type: ignore[arg-type]
        ]

    common = [
        name
        for name in dir(MockPublicSdkClient)
        if not name.startswith("_")
        and callable(inspect.getattr_static(MockPublicSdkClient, name))
        and callable(getattr(PublicApiClient, name, None))
    ]
    assert {"perform_preflight_calculation", "place_order", "get_bars", "search_orders"} <= set(common)
    mismatched = {
        name: (params(getattr(MockPublicSdkClient, name)), params(getattr(PublicApiClient, name)))
        for name in common
        if params(getattr(MockPublicSdkClient, name)) != params(getattr(PublicApiClient, name))
    }
    assert mismatched == {}


def test_mock_responses_have_every_field_of_the_sdk_models() -> None:
    mock = MockPublicSdkClient(today=dt.date(2027, 2, 10))
    order, preflight = _spread_requests(dt.date(2027, 2, 12))
    single = PreflightRequest(
        instrument=OrderInstrument(symbol="SPY270212C00716000", type=InstrumentType.OPTION),
        order_side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        expiration=OrderExpirationRequest(time_in_force=TimeInForce.DAY),
        quantity=Decimal("1"),
        limit_price=Decimal("1.00"),
    )
    accounts = mock.get_accounts()
    portfolio = mock.get_portfolio()  # before any order: every value is the mock's own
    chain = mock.get_option_chain(OptionChainRequest(instrument=SPY, expiration_date="2027-02-12"))
    multi = mock.perform_multi_leg_preflight_calculation(preflight)
    mock.place_order(EQUITY_ORDER)
    mock.place_multileg_order(order)
    built = [
        (AccountsResponse, accounts),
        (Account, accounts.accounts[0]),
        (Portfolio, portfolio),
        (BuyingPower, portfolio.buying_power),
        (PortfolioPosition, portfolio.positions[0]),
        (Quote, mock.get_quotes([SPY])[0]),
        (OptionExpirationsResponse, mock.get_option_expirations(OptionExpirationsRequest(instrument=SPY))),
        (OptionChainResponse, chain),
        (Quote, chain.puts[0]),
        (QuoteOptionDetails, chain.puts[0].option_details),
        (PreflightResponse, mock.perform_preflight_calculation(single)),
        (PreflightMultiLegResponse, multi),
        (PreflightLegResponse, multi.legs[0]),
    ]
    read_back = [
        (OrderV2, mock.get_order(EQUITY_ORDER.order_id)),
        (OrderV2, mock.get_order(order.order_id)),
        (OrderV2, mock.search_orders()[0]),
    ]
    missing = {
        f"{model.__name__} #{i}": sorted(f for f in model.model_fields if not hasattr(obj, f))
        for i, (model, obj) in enumerate(built + read_back)
    }
    assert all(not names for names in missing.values()), missing
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # request objects echoed back serialize with a warning
        for model, obj in built:
            assert isinstance(obj, model) and isinstance(obj, BaseModel)
            model.model_validate(obj.model_dump(by_alias=True))  # its values are valid for the SDK


def test_mock_today_is_new_york_today_and_expirations_follow_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from public_bot_migrate.compat import mock_sdk

    before = dt.datetime.now(NY).date()
    assert mock_sdk._new_york_today() in {before, dt.datetime.now(NY).date()}
    monkeypatch.setattr(mock_sdk, "_new_york_today", lambda: dt.date(2027, 6, 30))
    assert MockPublicSdkClient().today == dt.date(2027, 6, 30)  # not a date fixed in the code

    saturday = dt.date(2027, 2, 13)
    mock = MockPublicSdkClient(today=saturday)
    listed = [
        dt.date.fromisoformat(e)
        for e in mock.get_option_expirations(OptionExpirationsRequest(instrument=SPY)).expirations
    ]
    expected = {saturday}  # today always, so a 0DTE bot can be checked on any day
    for n in range(1, 91):
        day = saturday + dt.timedelta(days=n)
        if (n <= 14 and day.weekday() < 5) or day.weekday() == 4:
            expected.add(day)
    assert listed == sorted(expected)
    assert listed[1] == dt.date(2027, 2, 15) and listed[-1] == dt.date(2027, 5, 14)

    client = SchwabCompatClient(mock, default_account_id=mock.account_id, guard_config=GuardConfig())
    chain = client.get_option_chain("SPY", from_date=saturday, to_date=dt.date(2027, 2, 16)).json()
    assert sorted(chain["putExpDateMap"]) == ["2027-02-13:0", "2027-02-15:2", "2027-02-16:3"]


@pytest.mark.parametrize(
    "call",
    [
        "import requests; requests.post('https://api.public.com/userapigateway/trading/A1/order', json={})",
        "import httpx; httpx.delete('https://api.public.com/userapigateway/trading/A1/order/X')",
    ],
)
def test_a_raw_http_write_in_a_mock_run_counts_as_a_broker_write(tmp_path: Path, call: str) -> None:
    res = _run(tmp_path, f"""
        try:
            {call}
        except Exception:
            pass
        """)
    assert not res.passed and res.broker_write_count == 1, res

