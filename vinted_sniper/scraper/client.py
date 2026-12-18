"""Async HTTP client for Vinted.pt using curl_cffi."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Any

from curl_cffi.requests import AsyncSession

from vinted_sniper.core.models import Listing, ListingDetail
from vinted_sniper.scraper.parser import BASE_URL, parse_catalog_html, parse_item_detail_html

logger = logging.getLogger(__name__)

CATALOG_URL = f"{BASE_URL}/catalog"


class VintedClient:
    """Async Vinted.pt HTTP client with request pacing and 429 backoff."""

    def __init__(
        self,
        *,
        impersonate: str = "chrome120",
        min_request_gap_s: float = 2.0,
        rate_limit_backoff_s: float = 60.0,
        timeout_s: float = 20.0,
    ) -> None:
        self._impersonate = impersonate
        self._min_request_gap_s = min_request_gap_s
        self._rate_limit_backoff_s = rate_limit_backoff_s
        self._timeout_s = timeout_s
        self._session: AsyncSession | None = None
        self._lock = asyncio.Lock()
        self._last_request_ts: float = 0.0
        self._cooldown_until: float = 0.0

    async def __aenter__(self) -> VintedClient:
        await self.ensure_session()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    async def close(self) -> None:
        if self._session is not None:
            try:
                await self._session.close()
            except Exception:  # noqa: BLE001
                logger.debug("Ignoring error while closing Vinted session.", exc_info=True)
            finally:
                self._session = None

    async def ensure_session(self, *, force_refresh: bool = False) -> bool:
        """Open or refresh the Vinted session and capture web cookies."""
        if force_refresh:
            await self.close()
        if self._session is not None:
            return True

        session = AsyncSession(impersonate=self._impersonate)
        try:
            response = await session.get(BASE_URL, timeout=self._timeout_s)
            if response.status_code == 200:
                self._session = session
                logger.info("Vinted session initialized (HTTP 200).")
                return True
            logger.warning("Vinted session init failed: HTTP %s", response.status_code)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Vinted session init error: %s", exc)

        with contextlib.suppress(Exception):
            await session.close()
        return False

    async def _pace_requests(self) -> None:
        """Enforce global request pacing and 429 cooldown across concurrent watchers."""
        now = time.monotonic()
        if now < self._cooldown_until:
            wait_s = self._cooldown_until - now
            logger.warning("Rate-limit cooldown active, waiting %.1fs...", wait_s)
            await asyncio.sleep(wait_s)
            now = time.monotonic()

        elapsed = now - self._last_request_ts
        if elapsed < self._min_request_gap_s:
            await asyncio.sleep(self._min_request_gap_s - elapsed)
        self._last_request_ts = time.monotonic()

    async def _get_html(self, url: str, params: dict[str, Any] | None = None) -> str | None:
        """Perform a paced GET request with automatic 401/403 session retry."""
        async with self._lock:
            for attempt in range(2):
                if not await self.ensure_session():
                    return None
                assert self._session is not None

                await self._pace_requests()
                try:
                    response = await self._session.get(
                        url, params=params, timeout=self._timeout_s
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("HTTP request failed for %s: %s", url, exc)
                    return None

                if response.status_code == 200:
                    return response.text

                if response.status_code == 429:
                    self._cooldown_until = time.monotonic() + self._rate_limit_backoff_s
                    logger.warning(
                        "HTTP 429 rate-limited on %s; cooling down %.0fs.",
                        url,
                        self._rate_limit_backoff_s,
                    )
                    return None

                if response.status_code in (401, 403) and attempt == 0:
                    logger.warning(
                        "HTTP %s on %s; refreshing Vinted session and retrying once.",
                        response.status_code,
                        url,
                    )
                    await self.ensure_session(force_refresh=True)
                    continue

                logger.warning("Unexpected HTTP %s for %s", response.status_code, url)
                return None
        return None

    async def search_catalog(
        self,
        *,
        search_query: str = "",
        catalog_id: int | None = None,
        brand_id: int | None = None,
        price_to: float | None = None,
        order: str = "newest_first",
        page: int = 1,
        limit: int | None = None,
    ) -> list[Listing]:
        """Fetch and parse listings from Vinted `/catalog`."""
        params: dict[str, Any] = {
            "search_text": search_query,
            "order": order,
        }
        if catalog_id is not None:
            params["catalog[]"] = catalog_id
        if brand_id is not None:
            params["brand_ids[]"] = brand_id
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
        html = await self._get_html(full_url)
        if not html:
            return None
        return await asyncio.to_thread(parse_item_detail_html, item_id, html)
