# `public-bot-migrate verify`

`verify` runs a migrated bot with every broker write blocked and tells you whether the bot tried one. Run it before you set `PUBLIC_LIVE=1`:

```bash
public-bot-migrate verify bot.py                   # offline, against the built-in mock SDK (no API key)
public-bot-migrate verify --live-preflight bot.py  # real reads and preflights at Public, writes still blocked
```

A pass prints `[PASS] ... broker_writes=0` and exits 0. A clean run that built no order prints `[NO ORDERS]` and exits 3, because it proved nothing about the bot's orders: the market was closed, the strategy was paused, or an exception was swallowed. Anything else prints `[FAIL]` with the reason and exits 1.

`verify` is a safety net for a bot under migration, written by a normal developer. It is not a sandbox for hostile code (see [What verify does not see](#what-verify-does-not-see)). It needs macOS or Linux; elsewhere it raises `MigrationError`, and `scan` and `run` still work.

## How a run works

- Each run gets its own throwaway Python environment (a venv layered over the one you run `verify` from). Its interpreter installs the guards at startup, before any bot code, whatever flags it is started with (`-I`, `-E` and `-s` included). It is `sys.executable` and the `python` first on `PATH` for every process of the run, so threads, `atexit` handlers, `multiprocessing` workers (fork, spawn, forkserver) and subprocesses are all guarded.
- Any other Python the bot starts gets the guards from a startup hook in its environment. A Python that can import the broker SDK but not this kit does not start. A Python that has neither runs with those imports blocked.
- Verify refuses to start a Python process it can see would run unguarded: another interpreter with `-S`, `-I`, `-E` or a stripped environment, started directly or through `env`, `nice`, `caffeinate`, `time`, `timeout`, `stdbuf`, `sudo` and similar wrappers, a shell command or a `#!` line. A refused launch fails the run. `sys.executable` with `-S` is refused too, because `-S` skips every startup hook.
- The bot sees `sys.path` as under `python bot.py`: its own folder first, and not the folder you ran `verify` from. A module in the bot's folder named like one verify loaded first (for example a credentials file called `secrets.py`) is the one the bot imports, as under plain Python. If it has the name of a module the guards rely on (`requests.py`, `http/`, `json.py`, `socket.py` ...), verify stops before running the bot and asks you to rename it.
- Verify waits for every process the run started before it decides. It stops whatever is left when the run times out, when you press Ctrl-C, on SIGTERM or SIGHUP, and, through a small watchdog process, when `verify` itself is killed (`kill -9`, an IDE stop button, a CI cancel). Then it deletes the run's environment; a Python process still starting from it exits at once.

## What fails the run

- Any attempted broker write (place, cancel, replace, or a raw POST/PUT/DELETE to Public), from any process of the run.
- `live=True` hard-coded in a `GuardConfig` (passed to `ExecutionGuard` or assigned to `guard.config` later), or `PUBLIC_LIVE=1` set by the script. The run starts with `PUBLIC_LIVE` unset, so a default such as `os.environ.setdefault("PUBLIC_LIVE", "1")` is caught too, and so is setting it before starting a subprocess or worker. Every guard still runs dry-run.
- `require_preflight=False` in a `GuardConfig`: verify requires a preflight before every placement. The guard still preflights during the run.
- A crash of the script's own process, an `os._exit`, or an `os.exec*` that replaces it (verify needs the script to return; re-exec only when not under verify, or run the work in a subprocess). A daemonizing `if os.fork() > 0: os._exit(0)` fails for the same reason. A process the script forks with raw `os.fork` exits as it would under `python bot.py`: its crash does not fail the run, but its writes and violations do, and it cannot hide a crash of the script.
- A timeout (`--timeout`, default 300 s). A bot that loops forever needs a way to stop for the check, for example a one-shot or max-iterations switch read from an environment variable.
- A background process still running at the timeout, or a refused launch.
- `AsyncPublicApiClient` or schwab-py's `AsyncClient` being built: verify does not support async clients yet. `isinstance` checks, subclass definitions and type annotations that name them still work.

Verify runs every guard without the 0DTE entry cutoff, so a pass after 15:45 ET says nothing about whether the cutoff would block the order live. Test time-of-day rules with a fixed `clock=` in a unit test.

## Clients and the offline mock

Every Public client the bot gets, however it gets it (`PublicApiClient` and subclasses of it, `MockPublicSdkClient`, `easy_client`, leftover `schwab.auth` / `schwab.client.Client`), blocks and records writes. Below the client, the SDK's HTTP layer, `requests`, `urllib3`, `http.client`/`urllib` and `httpx` refuse writes to Public; in a mock run they refuse any request to Public.

In a mock run (the default):

- The bot never sees your API key: verify replaces it with a dummy value.
- Each `PublicApiClient(...)` or `easy_client()` call returns its own client object, as in production, with its own settings (`config`, `api_endpoint`, `api_client`), guard bookkeeping (dry-run order book, rate limit, replace registry) and the attributes the bot sets. As in a real dry run, a dry-run order is visible only through guards built on the client object it was placed through: reuse one client to place and poll.
- There is no made-up account. An account-scoped call without `account_id` uses `config.default_account_number`, or raises `ValueError('No account ID provided')`, as the SDK does. Give a native bot an account in its `PublicApiClientConfiguration`, or look one up with `get_accounts()` (see `examples/*/after_native.py`). `easy_client()` still reads `PUBLIC_ACCOUNT_ID`.
- The mock's date is today's date in New York. It lists expirations for today (on any day, so a 0DTE bot can be verified on a weekend), every weekday of the next 14 days, then every Friday out to 90 days. Its responses are the SDK's own model objects with every field set, and its methods take the SDK's parameter names.
- `client.api_client` reads like the SDK's (`timeout`, `base_url`, an editable `session.headers`), but any actual request through it raises `VerifyMockMissing`. So does a read the mock cannot serve; the error names it. Use `--live-preflight` for those.
- The mock account holds $300,000 in cash and 200 shares of SPY. `get_bars` returns a made-up price history that ends at the mock quote.
- `preflights=` counts preflights the mock answered. In `--live-preflight` it counts each preflight request sent to Public, however it was sent (client method, `strategy_preflight`, raw `api_client.post`), including ones Public answered with an error.

In `--live-preflight`, reads and preflights go to Public with your key; every write is still blocked and fails the run.

## What verify does not see

- Code that skips the kit, the SDK and the HTTP libraries above: raw sockets, `ctypes`, another HTTP client, or a program such as `curl`.
- A shell script file that starts Python with a stripped environment.
- A Python without this kit that itself starts another Python with a stripped environment.
- A separate worker script started as `sys.executable worker.py` still sees verify's copies of modules its folder shadows.
- Deliberate tampering with the guards (editing `sys.meta_path`, reloading `http.client`, removing hooks).
