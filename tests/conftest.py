"""Settings shared by every test."""

import os

import pytest


@pytest.fixture(autouse=True)
def _no_public_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run each test without the PUBLIC_* environment variables of the person running it.

    The kit reads its settings from PUBLIC_* variables (GuardConfig.from_env, the shim's key
    and account lookups), and verify passes this process's environment on to the bot it runs.
    Left in place, a developer's own PUBLIC_SYMBOL_ALLOWLIST or PUBLIC_MAX_CONTRACTS would
    change test results, and PUBLIC_AUDIT_LOG would receive the tests' dry-run records. A test
    that needs one of these variables sets it with monkeypatch.setenv; monkeypatch puts the
    removed ones back after the test.
    """
    for name in list(os.environ):
        if name.startswith("PUBLIC_"):
            monkeypatch.delenv(name)
