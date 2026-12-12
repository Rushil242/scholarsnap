"""Live verification of the top results, inside the user's request, time-boxed.

For each shown scholarship we re-open its official source right now and confirm the
application window is still what the catalog says:
- NSP: the scheme is on the live listing with the same "Open till" date.
- Karnataka SSP: the department's live "Last date" matches.
- Buddy4Study: the detail page still shows the same deadline.
- Others: the apply link answers.
Pages shared by several results are fetched once. Anything not done within the
budget is reported "unverified"; the reply never waits longer.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import date, datetime, timezone

import httpx

from .http import make_client
from .models import Scholarship
from .sources import buddy4study, nsp, ssp

LOGGER = logging.getLogger("scholarsnap.live")
_PAGE_CACHE: dict[str, tuple[float, str]] = {}
_CACHE_TTL_S = 300.0


_INFLIGHT: dict[str, asyncio.Task] = {}


async def _fetch(client: httpx.AsyncClient, url: str) -> str:
    resp = await client.get(url)
    resp.raise_for_status()
    _PAGE_CACHE[url] = (time.monotonic(), resp.text)
    return resp.text


async def _page(client: httpx.AsyncClient, url: str) -> str:
    """Fetch once per URL: cached for 5 min, and concurrent callers share one request."""
    hit = _PAGE_CACHE.get(url)
    if hit and time.monotonic() - hit[0] < _CACHE_TTL_S:
        return hit[1]
    task = _INFLIGHT.get(url)
    if task is None or task.done():
        task = asyncio.ensure_future(_fetch(client, url))
        _INFLIGHT[url] = task
        task.add_done_callback(lambda _t, u=url: _INFLIGHT.pop(u, None))
        # Mark a failed fetch as handled even if every waiter already timed out.
        task.add_done_callback(lambda t: t.cancelled() or t.exception())
    return await asyncio.shield(task)


def _result(status: str, detail: str, started: float, deadline: str | None = None) -> dict:
    return {
        "status": status,
        "detail": detail,
        "deadline": deadline,
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "latency_ms": int((time.perf_counter() - started) * 1000),
    }


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


async def check_one(client: httpx.AsyncClient, s: Scholarship, today: date) -> dict:
    started = time.perf_counter()
    if s.source == "nsp":
        rows = nsp.parse_listing(await _page(client, nsp.LISTING_URL))
        key = _norm(s.name)[:60]
        row = next((r for r in rows if _norm(r["name"]).startswith(key[:40])), None)
        if not row:
            return _result("changed", "scheme no longer listed on NSP", started)
        if not row["is_open"]:
            return _result("closed", row["status_text"], started, row["deadline"])
        status = "verified" if row["deadline"] == s.deadline else "changed"
        return _result(status, row["status_text"], started, row["deadline"])

    if s.source == "ssp-karnataka":
        last_dates, schemes = ssp.parse_home(await _page(client, ssp.BASE))
        sid = s.id.removeprefix("ssp-ka-")
        scheme = next((x for x in schemes if x["scheme_id"] == sid), None)
        if not scheme:
            return _result("changed", "scheme no longer listed on SSP", started)
        live = last_dates.get(ssp._norm_dept(scheme["department"]))
        if live is None:
            return _result("verified", "listed on SSP (no department last date shown)", started)
        if date.fromisoformat(live) < today:
            return _result("closed", f"SSP last date {live}", started, live)
        return _result("verified" if live == s.deadline else "changed", f"SSP last date {live}", started, live)

    if s.source == "buddy4study":
        recs = buddy4study.parse_detail(await _page(client, s.source_url), s.source_url, "")
        rec = next((r for r in recs if r.id == s.id), recs[0] if len(recs) == 1 else None)
        if rec is None:
            return _result("unverified", "could not read the page", started)
        d = rec.deadline_date()
        if d is not None and d < today:
            return _result("closed", f"deadline {rec.deadline}", started, rec.deadline)
        return _result("verified" if rec.deadline == s.deadline else "changed", f"deadline {rec.deadline}", started, rec.deadline)

    url = s.apply_url or s.source_url
    resp = await client.get(url)
    return _result("verified" if resp.status_code < 400 else "unverified", f"official page HTTP {resp.status_code}", started)


async def verify(records: list[Scholarship], *, budget_s: float = 4.0, today: date | None = None) -> dict[str, dict]:
    """Verify records in parallel; return {id: result}. Never exceeds `budget_s`."""
    today = today or date.today()
    if not records:
        return {}
    started = time.perf_counter()
    out: dict[str, dict] = {}
    async with make_client(timeout=budget_s, max_connections=10) as client:
        tasks = {asyncio.create_task(check_one(client, s, today)): s for s in records}
        done, pending = await asyncio.wait(tasks, timeout=budget_s)
        for task in pending:
            task.cancel()
            out[tasks[task].id] = _result("unverified", "source slow to respond; check the official page", started)
        for task in done:
            s = tasks[task]
            try:
                out[s.id] = task.result()
            except Exception as exc:  # noqa: BLE001 - a failed check is reported, never raised
                out[s.id] = _result("unverified", f"could not reach source ({type(exc).__name__})", started)
    return out
