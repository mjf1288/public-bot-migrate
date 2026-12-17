"""HTTPX-compatible response wrapper returned by SchwabCompatClient."""

from __future__ import annotations

import http
import json
from collections.abc import Iterator, Mapping, MutableMapping
from typing import Any

try:  # schwab-py depends on httpx, so a migrated bot usually has it
    import httpx as _httpx
    from httpx import HTTPStatusError as _HTTPStatusError
except ImportError:  # pragma: no cover - exercised only without httpx installed
    _httpx = None  # type: ignore[assignment]

    class _HTTPStatusError(RuntimeError):  # type: ignore[no-redef]
        def __init__(self, message: str, *, request: Any = None, response: Any = None) -> None:
            super().__init__(message)
            self.request = request
            self.response = response


class CompatHTTPError(_HTTPStatusError, RuntimeError):
    """Raised by CompatResponse.raise_for_status() on non-2xx responses.

    It is an ``httpx.HTTPStatusError`` (when httpx is installed), so a schwab-py bot's
    ``except httpx.HTTPStatusError as e: e.response.status_code`` handler works unchanged.
    It is also a RuntimeError, as in earlier versions of the kit.
    """


class CaseInsensitiveHeaders(MutableMapping[str, str]):
    """Header mapping whose keys ignore case, like ``httpx.Headers``.

    Used when httpx is not installed, so ``r.headers["location"]`` finds "Location".
    """

    def __init__(self, data: Mapping[str, str] | None = None) -> None:
        self._items: dict[str, tuple[str, str]] = {}
        for key, value in (data or {}).items():
            self[key] = value

    def __getitem__(self, key: str) -> str:
        return self._items[key.lower()][1]

    def __setitem__(self, key: str, value: str) -> None:
        self._items[key.lower()] = (key, value)

    def __delitem__(self, key: str) -> None:
        del self._items[key.lower()]

    def __iter__(self) -> Iterator[str]:
        return (key for key, _ in self._items.values())

    def __len__(self) -> int:
        return len(self._items)

    def __repr__(self) -> str:
        return f"{type(self).__name__}({dict(self.items())!r})"


def _make_headers(headers: Mapping[str, str] | None) -> MutableMapping[str, str]:
    if _httpx is not None:
        return _httpx.Headers(dict(headers or {}))
    return CaseInsensitiveHeaders(headers)


_DEFAULT_URL = "https://api.public.com/"


class CompatResponse:
    """Minimal httpx.Response-compatible wrapper so existing schwab-py checks work unchanged.

    Headers ignore case (``r.headers["location"]`` works), and the status helpers
    (is_success, is_error, is_client_error, is_server_error, reason_phrase) behave as they do
    on ``httpx.Response``. The body is kept parsed: ``text`` is its JSON encoding ("" when
    empty) and ``content`` is ``text`` in UTF-8. As on httpx, ``json()`` raises
    ``json.JSONDecodeError`` (a ValueError) for an empty body and passes keyword arguments
    such as ``parse_float=Decimal`` to ``json.loads``.
    """

    def __init__(
        self,
        status_code: int = 200,
        data: Any = None,
        *,
        headers: Mapping[str, str] | None = None,
        url: str | None = None,
    ) -> None:
        self.status_code = status_code
        self._data = data
        self.headers: MutableMapping[str, str] = _make_headers(headers)
        self.url = url or self.headers.get("Location") or _DEFAULT_URL

    @property
    def is_success(self) -> bool:
        return 200 <= self.status_code < 300

    @property
    def is_error(self) -> bool:
        return 400 <= self.status_code <= 599

    @property
    def is_client_error(self) -> bool:
        return 400 <= self.status_code <= 499

    @property
    def is_server_error(self) -> bool:
        return 500 <= self.status_code <= 599

    @property
    def reason_phrase(self) -> str:
        try:
            return http.HTTPStatus(self.status_code).phrase
        except ValueError:
            return ""

    @property
    def text(self) -> str:
        if self._data is None:
            return ""
        if isinstance(self._data, str):
            return self._data
        return json.dumps(self._data)

    @property
    def content(self) -> bytes:
        return self.text.encode("utf-8")

    def json(self, **kwargs: Any) -> Any:
        """The parsed body. Keyword arguments go to ``json.loads`` on the body text.

        An empty body (the 201 from place_order or replace_order) raises
        ``json.JSONDecodeError``, a ValueError, as ``httpx.Response.json()`` does.
        """
        if self._data is None:
            raise json.JSONDecodeError(
                "Expecting value: the response body is empty (e.g., 201 Created from place_order)",
                "",
                0,
            )
        if kwargs or isinstance(self._data, str):
            return json.loads(self.text, **kwargs)
        return self._data

    def raise_for_status(self) -> CompatResponse:
        if self.is_success:
            return self
        message = f"HTTP {self.status_code}: {self.text}"
        if _httpx is None:
            raise CompatHTTPError(message, request=None, response=self)
        request = _httpx.Request("GET", self.url)
        headers = _httpx.Headers({"Content-Type": "application/json"})
        headers.update(self.headers)
        response = _httpx.Response(
            self.status_code,
            request=request,
            content=self.content,
            headers=headers,
        )
        raise CompatHTTPError(message, request=request, response=response)
