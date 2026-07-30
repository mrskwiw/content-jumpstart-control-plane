"""Shared test doubles for provider tests — a fake ``requests`` session.

No network. Providers accept an injected ``session``; :class:`FakeSession`
replays queued responses (or raises a queued exception to simulate a transport
error) and records every call so tests can assert method/URL/body.
"""

from __future__ import annotations

from typing import Any


class FakeResponse:
    """Minimal stand-in for ``requests.Response``."""

    def __init__(self, status_code: int = 200, json_data: Any = None, text: str = "") -> None:
        self.status_code = status_code
        self._json = json_data
        self.text = text
        self.content = b"{}" if json_data is not None else b""

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 300

    def json(self) -> Any:
        return self._json


class FakeSession:
    """Replays queued responses. A single queued item repeats (for poll loops)."""

    def __init__(self, responses: list[Any]) -> None:
        self.headers: dict[str, str] = {}
        self._responses = list(responses)
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def request(
        self, method: str, url: str, timeout: float | None = None, **kwargs: Any
    ) -> FakeResponse:
        self.calls.append((method, url, kwargs))
        item = self._responses[0] if len(self._responses) == 1 else self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        assert isinstance(item, FakeResponse)
        return item
