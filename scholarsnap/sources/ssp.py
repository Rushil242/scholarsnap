"""Karnataka State Scholarship Portal (ssp.karnataka.gov.in) — post-matric schemes.

Home page: department last dates + scheme list (with scheme ids).
`SchemeEligibility.ashx?scheme_id=..` returns the official eligibility table as JSON,
so these rules are structured and official.
"""

from __future__ import annotations

import asyncio
import logging
import re

import httpx
from selectolax.lexbor import LexborHTMLParser

from ..models import ANY, Scholarship
from ..rules import (
    clean_text,
    parse_categories,
    parse_date,
    parse_gender,
    parse_income_cap,
    parse_levels,
    parse_min_marks,
    parse_required_tags,
)
from ..vocab import find_streams
from ..http import get_text

LOGGER = logging.getLogger("scholarsnap.ssp")
# Post-matric 2026-27 student application login (linked from the SSP home page).
APPLY_URL = "https://ssp.postmatric.karnataka.gov.in/post_sa_2627/login"
BASE = "https://ssp.karnataka.gov.in/"
ELIG_URL = BASE + "SchemeEligibility.ashx?scheme_id={sid}&lang=en&MetricType={mt}"

STANDARD_DOCS = [
    "SATS / student ID and college registration",
    "Aadhaar linked & seeded bank account (NPCI mapped)",
    "Caste and income certificate (RD number from Nadakacheri)",
    "Previous year marks card",
    "NSP OTR number (SC/ST/OBC schemes)",
]


def _norm_dept(name: str) -> str:
    """Normalise department names so 'Department of Minority welfare' matches 'Minorities Welfare Department'."""
    low = name.lower()
    keys = [
        ("social welfare", "social"), ("tribal", "tribal"), ("backward", "bcw"), ("minorit", "minority"),
        ("technical education", "dte"), ("medical education", "dme"), ("ayush", "ayush"), ("brahmin", "brahmin"),
        ("disab", "disability"), ("collegiate", "collegiate"), ("arya v", "aryavysya"), ("labour", "labour"),
        ("construction", "labour"), ("primary and secondary", "school"), ("school education", "school"),
        ("agricultur", "agri"), ("handloom", "handloom"), ("transport", "transport"), ("fisher", "fisheries"),
        ("sainik", "sainik"),
    ]
    for needle, key in keys:
        if needle in low:
            return key
    return low.strip()


def parse_home(html: str) -> tuple[dict[str, str], list[dict]]:
    """Return ({dept_key: iso_last_date} for post-matric, [scheme dicts] for post-matric)."""
    tree = LexborHTMLParser(html)
    last_dates: dict[str, str] = {}
    panel = tree.css_first("#ld-post")
    for card in (panel.css("article.ld-card") if panel else []):
        title = card.css_first(".ld-card-main-title")
        body = card.text(separator=" ", strip=True)
        iso = parse_date(body)
        if title and iso:
            last_dates[_norm_dept(title.text(strip=True))] = iso
    schemes = []
    for item in tree.css("div.ssp-acc-item"):
        body = item.css_first("div.ssp-acc-body")
        if not body or not (body.attributes.get("id") or "").startswith("post-sch-body"):
            continue
        dept_el = item.css_first("button span")
        dept = dept_el.text(strip=True) if dept_el else ""
        for li in body.css("li.scheme-li"):
            sid = li.attributes.get("data-scheme-id") or ""
            if not sid.isdigit() or sid == "0":
                continue
            schemes.append({
                "scheme_id": sid,
                "metric_type": li.attributes.get("data-metric-type") or "2",
                "name": re.sub(r"\s+", " ", li.text(strip=True)).replace("ⓘ", "").strip(),
                "department": dept,
            })
    return last_dates, schemes


def rules_from_eligibility(items: list[dict]) -> dict:
    """Map SSP's [{EligibilityName, EligibilityDescription}] table to structured rules."""
    table = {str(i.get("EligibilityName", "")).strip(): clean_text(str(i.get("EligibilityDescription", ""))) for i in items}
    out: dict = {"table": table, "evidence": {}, "conditions": []}
    caste = table.get("Caste", "")
    if caste:
        cats, _ = parse_categories(caste)
        if re.search(r"\ball\b", caste, re.I) and not re.search(r"only", caste, re.I):
            cats = [ANY]
        out["categories"] = cats
        out["evidence"]["category"] = f"Caste: {caste}"
    income = table.get("Family annual income", "")
    if income:
        cap, _ = parse_income_cap("income " + income)
        if cap:
            out["income_cap"] = cap
            out["evidence"]["income"] = f"Family annual income: {income}"
    course = table.get("Course Type", "") or table.get("Course", "")
    if course:
        levels = parse_levels(course)
        if re.search(r"^all$", course, re.I) or not levels:
            levels = ["class11-12", "diploma", "ug", "pg", "phd"]
        out["levels"] = levels
        streams = find_streams(course)
        if re.search(r"general\s+degree", course, re.I):
            streams = ["arts", "science", "commerce"]
        elif re.search(r"technical\s+and\s+medical|professional\s+courses", course, re.I):
            streams = ["engineering", "medical", "pharmacy", "architecture", "agriculture", "law", "management", "computer-applications"]
        if streams:
            out["streams"] = streams
        out["evidence"]["course"] = f"Course Type: {course}"
    for key in ("Previous year percentage", "Marks", "Percentage"):
        if table.get(key):
            marks, _ = parse_min_marks(table[key] + " marks")
            if marks:
                out["min_marks"] = marks
                out["evidence"]["marks"] = f"{key}: {table[key]}"
    for key in ("Gender", "Sibling criteria"):
        if table.get(key):
            g, _ = parse_gender(table[key])
            if key == "Gender" and g != ANY:
                out["gender"] = g
    soft_keys = ["College Type", "College Seat Type", "Dayscholar / Hosteller", "Sibling criteria",
                 "Pass in All Subjects in previous year", "Year repeater (Detained/Discontinued)",
                 "Parent's occupation", "Previous year percentage", "Any other condition"]
    for key in soft_keys:
        val = table.get(key, "")
        if val and val.lower() not in {"all", "na", "n/a", "-", "any"}:
            out["conditions"].append(f"{key}: {val}")
    return out


def _apply(sch: Scholarship, rules: dict) -> None:
    sch.categories = rules.get("categories", sch.categories)
    sch.max_family_income_inr = rules.get("income_cap", sch.max_family_income_inr)
    sch.levels = rules.get("levels", sch.levels)
    sch.streams = rules.get("streams", sch.streams)
    sch.min_marks_percent = rules.get("min_marks", sch.min_marks_percent)
    sch.gender = rules.get("gender", sch.gender)
    sch.evidence.update(rules.get("evidence", {}))
    sch.conditions.extend(rules.get("conditions", []))
    sch.eligibility_text = "; ".join(f"{k}: {v}" for k, v in rules.get("table", {}).items())
    sch.rules_from = "official-structured"


def _name_rules(sch: Scholarship) -> None:
    """Rules visible in the scheme/department name (used when the endpoint fails, and for gender/tags)."""
    text = f"{sch.name} ({sch.provider})"
    g, _ = parse_gender(sch.name)
    if g != ANY:
        sch.gender = g
        sch.evidence.setdefault("gender", f"Scheme name: {sch.name}")
    tags, _ = parse_required_tags(text)
    dept = _norm_dept(sch.provider)
    if dept == "disability":
        tags.append("disability")
    if dept in {"labour", "handloom", "transport", "fisheries", "agri"} and "worker-ward" not in tags:
        tags.append("worker-ward" if dept != "agri" else "farmer-ward")
    if dept == "sainik" or "defense" in sch.name.lower() or "defence" in sch.name.lower():
        tags.append("defence-ward")
    sch.required_tags = sorted(set(tags))
    if re.search(r"special\s+category", sch.name, re.I):
        sch.required_tags.append("special-category")
    if dept == "minority":
        sch.categories = ["Minority"]
    if dept in {"brahmin", "aryavysya"}:
        sch.conditions.append(f"Only for the {'Brahmin' if dept == 'brahmin' else 'Arya Vysya'} community")
        sch.required_tags.append("community-" + dept)
    if dept == "dme":
        sch.streams = ["medical"]
    if dept == "ayush":
        sch.streams = ["medical"]
    if dept == "dte":
        sch.streams = ["engineering", "pharmacy", "architecture"]
        sch.levels = sch.levels or ["diploma"]
    cats, _ = parse_categories(sch.name)
    if cats != [ANY] and sch.categories == [ANY]:
        sch.categories = cats
        sch.evidence.setdefault("category", f"Scheme name: {sch.name}")
    if "fee reimbursement" in sch.name.lower() and "income" in sch.name.lower():
        cap, ev = parse_income_cap(sch.name)
        if cap:
            sch.max_family_income_inr = cap
            sch.evidence["income"] = f"Scheme name: {sch.name}"


async def scrape(client: httpx.AsyncClient, fetched_at: str) -> list[Scholarship]:
    html = await get_text(client, BASE, retries=2)
    last_dates, schemes = parse_home(html)
    if not schemes:
        raise RuntimeError("SSP home parsed to zero schemes (layout changed?)")
    sem = asyncio.Semaphore(5)

    async def elig(s: dict) -> list[dict] | None:
        async with sem:
            try:
                resp = await client.get(ELIG_URL.format(sid=s["scheme_id"], mt=s["metric_type"]))
                resp.raise_for_status()
                return resp.json().get("eligibility") or None
            except Exception as exc:  # noqa: BLE001
                LOGGER.info("SSP eligibility %s failed: %s", s["scheme_id"], type(exc).__name__)
                return None

    tables = await asyncio.gather(*(elig(s) for s in schemes))
    records = []
    for s, table in zip(schemes, tables):
        dept_key = _norm_dept(s["department"])
        deadline = last_dates.get(dept_key)
        sch = Scholarship(
            id=f"ssp-ka-{s['scheme_id']}",
            name=s["name"],
            provider=f"Govt of Karnataka · {s['department']}",
            source="ssp-karnataka",
            type="state",
            source_url=BASE,
            fetched_at=fetched_at,
            apply_url=APPLY_URL,
            states=["Karnataka"],
            deadline=deadline,
            deadline_note=(f"SSP last date for {s['department']}" if deadline else "Check SSP 'Last Dates' for this department"),
            documents=list(STANDARD_DOCS),
            rules_from="official-text",
        )
        if table:
            _apply(sch, rules_from_eligibility(table))
        _name_rules(sch)
        if not sch.levels:
            sch.levels = ["class11-12", "diploma", "ug", "pg", "phd"]
        if not table:
            sch.conditions.append("Eligibility table could not be fetched live; rules taken from the scheme name")
        sch.amount_text = sch.amount_text or "As per Govt of Karnataka scheme norms (fee/maintenance)"
        records.append(sch)
    LOGGER.info("SSP: %d schemes (%d with official eligibility tables)", len(records), sum(1 for t in tables if t))
    return records
