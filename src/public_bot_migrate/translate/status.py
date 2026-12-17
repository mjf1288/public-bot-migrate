"""Bidirectional order status mapping between schwab-py and Public.com."""

from __future__ import annotations

from typing import Any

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
    OrderStatus.UNKNOWN.value: "UNKNOWN",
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
    """Convert a Schwab status string/enum to a Public OrderStatus, or None if unmapped.

    For filtering orders, use public_statuses_for_schwab instead: it returns exactly the
    Public statuses that read back as the given Schwab status.
    """
    key = status.value if hasattr(status, "value") else str(status).upper()
    return SCHWAB_TO_PUBLIC_STATUS.get(key)


def public_statuses_for_schwab(status: Any) -> list[OrderStatus]:
    """Every Public status that reads back (via public_status_to_schwab) as ``status``.

    WORKING gives [NEW, PARTIALLY_FILLED]; PENDING_CANCEL gives [QUEUED_CANCELLED,
    PENDING_CANCEL]. A Schwab status that Public never reports (AWAITING_*, QUEUED,
    ACCEPTED, PENDING_RECALL, ...) gives [], so a filter on it matches nothing.
    """
    key = str(getattr(status, "value", status)).upper()
    return [OrderStatus(pub) for pub, schwab in PUBLIC_TO_SCHWAB_STATUS.items() if schwab == key]
