"""Async HTTP client for Vinted.pt using curl_cffi."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import random
import time
from typing import Any
from urllib.parse import urlparse

from curl_cffi.requests import AsyncSession

from vinted_sniper.core.models import Listing, ListingDetail
from vinted_sniper.scraper.parser import BASE_URL, parse_catalog_html, parse_item_detail_html

logger = logging.getLogger(__name__)

CATALOG_URL = f"{BASE_URL}/catalog"
MAX_RATE_LIMIT_BACKOFF_S = 600.0


def _is_vinted_pt_url(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return parsed.scheme in ("http", "https") and (host == "vinted.pt" or host.endswith(".vinted.pt"))


def _parse_retry_after(headers: Any) -> float | None:
    """Parse an integer/float Retry-After HTTP header if present."""
    if headers is None:
        return None
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if not raw:
        return None
    try:
        val = float(str(raw).strip())
        return val if (math.isfinite(val) and val > 0) else None
    except ValueError:
        return None


class VintedClient:
    """Async Vinted.pt HTTP client with request pacing, Retry-After, and 429 backoff."""

    def __init__(
        self,
        *,
        impersonate: str = "chrome120",
        min_request_gap_s: float = 2.0,
        rate_limit_backoff_s: float = 60.0,
        timeout_s: float = 20.0,
        max_in_flight: int = 2,
    ) -> None:
        self._impersonate = impersonate
        self._min_request_gap_s = min_request_gap_s
        self._rate_limit_backoff_s = rate_limit_backoff_s
        self._timeout_s = timeout_s
        self._session: AsyncSession | None = None
        self._retired_sessions: list[AsyncSession] = []
        self._in_flight_count: int = 0
        self._pace_lock = asyncio.Lock()
        self._session_lock = asyncio.Lock()
        self._in_flight_sem = asyncio.Semaphore(max(1, max_in_flight))
        self._last_request_ts: float = 0.0
        self._cooldown_until: float = 0.0
        self._consecutive_429: int = 0
        self._consecutive_transport_errors: int = 0
        self.requests_total: int = 0
        self.rate_limit_hits: int = 0
        self.last_http_error: str | None = None

    async def __aenter__(self) -> VintedClient:
        await self.ensure_session()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    async def close(self) -> None:
        async with self._session_lock:
            sessions_to_close: list[AsyncSession] = list(self._retired_sessions)
            self._retired_sessions.clear()
            if self._session is not None:
                sessions_to_close.append(self._session)
                self._session = None
        for sess in sessions_to_close:
            await self._close_session_instance(sess)

    async def _close_session_instance(self, sess: AsyncSession) -> None:
        try:
            await sess.close()
        except Exception:  # noqa: BLE001
            logger.debug("Ignoring error while closing Vinted session.", exc_info=True)

    async def _retire_current_session(self) -> None:
        """Detach the current session and close it immediately if no requests are in flight."""
        to_close: list[AsyncSession] = []
        async with self._session_lock:
            if self._session is not None:
                self._retired_sessions.append(self._session)
                self._session = None
            if self._in_flight_count == 0 and self._retired_sessions:
                to_close = list(self._retired_sessions)
                self._retired_sessions.clear()
        for sess in to_close:
            await self._close_session_instance(sess)

    async def _drain_retired_if_idle(self) -> None:
        to_close: list[AsyncSession] = []
        async with self._session_lock:
            if self._in_flight_count == 0 and self._retired_sessions:
                to_close = list(self._retired_sessions)
                self._retired_sessions.clear()
        for sess in to_close:
            await self._close_session_instance(sess)

    def _record_rate_limit(self, url: str, headers: Any = None) -> float:
        """Compute and apply Retry-After or escalating exponential backoff for HTTP 429."""
        self.rate_limit_hits += 1
        self._consecutive_429 += 1
        retry_after = _parse_retry_after(headers)
        if retry_after is not None:
            wait_s = min(retry_after, MAX_RATE_LIMIT_BACKOFF_S)
        else:
            base = self._rate_limit_backoff_s * (2 ** min(self._consecutive_429 - 1, 4))
            jitter = random.uniform(0.0, min(10.0, base * 0.1))
            wait_s = min(base + jitter, MAX_RATE_LIMIT_BACKOFF_S)
        self._cooldown_until = max(self._cooldown_until, time.monotonic() + wait_s)
        self.last_http_error = f"HTTP 429 on {url} (cooldown {wait_s:.0f}s)"
        logger.warning(
            "HTTP 429 rate-limited on %s (#%d); cooling down %.0fs.",
            url,
            self._consecutive_429,
            wait_s,
        )
        return wait_s

    async def _pace_requests(self) -> None:
        """Reserve the next request dispatch slot without holding the lock across network I/O."""
        while True:
            async with self._pace_lock:
                now = time.monotonic()
                if now < self._cooldown_until:
                    wait_s = self._cooldown_until - now
                    logger.warning("Rate-limit cooldown active, waiting %.1fs...", wait_s)
                else:
                    elapsed = now - self._last_request_ts
                    if elapsed >= self._min_request_gap_s:
                        self._last_request_ts = now
                        return
                    wait_s = self._min_request_gap_s - elapsed
            await asyncio.sleep(wait_s)

    async def ensure_session(self, *, force_refresh: bool = False) -> bool:
        """Open or refresh the Vinted session and capture web cookies without holding locks across sleeps."""
        if force_refresh:
            await self._retire_current_session()

        async with self._session_lock:
            if self._session is not None:
                return True

        # Pace BEFORE acquiring session lock so shutdown/close never stalls on cooldown sleeps.
        await self._pace_requests()
        session = AsyncSession(impersonate=self._impersonate)
        try:
            response = await session.get(BASE_URL, timeout=self._timeout_s)
            self.requests_total += 1
            if response.status_code == 200:
                async with self._session_lock:
                    if self._session is None:
                        self._session = session
                        session = None  # ownership transferred
                if session is not None:
                    await self._close_session_instance(session)
                self._consecutive_429 = 0
                self._consecutive_transport_errors = 0
                logger.info("Vinted session initialized (HTTP 200).")
                return True
            if response.status_code == 429:
                self._record_rate_limit(BASE_URL, getattr(response, "headers", None))
            else:
                self.last_http_error = f"Session init HTTP {response.status_code}"
                logger.warning("Vinted session init failed: HTTP %s", response.status_code)
        except Exception as exc:  # noqa: BLE001
            self.last_http_error = f"Session init error: {exc}"
            logger.warning("Vinted session init error: %s", exc)

        if session is not None:
            with contextlib.suppress(Exception):
                await session.close()
        return False

    async def _get_html(self, url: str, params: dict[str, Any] | None = None) -> str | None:
        """Perform a paced GET request with automatic 401/403 session retry."""
        for attempt in range(2):
            if not await self.ensure_session():
                return None

            # Pace BEFORE borrowing self._session so a 429 sleep cannot hold a stale closed session.
            await self._pace_requests()
            async with self._in_flight_sem:
                async with self._session_lock:
                    session = self._session
                    if session is not None:
                        self._in_flight_count += 1
                if session is None:
                    if not await self.ensure_session():
                        return None
                    async with self._session_lock:
                        session = self._session
                        if session is None:
                            return None
                        self._in_flight_count += 1

                try:
                    response = await session.get(url, params=params, timeout=self._timeout_s)
                    self.requests_total += 1
                except Exception as exc:  # noqa: BLE001
                    self._consecutive_transport_errors += 1
                    self.last_http_error = f"Transport error on {url}: {exc}"
                    logger.warning("HTTP request failed for %s: %s", url, exc)
                    response = None
                finally:
                    async with self._session_lock:
                        self._in_flight_count = max(0, self._in_flight_count - 1)
                    await self._drain_retired_if_idle()

            if response is None:
                if self._consecutive_transport_errors >= 2:
                    await self._retire_current_session()
                return None

            if response.status_code == 200:
                self._consecutive_429 = 0
                self._consecutive_transport_errors = 0
                return response.text

            if response.status_code == 429:
                self._record_rate_limit(url, getattr(response, "headers", None))
                return None

            if response.status_code in (401, 403) and attempt == 0:
                logger.warning(
                    "HTTP %s on %s; refreshing Vinted session and retrying once.",
                    response.status_code,
                    url,
                )
                await self.ensure_session(force_refresh=True)
                continue

            self.last_http_error = f"HTTP {response.status_code} on {url}"
            logger.warning("Unexpected HTTP %s for %s", response.status_code, url)
            return None
        return None

    async def search_catalog(
        self,
        *,
        search_query: str = "",
        catalog_id: int | None = None,
        brand_id: int | None = None,
        price_from: float | None = None,
        price_to: float | None = None,
        order: str = "newest_first",
        page: int = 1,
        limit: int | None = None,
    ) -> list[Listing]:
        """Fetch and parse listings from Vinted `/catalog`."""
        params: dict[str, Any] = {
            "order": order,
        }
        if search_query:
            params["search_text"] = search_query
        if catalog_id is not None:
            params["catalog[]"] = catalog_id
        if brand_id is not None:
            params["brand_ids[]"] = brand_id
        if price_from is not None and price_from > 0:
            params["price_from"] = f"{price_from:.2f}".rstrip("0").rstrip(".")
        if price_to is not None and price_to > 0:
            params["price_to"] = f"{price_to:.2f}".rstrip("0").rstrip(".")
        if page > 1:
            params["page"] = page

        html = await self._get_html(CATALOG_URL, params=params)
        if not html:
            return []
        return await asyncio.to_thread(parse_catalog_html, html, limit)

    async def fetch_item_detail(self, item_id: str, url: str) -> ListingDetail | None:
        """Fetch and parse an individual Vinted item detail page."""
        full_url = url if url.startswith("http") else f"{BASE_URL}{url}"
        if not _is_vinted_pt_url(full_url):
            logger.warning("Refusing to fetch non-Vinted URL for item %s: %s", item_id, full_url)
            return None
        html = await self._get_html(full_url)
        if not html:
            return None
        return await asyncio.to_thread(parse_item_detail_html, item_id, html)
