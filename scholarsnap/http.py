"""Shared async HTTP helpers: polite headers, hard timeouts, one retry."""

from __future__ import annotations

import asyncio
import logging

import httpx

LOGGER = logging.getLogger("scholarsnap.http")

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 (compatible; ScholarSnap/1.0)"
)
HEADERS = {"User-Agent": USER_AGENT, "Accept-Language": "en-IN,en;q=0.9"}


def make_client(timeout: float = 15.0, max_connections: int = 8) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        headers=HEADERS,
        timeout=httpx.Timeout(timeout, connect=min(timeout, 8.0)),
        follow_redirects=True,
        limits=httpx.Limits(max_connections=max_connections),
    )


async def get_text(client: httpx.AsyncClient, url: str, *, retries: int = 1, **kwargs) -> str:
    """GET `url` and return text. Government portals time out at random, so retry once."""
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            resp = await client.get(url, **kwargs)
            resp.raise_for_status()
            return resp.text
        except (httpx.TimeoutException, httpx.TransportError, httpx.HTTPStatusError) as exc:
            last_exc = exc
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500:
                break
            if attempt < retries:
                await asyncio.sleep(0.5 * (attempt + 1))
    raise last_exc  # type: ignore[misc]


async def get_bytes(client: httpx.AsyncClient, url: str, *, retries: int = 1) -> bytes:
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            resp = await client.get(url)
            resp.raise_for_status()
            return resp.content
        except (httpx.TimeoutException, httpx.TransportError, httpx.HTTPStatusError) as exc:
            last_exc = exc
            if attempt < retries:
                await asyncio.sleep(0.5 * (attempt + 1))
    raise last_exc  # type: ignore[misc]
