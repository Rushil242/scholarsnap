"""Catalog: the live-scraped scholarship set, refreshed in the background.

- `refresh()` runs every source in parallel with its own time limit.
- A source that fails keeps its last good records (marked stale) instead of vanishing.
- The snapshot is written atomically to data/catalog.json with per-source status, so
  the agent can answer instantly after a restart and say how fresh each source is.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from datetime import date, datetime, timezone
from pathlib import Path

from .http import make_client
from .models import Scholarship
from .sources import aicte, buddy4study, nsp, ssp

LOGGER = logging.getLogger("scholarsnap.catalog")
DATA_DIR = Path(os.getenv("SCHOLARSNAP_DATA_DIR", Path(__file__).resolve().parent.parent / "data"))
SNAPSHOT = DATA_DIR / "catalog.json"
SOURCE_LABELS = {
    "nsp": "National Scholarship Portal",
    "ssp-karnataka": "Karnataka SSP",
    "aicte": "AICTE",
    "buddy4study": "Buddy4Study",
}
SOURCE_TIMEOUTS = {"nsp": 150.0, "ssp-karnataka": 90.0, "aicte": 40.0, "buddy4study": 240.0}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Catalog:
    def __init__(self, path: Path = SNAPSHOT):
        self.path = path
        self.records: list[Scholarship] = []
        self.status: dict[str, dict] = {}
        self.refreshed_at: str | None = None
        self._lock = asyncio.Lock()

    # ---------------------------------------------------------------- persistence
    def load(self) -> bool:
        try:
            data = json.loads(self.path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            return False
        self.records = [Scholarship.from_dict(r) for r in data.get("records", [])]
        self.status = data.get("status", {})
        self.refreshed_at = data.get("refreshed_at")
        LOGGER.info("Loaded %d records from %s", len(self.records), self.path)
        return True

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "refreshed_at": self.refreshed_at,
            "status": self.status,
            "count": len(self.records),
            "records": [r.to_dict() for r in self.records],
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1))
        tmp.replace(self.path)

    # ------------------------------------------------------------------- refresh
    async def refresh(self, *, sources: list[str] | None = None) -> dict[str, dict]:
        async with self._lock:
            return await self._refresh(sources or list(SOURCE_LABELS))

    async def _refresh(self, sources: list[str]) -> dict[str, dict]:
        fetched_at = now_iso()
        results: dict[str, list[Scholarship]] = {}
        aicte_blocks: dict[str, str] = {}

        async with make_client(timeout=20.0) as client:
            async def run(name: str):
                started = time.perf_counter()
                try:
                    if name == "nsp":
                        recs = await nsp.scrape(client, fetched_at)
                    elif name == "ssp-karnataka":
                        recs = await ssp.scrape(client, fetched_at)
                    elif name == "aicte":
                        aicte_blocks.update(await aicte.fetch_blocks(client))
                        recs = aicte.records_from_blocks(aicte_blocks, fetched_at)
                    elif name == "buddy4study":
                        recs = await buddy4study.scrape(client, fetched_at)
                    else:
                        raise ValueError(name)
                    results[name] = recs
                    self.status[name] = {
                        "ok": True, "count": len(recs), "fetched_at": fetched_at,
                        "seconds": round(time.perf_counter() - started, 1), "error": None,
                    }
                except Exception as exc:  # noqa: BLE001 - one source failing must not stop others
                    LOGGER.warning("Source %s failed: %s: %s", name, type(exc).__name__, exc)
                    prev = self.status.get(name, {})
                    self.status[name] = {
                        **prev, "ok": False, "error": f"{type(exc).__name__}",
                        "last_attempt": fetched_at,
                    }

            async def guarded(name: str):
                try:
                    await asyncio.wait_for(run(name), timeout=SOURCE_TIMEOUTS.get(name, 120.0))
                except asyncio.TimeoutError:
                    prev = self.status.get(name, {})
                    self.status[name] = {**prev, "ok": False, "error": "Timeout", "last_attempt": fetched_at}

            await asyncio.gather(*(guarded(s) for s in sources))

        if "nsp" in results and aicte_blocks:
            aicte.enrich_nsp(results["nsp"], aicte_blocks)

        # Merge: fresh records for sources that worked, last-good records for the rest.
        merged: list[Scholarship] = []
        for name in SOURCE_LABELS:
            if name in results:
                merged.extend(results[name])
            else:
                merged.extend(r for r in self.records if r.source == name)
        self.records = dedupe(merged)
        self.refreshed_at = fetched_at
        self.save()
        LOGGER.info("Catalog refreshed: %d records", len(self.records))
        return self.status

    # --------------------------------------------------------------------- views
    def live(self, today: date | None = None) -> list[Scholarship]:
        today = today or date.today()
        out = []
        for r in self.records:
            d = r.deadline_date()
            if d is not None and d < today:
                continue
            out.append(r)
        return out

    def get(self, sid: str) -> Scholarship | None:
        return next((r for r in self.records if r.id == sid), None)

    def freshness_line(self) -> str:
        parts = []
        for key, label in SOURCE_LABELS.items():
            st = self.status.get(key)
            if not st or not st.get("fetched_at"):
                continue
            mark = "" if st.get("ok") else " (stale)"
            parts.append(f"{label} {age_text(st['fetched_at'])}{mark}")
        return " · ".join(parts)


def age_text(iso: str) -> str:
    try:
        then = datetime.fromisoformat(iso)
    except ValueError:
        return "earlier"
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    mins = int((datetime.now(timezone.utc) - then).total_seconds() // 60)
    if mins < 1:
        return "just now"
    if mins < 60:
        return f"{mins} min ago"
    if mins < 48 * 60:
        return f"{mins // 60} h ago"
    return f"{mins // 1440} days ago"


def _key(name: str) -> str:
    name = re.sub(r"\b(20\d\d(-\d\d)?)\b", "", name.lower())
    return re.sub(r"[^a-z0-9]", "", name)


_STOP = {"scholarship", "scholarships", "scheme", "for", "the", "of", "and", "to", "in", "students", "student",
         "programme", "program", "nsp", "aicte", "2025", "2026", "2027", "26", "27", "a", "with"}


def _tokens(name: str) -> set[str]:
    return {t.rstrip("s") if len(t) > 4 else t for t in re.findall(r"[a-z]+", name.lower()) if t not in _STOP and len(t) > 1}


def _similar(a: str, b: str) -> bool:
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return False
    inter = ta & tb
    if len(inter) == 1 and min(len(ta), len(tb)) == 1:
        return len(next(iter(inter))) >= 6  # a single distinctive word, e.g. "swanath"
    return len(inter) >= 2 and len(inter) / min(len(ta), len(tb)) >= 0.75


def dedupe(records: list[Scholarship]) -> list[Scholarship]:
    """Drop aggregator copies of official schemes; keep the official record."""
    priority = {"nsp": 0, "ssp-karnataka": 1, "aicte": 2, "buddy4study": 3}
    seen: dict[str, Scholarship] = {}
    ids: set[str] = set()
    for r in sorted(records, key=lambda r: priority.get(r.source, 9)):
        k = _key(r.name)
        if r.id in ids:
            continue
        if r.source == "buddy4study" and any(
            o.source != "buddy4study" and _similar(o.name, r.name) for o in seen.values()
        ):
            continue  # aggregator copy of an official scheme
        if k in seen:
            if seen[k].source != r.source:
                continue
            k = f"{k}#{r.id}"  # same name, different department/scheme: keep both
        seen[k] = r
        ids.add(r.id)
    return list(seen.values())


async def refresh_loop(catalog: Catalog, every_hours: float) -> None:
    """Background task: refresh now if stale, then every `every_hours`."""
    while True:
        try:
            await catalog.refresh()
        except Exception as exc:  # noqa: BLE001
            LOGGER.error("Refresh loop error: %s", exc)
        await asyncio.sleep(every_hours * 3600)
