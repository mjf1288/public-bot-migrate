"""The process `verify` runs a bot in: ``python -m public_bot_migrate.cli._verify_child SCRIPT``.

verify starts it with the run's own interpreter, whose startup hook has already installed
the guards (see ``_verify_guard``). This module runs the script like ``python SCRIPT`` would,
records the outcome, then exits normally, so that non-daemon threads are joined and atexit
handlers run while every guard is still in place. Anything they try to write is recorded
and fails the run.

Like ``python SCRIPT``, the script's folder (symlinks resolved) is ``sys.path[0]``, in
place of the current directory that ``-m`` put there, and a module of that folder is
imported in place of a module verify itself loaded first. Only this process records the
result: a process the script forks with ``os.fork`` and that runs to the end of the script
exits as it would under ``python SCRIPT``, without recording one.
"""

from __future__ import annotations

import importlib.machinery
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

    shadowing = _drop_modules_the_script_shadows(folder)
    if shadowing:
        _verify_guard.record({"t": "result", "error": shadowing, **_verify_guard.summary()})
        return 0
    sys.argv = [script]
    if add_folder:
        sys.path.insert(0, folder)
    error: str | None = None
    try:
        runpy.run_path(script, run_name="__main__")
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


def _drop_modules_the_script_shadows(folder: str) -> str | None:
    """Let the script import its own modules, as under ``python SCRIPT``.

    verify's startup hook loads modules (the SDK, requests, and what they import) before the
    script's folder is on ``sys.path``; under ``python SCRIPT`` a module of that folder with
    the same name would be imported instead. Each such module verify loaded is dropped from
    ``sys.modules`` (modules that already imported it keep it), so the script's import finds
    its own file. If one of them is a module the guards rely on (``GUARD_MODULES``), the
    script cannot run under verify: returns the reason.
    """
    at_startup = _verify_guard.loaded_at_startup()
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
        if name in _verify_guard.GUARD_MODULES:
            return (
                f"verify cannot run the script: {spec.origin} has the same name as the {name} "
                "module, which verify's guards rely on (under `python SCRIPT` it would also "
                f"replace {name} for the SDK and every other library). Rename it."
            )
        for key in [k for k in sys.modules if k == name or k.startswith(name + ".")]:
            del sys.modules[key]
    return None


if __name__ == "__main__":
    sys.exit(main(sys.argv))
