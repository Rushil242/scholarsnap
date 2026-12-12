"""National Scholarship Portal (scholarships.gov.in) — central schemes.

The listing page gives name, ministry, live application window and the guideline PDF.
Eligibility numbers (income cap, amount, marks) only exist in the PDFs, so those are
read by `pdf_rules`. Target groups (category, gender, special groups) come from the
scheme NAME, which NSP always spells out; PDF text mentions reservation quotas for
every category and would give false category limits.
"""

from __future__ import annotations

import hashlib
import logging
import re

import httpx
from selectolax.lexbor import LexborHTMLParser

from ..models import ANY, Scholarship
from ..rules import clean_text, parse_categories, parse_date, parse_gender, parse_levels, parse_required_tags
from ..vocab import NORTH_EAST, TECHNICAL_STREAMS
from ..http import get_text

LOGGER = logging.getLogger("scholarsnap.nsp")
LISTING_URL = "https://scholarships.gov.in/All-Scholarships"
APPLY_URL = "https://scholarships.gov.in/"

STANDARD_DOCS = [
    "NSP One Time Registration (OTR) number",
    "Aadhaar (or Aadhaar enrolment ID)",
    "Bank account seeded with Aadhaar",
    "Previous year marks card",
    "Fee receipt / bonafide certificate from institute",
]


def parse_listing(html: str) -> list[dict]:
    """Pure parser for the All-Scholarships page. Returns one dict per scheme."""
    tree = LexborHTMLParser(html)
    out: list[dict] = []
    for item in tree.css("div.accordion-item"):
        button = item.css_first(".accordion-button")
        ministry = button.text(strip=True) if button else ""
        for row in item.css("div.row"):
            h6 = row.css_first("h6")
            if not h6:
                continue
            name = re.sub(r"\s+", " ", h6.text(strip=True))
            spans = [re.sub(r"\s+", " ", s.text(strip=True)) for s in row.css("span")]
            student_span = next((s for s in spans if s.lower().startswith("student application")), "")
            links = {a.text(strip=True).lower(): a.attributes.get("href") or "" for a in row.css("a")}
            guideline = links.get("specifications") or links.get("guidelines") or ""
            out.append(
                {
                    "name": name,
                    "ministry": ministry,
                    "status_text": student_span,
                    "deadline": parse_date(student_span),
                    "is_open": "open till" in student_span.lower(),
                    "renewal_only": "renewal" in student_span.lower(),
                    "guideline_url": guideline if guideline.startswith("http") else "",
                    "faq_url": links.get("faq", ""),
                }
            )
    return out


def _name_rules(sch: Scholarship) -> None:
    name = sch.name
    low = name.lower()
    cats, ev = parse_categories(name)
    if cats != [ANY]:
        sch.categories, sch.evidence["category"] = cats, f"Scheme name: {name}"
    gender, _ = parse_gender(name)
    if gender != ANY:
        sch.gender, sch.evidence["gender"] = gender, f"Scheme name: {name}"
    tags, _ = parse_required_tags(name)
    if "covid-affected" in tags and "coaching" in low:
        tags.remove("covid-affected")  # coaching scheme is open to SC/OBC too
    sch.required_tags = tags

    levels = parse_levels(name)
    if "technical degree" in low:
        levels, sch.streams = ["ug"], list(TECHNICAL_STREAMS)
    elif "technical diploma" in low:
        levels, sch.streams = ["diploma"], list(TECHNICAL_STREAMS)
    if "top class education in schools" in low or "means cum merit" in low:
        levels = ["school"]
    if "nts-ug" in low:
        levels = ["ug"]
    if "nts-pg" in low or "post graduate scholarship" in low:
        levels = ["pg"]
    if "jrf" in low:
        levels = ["phd"]
    elif "fellowship" in low and not levels:
        levels = ["pg", "phd"]
    sch.levels = levels

    if "icar" in low:
        sch.streams = ["agriculture"]
        sch.conditions.append("Only for students admitted through the ICAR entrance/counselling")
    if "statistical institut" in low:
        sch.streams = ["statistics"]
        sch.conditions.append("Only for students of the Indian Statistical Institute")
    if "scholarship for college and university students" in low:
        sch.conditions.append("Must be above the 80th percentile of your Class 12 board results")
    if "renewable energy" in low:
        sch.streams = ["engineering", "science"]
        sch.conditions.append("Research fellowship in renewable energy (selected institutes)")
    if "top class" in low:
        sch.conditions.append("Must be studying in an institute notified as 'Top Class' for this scheme")
    if "coaching" in low:
        sch.conditions.append("Free coaching for competitive exams, not a fee scholarship")
    if "ner" in re.findall(r"[a-z]+", low) or "ishan uday" in low or "north east" in low:
        sch.states = list(NORTH_EAST)
    if "jammu kashmir" in low or "j&k" in low:
        sch.states = ["Jammu and Kashmir", "Ladakh"]
    if "merit based" in low and not sch.min_marks_percent:
        sch.conditions.append("Merit based: selection depends on marks")


def build_records(rows: list[dict], fetched_at: str) -> list[Scholarship]:
    records = []
    for row in rows:
        sid = "nsp-" + hashlib.sha1(row["name"].encode()).hexdigest()[:10]
        sch = Scholarship(
            id=sid,
            name=re.sub(r"\s*\((Merit|Welfare) Based Scheme\)\s*$", "", row["name"]).strip(),
            provider=row["ministry"] or "Government of India",
            source="nsp",
            type="central",
            source_url=LISTING_URL,
            fetched_at=fetched_at,
            apply_url=APPLY_URL,
            guideline_url=row["guideline_url"],
            deadline=row["deadline"],
            deadline_note=row["status_text"],
            documents=list(STANDARD_DOCS),
            rules_from="official-text",
        )
        _name_rules(sch)
        if row.get("renewal_only"):
            sch.conditions.append("Open for renewal applications only this year")
        records.append(sch)
    return records


async def scrape(client: httpx.AsyncClient, fetched_at: str, *, with_pdfs: bool = True) -> list[Scholarship]:
    html = await get_text(client, LISTING_URL, retries=2)
    rows = parse_listing(html)
    if not rows:
        raise RuntimeError("NSP listing parsed to zero schemes (page layout changed?)")
    records = build_records(rows, fetched_at)
    if with_pdfs:
        from ..pdf_rules import enrich_from_pdfs

        await enrich_from_pdfs(client, records)
    for r in records:
        if not r.eligibility_text:
            r.eligibility_text = clean_text(r.name)
    LOGGER.info("NSP: %d schemes", len(records))
    return records
