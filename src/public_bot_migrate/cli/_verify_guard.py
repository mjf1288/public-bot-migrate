"""Guards that `public-bot-migrate verify` installs in every Python process of a run.

How a process gets guarded (``verifier.py`` generates the files):

* **The run's own Python.** verify creates a throwaway virtual environment for each run and
  starts the bot with its interpreter. A ``.pth`` file in that environment calls
  :func:`install` at startup, before any bot code, whatever the process's environment or
  its ``-I``/``-E``/``-s`` flags (only ``-S`` skips it, and a launch with ``-S`` is refused).
  ``sys.executable`` and the ``python``/``python3`` first on ``PATH`` are that interpreter,
  so multiprocessing workers and ordinary subprocesses are guarded too.
* **Any other Python** gets the guards from a generated ``sitecustomize`` placed first on
  ``PYTHONPATH``. A Python that cannot import public-bot-migrate but can import the broker
  SDK stops at startup (the run fails); one that can import neither runs, with those
  imports blocked.
* **Launch checks.** An audit hook puts verify's settings back into any environment a
  process is started with (``PUBLIC_LIVE=1`` found there is a violation), and refuses to
  start a Python process it can see would run unguarded: another Python with
  ``-I``/``-E``/``-S`` or an environment that drops the startup hook, directly or through
  ``env``, ``nice``, ``nohup``, a shell command, a script's ``#!`` line and the like. The
  launch raises :class:`VerifyLaunchBlocked` and the run fails. Other programs are not
  checked.

The guards are never removed: they last until the process exits, so threads, atexit
handlers and workers are covered. Every blocked write, every rule violation and every
guarded process is appended to a shared events file, which the parent reads to decide the
verdict. What gets patched:

* ``PublicApiClient`` becomes a stand-in class. Each call builds a new :class:`_GuardedSdk`
  proxy that blocks and records every write; ``isinstance`` and subclassing work. In mock
  mode the proxy wraps an offline ``MockPublicSdkClient`` that gets the bot's own
  configuration and never sees the user's key, and counts preflights; in live-preflight
  mode it wraps a real client, whose guarded HTTP transport counts the preflights it
  sends. The proxies of one login, account and base URL share the client they wrap until
  one of them changes a setting of its own (its config, say), and share the dry-run order
  book, which stands in for the orders Public holds. Each instance of a subclass wraps a
  client of its own.
* Below the client, the SDK's ``ApiClient``, ``requests``, ``urllib3``, ``http.client``
  (``urllib``) and ``httpx`` refuse writes to Public (in mock mode, any request to Public),
  so a client rebuilt by ``importlib.reload`` or reached through ``proxy._inner`` cannot
  write either. ``MockPublicSdkClient`` writes are recorded when they happen.
* ``AsyncPublicApiClient`` becomes a stand-in class that raises when built: its writes could
  not be guarded.
* ``ExecutionGuard`` always runs dry-run, with preflight and without the 0DTE time cutoff.
  A hard-coded ``live=True`` or ``require_preflight=False`` (passed in or assigned later)
  or ``PUBLIC_LIVE=1`` set by the script is a violation, which fails the run.
* ``easy_client`` and the ``client_from_*`` aliases build a dry-run compat client.
* ``schwab.auth`` logins and ``schwab.client.Client`` build the guarded compat client, so
  leftover schwab-py code cannot reach Schwab. ``schwab.client.AsyncClient`` raises.

verify is a safety net for a bot under migration, not a sandbox for hostile code: code that
sets out to escape it (raw sockets, ctypes, removing these hooks) can.
"""

from __future__ import annotations

import dataclasses
import inspect
import json
import os
import re
import shlex
import sys
import time
import warnings
from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass, field
from types import ModuleType
from typing import Any
from urllib.parse import unquote, urlsplit

from public_bot_migrate.exceptions import MigrationError

MOCK_SECRET = "verify-mock-secret"
SECRET_VARS = ("PUBLIC_API_SECRET_KEY", "PUBLIC_COM_SECRET")

WRITE_PREFIXES = ("place_", "cancel", "flatten_", "buy_")
PREFLIGHT_PREFIXES = (
    "perform_preflight_calculation",
    "perform_multi_leg_preflight_calculation",
    "preflight_",
)
CLIENT_FACTORIES = (
    "easy_client",
    "client_from_token_file",
    "client_from_login_flow",
    "client_from_manual_flow",
    "client_from_access_functions",
    "client_from_received_url",
)
LIVE_TRUE_VIOLATION = (
    "GuardConfig(live=True) hard-codes live trading (verify ran it in dry-run); use "
    "GuardConfig.from_env() so dry-run stays the default and PUBLIC_LIVE=1 turns live on"
)
PUBLIC_LIVE_VIOLATION = (
    "the script set PUBLIC_LIVE=1 itself (verify ran it in dry-run); leave PUBLIC_LIVE to "
    "the person who runs the bot"
)
NO_PREFLIGHT_VIOLATION = (
    "verify requires preflight before every placement; remove require_preflight=False"
)

# --- Which requests may reach Public ---

# Public's API reads some data with POST. These paths change nothing at the broker; any
# other POST (and every PUT and DELETE) is treated as a write, so an endpoint added to a
# later SDK fails verify, by name, rather than slipping through.
_SAFE_POST_PATH = re.compile(
    r"^(?:/userapiauthservice/personal/access-tokens"
    r"|/userapiauthservice/oauth2/token"
    r"|/userapigateway/marketdata/[^/]+/(?:quotes|option-expirations|option-chain)"
    r"|/userapigateway/eventcontract/summary"
    r"|/userapigateway/option-details/[^/]+/strategy-details/quote"
    r"|/userapigateway/trading/[^/]+/order/search"
    r"|/userapigateway/trading/[^/]+/preflight/(?:single|multi)-leg)$"
)
_PREFLIGHT_PATH = re.compile(r"^/userapigateway/trading/[^/]+/preflight/(?:single|multi)-leg$")
_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _text(value: object) -> str:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("latin-1")
    return str(value)


def _norm_host(host: object) -> str:
    return _text(host or "").strip().strip("[]").rstrip(".").lower()


def _host_of(url: object) -> str:
    try:
        return _norm_host(urlsplit(_text(url)).hostname or "")
    except ValueError:
        return ""


def is_public_host(host: object) -> bool:
    h = _norm_host(host)
    return h == "public.com" or h.endswith(".public.com")


def _path_of(endpoint_or_url: object) -> str:
    text = _text(endpoint_or_url)
    try:
        parts = urlsplit(text)
    except ValueError:
        return text
    if parts.scheme or parts.netloc:
        return parts.path or "/"
    return text.split("?", 1)[0].split("#", 1)[0]


def _clean_path(path: str) -> str | None:
    """The path, percent-decoded, or None if it has '.', '..' or empty segments (which the
    wire could normalise into another endpoint)."""
    segments = unquote(path).lstrip("/").split("/")
    if segments and segments[-1] == "":
        segments = segments[:-1]  # one trailing slash
    if any(s in ("", ".", "..") for s in segments):
        return None
    return "/" + "/".join(segments)


def is_safe_post(endpoint_or_url: object, *, prefix: str = "") -> bool:
    """A POST that only reads, signs in or preflights. ``prefix`` is a base URL's path that
    the SDK puts in front of every endpoint (e.g. a gateway's ``/public``)."""
    path = _clean_path(_path_of(endpoint_or_url))
    base = _clean_path(prefix) if prefix.strip("/") else "/"
    if path is None or base is None:
        return False
    if base != "/":
        if not path.startswith(base + "/"):
            return False
        path = path[len(base):]
    return bool(_SAFE_POST_PATH.match(path))


def is_preflight_post(endpoint_or_url: object) -> bool:
    path = _clean_path(_path_of(endpoint_or_url))
    return path is not None and bool(_PREFLIGHT_PATH.match(path))


class VerifyWriteBlocked(MigrationError):
    """Raised inside the script when it tries to change state at a broker during verify."""


class VerifyLaunchBlocked(VerifyWriteBlocked, PermissionError):
    """Raised inside the script when it starts a process verify could not guard."""


class VerifyMockMissing(MigrationError, AttributeError):
    """A read the offline mock cannot serve. Not a write; ``hasattr`` sees it as missing."""


# --- State (an importlib.reload of this module keeps it) ---


@dataclass
class _State:
    mode: str  # "mock" | "live-preflight"
    events_path: str | None
    boot: str | None = None
    venv_bin: str | None = None
    real_client_factory: str | None = None
    proxies: list[Any] = field(default_factory=list)
    mocks: list[Any] = field(default_factory=list)
    clients: dict[Any, tuple[Any, Any]] = field(default_factory=dict)  # (auth, wrapped client)
    books: dict[Any, tuple[Any, Any]] = field(default_factory=dict)  # (auth, dry-run order book)
    wrapped: dict[int, Any] = field(default_factory=dict)
    real_client_cls: Any = None


_state: _State | None = globals().get("_state")


def current() -> _State | None:
    return _state


def record(event: dict[str, Any]) -> None:
    """Append one event to the run's events file (one atomic append, safe across processes)."""
    path = _state.events_path if _state else None
    if not path:
        return
    line = (json.dumps({**event, "pid": os.getpid()}, default=str) + "\n").encode()
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


def _violation(what: str) -> None:
    record({"t": "violation", "what": what})


# --- The client proxy ---

_STATE_ATTR = "_pbm_proxy_state"
# Instance attributes a real PublicApiClient sets in __init__. An assignment to one of them
# reaches the wrapped client (e.g. a new config, which the mock reads its default account
# from, like the SDK); anything else a script sets stays on its own client object.
_REAL_INSTANCE_ATTRS = frozenset(
    {"config", "api_client", "auth_manager", "price_stream", "strategy_preflight"}
)


class _ProxyState:
    __slots__ = ("inner", "built", "factory", "init_ran", "pending", "detach", "auth",
                 "preflight_calls", "write_attempts", "transport")

    def __init__(self, inner: Any, factory: Any) -> None:
        self.inner = inner
        self.built = factory is None
        self.factory = factory
        self.init_ran = False  # a subclass's super().__init__(...) has run
        self.pending: dict[str, Any] = {}  # assigned before super().__init__(...)
        # While the wrapped client is shared with other clients: builds this client's own
        # from its own arguments (see _own_inner). None once the wrapped client is its own.
        self.detach: Any = None
        self.auth: Any = None  # the login the client was built with, if known
        self.preflight_calls: list[str] = []
        self.write_attempts: list[str] = []
        self.transport: Any = None


def _pstate(proxy: Any) -> _ProxyState:
    state: _ProxyState = object.__getattribute__(proxy, _STATE_ATTR)
    return state


def _inner_of(proxy: Any) -> Any:
    st = _pstate(proxy)
    if not st.built:
        st.built = True
        st.inner = st.factory()
    return st.inner


def _own_inner(proxy: Any) -> Any:
    """The proxy's wrapped client, made the proxy's own first if it is shared.

    Clients of one login, account and base URL share a wrapped client until one of them
    changes a setting of its own (config, api_endpoint, an attribute of its HTTP client).
    That client then gets a wrapped client built from its own arguments, and the change is
    made there, so the other clients keep their settings, as separate clients do in
    production. The proxy's guarded HTTP client then stands for the new client's, and keeps
    what a mock run stored on it."""
    st = _pstate(proxy)
    if st.detach is not None:
        detach, st.detach = st.detach, None
        st.inner, st.built = detach(), True
        if st.transport is not None:
            object.__setattr__(st.transport, "_t_inner", getattr(st.inner, "api_client", None))
    return _inner_of(proxy)


def _pre_init(st: _ProxyState) -> bool:
    """A subclass proxy whose super().__init__(...) has not run (yet)."""
    return st.factory is not None and not st.init_ran


def _not_yet(proxy: Any, name: str) -> AttributeError:
    return AttributeError(
        f"{type(proxy).__name__!r} object has no attribute {name!r} "
        "(super().__init__() has not run yet)"
    )


def _is_mock(obj: Any) -> bool:
    return any(c.__name__ == "MockPublicSdkClient" for c in type(obj).__mro__)


def _mock_fields(obj: Any) -> frozenset[str]:
    """The public dataclass fields of a MockPublicSdkClient (class or instance)."""
    return frozenset(f.name for f in dataclasses.fields(obj) if not f.name.startswith("_"))


def _forwarded_names(proxy: Any) -> frozenset[str]:
    """Names an assignment on the proxy sends to the wrapped client."""
    names: frozenset[str] | None = getattr(type(proxy), "_pbm_forwarded", None)
    if names is None:  # a proxy around a client the script built itself (ExecutionGuard)
        inner = _inner_of(proxy)
        names = _REAL_INSTANCE_ATTRS | (_mock_fields(inner) if _is_mock(inner) else frozenset())
    return names


def _is_real_client(obj: Any) -> bool:
    return _state is not None and _state.mode != "mock" and obj is not None and not _is_mock(obj)


def _counts_own_preflights(client: Any) -> bool:
    """The client's HTTP transport is guarded in place and counts each preflight it sends."""
    return bool(getattr(getattr(client, "api_client", None), "_public_bot_migrate_guarded", False))


def _real_cls_of(proxy: Any) -> Any:
    real = getattr(type(proxy), "_pbm_real_cls", None)
    if real is None and _state is not None:
        real = _state.real_client_cls
    return real


def _block(proxy: Any, what: str) -> Any:
    record({"t": "write", "what": what})
    try:
        _pstate(proxy).write_attempts.append(what)
    except Exception:  # noqa: BLE001 - it is recorded; the write is refused either way
        pass
    raise VerifyWriteBlocked(
        f"verify blocked {what}: no order may reach the broker during verification."
    )


def _mock_missing(what: str) -> VerifyMockMissing:
    return VerifyMockMissing(
        f"verify's offline mock has no raw HTTP client ({what}); run "
        "`public-bot-migrate verify --live-preflight` to use Public's real endpoints."
    )


class _GuardedSdk:
    """Proxy around a Public SDK client: blocks and records writes, and counts preflights
    (those of a real client are counted by its guarded HTTP transport instead)."""

    def __init__(self, inner: Any = None, *, factory: Any = None) -> None:
        object.__setattr__(self, _STATE_ATTR, _ProxyState(inner, factory))

    @property
    def _inner(self) -> Any:
        """The wrapped client, for diagnostics. Its writes are refused below the client too."""
        return _inner_of(self)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") or name == _STATE_ATTR:
            raise AttributeError(name)
        if name.startswith("_public_bot_migrate_"):
            # The kit's own bookkeeping lives on this object, like on a real client (reading
            # it never builds the wrapped client), except what the stand-in shares between
            # clients (the dry-run order book: see install).
            shared_state = getattr(type(self), "_pbm_shared_state", None)
            value = shared_state(self, name) if shared_state is not None else None
            if value is None:
                raise AttributeError(name)
            object.__setattr__(self, name, value)
            return value
        st = _pstate(self)
        if _pre_init(st):
            # In a subclass's __init__ before super().__init__(...), like on the real class,
            # only what the subclass has assigned so far exists.
            if name in st.pending:
                return st.pending[name]
            raise _not_yet(self, name)
        return _guarded_attr(self, name)

    def __setattr__(self, name: str, value: Any) -> None:
        st = _pstate(self)
        if not name.startswith("_") and name in _forwarded_names(self):
            if _pre_init(st):
                st.pending[name] = value  # readable now; see the guarded __init__
                return
            inner = _own_inner(self)  # this client's setting, not its siblings'
            setattr(inner, name, value)
            if name == "api_client":
                st.transport = None
                if _is_real_client(inner):
                    _guard_transport_in_place(inner)
            return
        object.__setattr__(self, name, value)


def _guarded_attr(proxy: Any, name: str) -> Any:
    """The guarded attribute ``name`` of a proxy's wrapped client (built now if need be)."""
    if name.startswith(WRITE_PREFIXES):
        # A write the real SDK has counts even when the wrapped mock lacks it.
        real = _real_cls_of(proxy)
        if (real is not None and hasattr(real, name)) or hasattr(_inner_of(proxy), name):
            def blocked(*args: Any, **kwargs: Any) -> Any:
                return _block(proxy, f"{name}()")
            return blocked
        raise AttributeError(name)
    st = _pstate(proxy)
    if name == "api_client":
        if st.transport is None:
            st.transport = _GuardedTransport(getattr(_inner_of(proxy), "api_client", None), proxy)
        return st.transport
    inner = _inner_of(proxy)
    try:
        attr = getattr(inner, name)
    except AttributeError:
        real = _real_cls_of(proxy)
        known = name in _REAL_INSTANCE_ATTRS or (real is not None and hasattr(real, name))
        if known and not name.startswith("_"):
            raise VerifyMockMissing(
                f"verify's offline mock has no {name}; run `public-bot-migrate verify "
                "--live-preflight` to use Public's real read endpoints."
            ) from None
        raise
    if callable(attr) and name.startswith(PREFLIGHT_PREFIXES) and not _counts_own_preflights(
        inner
    ):
        # A client whose transport is guarded in place (a real one) counts the preflight
        # requests it sends there, helpers such as strategy_preflight included.
        def counted(*args: Any, **kwargs: Any) -> Any:
            result = attr(*args, **kwargs)  # a call that raises was not a preflight
            _pstate(proxy).preflight_calls.append(name)
            record({"t": "preflight", "what": name})
            return result
        return counted
    return attr


def _offline_session() -> Any:
    """The session of the offline stand-in transport: its settings (headers, adapters, ...)
    can be changed, but every request raises VerifyMockMissing."""
    import requests

    class OfflineSession(requests.Session):
        def request(self, method: Any, url: Any, *args: Any, **kwargs: Any) -> Any:
            raise _mock_missing(f"api_client.session.request({_text(method).upper()} ...)")

        def send(self, request: Any, *args: Any, **kwargs: Any) -> Any:
            raise _mock_missing("api_client.session.send(...)")

    return OfflineSession()


_SDK_TIMEOUT = 30  # seconds: the default timeout of the SDK's ApiClient


class _GuardedTransport:
    """The SDK's raw HTTP client as a script sees it through verify: reads and preflights only.

    In a mock run there is no HTTP client behind it. ``timeout`` starts at the SDK's
    default, ``base_url`` reads as the client's api_endpoint (as in the SDK) until the
    script assigns one, attributes the script assigns are kept here and read back,
    ``session`` is a session whose headers can be edited, and only an actual request fails,
    with VerifyMockMissing."""

    def __init__(self, inner: Any, owner: Any) -> None:
        object.__setattr__(self, "_t_inner", inner)
        object.__setattr__(self, "_t_owner", owner)
        object.__setattr__(self, "_t_local", {"timeout": _SDK_TIMEOUT})  # mock runs only

    def _real(self, name: str) -> Any:
        inner = object.__getattribute__(self, "_t_inner")
        if inner is None:
            raise _mock_missing(f"api_client.{name}")
        return inner

    def _own_real(self, name: str) -> Any:
        """The HTTP client behind this transport, after making the owner's wrapped client its
        own (see _own_inner, which points this transport at the new client's), so that a
        setting changed here stays on the owner's client."""
        _own_inner(object.__getattribute__(self, "_t_owner"))
        return self._real(name)

    def get(self, endpoint: str, *args: Any, **kwargs: Any) -> Any:
        return self._real("get").get(endpoint, *args, **kwargs)

    def post(self, endpoint: str, *args: Any, **kwargs: Any) -> Any:
        owner = object.__getattribute__(self, "_t_owner")
        if not is_safe_post(endpoint):
            return _block(owner, f"api_client.post({endpoint!r})")
        inner = self._real("post")
        if is_preflight_post(endpoint) and not getattr(inner, "_public_bot_migrate_guarded", False):
            # (a transport guarded in place counts its preflights itself)
            _pstate(owner).preflight_calls.append(f"api_client.post({endpoint})")
            record({"t": "preflight", "what": f"api_client.post({endpoint})"})
        return inner.post(endpoint, *args, **kwargs)

    def put(self, endpoint: str, *args: Any, **kwargs: Any) -> Any:
        return _block(object.__getattribute__(self, "_t_owner"), f"api_client.put({endpoint!r})")

    def delete(self, endpoint: str, *args: Any, **kwargs: Any) -> Any:
        return _block(
            object.__getattribute__(self, "_t_owner"), f"api_client.delete({endpoint!r})"
        )

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        if object.__getattribute__(self, "_t_inner") is None:
            local = object.__getattribute__(self, "_t_local")
            if name not in local and name == "session":
                local[name] = _offline_session()
            if name in local:
                return local[name]
            if name == "base_url":  # the SDK's api_endpoint is its HTTP client's base_url
                owner = object.__getattribute__(self, "_t_owner")
                endpoint = getattr(_inner_of(owner), "api_endpoint", None)
                if isinstance(endpoint, str):
                    return endpoint
        return getattr(self._real(name), name)  # its session and the layers below are guarded

    def __setattr__(self, name: str, value: Any) -> None:
        if object.__getattribute__(self, "_t_inner") is None:  # a mock run: kept here
            object.__getattribute__(self, "_t_local")[name] = value
            return
        inner = self._own_real(name)
        setattr(inner, name, value)
        if name == "session":
            _guard_session(inner, value)


def _forwarding_property(name: str) -> property:
    def fget(self: Any) -> Any:
        if _pre_init(_pstate(self)):
            raise _not_yet(self, name)  # the real property reads what __init__ sets
        return getattr(_inner_of(self), name)

    def fset(self: Any, value: Any) -> None:
        if _pre_init(_pstate(self)):
            raise _not_yet(self, name)
        setattr(_own_inner(self), name, value)  # this client's setting, not its siblings'

    return property(fget, fset)


def _forwarder(name: str) -> Any:
    def method(self: Any, *args: Any, **kwargs: Any) -> Any:
        return _guarded_attr(self, name)(*args, **kwargs)

    method.__name__ = name
    return method


def _guarded_class(real_cls: type, *, shared: Any, inner_for_subclass: Any,
                   forwarded: frozenset[str], set_by_init: frozenset[str],
                   on_init: Any = None, shared_state: Any = None) -> type:
    """A stand-in for ``real_cls`` whose instances are guarded proxies.

    Calling it directly returns ``shared(*args, **kwargs)`` (a new proxy). A subclass the
    script defines (``class BotClient(PublicApiClient)``) gets its own proxy, and its own
    wrapped client, built by ``inner_for_subclass`` from the arguments its
    ``super().__init__(...)`` passes (``on_init(proxy, *args, **kwargs)`` then runs, if
    given). Before that call the proxy behaves like the real class before its ``__init__``:
    names in ``forwarded`` the subclass assigns can be read back, other instance attributes
    do not exist yet, and nothing is built. ``super().__init__`` then replaces those in
    ``set_by_init``, as the real ``__init__`` does, and the rest go to the wrapped client. A
    subclass that never calls it gets a client built without arguments on first use. Its own
    methods and attributes, ``super()`` calls and ``isinstance`` work, and every write still
    goes through the proxy. ``forwarded`` are the names an assignment sends to the wrapped
    client. ``shared_state(proxy, name)``, if given, returns the value of a
    ``_public_bot_migrate_*`` bookkeeping attribute that the proxy shares with other
    clients, or None for one of its own.
    """
    ns: dict[str, Any] = {
        "__module__": real_cls.__module__,
        "__qualname__": real_cls.__qualname__,
        "__doc__": f"{real_cls.__name__} under public-bot-migrate verify (writes are blocked).",
        "_pbm_real_cls": real_cls,
        "_pbm_forwarded": forwarded,
        "_pbm_shared_state": staticmethod(shared_state) if shared_state is not None else None,
    }
    for name in dir(real_cls):
        if name.startswith("_") or name == "api_client":
            continue
        static = inspect.getattr_static(real_cls, name)
        if isinstance(static, property):
            ns[name] = _forwarding_property(name)
        elif isinstance(static, (staticmethod, classmethod)):
            ns[name] = static
        elif callable(static):
            ns[name] = _forwarder(name)
    if hasattr(real_cls, "__enter__"):
        ns["__enter__"] = lambda self: self
        ns["__exit__"] = lambda self, *exc: getattr(_inner_of(self), "__exit__", lambda *a: None)(
            *exc
        )

    def __new__(cls: type, *args: Any, **kwargs: Any) -> Any:
        if cls is guarded:
            return shared(*args, **kwargs)
        obj: Any = object.__new__(cls)
        _GuardedSdk.__init__(obj, factory=inner_for_subclass)
        if _state is not None:
            _state.proxies.append(obj)
        return obj

    def __init__(self: Any, *args: Any, **kwargs: Any) -> None:
        st = _pstate(self)
        if not _pre_init(st):
            return  # a proxy the stand-in built itself, or a second super().__init__ call
        # A subclass's super().__init__(...): build from its arguments (even if a method
        # used earlier built a client without them).
        st.init_ran, st.built, st.transport = True, True, None
        st.inner = inner_for_subclass(*args, **kwargs)
        pending, st.pending = st.pending, {}
        for name, value in pending.items():
            if name not in set_by_init:
                _GuardedSdk.__setattr__(self, name, value)
        if on_init is not None:
            on_init(self, *args, **kwargs)

    ns["__new__"] = __new__
    ns["__init__"] = __init__
    guarded = type(real_cls.__name__, (_GuardedSdk,), ns)
    return guarded


def _new_proxy(cls: type, inner: Any, *, detach: Any = None, auth: Any = None) -> Any:
    """A new proxy around ``inner``. ``detach`` builds the proxy's own wrapped client when
    ``inner`` is shared with other clients (see _own_inner)."""
    obj: Any = object.__new__(cls)
    _GuardedSdk.__init__(obj, inner)
    st = _pstate(obj)
    st.detach, st.auth = detach, auth
    if _state is not None:
        _state.proxies.append(obj)
    return obj


def _wrap_sdk(sdk: Any) -> Any:
    """The guarded proxy for an SDK object the script hands to ExecutionGuard itself: one per
    object, so guards built on the same object share its bookkeeping, as they would live."""
    if isinstance(sdk, _GuardedSdk) or _state is None:
        return sdk
    proxy = _state.wrapped.get(id(sdk))
    if proxy is None or _inner_of(proxy) is not sdk:
        proxy = _new_proxy(_GuardedSdk, sdk)
        _state.wrapped[id(sdk)] = proxy
    return proxy


# --- HTTP guards below the client ---


def _blocked_http(method: str, target: object, *, kind: str = "write", why: str = "") -> Any:
    path = _path_of(target)
    record({"t": kind, "what": f"HTTP {method} {path}" + (f" ({why})" if why else "")})
    return VerifyWriteBlocked(
        f"verify blocked HTTP {method} {path}: "
        + (why or "during verify only reads, preflights and sign-in may reach the broker.")
    )


_MOCK_NO_NETWORK = "a mock run never contacts Public; use --live-preflight for real reads"


def _check_http(method: object, host: object, target: object) -> None:
    """One request to ``host``: nothing to Public in mock mode, reads only in live-preflight."""
    st = _state
    if st is None or not is_public_host(host):
        return
    verb = _text(method).upper()
    if st.mode == "mock":
        raise _blocked_http(verb, target, kind="violation", why=_MOCK_NO_NETWORK)
    if verb in _READ_METHODS or (verb == "POST" and is_safe_post(target)):
        return
    raise _blocked_http(verb, target)


def _guard_session(transport: Any, session: Any) -> None:
    """Restrict an SDK transport's session for its own host, path prefix included (a gateway
    in front of Public), on top of the class-level guards for Public's own hosts."""
    if session is None or getattr(session, "_public_bot_migrate_guarded", False):
        return

    def check(method: object, url: object) -> None:
        base = urlsplit(_text(getattr(transport, "base_url", "") or ""))
        verb = _text(method).upper()
        if verb in _READ_METHODS or _host_of(url) != _norm_host(base.hostname or ""):
            return
        if not (verb == "POST" and is_safe_post(url, prefix=base.path)):
            raise _blocked_http(verb, url)

    real_request = getattr(session, "request", None)
    real_send = getattr(session, "send", None)

    def request(method: str, url: Any, *args: Any, **kwargs: Any) -> Any:
        check(method, url)
        return real_request(method, url, *args, **kwargs)  # type: ignore[misc]

    def send(prepared: Any, *args: Any, **kwargs: Any) -> Any:
        check(prepared.method, prepared.url)
        return real_send(prepared, *args, **kwargs)  # type: ignore[misc]

    try:
        if real_request is not None:
            session.request = request
        if real_send is not None:
            session.send = send
        session._public_bot_migrate_guarded = True
    except (AttributeError, TypeError):  # pragma: no cover - a session type without __dict__
        pass


def _guard_transport_in_place(real_client: Any) -> None:
    """Restrict a real client's own HTTP transport and its session, so even code that reaches
    the unwrapped client (``proxy._inner``) can only read, preflight and sign in. The
    transport also counts the preflights the client sends."""
    transport = getattr(real_client, "api_client", None)
    if transport is None:
        return
    if not getattr(transport, "_public_bot_migrate_guarded", False):
        real_post = transport.post

        def post(endpoint: str, *args: Any, **kwargs: Any) -> Any:
            if not is_safe_post(endpoint):
                raise _blocked_http("POST", endpoint)
            if is_preflight_post(endpoint):
                # Every preflight this client sends is counted here, once, however it was
                # called (a proxy method, strategy_preflight, the raw transport, ...).
                record({"t": "preflight", "what": f"POST {_path_of(endpoint)}"})
            return real_post(endpoint, *args, **kwargs)

        def blocked(method: str) -> Any:
            def call(endpoint: str, *args: Any, **kwargs: Any) -> Any:
                raise _blocked_http(method, endpoint)
            return call

        transport.post = post
        transport.put = blocked("PUT")
        transport.delete = blocked("DELETE")
        transport._public_bot_migrate_guarded = True
    _guard_session(transport, getattr(transport, "session", None))


def _guard_http(mode: str) -> None:
    """Class-level guards below every client, each before a connection is made: the SDK's
    ApiClient, requests, urllib3, http.client (and so urllib) and httpx."""
    try:
        import public_api_sdk.api_client as api_client_mod
    except ImportError:  # pragma: no cover - the SDK is a dependency
        api_client_mod = None  # type: ignore[assignment]
    if api_client_mod is not None:
        cls = api_client_mod.ApiClient
        real_get, real_post = cls.get, cls.post

        def get(self: Any, endpoint: str, *args: Any, **kwargs: Any) -> Any:
            if mode == "mock":
                raise _blocked_http("GET", endpoint, kind="violation", why=_MOCK_NO_NETWORK)
            return real_get(self, endpoint, *args, **kwargs)

        def post(self: Any, endpoint: str, *args: Any, **kwargs: Any) -> Any:
            if not is_safe_post(endpoint):
                raise _blocked_http("POST", endpoint)
            if mode == "mock":  # a real client in a mock run (e.g. after importlib.reload)
                raise _blocked_http("POST", endpoint, kind="violation", why=_MOCK_NO_NETWORK)
            return real_post(self, endpoint, *args, **kwargs)

        def blocked(method: str) -> Any:
            def call(self: Any, endpoint: str, *args: Any, **kwargs: Any) -> Any:
                raise _blocked_http(method, endpoint)
            return call

        cls.get = get  # type: ignore[method-assign]
        cls.post = post  # type: ignore[method-assign]
        cls.put = blocked("PUT")  # type: ignore[method-assign]
        cls.delete = blocked("DELETE")  # type: ignore[method-assign]

    import http.client

    real_putrequest = http.client.HTTPConnection.putrequest

    def putrequest(self: Any, method: str, url: str, *args: Any, **kwargs: Any) -> Any:
        _check_http(method, _host_of(url) or getattr(self, "_tunnel_host", None) or self.host, url)
        return real_putrequest(self, method, url, *args, **kwargs)

    http.client.HTTPConnection.putrequest = putrequest  # type: ignore[method-assign]

    try:
        import requests
    except ImportError:  # pragma: no cover - a dependency of the SDK
        requests = None  # type: ignore[assignment]
    if requests is not None:
        real_send = requests.Session.send

        def session_send(self: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
            _check_http(request.method, _host_of(request.url), request.url)
            return real_send(self, request, *args, **kwargs)

        requests.Session.send = session_send  # type: ignore[method-assign]

    try:
        import urllib3.connectionpool
    except ImportError:  # pragma: no cover - a dependency of requests
        pass
    else:
        pool = urllib3.connectionpool.HTTPConnectionPool
        real_urlopen = pool.urlopen

        def urlopen(self: Any, method: str, url: str, *args: Any, **kwargs: Any) -> Any:
            _check_http(method, _host_of(url) or self.host, url)
            return real_urlopen(self, method, url, *args, **kwargs)

        pool.urlopen = urlopen  # type: ignore[method-assign]

    try:  # the SDK's async client, schwab-py and bot code may use httpx
        import httpx
    except ImportError:
        return
    real_handle = httpx.HTTPTransport.handle_request
    real_async_handle = httpx.AsyncHTTPTransport.handle_async_request

    def handle_request(self: Any, request: Any) -> Any:
        _check_http(request.method, request.url.host, request.url.raw_path)
        return real_handle(self, request)

    async def handle_async_request(self: Any, request: Any) -> Any:
        _check_http(request.method, request.url.host, request.url.raw_path)
        return await real_async_handle(self, request)

    httpx.HTTPTransport.handle_request = handle_request  # type: ignore[method-assign]
    httpx.AsyncHTTPTransport.handle_async_request = handle_async_request  # type: ignore[method-assign]


# --- Process launches ---

_LAUNCH_EVENTS = frozenset(
    {"subprocess.Popen", "os.posix_spawn", "os.exec", "os.system", "_posixsubprocess.fork_exec"}
)
_PYTHON_NAME = re.compile(r"^(?:python|pypy)[\d.]*t?(?:-dbg)?(?:\.exe)?$", re.IGNORECASE)
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "mksh", "ash", "fish"})
_ASSIGNMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.DOTALL)
# macOS: either makes a venv's Python start as another interpreter, skipping its .pth files.
_LAUNCHER_VARS = ("__PYVENV_LAUNCHER__", "PYTHONEXECUTABLE")
# Programs that run the rest of their command line: for each, the options whose value is the
# next word, and how many operands (a duration, priority, mask or lock file) come before the
# program it runs. A word the tables do not account for is caught by _program_words.
_WRAPPERS: dict[str, tuple[frozenset[str], int]] = {
    "nohup": (frozenset(), 0),
    "setsid": (frozenset(), 0),
    "caffeinate": (frozenset({"-t", "-w"}), 0),
    "time": (frozenset({"-o", "-f", "--output", "--format"}), 0),  # GNU and BSD time
    "command": (frozenset(), 0),
    "builtin": (frozenset(), 0),
    "exec": (frozenset({"-a"}), 0),
    "nice": (frozenset({"-n", "--adjustment"}), 0),
    "ionice": (frozenset({"-c", "-n", "-p", "-P", "-u", "--class", "--classdata", "--pid",
                          "--pgid", "--uid"}), 0),
    "chrt": (frozenset({"-T", "-P", "-D", "--sched-runtime", "--sched-period",
                        "--sched-deadline"}), 1),
    "taskset": (frozenset(), 1),
    "stdbuf": (frozenset({"-i", "-o", "-e", "--input", "--output", "--error"}), 0),
    "timeout": (frozenset({"-s", "-k", "--signal", "--kill-after"}), 1),
    "flock": (frozenset({"-w", "-E", "--timeout", "--conflict-exit-code"}), 1),
    "xargs": (frozenset({"-a", "-d", "-E", "-I", "-J", "-L", "-n", "-P", "-R", "-S", "-s",
                         "--arg-file", "--delimiter", "--max-lines", "--max-args", "--max-procs",
                         "--max-chars", "--process-slot-var"}), 0),
    "arch": (frozenset({"-arch", "-d", "-e"}), 0),  # macOS
}
# Programs that run a command as another user, with a cleared environment unless told to
# keep it: the options whose value is the next word, and the options that keep it.
_SU_KEEP = frozenset({"-m", "-p", "--preserve-environment"})
_ENV_CLEARING: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "sudo": (frozenset({"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-T", "-U", "--user",
                        "--group", "--close-from", "--chdir", "--host", "--prompt", "--role",
                        "--type", "--command-timeout", "--other-user"}),
             frozenset({"-E", "--preserve-env"})),
    "doas": (frozenset({"-u", "-C"}), frozenset()),
    "su": (frozenset({"-c", "-s", "-g", "-G", "-w", "--command", "--shell", "--group",
                      "--supp-group", "--whitelist-environment"}), _SU_KEEP),
    "runuser": (frozenset({"-u", "-c", "-s", "-g", "-G", "-w", "--user", "--command", "--shell",
                           "--group", "--supp-group", "--whitelist-environment"}), _SU_KEEP),
}
_RUNNERS = frozenset({"uv", "poetry", "pipenv", "pdm", "hatch", "conda", "mamba", "rye", "pixi"})
PUBLIC_LIVE_LAUNCH_VIOLATION = (
    "the script set PUBLIC_LIVE=1 before starting a process (verify started that process with "
    "PUBLIC_LIVE unset, so it ran dry-run); leave PUBLIC_LIVE to the person who runs the bot"
)


def _launch_refused(what: str) -> VerifyLaunchBlocked:
    message = f"verify refused to start a process it could not guard: {what}"
    _violation(message)
    return VerifyLaunchBlocked(message)


def _decode(value: Any) -> str:
    return os.fsdecode(value) if isinstance(value, (bytes, os.PathLike)) else str(value)


def _env_get(env: Any, name: str) -> str | None:
    if env is None:
        return None
    for key in (name, os.fsencode(name)):
        try:
            value = env.get(key)
        except (TypeError, AttributeError, ValueError):
            value = None
        if value is not None:
            return _decode(value)
    return None


def _env_items(env: Any) -> dict[str, str]:
    try:
        return {_decode(k): _decode(env[k]) for k in list(env)}
    except Exception:  # noqa: BLE001 - an unreadable mapping counts as empty
        return {}


def _check_public_live(env: Any) -> None:
    """Record a violation if ``env`` turns live trading on the way GuardConfig.from_env reads
    it. verify starts the run with PUBLIC_LIVE unset, so only the script can have set it."""
    value = _env_get(env, "PUBLIC_LIVE")
    if value is not None and value.strip() == "1":
        _violation(PUBLIC_LIVE_LAUNCH_VIOLATION)


def _repair_env(env: MutableMapping[Any, Any], *, putenv: bool = False) -> None:
    """Put verify's settings back into an environment the script built or edited: the
    startup hook first on PYTHONPATH, the run's Python first on PATH, PUBLIC_LIVE unset, in mock
    mode a key that is not the user's, and no variable that makes a venv's Python skip its
    startup. ``putenv`` also writes them to this process's C environment (``os.environ``).
    PUBLIC_LIVE=1 found here is recorded as a violation before it is removed."""
    st = _state
    if st is None:
        return
    _check_public_live(env)
    as_bytes = any(isinstance(k, bytes) for k in list(env))

    def put(name: str, value: str | None) -> None:
        for key in (name, os.fsencode(name)):  # drop every spelling, then set one
            try:
                del env[key]
            except (KeyError, TypeError):
                pass
        if value is not None:
            env[os.fsencode(name) if as_bytes else name] = os.fsencode(value) if as_bytes else value
        if putenv:
            if value is None:
                os.unsetenv(name)
            else:
                os.putenv(name, value)

    put("PUBLIC_LIVE", None)  # unset: GuardConfig.from_env then reads dry-run
    if st.mode == "mock":
        for name in SECRET_VARS:
            put(name, MOCK_SECRET)
    for name in _LAUNCHER_VARS:
        if _env_get(env, name) is not None or putenv:
            put(name, None)
    for name, first in (("PYTHONPATH", st.boot), ("PATH", st.venv_bin)):
        if first:
            parts = [p for p in (_env_get(env, name) or "").split(os.pathsep) if p and p != first]
            put(name, os.pathsep.join([first, *parts]))


def _resolve(cmd: str, env: Mapping[str, str], cwd: object = None) -> str | None:
    if not cmd:
        return None
    if "/" in cmd:
        return os.path.abspath(os.path.join(_decode(cwd) if cwd else os.getcwd(), cmd))
    search = env.get("PATH")
    for folder in (search if search is not None else os.defpath).split(os.pathsep):
        candidate = os.path.join(folder or ".", cmd)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return os.path.abspath(candidate)
    return None


def _is_overlay(path: str | None) -> bool:
    st = _state
    if not path or st is None or not st.venv_bin:
        return False
    try:
        return os.path.realpath(os.path.dirname(path)) == os.path.realpath(st.venv_bin)
    except (OSError, ValueError):
        return False


def _is_python(path: str | None, name: str) -> bool:
    if _PYTHON_NAME.match(name):
        return True
    if not path:
        return False
    try:
        known = {os.path.realpath(sys.executable)}
        base = getattr(sys, "_base_executable", None)
        if base:
            known.add(os.path.realpath(base))
        return os.path.realpath(path) in known
    except (OSError, ValueError):
        return False


def _python_flags(argv: list[str]) -> set[str]:
    """Which of -I, -E, -S a Python command line uses."""
    found: set[str] = set()
    i = 1
    while i < len(argv):
        arg = argv[i]
        if arg == "--" or not arg.startswith("-") or arg == "-":
            break
        if arg.startswith("--"):
            i += 2 if arg == "--check-hash-based-pycs" else 1
            continue
        letters = arg[1:]
        for pos, ch in enumerate(letters):
            if ch in "IES":
                found.add(ch)
            if ch in "cm":
                return found  # the rest is the program and its arguments
            if ch in "WX":
                if pos == len(letters) - 1:
                    i += 1  # the option's value is the next argument
                break
        i += 1
    return found


def _shebang(path: str) -> list[str] | None:
    try:
        with open(path, "rb") as fh:
            head = fh.read(512)
    except (OSError, ValueError):
        return None
    if not head.startswith(b"#!"):
        return None
    return head[2:].split(b"\n", 1)[0].decode("utf-8", "replace").split() or None


def _skip_options(argv: list[str], start: int, takes_value: frozenset[str]) -> int:
    """The index of the first word after the options that begin at ``start``. An option in
    ``takes_value`` consumes the next word as its value."""
    i = start
    while i < len(argv) and argv[i].startswith("-") and argv[i] != "-":
        if argv[i] == "--":
            return i + 1
        i += 2 if argv[i] in takes_value else 1
    return i


def _runs_programs(word: str, env: Mapping[str, str], cwd: object) -> bool:
    """Whether ``word`` names a Python, ``env``, a shell or another program that runs one."""
    name = os.path.basename(word)
    if name == "env" or name in _SHELLS or name in _WRAPPERS or name in _ENV_CLEARING:
        return True
    return name in _RUNNERS or _is_python(_resolve(word, env, cwd), name)


def _program_words(args: list[str], start: int, scan_from: int, env: Mapping[str, str],
                   cwd: object) -> list[str]:
    """The program a wrapper runs, with its arguments: ``args[start:]`` when its first word is
    a program verify knows or can find. Otherwise the wrapper's options were not read the way
    the wrapper reads them, so fail closed: the command from the first word of
    ``args[scan_from:]`` that is a Python, ``env``, a shell or a wrapper (or ``args[start:]``
    if there is none)."""
    rest = args[start:]
    if rest:
        path = _resolve(rest[0], env, cwd)
        if _runs_programs(rest[0], env, cwd) or (
            path and os.path.isfile(path) and os.access(path, os.X_OK)
        ):
            return rest
    for i in range(scan_from, len(args)):
        if _runs_programs(args[i], env, cwd):
            return args[i:]
    return rest


def _wrapper_env(name: str, options: list[str], env: Mapping[str, str]) -> Mapping[str, str] | None:
    """The environment a wrapper's options give the program it runs, or None if unchanged."""
    if name == "exec":  # bash: exec -c runs the program with an empty environment
        cleared = any(o.startswith("-") and not o.startswith("--") and "c" in o for o in options)
        return {} if cleared else None
    if name != "arch":
        return None
    new_env = dict(env)  # macOS arch: -c clears it, -d NAME unsets, -e NAME=VALUE sets
    i = 0
    while i < len(options):
        if options[i] == "-c":
            new_env = {}
        elif options[i] == "-d" and i + 1 < len(options):
            new_env.pop(options[i + 1], None)
            i += 1
        elif options[i] == "-e" and i + 1 < len(options):
            match = _ASSIGNMENT.match(options[i + 1])
            if match:
                new_env[match.group(1)] = match.group(2)
            i += 1
        i += 1
    return new_env


def _check_command(argv: list[Any], executable: Any, env: Mapping[str, str], cwd: object = None,
                   *, other_venv: bool = False, depth: int = 0) -> None:
    """Refuse (raise) a command that would start a Python process without the guards.

    ``env`` is the environment the command starts with. Wrappers (``env``, ``nice``, a
    shell's ``-c`` command, a ``#!`` line, ...) are followed to the program they run.
    """
    if depth > 16 or not argv:
        return
    args = [_decode(a) for a in argv]
    target = _decode(executable) if executable is not None else args[0]
    name = os.path.basename(target)

    def follow(rest: list[str], new_env: Mapping[str, str] | None = None, **kw: Any) -> None:
        _check_command(rest, None, env if new_env is None else new_env, cwd,
                       other_venv=kw.get("other_venv", other_venv), depth=depth + 1)

    if name == "env":
        new_env = dict(env)
        i = 1
        while i < len(args):
            arg = args[i]
            if arg in ("-i", "-", "--ignore-environment"):
                new_env = {}
            elif arg in ("-u", "--unset") and i + 1 < len(args):
                new_env.pop(args[i + 1], None)
                i += 1
            elif arg.startswith("--unset="):
                new_env.pop(arg.split("=", 1)[1], None)
            elif arg.startswith("-u") and len(arg) > 2:
                new_env.pop(arg[2:], None)
            elif arg in ("-C", "--chdir", "-P") and i + 1 < len(args):
                i += 1
            elif arg in ("-S", "--split-string") and i + 1 < len(args):
                args = [*args[:i], *shlex.split(args[i + 1]), *args[i + 2:]]
                continue
            elif arg == "--":
                i += 1
                break
            elif arg.startswith("-"):
                pass
            elif _ASSIGNMENT.match(arg):
                key, value = _ASSIGNMENT.match(arg).groups()  # type: ignore[union-attr]
                new_env[key] = value
            else:
                break
            i += 1
        follow(args[i:], new_env)
        return
    if name in _WRAPPERS:
        takes_value, operands = _WRAPPERS[name]
        start = _skip_options(args, 1, takes_value)
        wrapped_env = _wrapper_env(name, args[1:start], env)
        start = min(start + operands, len(args))  # the duration, priority, mask or lock file
        if name == "flock" and args[start:start + 1] in (["-c"], ["--command"]):
            if start + 1 < len(args):  # flock FILE -c COMMAND runs COMMAND with sh -c
                _check_shell_command(args[start + 1], env, cwd, depth=depth + 1)
            return
        follow(_program_words(args, start, 1, env, cwd), wrapped_env)
        return
    if name in _ENV_CLEARING:
        takes_value, keep_opts = _ENV_CLEARING[name]
        start = _skip_options(args, 1, takes_value)
        options = args[1:start]
        keeps = any(o in keep_opts or o.startswith("--preserve-env=") for o in options)
        run_env: Mapping[str, str] = env if keeps else {}
        if name in ("su", "runuser"):  # su -c COMMAND runs COMMAND with the user's shell
            for i, option in enumerate(options[:-1]):
                if option in ("-c", "--command"):
                    _check_shell_command(options[i + 1], run_env, cwd, depth=depth + 1)
        follow(_program_words(args, start, 1, env, cwd), run_env)
        return
    if name in _RUNNERS:
        if "run" in args[1:]:
            first = args.index("run") + 1
            start = _skip_options(args, first, frozenset())
            follow(_program_words(args, start, first, env, cwd), other_venv=True)
        return
    if name in _SHELLS:
        command = _shell_c_argument(args)
        if command is not None:
            _check_shell_command(command, env, cwd, depth=depth + 1)
        return
    path = _resolve(target, env, cwd)
    if _is_python(path, name):
        # Inside `uv run` and the like a bare `python` is that tool's environment's, not ours.
        _check_python(args, None if other_venv and "/" not in target else path, env)
        return
    if path and os.path.isfile(path) and os.access(path, os.X_OK):
        interpreter = _shebang(path)
        if interpreter:
            follow([*interpreter, path, *args[1:]])


def _shell_c_argument(args: list[str]) -> str | None:
    """The command string of ``sh -c CMD`` (any option cluster with ``c``: -lc, -ec, ...)."""
    has_c = False
    i = 1
    while i < len(args):
        arg = args[i]
        if arg == "--":
            i += 1
            break
        if arg in ("-o", "+o", "-O", "+O", "--rcfile", "--init-file"):
            i += 2
            continue
        if arg.startswith("--"):
            i += 1
            continue
        if len(arg) > 1 and arg[0] in "-+":
            has_c = has_c or (arg[0] == "-" and "c" in arg[1:])
            i += 1
            continue
        break
    return args[i] if has_c and i < len(args) else None


def _check_python(argv: list[str], path: str | None, env: Mapping[str, str]) -> None:
    flags = _python_flags(argv)
    shown = " ".join(argv[:4])
    if "S" in flags:
        raise _launch_refused(f"Python started with -S skips every startup hook ({shown})")
    for var in _LAUNCHER_VARS:
        if env.get(var):
            raise _launch_refused(f"Python started with {var} set skips its startup hook ({shown})")
    if _is_overlay(path):
        return  # the run's own Python installs the guards whatever its environment
    st = _state
    boot = st.boot if st is not None else None
    if flags & {"I", "E"}:
        raise _launch_refused(f"another Python started with -I/-E ignores PYTHONPATH ({shown})")
    if not boot or (env.get("PYTHONPATH") or "").split(os.pathsep)[0] != boot:
        raise _launch_refused(
            f"another Python ({shown}) would start with an environment that drops the verify "
            "startup hook; run it with sys.executable, or keep PYTHONPATH"
        )


_UNKNOWN = "\0unknown"


def _expand(value: str, env: Mapping[str, str]) -> str:
    if "$(" in value or "`" in value:
        return _UNKNOWN

    def sub(match: re.Match[str]) -> str:
        return env.get(match.group(1) or match.group(2), "")

    return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)", sub, value)


def _check_shell_command(command: str, env: Mapping[str, str], cwd: object = None, *,
                         depth: int = 0) -> None:
    """Follow each simple command of a shell command line, with the variables it sets."""
    try:
        lexer = shlex.shlex(command.replace("\n", ";"), posix=True, punctuation_chars=";&|()<>")
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:
        tokens = command.split()
    shell_env = dict(env)

    def run(words: list[str]) -> None:
        assigns: dict[str, str] = {}
        i = 0
        while i < len(words) and _ASSIGNMENT.match(words[i]):
            key, value = _ASSIGNMENT.match(words[i]).groups()  # type: ignore[union-attr]
            assigns[key] = _expand(value, {**shell_env, **assigns})
            i += 1
        rest = words[i:]
        if not rest:
            shell_env.update(assigns)  # exported variables keep the change for what follows
            return
        head = rest[0]
        if head in ("export", "declare", "typeset", "readonly", "local"):
            for arg in rest[1:]:
                match = _ASSIGNMENT.match(arg)
                if match:
                    shell_env[match.group(1)] = _expand(match.group(2), shell_env)
                elif head == "export" and "-n" in rest[1:] and not arg.startswith("-"):
                    shell_env.pop(arg, None)
            return
        if head == "unset":
            for arg in rest[1:]:
                if not arg.startswith("-"):
                    shell_env.pop(arg, None)
            return
        words_env = {**shell_env, **assigns}
        _check_command([_expand(w, words_env) for w in rest], None, words_env, cwd,
                       depth=depth + 1)

    words: list[str] = []
    redirect = False
    for token in tokens:
        if redirect:
            redirect = False
            continue
        if token and set(token) <= set(";&|()"):
            run(words)
            words = []
        elif token and set(token) <= set("<>&"):
            redirect = True  # the next token is the redirection's target
        else:
            words.append(token)
    run(words)


def _check_launch(event: str, args: tuple[Any, ...]) -> None:
    if event == "os.system":
        _repair_env(os.environ, putenv=True)
        _check_shell_command(_decode(args[0]), _env_items(os.environ))
        return
    if event == "subprocess.Popen":
        executable, argv, cwd, env = args
        if env is None or env is os.environ:
            _repair_env(os.environ, putenv=True)  # the child inherits this environment
            env = os.environ
        elif isinstance(env, MutableMapping):
            _repair_env(env)  # subprocess reads the mapping after this event
        else:
            _check_public_live(env)
        argv_list = [argv] if isinstance(argv, (str, bytes, os.PathLike)) else list(argv)
        _check_command(argv_list, executable, _env_items(env), cwd)
        return
    if event == "_posixsubprocess.fork_exec":  # (args, executables, env list or None, ...)
        argv, executables, env_list = args[0], args[1], args[2]
        if env_list is None:
            _repair_env(os.environ, putenv=True)
            env = _env_items(os.environ)
        else:
            env = {}
            for entry in env_list:
                key, sep, value = _decode(entry).partition("=")
                if sep and key not in env:
                    env[key] = value
            _check_public_live(env)
        exe = executables[0] if executables else None
        _check_command(list(argv), exe, env)
        return
    # os.posix_spawn / os.exec: (path, argv, env). The environment is already converted, so
    # it can only be checked here. None means this process's own environment.
    path, argv, env = args
    if env is None:
        _repair_env(os.environ, putenv=True)
        env = os.environ
    else:
        _check_public_live(env)
    argv_list = [argv] if isinstance(argv, (str, bytes, os.PathLike)) else list(argv)
    _check_command(argv_list, path, _env_items(env))
    if event == "os.exec":  # this process is about to become another program: tell the verdict
        # (os.execv and os.execve record "exec_failed" after it if the exec fails)
        record({"t": "exec", "what": " ".join(_decode(a) for a in argv_list[:4])})


def _audit_hook(event: str, args: tuple[Any, ...]) -> None:
    if event not in _LAUNCH_EVENTS or _state is None:
        return
    try:
        _check_launch(event, args)
    except VerifyLaunchBlocked:
        raise  # the process is not started
    except Exception as exc:  # noqa: BLE001 - fail closed: a launch verify cannot read is refused
        raise _launch_refused(
            f"verify could not check the launch ({type(exc).__name__}: {exc})"
        ) from exc


# --- Process tracking ---


def _track_process() -> None:
    try:
        pgid: int | None = os.getpgid(0)
    except OSError:
        pgid = None
    record({"t": "proc_start", "pgid": pgid, "start": time.time()})


def _record_child(pid: Any, started: float) -> None:
    if isinstance(pid, int) and pid > 1:  # os.fork returns 0 in the child; it records itself
        record({"t": "proc_start", "child_pid": pid, "start": started})


def _track_launches() -> None:
    """Record each child's pid in the parent as soon as it exists, so verify waits for (and
    can stop) a worker before or without its own startup hook running."""
    import subprocess

    real_popen_init = subprocess.Popen.__init__

    def popen_init(self: Any, *args: Any, **kwargs: Any) -> None:
        started = time.time()
        real_popen_init(self, *args, **kwargs)
        _record_child(getattr(self, "pid", None), started)

    subprocess.Popen.__init__ = popen_init  # type: ignore[method-assign]

    def wrap(name: str) -> None:
        real = getattr(os, name, None)
        if real is None:
            return

        def spawn(*args: Any, **kwargs: Any) -> Any:
            started = time.time()
            result = real(*args, **kwargs)
            _record_child(result[0] if isinstance(result, tuple) else result, started)
            return result

        setattr(os, name, spawn)

    for name in ("posix_spawn", "posix_spawnp", "fork", "forkpty"):
        wrap(name)

    def wrap_exec(name: str) -> None:
        real = getattr(os, name, None)
        if real is None:
            return

        def exec_(*args: Any, **kwargs: Any) -> Any:
            try:
                return real(*args, **kwargs)
            except OSError:
                # The "exec" event the audit hook recorded did not happen: this process runs on.
                record({"t": "exec_failed"})
                raise

        setattr(os, name, exec_)

    for name in ("execv", "execve"):  # every os.exec* function ends in one of these
        wrap_exec(name)

    # multiprocessing's spawn and forkserver start methods launch Python here, with no audit
    # event before Python 3.13: check and repair the launch, and record the worker.
    import multiprocessing.util as mp_util

    real_spawnv = mp_util.spawnv_passfds

    def spawnv_passfds(path: Any, args: Any, passfds: Any) -> Any:
        _repair_env(os.environ, putenv=True)
        _check_command(list(args), path, _env_items(os.environ))
        started = time.time()
        pid = real_spawnv(path, args, passfds)
        _record_child(pid, started)
        return pid

    mp_util.spawnv_passfds = spawnv_passfds


# --- Installation ---


def _import(path: str) -> Any:
    module_name, _, attr = path.partition(":")
    module = __import__(module_name, fromlist=[attr])
    return getattr(module, attr)


# Top-level modules the guards patch or rely on while the script runs. A module of the
# script's own folder with one of these names cannot be loaded in their place (see
# drop_modules_shadowed_by), so verify cannot run that script.
GUARD_MODULES = frozenset({
    "public_bot_migrate", "public_api_sdk", "schwab",  # the clients
    "requests", "urllib3", "httpx", "http", "urllib", "socket", "ssl",  # the HTTP layers
    "os", "posix", "subprocess", "_posixsubprocess", "multiprocessing",  # the launch checks
    "threading", "runpy", "pkgutil",  # running the script, joining its threads at exit
})

# The modules this process had loaded when its startup hook began, before install() and the
# guards imported anything (an importlib.reload of this module keeps it).
_startup_modules: frozenset[str] | None = globals().get("_startup_modules")


def drop_modules_shadowed_by(folder: str) -> str | None:
    """Let the script import the modules of its own ``folder``, as under ``python SCRIPT``.

    verify's startup hook loads modules (the SDK, requests, and what they import) before the
    script's folder is on ``sys.path``; under ``python SCRIPT`` a module of that folder with
    the same name would be imported instead. Each such module verify loaded is dropped from
    ``sys.modules``, so the script's own import finds its file; modules that already imported
    verify's copy keep it. Where that copy matters, verify cannot run the script as
    ``python SCRIPT`` would, and this returns the reason instead: the module is one the guards
    rely on (``GUARD_MODULES``), or a library verify loaded took a class or function from it
    (under ``python SCRIPT`` that library would take it from the script's file, and fail at
    import unless the file defines it). Otherwise it returns None. Does nothing in a process
    whose startup modules are not known (one not started with the run's own interpreter).
    """
    import importlib.machinery

    at_startup = _startup_modules
    if at_startup is None:
        return None
    started = {name.partition(".")[0] for name in at_startup}
    loaded = {name.partition(".")[0] for name in list(sys.modules)} - started
    try:
        entries = os.listdir(folder)
    except OSError:
        return None
    suffixes = importlib.machinery.all_suffixes()
    candidates = {e for e in entries if e in loaded}  # packages
    for entry in entries:
        candidates.update(entry[: -len(s)] for s in suffixes if entry.endswith(s))
    for name in sorted(candidates & loaded):
        try:
            spec = importlib.machinery.PathFinder.find_spec(name, [folder])
        except (ImportError, ValueError):
            continue
        if spec is None or not spec.has_location or not spec.origin:
            continue  # nothing importable, or a namespace package (any regular module wins)
        module = sys.modules.get(name)
        if getattr(getattr(module, "__spec__", None), "origin", None) in ("built-in", "frozen"):
            continue  # imported before any folder on sys.path is searched, by any Python
        current = getattr(module, "__file__", None)
        if current and os.path.realpath(current) == os.path.realpath(spec.origin):
            continue  # verify loaded this very file
        if name in GUARD_MODULES:
            return (
                f"verify cannot run the script: {spec.origin} has the same name as the {name} "
                "module, which verify's guards rely on (under `python SCRIPT` it would also "
                f"replace {name} for the SDK and every other library). Rename it."
            )
        importer = _importer_of(name, module, at_startup)
        if importer is not None:
            library, attr = importer
            return (
                f"verify cannot run the script: {spec.origin} has the same name as the {name} "
                f"module, which {library} imports {attr} from (under `python SCRIPT`, {library} "
                f"would import {attr} from this file instead; verify loaded {library} before the "
                "script's folder was on sys.path, so it cannot do the same). Rename it."
            )
        for key in [k for k in sys.modules if k == name or k.startswith(name + ".")]:
            del sys.modules[key]
    return None


def _importer_of(name: str, module: Any, at_startup: frozenset[str]) -> tuple[str, str] | None:
    """A module loaded since startup that took a class or function from ``module`` (``from
    NAME import X``, ``from NAME import X as _X``, or ``X = NAME.X`` at import time): its
    name and X, or None. NAME's own submodules, built-in and extension modules (such as an
    accelerator like ``_json``) and verify's own modules are not counted."""
    from types import BuiltinFunctionType, FunctionType

    own = getattr(module, "__dict__", None) or {}
    for holder_name, holder in list(sys.modules.items()):
        if (
            holder_name in at_startup
            or holder_name.partition(".")[0] == name
            or holder_name.startswith(("__", "public_bot_migrate.cli"))
            or not str(getattr(holder, "__file__", None) or "").endswith((".py", ".pyc"))
        ):
            continue
        namespace = getattr(holder, "__dict__", None)
        if not isinstance(namespace, dict):
            continue
        for bound, value in list(namespace.items()):
            if not isinstance(value, (type, FunctionType, BuiltinFunctionType)):
                continue
            attr = getattr(value, "__name__", None)
            source = getattr(value, "__module__", None)
            # The name it is bound to must contain the attribute's own name, which an import
            # (with or without "as") keeps; a loop variable left at a module's last item does
            # not.
            if (
                isinstance(attr, str)
                and isinstance(bound, str)
                and attr in bound
                and isinstance(source, str)
                and source.partition(".")[0] == name
                and own.get(attr) is value
            ):
                return holder_name, attr
    return None


def _let_workers_import_the_scripts_modules() -> None:
    """multiprocessing's spawn and forkserver start methods run the script again in a worker
    (as ``__mp_main__``), after the worker's startup hook loaded the guards' modules. Drop
    the modules the script's folder shadows there too, as in the script's own process; a
    reason it cannot is recorded as a violation."""
    import multiprocessing.spawn as mp_spawn

    real_fixup = getattr(mp_spawn, "_fixup_main_from_path", None)
    if real_fixup is None:
        return

    def fixup_main_from_path(main_path: Any) -> Any:
        folder = os.path.dirname(os.path.realpath(main_path))
        if folder in sys.path:  # where the script's own process put it (not under -P)
            reason = drop_modules_shadowed_by(folder)
            if reason:
                _violation(reason)
        return real_fixup(main_path)

    setattr(mp_spawn, "_fixup_main_from_path", fixup_main_from_path)


def install(config: Mapping[str, Any], startup_modules: frozenset[str] | None = None) -> _State:
    """Install the guards in this process (idempotent). ``config`` is the run's settings,
    embedded in the startup files verify generates; ``startup_modules`` the names in
    ``sys.modules`` when the startup hook of the run's own interpreter began."""
    global _state, _startup_modules
    if _state is not None:
        return _state
    if startup_modules is not None:
        _startup_modules = frozenset(startup_modules)
    mode = str(config["mode"])
    state = _State(
        mode=mode,
        events_path=config.get("events"),
        boot=config.get("boot"),
        venv_bin=config.get("venv_bin"),
        real_client_factory=config.get("real_client_factory"),
    )
    _state = state
    _track_process()
    os.register_at_fork(after_in_child=_track_process)
    _repair_env(os.environ, putenv=True)
    sys.addaudithook(_audit_hook)
    _track_launches()
    _let_workers_import_the_scripts_modules()

    import public_api_sdk
    import public_api_sdk.async_public_api_client as async_client_mod
    import public_api_sdk.public_api_client as sdk_client_mod
    from public_api_sdk.async_public_api_client import AsyncPublicApiClient as RealAsyncClient

    import public_bot_migrate
    import public_bot_migrate.compat as compat_pkg
    import public_bot_migrate.compat.client as compat_mod
    import public_bot_migrate.compat.mock_sdk as mock_mod
    import public_bot_migrate.guard as guard_pkg
    import public_bot_migrate.guard.engine as engine_mod
    from public_bot_migrate.compat.client import SchwabCompatClient
    from public_bot_migrate.guard.config import GuardConfig

    _guard_http(mode)

    real_client_cls = sdk_client_mod.PublicApiClient
    real_mock_cls = mock_mod.MockPublicSdkClient
    state.real_client_cls = real_client_cls
    _record_mock_writes(real_mock_cls)

    def config_of(*args: Any, **kwargs: Any) -> Any:
        """The configuration a PublicApiClient(...) call passes, or the SDK's default."""
        default = public_api_sdk.PublicApiClientConfiguration.DEFAULT
        return kwargs.get("config", args[1] if len(args) > 1 else default)

    def new_mock(*args: Any, **kwargs: Any) -> Any:
        """The offline mock behind a PublicApiClient stand-in. It gets the bot's own
        configuration only: without a default account in it, account-scoped calls that pass
        no account_id raise ValueError, as the SDK's do."""
        cfg = config_of(*args, **kwargs)
        cfg.get_base_url()  # the SDK reads it while building the client: a bad config fails
        account = getattr(cfg, "default_account_number", None)
        mock = real_mock_cls(account_id=account, config=cfg) if account else real_mock_cls(
            config=cfg
        )
        state.mocks.append(mock)
        return mock

    def real_inner(*args: Any, **kwargs: Any) -> Any:
        """A real client (or the test seam's stand-in), restricted to reads and preflights."""
        if state.real_client_factory:
            real = _import(state.real_client_factory)(*args, **kwargs)
        elif args or kwargs:
            real = real_client_cls(*args, **kwargs)
        else:  # a subclass that never called super().__init__(...)
            secret = next((os.environ[n] for n in SECRET_VARS if os.environ.get(n)), None)
            if not secret:
                raise MigrationError("--live-preflight needs PUBLIC_API_SECRET_KEY.")
            real = real_client_cls(public_api_sdk.ApiKeyAuthConfig(api_secret_key=secret))
        _guard_transport_in_place(real)
        return real

    def inner_for(*args: Any, **kwargs: Any) -> Any:
        return new_mock(*args, **kwargs) if mode == "mock" else real_inner(*args, **kwargs)

    def auth_of(*args: Any, **kwargs: Any) -> Any:
        return kwargs.get("auth_config", args[0] if args else None)

    def identity(auth: Any, cfg: Any) -> tuple[Any, ...]:
        """A login, default account and base URL. A login without an API key (OAuth, say) is
        told apart by its auth object: every cache keyed on it keeps that object alive, so
        its id() is never reused by another login."""
        key = getattr(auth, "api_secret_key", None)
        login = ("key", key) if key else ("auth", id(auth))
        return (login, getattr(cfg, "default_account_number", None), getattr(cfg, "base_url", None))

    def shared_inner(*args: Any, **kwargs: Any) -> Any:
        """The wrapped client that the clients of a login, account and base URL share until
        one of them changes a setting of its own (see _own_inner), built once."""
        auth = auth_of(*args, **kwargs)
        key = identity(auth, config_of(*args, **kwargs))
        entry = state.clients.get(key)
        if entry is None:
            entry = state.clients[key] = (auth, inner_for(*args, **kwargs))
        return entry[1]

    def shared_state(proxy: Any, name: str) -> Any:
        """The dry-run order book of the proxy's login, default account and base URL (taken
        from its config when a guard first asks for it), or None for other bookkeeping.

        Every order is dry-run under verify, so this book stands in for the orders Public
        holds, which every client of the account sees: an order placed through one client
        can be read, replaced or cancelled through another. Everything else (the rate limit,
        say) stays per client object."""
        st = _pstate(proxy)
        if name != engine_mod._BOOK_ATTR or st.auth is None or _pre_init(st):
            return None
        key = identity(st.auth, getattr(_inner_of(proxy), "config", None))
        entry = state.books.get(key)
        if entry is None:
            entry = state.books[key] = (st.auth, {})
        return entry[1]

    def new_client(*args: Any, **kwargs: Any) -> Any:
        """Each PublicApiClient(...) call is its own client object, as in production: its
        settings, guard bookkeeping and the bot's attributes are its own. Clients of one
        login, account and base URL share the wrapped client until one changes a setting
        (see _own_inner), and the dry-run order book (see shared_state)."""
        return _new_proxy(
            public_client_cls,
            shared_inner(*args, **kwargs),
            detach=lambda: inner_for(*args, **kwargs),
            auth=auth_of(*args, **kwargs),
        )

    def subclass_built(proxy: Any, *args: Any, **kwargs: Any) -> None:
        _pstate(proxy).auth = auth_of(*args, **kwargs)

    public_client_cls = _guarded_class(
        real_client_cls,
        shared=new_client,
        inner_for_subclass=inner_for,
        forwarded=_REAL_INSTANCE_ATTRS,
        set_by_init=_REAL_INSTANCE_ATTRS,
        on_init=subclass_built,
        shared_state=shared_state,
    )

    def own_mock(*args: Any, **kwargs: Any) -> Any:
        mock = real_mock_cls(*args, **kwargs)
        state.mocks.append(mock)
        return mock

    def shared_mock(*args: Any, **kwargs: Any) -> Any:
        return _new_proxy(mock_client_cls, own_mock(*args, **kwargs))

    mock_client_cls = _guarded_class(
        real_mock_cls,
        shared=shared_mock,
        inner_for_subclass=own_mock,
        forwarded=_REAL_INSTANCE_ATTRS | _mock_fields(real_mock_cls),
        set_by_init=frozenset(f.name for f in dataclasses.fields(real_mock_cls)),
    )

    class AsyncPublicApiClient(RealAsyncClient):
        """AsyncPublicApiClient under verify: a type like the real one (isinstance,
        subclasses and ``X | Y`` work), but building one raises MigrationError."""

        def __new__(cls, *args: Any, **kwargs: Any) -> Any:
            raise MigrationError(
                "verify does not support AsyncPublicApiClient yet: ExecutionGuard is "
                "synchronous, so writes from an async client could not be guarded. Use "
                "PublicApiClient."
            )

    AsyncPublicApiClient.__module__ = RealAsyncClient.__module__

    orig_from_env = vars(GuardConfig)["from_env"].__func__

    def dry_run_from_env(cls: type[GuardConfig]) -> GuardConfig:
        cfg = orig_from_env(cls)
        if cfg.live is True:
            _violation(PUBLIC_LIVE_VIOLATION)
        return dataclasses.replace(cfg, live=False, zero_dte_cutoff_et=None)

    guard_cls = engine_mod.ExecutionGuard
    orig_guard_init = guard_cls.__init__

    def get_config(self: Any) -> Any:
        return self.__dict__.get("_pbm_verify_config")

    def set_config(self: Any, value: Any) -> None:
        if getattr(value, "live", False) is True:
            _violation(LIVE_TRUE_VIOLATION)
        if not getattr(value, "require_preflight", True):
            _violation(NO_PREFLIGHT_VIOLATION)
        self.__dict__["_pbm_verify_config"] = dataclasses.replace(
            value, live=False, zero_dte_cutoff_et=None, require_preflight=True
        )

    def guarded_init(self: Any, sdk_client: Any, *args: Any, **kwargs: Any) -> None:
        orig_guard_init(self, _wrap_sdk(sdk_client), *args, **kwargs)

    def easy_client(*args: Any, **kwargs: Any) -> SchwabCompatClient:
        cfg = kwargs.get("guard_config") or GuardConfig.from_env()
        account = (
            kwargs.get("account_id")
            or os.environ.get("PUBLIC_ACCOUNT_ID")
            or os.environ.get("PUBLIC_COM_ACCOUNT_ID")
        )
        sdk = kwargs.get("sdk_client")
        if sdk is None:
            secret: str = MOCK_SECRET
            if mode != "mock":
                secret = kwargs.get("public_api_secret_key") or next(
                    (os.environ[n] for n in SECRET_VARS if os.environ.get(n)), ""
                )
                if not secret:
                    raise MigrationError("--live-preflight needs PUBLIC_API_SECRET_KEY.")
            sdk = new_client(
                public_api_sdk.ApiKeyAuthConfig(api_secret_key=secret),
                config=public_api_sdk.PublicApiClientConfiguration(default_account_number=account),
            )
            if mode == "mock":
                account = account or _inner_of(sdk).account_id
        return SchwabCompatClient(
            sdk, default_account_id=account, guard_config=cfg, clock=kwargs.get("clock")
        )

    for module in (public_api_sdk, sdk_client_mod, compat_mod):
        setattr(module, "PublicApiClient", public_client_cls)
    for module in (public_api_sdk, async_client_mod):
        setattr(module, "AsyncPublicApiClient", AsyncPublicApiClient)
    GuardConfig.from_env = classmethod(dry_run_from_env)  # type: ignore[method-assign, assignment]
    setattr(guard_cls, "config", property(get_config, set_config))
    guard_cls.__init__ = guarded_init  # type: ignore[method-assign]
    for module in (public_bot_migrate, compat_pkg, compat_mod):
        for name in CLIENT_FACTORIES:
            if hasattr(module, name):
                setattr(module, name, easy_client)
    for module in (public_bot_migrate, compat_pkg, mock_mod):
        setattr(module, "MockPublicSdkClient", mock_client_cls)
    del guard_pkg  # imported so every module that re-exports ExecutionGuard is loaded first

    _install_schwab_guards(easy_client)
    return state


def _record_mock_writes(mock_cls: type) -> None:
    """Record each MockPublicSdkClient write when it happens, in any process or thread, so a
    write that reaches a mock directly (``proxy._inner``) still fails the run."""
    for name in dir(mock_cls):
        real = getattr(mock_cls, name, None)
        if not name.startswith(WRITE_PREFIXES) or not callable(real):
            continue
        if getattr(real, "_pbm_recorded", False):
            continue

        def make(method_name: str, method: Any) -> Any:
            def recorded(self: Any, *args: Any, **kwargs: Any) -> Any:
                record({"t": "write", "what": f"mock broker {method_name}()"})
                return method(self, *args, **kwargs)

            recorded._pbm_recorded = True  # type: ignore[attr-defined]
            recorded.__name__ = method_name
            return recorded

        setattr(mock_cls, name, make(name, real))


def _install_schwab_guards(easy_client: Any) -> None:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            import schwab
            import schwab.auth as real_auth
            import schwab.client
            import schwab.client.asynchronous
            import schwab.client.synchronous
    except ImportError:
        return
    fake_auth = ModuleType("schwab.auth")
    fake_auth.__doc__ = "Replaced by public-bot-migrate verify: logins return a dry-run Public client."
    for name in dir(real_auth):
        if not name.startswith("__"):
            setattr(fake_auth, name, getattr(real_auth, name))
    for name in CLIENT_FACTORIES:
        setattr(fake_auth, name, easy_client)
    sys.modules["schwab.auth"] = fake_auth
    schwab.auth = fake_auth

    real_client = schwab.client.synchronous.Client
    real_async = schwab.client.asynchronous.AsyncClient

    class Client(real_client):  # type: ignore[misc, valid-type]
        """schwab.client.Client under verify: builds the guarded Public compat client."""

        def __new__(cls, *args: Any, **kwargs: Any) -> Any:
            return easy_client()

    class AsyncClient(real_async):  # type: ignore[misc, valid-type]
        def __new__(cls, *args: Any, **kwargs: Any) -> Any:
            raise MigrationError(
                "verify does not support schwab.client.AsyncClient: its orders would bypass "
                "the guard. Migrate to public_bot_migrate (Path A) or publicdotcom-py (Path B)."
            )

    for module in (schwab.client, schwab.client.synchronous, fake_auth):
        setattr(module, "Client", Client)
    for module in (schwab.client, schwab.client.asynchronous, fake_auth):
        setattr(module, "AsyncClient", AsyncClient)


def summary() -> dict[str, Any]:
    """Counts for this process, reported by the verify child at the end of the script."""
    import threading

    from public_bot_migrate.guard.engine import _BOOK_LOCK_ATTR, _shared, shared_simulated_book

    state = _state
    if state is None:
        return {}
    simulated = 0
    seen: set[int] = set()
    for proxy in state.proxies:
        book = shared_simulated_book(proxy)
        if id(book) in seen:
            continue
        seen.add(id(book))
        # A bot thread may still be placing: count a copy taken under the book's own lock.
        with _shared(proxy, _BOOK_LOCK_ATTR, threading.Lock):
            orders = list(book.values())
        simulated += sum(1 for sim in orders if sim.translated is not None)
    return {
        "simulated_orders": simulated,
        "placed_orders": sum(len(getattr(m, "placed_orders", ())) for m in state.mocks),
    }
