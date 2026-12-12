"""Buddy4Study — private/CSR scholarships.

Discovery: sitemap index -> scholarship URLs, newest `lastmod` first (old pages are
mostly expired). Detail pages are server-rendered Next.js with the record in
`__NEXT_DATA__`, including structured rules (gender/state/class/course) and the
eligibility HTML. Two page shapes exist: a single scholarship, or a "brand page" that
lists several programmes. Records are labelled as aggregator data and link back.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from datetime import date, datetime, timedelta

import httpx

from ..models import ANY, Scholarship
from ..rules import apply_text_rules, clean_text, parse_categories, parse_gender, parse_required_tags
from ..vocab import canonical_state, find_states, find_streams
from ..http import get_text

LOGGER = logging.getLogger("scholarsnap.b4s")
SITEMAP_INDEX = "https://www.buddy4study.com/sitemap.xml"
SITE = "https://www.buddy4study.com"
_NEXT = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)
_LOC = re.compile(r"<url>\s*<loc>([^<]+)</loc>(?:(?!</url>).)*?<lastmod>([^<]+)</lastmod>", re.S)

_CLASS_TO_LEVEL = [
    (r"class\s*(11|12)|11th|12th", "class11-12"),
    (r"diploma|polytechnic|iti", "diploma"),
    (r"post\s*graduation|\bpg\b|master", "pg"),
    (r"graduation|\bug\b|bachelor|college level", "ug"),
    (r"ph\.?d|doctoral|research", "phd"),
    (r"class\s*([1-9]|10)\b", "school"),
]


def _levels_from_rules(values: list[str]) -> list[str]:
    found = set()
    for v in values:
        for pat, lvl in _CLASS_TO_LEVEL:
            if re.search(pat, v, re.I):
                found.add(lvl)
    if any(re.search(r"college level", v, re.I) for v in values):
        found |= {"ug", "pg"}
    order = ["school", "class11-12", "diploma", "ug", "pg", "phd"]
    return [lvl for lvl in order if lvl in found]


def parse_sitemap(xml: str, *, since: date) -> list[tuple[str, str]]:
    out = []
    for loc, lastmod in _LOC.findall(xml):
        loc = loc.strip()
        if "/scholarship/" not in loc or "interest-form" in loc:
            continue
        if lastmod[:10] >= since.isoformat():
            out.append((loc, lastmod[:10]))
    return out


def _finalize(sch: Scholarship, tag_text: str) -> Scholarship:
    """Aggregator-specific clean-up so free text never adds hard restrictions by accident."""
    # Special groups only from the title / structured rules: body text usually says
    # "preference to orphans, disabled..." which is not a requirement.
    tags, ev = parse_required_tags(tag_text)
    sch.required_tags = tags
    if tags:
        sch.evidence["special"] = ev
    else:
        sch.evidence.pop("special", None)
    lv = sch.levels
    if "school" in lv and any(x in lv for x in ("class11-12", "diploma", "ug", "pg")):
        lv.remove("school")
    if "class11-12" in lv and "ug" in lv and not re.search(r"class\s*(11|12|xi)|11th|12th", sch.name, re.I):
        lv.remove("class11-12")
    # Title naming one level wins over a broad "college level" tag.
    ug_title = re.search(r"under[\s-]?graduate|\bUG\b", sch.name, re.I)
    pg_title = re.search(r"post[\s-]?graduate|\bPG\b|master", sch.name, re.I)
    if ug_title and not pg_title and "ug" in lv:
        sch.levels = lv = [x for x in lv if x not in ("pg", "phd")]
    elif pg_title and not ug_title and "pg" in lv:
        sch.levels = lv = [x for x in lv if x not in ("school", "class11-12", "diploma", "ug")]
    if sch.states == ["ANY"]:
        title_states = find_states(sch.name)
        if title_states and not re.search(r"all\s+india|pan[\s-]india", sch.name, re.I):
            sch.states = title_states
            sch.evidence["state"] = f"Scheme name: {sch.name}"
    if re.search(r"pre[\s-]?matric", sch.name, re.I):
        sch.levels = ["school"]
    sch.conditions.append("Listed on Buddy4Study (aggregator): confirm details on the provider's page before applying")
    return sch


def _from_full(sc: dict, url: str, fetched_at: str) -> Scholarship | None:
    if sc.get("isDeleted") or sc.get("oppurtunityType", "Scholarship") not in ("Scholarship", None):
        return None
    ml = (sc.get("scholarshipMultilinguals") or [{}])[0] or {}
    body = (sc.get("scholarshipBodyMultilinguals") or [{}])[0] or {}
    providers = sc.get("scholarshipProviders") or []
    links = [l.get("url") for l in sc.get("scholarshipWebsiteLinks") or [] if l.get("url")]
    rules: dict[str, list[str]] = {}
    for r in sc.get("scholarshipRules") or []:
        rule = r.get("rule") or {}
        rtype = ((rule.get("ruletype") or {}).get("ruleType") or "").lower()
        if rtype and rule.get("ruleValue"):
            rules.setdefault(rtype, []).append(str(rule["ruleValue"]))
    countries = [((c.get("country") or {}).get("name") or "") for c in sc.get("scholarshipSourceCountries") or []]
    if countries and "India" not in countries:
        return None
    if "foreign-yes" in rules.get("foreign", []):
        return None

    sch = Scholarship(
        id=f"b4s-{sc.get('id')}",
        name=ml.get("title") or sc.get("scholarshipName") or "",
        provider=(providers[0].get("providerName") if providers else "") or "Private / CSR",
        source="buddy4study",
        type="private",
        source_url=url,
        fetched_at=fetched_at,
        apply_url=links[0] if links else url,
        deadline=(sc.get("deadlineDate") or None),
        deadline_note="Rolling / always open" if sc.get("infiniteDeadline") else "",
        amount_text=clean_text(ml.get("purposeAward") or "")[:120],
        rules_from="aggregator",
    )
    # Structured rules first.
    genders = [g.lower() for g in rules.get("gender", [])]
    if genders and all("female" in g or "girl" in g for g in genders):
        sch.gender = "Female"
        sch.evidence["gender"] = f"Buddy4Study rule: gender = {', '.join(rules['gender'])}"
    elif genders and all(g in {"male", "boys"} for g in genders):
        sch.gender = "Male"
    states = [canonical_state(s) for s in rules.get("state", [])]
    states = [s for s in states if s]
    if states and "ANY" not in states:
        sch.states = sorted(set(states))
        sch.evidence["state"] = f"Buddy4Study rule: state = {', '.join(rules['state'])}"
    levels = _levels_from_rules(rules.get("class", []) + rules.get("level", []))
    if levels:
        sch.levels = levels
    streams = sorted({s for c in rules.get("course", []) for s in find_streams(c)})
    if streams and not any(re.search(r"\ball\b", c, re.I) for c in rules.get("course", [])):
        sch.streams = streams
        sch.evidence["course"] = f"Buddy4Study rule: course = {', '.join(rules['course'][:6])}"
    special = " ".join(rules.get("special", []))
    elig_text = clean_text(body.get("eligibility") or "")
    sch.eligibility_text = elig_text[:1500]
    cats, ev = parse_categories(special + " " + elig_text)
    if cats != [ANY]:
        sch.categories, sch.evidence["category"] = cats, ev
    docs_text = clean_text(body.get("required_document") or "")
    sch.documents = [d.strip(" .") for d in re.split(r"\.\s+|;|\n", docs_text) if 3 < len(d.strip()) < 90][:10]
    # Free text fills income cap, marks, special groups, and anything structured rules missed.
    apply_text_rules(sch, elig_text + " " + special, rules_from="aggregator")
    if sch.deadline is None and not sch.deadline_note:
        sch.deadline_note = "Deadline not listed"
    return _finalize(sch, sch.name + " " + special)


def _from_brand(brand: dict, url: str, fetched_at: str) -> list[Scholarship]:
    out = []
    for item in brand.get("scholarships") or []:
        if not item.get("title"):
            continue
        slug = item.get("slug") or ""
        sch = Scholarship(
            id=f"b4s-{item.get('scholarshipId')}",
            name=item["title"],
            provider=brand.get("programName") or brand.get("name") or "Private / CSR",
            source="buddy4study",
            type="private",
            source_url=url,
            fetched_at=fetched_at,
            apply_url=f"{SITE}/page/{slug}" if slug else url,
            deadline=item.get("deadline") or None,
            rules_from="aggregator",
        )
        elig = clean_text(item.get("eligibility") or "")
        sch.eligibility_text = elig[:1500]
        g, ev = parse_gender(item["title"] + " " + elig)
        if g != ANY:
            sch.gender, sch.evidence["gender"] = g, ev
        cats, ev = parse_categories(elig)
        if cats != [ANY]:
            sch.categories, sch.evidence["category"] = cats, ev
        apply_text_rules(sch, item["title"] + ". " + elig, rules_from="aggregator")
        streams = find_streams(item["title"]) or find_streams(elig)
        if streams and len(streams) <= 3:
            sch.streams = streams
        out.append(_finalize(sch, item["title"]))
    return out


def parse_detail(html: str, url: str, fetched_at: str) -> list[Scholarship]:
    m = _NEXT.search(html)
    if not m:
        return []
    try:
        props = json.loads(m.group(1)).get("props", {}).get("pageProps", {})
    except json.JSONDecodeError:
        return []
    wrapper = props.get("scholarship") or {}
    if isinstance(wrapper.get("scholarship"), dict):
        rec = _from_full(wrapper["scholarship"], url, fetched_at)
        return [rec] if rec else []
    if wrapper.get("source") == "brand-page" and isinstance(wrapper.get("brandPage"), dict):
        return _from_brand(wrapper["brandPage"], url, fetched_at)
    return []


async def scrape(client: httpx.AsyncClient, fetched_at: str, *, today: date | None = None,
                 max_pages: int | None = None, lookback_days: int | None = None) -> list[Scholarship]:
    today = today or date.today()
    max_pages = max_pages or int(os.getenv("B4S_MAX_PAGES", "260"))
    lookback_days = lookback_days or int(os.getenv("B4S_LOOKBACK_DAYS", "120"))
    index = await get_text(client, SITEMAP_INDEX, retries=1)
    sitemap_urls = [u for u in re.findall(r"<loc>([^<]+)</loc>", index) if re.search(r"/sitemap\d+\.xml$", u)]
    since = today - timedelta(days=lookback_days)

    async def sm(u: str) -> list[tuple[str, str]]:
        try:
            return parse_sitemap(await get_text(client, u, retries=1), since=since)
        except Exception as exc:  # noqa: BLE001
            LOGGER.info("sitemap %s failed: %s", u, type(exc).__name__)
            return []

    entries = [e for chunk in await asyncio.gather(*(sm(u) for u in sitemap_urls)) for e in chunk]
    entries = sorted(dict(entries).items(), key=lambda e: e[1], reverse=True)[:max_pages]
    sem = asyncio.Semaphore(int(os.getenv("B4S_CONCURRENCY", "6")))

    async def detail(url: str) -> list[Scholarship]:
        async with sem:
            try:
                return parse_detail(await get_text(client, url, retries=1), url, fetched_at)
            except Exception as exc:  # noqa: BLE001
                LOGGER.debug("detail %s failed: %s", url, type(exc).__name__)
                return []

    results = await asyncio.gather(*(detail(u) for u, _ in entries))
    records: dict[str, Scholarship] = {}
    for recs in results:
        for r in recs:
            d = r.deadline_date()
            if d is not None and d < today:
                continue  # expired
            if d is None and r.deadline_note != "Rolling / always open":
                continue  # no live deadline: can't promise it is open
            records.setdefault(r.id, r)
    LOGGER.info("Buddy4Study: %d live of %d pages", len(records), len(entries))
    return list(records.values())


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")
