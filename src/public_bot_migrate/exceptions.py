"""Custom exception hierarchy for public-bot-migrate.

The errors the guard raises can be pickled, so they survive a ProcessPoolExecutor or
multiprocessing worker. A cause that cannot be pickled travels as its repr().
"""

from __future__ import annotations

import pickle
from typing import Any


def _portable_cause(cause: BaseException | str | None) -> BaseException | str | None:
    """The cause itself when it survives a pickle round trip, else its repr()."""
    if cause is None or isinstance(cause, str):
        return cause
    try:
        pickle.loads(pickle.dumps(cause))  # our own bytes, produced on the line itself
    except Exception:  # noqa: BLE001 - anything that cannot cross a process boundary
        return repr(cause)
    return cause


def _describe(cause: BaseException | str | None) -> str:
    if cause is None:
        return ""
    if isinstance(cause, str):
        return cause
    return f"{type(cause).__name__}: {cause}"


class MigrationError(Exception):
    """Base error for migration adapter, translation, and verification failures."""


class UnsupportedOrderError(MigrationError):
    """Raised when a Schwab order spec cannot be safely mapped to Public's API."""

    def __init__(self, message: str, hint: str | None = None) -> None:
        self.hint = hint
        full = f"{message} Hint: {hint}" if hint else message
        super().__init__(full)


class GuardRejectedError(MigrationError):
    """Raised when the deterministic execution guard blocks an order. Nothing was sent."""

    def __init__(self, reason: str, details: dict[str, object] | None = None) -> None:
        self.reason = reason
        self.details = details or {}
        super().__init__(f"Guard rejected order: {reason}")

    def __reduce__(self) -> tuple[Any, ...]:
        return (type(self), (self.reason, self.details))


class GuardRateLimitError(GuardRejectedError):
    """The guard's own orders-per-minute limit was reached. Nothing was sent.

    The limit also covers closing orders, because it stops runaway loops. A bot that must get
    out waits ``retry_after_s`` seconds and submits again.
    """

    def __init__(
        self, reason: str, details: dict[str, object] | None = None, *, retry_after_s: float = 60.0
    ) -> None:
        super().__init__(reason, details)
        self.retry_after_s = retry_after_s

    def __reduce__(self) -> tuple[Any, ...]:
        return (_rate_limit_error, (self.reason, self.details, self.retry_after_s))


def _rate_limit_error(
    reason: str, details: dict[str, object], retry_after_s: float
) -> GuardRateLimitError:
    return GuardRateLimitError(reason, details, retry_after_s=retry_after_s)


class ReplaceIncompleteError(MigrationError):
    """A replace stopped after the cancel (or atomic cancel-and-replace) of the original
    order was sent to the broker.

    Unlike GuardRejectedError (which always means nothing was sent), the broker has
    received a cancel. The replacement was not placed, failed, or may or may not have
    reached the broker. ``reason`` says what is known. The bot must read the original
    (and, when ``replacement_order_id`` is set, the replacement) before acting.

    What to do next depends on the original. If it is cancelled (a cancel-then-place),
    submitting the same replacement again under the same order_id is safe. If it is still
    NEW, never submit the replacement as a new order, because both could fill: replace the
    original again with a fresh order_id.
    """

    def __init__(
        self,
        original_order_id: str,
        reason: str,
        cause: BaseException | str | None = None,
        *,
        replacement_order_id: str | None = None,
    ) -> None:
        self.original_order_id = original_order_id
        self.reason = reason
        self.cause = cause
        # The order_id to look the replacement up under. None when it was never sent.
        self.replacement_order_id = replacement_order_id
        super().__init__(
            f"Replace of order {original_order_id} did not finish after a request was sent to "
            f"the broker: {reason}"
        )

    def __reduce__(self) -> tuple[Any, ...]:
        return (
            type(self),
            (self.original_order_id, self.reason, _portable_cause(self.cause)),
            {"replacement_order_id": self.replacement_order_id},
        )


class PlacementUncertainError(MigrationError):
    """A live placement failed and the guard could not tell whether Public received it.

    The guard looked for the order under ``order_id`` and could not confirm it. This
    happens in two ways, told apart by ``resent``:

    * The first attempt failed ambiguously (a timeout, a connection error, a 5xx, 408 or
      429), the guard did not find the order under that id (Public answered 404, or looking
      for it failed; the message says which), and it re-sent the order once under the same
      order_id; that failed too. ``resent`` is True and ``cause`` is the re-send's error (the
      first error is named in the message).
    * Public refused the order with a 4xx, but looking for it afterwards failed, so the
      guard cannot rule out that an earlier attempt (before the SDK's retries) was accepted.
      Nothing was re-sent. ``resent`` is False and ``cause`` (also ``__cause__``) is the
      APIError Public answered with.

    This is not an APIError, even in the second case. Read the order before acting.
    Re-sending a request with this order_id is safe: Public treats a reused order_id as the
    same order, so it cannot create a second order.
    """

    def __init__(
        self,
        order_id: str,
        cause: BaseException | str | None = None,
        detail: str | None = None,
        resent: bool = False,
    ) -> None:
        self.order_id = order_id
        self.cause = cause
        self.detail = detail
        # Whether the guard re-sent the order once under the same order_id before giving up.
        self.resent = resent
        what = _describe(cause)
        resend = (
            "The guard re-sent it once under the same order_id, and that failed as well. "
            if resent
            else "The guard did not re-send it. "
        )
        super().__init__(
            f"Placing order {order_id} failed{f' ({what})' if what else ''} and the guard could "
            f"not confirm whether Public received it. {f'{detail} ' if detail else ''}{resend}"
            f"Read order {order_id} before acting. Re-sending the same request with order_id "
            f"{order_id} is safe: Public treats a reused order_id as the same order, so it "
            "cannot create a second order."
        )

    def __reduce__(self) -> tuple[Any, ...]:
        return (
            type(self),
            (self.order_id, _portable_cause(self.cause), self.detail, self.resent),
        )


class DryRunBlockedError(GuardRejectedError):
    """Raised when live placement is attempted while PUBLIC_LIVE is not enabled."""

    def __init__(self, preflight_summary: dict[str, object] | None = None) -> None:
        super().__init__(
            "Dry-run mode is active (set PUBLIC_LIVE=1 to submit live orders).",
            details={"preflight": preflight_summary or {}},
        )

    def __reduce__(self) -> tuple[Any, ...]:
        preflight = self.details.get("preflight")
        return (type(self), (preflight if isinstance(preflight, dict) else None,))
