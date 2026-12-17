"""The process `verify` runs a bot in: ``python -m public_bot_migrate.cli._verify_child SCRIPT``.

verify starts it with the run's own interpreter, whose startup hook has already installed
the guards (see ``_verify_guard``). This module runs the script like ``python SCRIPT`` would,
records the outcome, then exits normally, so that non-daemon threads are joined and atexit
handlers run while every guard is still in place. Anything they try to write is recorded
and fails the run.

Like ``python SCRIPT``, the script's folder (symlinks resolved) is ``sys.path[0]``, in
place of the current directory that ``-m`` put there, ``__file__`` is absolute (so is
``sys.argv[0]``, which runpy sets to the same path), and a module of that folder is imported
in place of a module verify itself loaded first (``_verify_guard.drop_modules_shadowed_by``).
Only this process records the result: a process the script forks with ``os.fork`` and that
runs to the end of the script exits as it would under ``python SCRIPT``, without recording
one.
"""

from __future__ import annotations

import os
import runpy
import sys
import traceback

from public_bot_migrate.cli import _verify_guard


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: python -m public_bot_migrate.cli._verify_child SCRIPT", file=sys.stderr)
        return 2
    script = argv[1]
    if _verify_guard.current() is None:
        # Not started by verify (or its startup hook did not run): never run the script
        # unguarded.
        print(
            "public-bot-migrate verify: the verify guards are not installed in this process; "
            "run `public-bot-migrate verify SCRIPT` instead.",
            file=sys.stderr,
        )
        return 97
    main_pid = os.getpid()
    folder = os.path.dirname(os.path.realpath(script))
    add_folder = not getattr(sys.flags, "safe_path", False)  # `python -P SCRIPT` adds none
    if add_folder and sys.path and sys.path[0] == os.getcwd():
        del sys.path[0]  # the current directory, which -m put there; the folder replaces it
    import pkgutil  # noqa: F401 - runpy.run_path imports it: load it from the standard library

    # Under `python -P SCRIPT` the folder is not searched, so it shadows nothing.
    shadowing = _verify_guard.drop_modules_shadowed_by(folder) if add_folder else None
    if shadowing:
        _verify_guard.record({"t": "result", "error": shadowing, **_verify_guard.summary()})
        return 0
    # `python SCRIPT` makes __file__ absolute (the current directory joined to the path, not
    # normalized). runpy sets sys.argv[0] to the same path while the script runs.
    path = os.path.join(os.getcwd(), script)
    sys.argv = [path]
    if add_folder:
        sys.path.insert(0, folder)
    error: str | None = None
    try:
        runpy.run_path(path, run_name="__main__")
    except SystemExit as exc:
        if os.getpid() != main_pid:
            raise  # a process the script forked exits as it would under `python SCRIPT`
        if exc.code not in (None, 0):
            error = f"Script exited with status {exc.code!r}."
    except BaseException as exc:  # noqa: BLE001 - KeyboardInterrupt included: any failure fails verify
        if os.getpid() != main_pid:
            raise
        traceback.print_exc()
        error = f"{type(exc).__name__}: {exc}"
    if os.getpid() != main_pid:
        return 0  # a forked process that reached the end of the script: not the script's result
    _verify_guard.record({"t": "result", "error": error, **_verify_guard.summary()})
    for stream in (sys.stdout, sys.stderr):
        # Like CPython's own shutdown: a stream the script closed or replaced is skipped.
        if stream is not None and not getattr(stream, "closed", False):
            try:
                stream.flush()
            except (OSError, ValueError):
                pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
