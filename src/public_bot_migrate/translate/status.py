"""Bidirectional order status mapping between schwab-py and Public.com."""

from __future__ import annotations

from public_api_sdk import OrderStatus

PUBLIC_TO_SCHWAB_STATUS: dict[str, str] = {
    OrderStatus.NEW.value: "WORKING",
    OrderStatus.PARTIALLY_FILLED.value: "WORKING",
    OrderStatus.FILLED.value: "FILLED",
    OrderStatus.CANCELLED.value: "CANCELED",
    OrderStatus.QUEUED_CANCELLED.value: "PENDING_CANCEL",
    OrderStatus.PENDING_CANCEL.value: "PENDING_CANCEL",
    OrderStatus.PENDING_REPLACE.value: "PENDING_REPLACE",
    OrderStatus.REPLACED.value: "REPLACED",
    OrderStatus.REJECTED.value: "REJECTED",
    OrderStatus.EXPIRED.value: "EXPIRED",
    OrderStatus.UNKNOWN.value: "WORKING",
}

SCHWAB_TO_PUBLIC_STATUS: dict[str, OrderStatus] = {
    "WORKING": OrderStatus.NEW,
    "QUEUED": OrderStatus.NEW,
    "ACCEPTED": OrderStatus.NEW,
    "AWAITING_PARENT_ORDER": OrderStatus.NEW,
    "AWAITING_CONDITION": OrderStatus.NEW,
    "FILLED": OrderStatus.FILLED,
    "CANCELED": OrderStatus.CANCELLED,
    "CANCELLED": OrderStatus.CANCELLED,
    "PENDING_CANCEL": OrderStatus.PENDING_CANCEL,
    "PENDING_REPLACE": OrderStatus.PENDING_REPLACE,
    "REPLACED": OrderStatus.REPLACED,
    "REJECTED": OrderStatus.REJECTED,
    "EXPIRED": OrderStatus.EXPIRED,
}


def public_status_to_schwab(status: OrderStatus | str) -> str:
    """Convert a Public OrderStatus (or raw string) to Schwab's status vocabulary."""
    key = status.value if isinstance(status, OrderStatus) else str(status).upper()
    return PUBLIC_TO_SCHWAB_STATUS.get(key, key)


def schwab_status_to_public(status: str) -> OrderStatus | None:
    """Convert a Schwab status string/enum to a Public OrderStatus, or None if unmapped."""
    key = status.value if hasattr(status, "value") else str(status).upper()
    return SCHWAB_TO_PUBLIC_STATUS.get(key)
