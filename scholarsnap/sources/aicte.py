"""AICTE student development schemes page — award amounts for AICTE schemes.

NSP already lists the AICTE schemes with live deadlines; this page adds the official
award amounts ("@ Rs 50000 ... each year") and the GATE/GPAT PG scholarship, which is
not on NSP.
"""

from __future__ import annotations

import logging
import re

import httpx
from selectolax.lexbor import LexborHTMLParser

from ..models import Scholarship
from ..pdf_rules import amount_from_text
from ..rules import parse_amount_max, parse_required_tags
from ..http import get_text

LOGGER = logging.getLogger("scholarsnap.aicte")
URL = "https://www.aicte.gov.in/schemes/students-development-schemes"
_HEADINGS = {
    "pragati": r"^PRAGATI SCHOLARSHIP",
    "saksham": r"^SAKSHAM SCHOLARSHIP",
    "swanath": r"SWANATH SCHOLARSHIP SCHEME",
    "sss-jk": r"^SPECIAL SCHOLARSHIP SCHEME FOR THE STUDENTS OF UNION TERRITORIES",
    "pg": r"^PG Scholarship$",
}


def parse_page(html: str) -> dict[str, str]:
    """Return {scheme_key: description text} for the schemes we know."""
    tree = LexborHTMLParser(html)
    for node in tree.css("script,style,nav,header,footer"):
        node.decompose()
    lines = [l.strip() for l in (tree.body.text(separator="\n") if tree.body else "").split("\n") if l.strip()]
    out: dict[str, str] = {}
    for i, line in enumerate(lines):
        for key, pat in _HEADINGS.items():
            if key not in out and re.search(pat, line, re.I):
                out[key] = " ".join(lines[i: i + 7])
    return out


def amount_for(text: str) -> tuple[str, int | None]:
    m = re.search(r"(?:@|of)\s*Rs\.?\s*([\d,]+)\s*/?-?\s*(?:as\s+incidentals\s+)?(per\s+annum|each\s+year|PM)?", text, re.I)
    if not m:
        phrase, yearly, _ = amount_from_text(text)
        return phrase, yearly
    value = int(m.group(1).replace(",", ""))
    per = (m.group(2) or "each year").strip()
    yearly = value * 12 if per.upper() == "PM" else value
    return f"Rs {value:,} {'per month' if per.upper() == 'PM' else 'per year'}", yearly


async def fetch_blocks(client: httpx.AsyncClient) -> dict[str, str]:
    return parse_page(await get_text(client, URL, retries=1))


def records_from_blocks(blocks: dict[str, str], fetched_at: str) -> list[Scholarship]:
    """Only the PG scholarship becomes its own record; the rest enrich NSP records."""
    records = []
    if "pg" in blocks:
        text = blocks["pg"]
        phrase, yearly = amount_for(text)
        records.append(Scholarship(
            id="aicte-pg-gate",
            name="AICTE PG Scholarship (GATE/GPAT qualified)",
            provider="All India Council for Technical Education",
            source="aicte",
            type="central",
            source_url=URL,
            fetched_at=fetched_at,
            apply_url="https://pgscholarship.aicte.gov.in/",
            levels=["pg"],
            streams=["engineering", "pharmacy", "architecture"],
            conditions=["Must be GATE/GPAT qualified and admitted to M.E./M.Tech/M.Arch/M.Pharm in an AICTE-approved institute",
                        "Paid via the institute; no fixed annual deadline"],
            amount_text=phrase or "Rs 12,400 per month",
            amount_inr_max=yearly or parse_amount_max(text),
            deadline=None,
            deadline_note="Applied through your institute after admission",
            eligibility_text=text,
            evidence={"amount": text[:200]},
            rules_from="official-text",
            documents=["GATE/GPAT scorecard", "Admission letter", "Aadhaar-linked bank account"],
        ))
    LOGGER.info("AICTE: %d blocks", len(blocks))
    return records


def enrich_nsp(records: list[Scholarship], blocks: dict[str, str]) -> None:
    """Fill official AICTE amounts into the matching NSP records."""
    for sch in records:
        low = sch.name.lower()
        for key in ("pragati", "saksham", "swanath"):
            if key in low and key in blocks:
                phrase, yearly = amount_for(blocks[key])
                if phrase:
                    sch.amount_text, sch.amount_inr_max = phrase, yearly
                    sch.evidence["amount"] = "AICTE: " + blocks[key][:220]
        if "swanath" in low and "swanath" in blocks:
            tags, ev = parse_required_tags(blocks["swanath"])
            if tags:
                sch.required_tags = sorted(set(sch.required_tags) | set(tags))
                sch.evidence["special"] = "AICTE: " + ev
        if "jammu kashmir" in low and "sss-jk" in blocks and "100000" in blocks["sss-jk"].replace(",", ""):
            sch.amount_text = "Up to Rs 1,00,000 maintenance + academic fee (Rs 30,000–3,00,000 by course) per year"
            sch.amount_inr_max = 4_00_000
            sch.evidence["amount"] = "AICTE: " + blocks["sss-jk"][:260]
