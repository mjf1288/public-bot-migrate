"""HTTPX-compatible response wrapper returned by SchwabCompatClient."""

from __future__ import annotations

import json
from typing import Any


class CompatHTTPError(RuntimeError):
    """Raised by CompatResponse.raise_for_status() on non-2xx responses."""


class CompatResponse:
    """Minimal httpx.Response-compatible wrapper so existing schwab-py checks work unchanged."""

    def __init__(
        self,
        status_code: int = 200,
        data: Any = None,
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self._data = data
        self.headers: dict[str, str] = dict(headers or {})

    @property
    def is_success(self) -> bool:
        return 200 <= self.status_code < 300

    @property
    def text(self) -> str:
        if self._data is None:
            return ""
        if isinstance(self._data, str):
            return self._data
        return json.dumps(self._data)

    def json(self) -> Any:
        if self._data is None:
            raise ValueError("Response body is empty (e.g., 201 Created from place_order).")
        return self._data

    def raise_for_status(self) -> CompatResponse:
        if not self.is_success:
            raise CompatHTTPError(f"HTTP {self.status_code}: {self.text}")
        return self
