"""Custom exception hierarchy for public-bot-migrate."""

from __future__ import annotations


class MigrationError(Exception):
    """Base error for migration adapter, translation, and verification failures."""


class UnsupportedOrderError(MigrationError):
    """Raised when a Schwab order spec cannot be safely mapped to Public's API."""

    def __init__(self, message: str, hint: str | None = None) -> None:
        self.hint = hint
        full = f"{message} Hint: {hint}" if hint else message
        super().__init__(full)


class GuardRejectedError(MigrationError):
    """Raised when the deterministic execution guard blocks an order."""

    def __init__(self, reason: str, details: dict[str, object] | None = None) -> None:
        self.reason = reason
        self.details = details or {}
        super().__init__(f"Guard rejected order: {reason}")


class DryRunBlockedError(GuardRejectedError):
    """Raised when live placement is attempted while PUBLIC_LIVE is not enabled."""

    def __init__(self, preflight_summary: dict[str, object] | None = None) -> None:
        super().__init__(
            "Dry-run mode is active (set PUBLIC_LIVE=1 to submit live orders).",
            details={"preflight": preflight_summary or {}},
        )
