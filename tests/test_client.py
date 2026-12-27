"""Unit tests for VintedClient pacing, Retry-After, 429 backoff, and session recovery."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from vinted_sniper.scraper import client as client_mod
from vinted_sniper.scraper.client import VintedClient


@dataclass
class _FakeResponse:
    status_code: int
    text: str = ""
    headers: dict[str, str] = field(default_factory=dict)


class _FakeSession:
    def __init__(self, responses: list[_FakeResponse | Exception]) -> None:
        self._responses = responses
        self.calls: list[tuple[str, dict[str, Any] | None]] = []
        self.closed = False

    async def get(
        self, url: str, params: dict[str, Any] | None = None, timeout: float = 20.0
    ) -> _FakeResponse:
        self.calls.append((url, params))
        if not self._responses:
            return _FakeResponse(status_code=200, text="<html></html>")
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def close(self) -> None:
        self.closed = True


async def test_client_handles_401_session_refresh_and_retries_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions: list[_FakeSession] = []
    responses = [
        _FakeResponse(200, "home"),  # initial session init
        _FakeResponse(401, "expired"),  # first catalog call
        _FakeResponse(200, "home2"),  # forced session refresh
        _FakeResponse(200, "<html>ok</html>"),  # retry succeeds
    ]

    def _make_session(**_kwargs: Any) -> _FakeSession:
        sess = _FakeSession(responses)
        sessions.append(sess)
        return sess

    monkeypatch.setattr(client_mod, "AsyncSession", _make_session)

    client = VintedClient(min_request_gap_s=0.0, rate_limit_backoff_s=1.0)
    html = await client._get_html("https://www.vinted.pt/catalog")
    await client.close()

    assert html == "<html>ok</html>"
    assert len(sessions) == 2
    assert sessions[0].closed is True
    assert sessions[1].closed is True


async def test_client_429_respects_retry_after_and_escalates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = [
        _FakeResponse(200, "home"),
        _FakeResponse(429, "slow down", headers={"Retry-After": "12"}),
        _FakeResponse(429, "slow down again"),
    ]
    monkeypatch.setattr(client_mod, "AsyncSession", lambda **_kw: _FakeSession(responses))

    client = VintedClient(min_request_gap_s=0.0, rate_limit_backoff_s=5.0)
    assert await client._get_html("https://www.vinted.pt/catalog") is None
    assert client.rate_limit_hits == 1
    assert client._consecutive_429 == 1

    # Reset cooldown to test second consecutive 429 escalating backoff without sleeping
    client._cooldown_until = 0.0
    assert await client._get_html("https://www.vinted.pt/catalog") is None
    assert client.rate_limit_hits == 2
    assert client._consecutive_429 == 2
    await client.close()


async def test_client_resets_session_after_repeated_transport_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[_FakeSession] = []
    responses: list[_FakeResponse | Exception] = [
        _FakeResponse(200, "home"),
        RuntimeError("tls reset"),
        RuntimeError("tls reset 2"),
    ]

    def _make_session(**_kwargs: Any) -> _FakeSession:
        sess = _FakeSession(responses)
        created.append(sess)
        return sess

    monkeypatch.setattr(client_mod, "AsyncSession", _make_session)

    client = VintedClient(min_request_gap_s=0.0)
    assert await client._get_html("https://www.vinted.pt/catalog") is None
    assert created[0].closed is False
    assert await client._get_html("https://www.vinted.pt/catalog") is None
    assert created[0].closed is True
    assert client._session is None


async def test_client_search_catalog_passes_price_from_and_omits_empty_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_params: list[dict[str, Any] | None] = []

    class _CapturingClient(VintedClient):
        async def _get_html(self, url: str, params: dict[str, Any] | None = None) -> str | None:
            captured_params.append(params)
            return None

    client = _CapturingClient(min_request_gap_s=0.0)
    await client.search_catalog(search_query="", catalog_id=3580, price_from=70.0, price_to=500.0)
    assert captured_params == [
        {"order": "newest_first", "catalog[]": 3580, "price_from": "70", "price_to": "500"}
    ]


async def test_client_refuses_non_vinted_url_and_ignores_nan_retry_after() -> None:
    client = VintedClient(min_request_gap_s=0.0, rate_limit_backoff_s=5.0)
    assert await client.fetch_item_detail("1", "https://evil.example.com/items/1") is None
    wait_s = client._record_rate_limit("https://www.vinted.pt/catalog", {"Retry-After": "nan"})
    assert 5.0 <= wait_s <= 15.0
