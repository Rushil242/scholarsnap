"""Read NSP guideline PDFs and pull out eligibility numbers, with quoted evidence.

Two passes, both offline from the user's request (run by the Scout during refresh):
1. Regex over the PDF text (income cap, award amount, minimum marks, levels).
2. Optional LLM pass for what regex missed (documents list, amount wording). Every
   LLM value must come with a quote that is found verbatim in the PDF text, or it is
   dropped. Results are cached per PDF so each PDF is read once.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import os
import re
from pathlib import Path

import httpx

from . import llm
from .http import get_bytes
from .models import Scholarship
from .rules import (
    _AMOUNT,
    clean_text,
    money_to_inr,
    parse_income_cap,
    parse_levels,
    parse_min_marks,
)

LOGGER = logging.getLogger("scholarsnap.pdf")
CACHE_DIR = Path(os.getenv("SCHOLARSNAP_CACHE_DIR", Path(__file__).resolve().parent.parent / "data" / "cache"))
MAX_PAGES = 12


def pdf_to_text(data: bytes) -> str:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    parts = []
    for page in reader.pages[:MAX_PAGES]:
        try:
            parts.append(page.extract_text() or "")
        except Exception:  # noqa: BLE001 - one bad page should not lose the rest
            continue
    return re.sub(r"[ \t]+", " ", "\n".join(parts))


_PERIODIC = re.compile(
    r"(?:rs\.?|inr|₹)\s*/?-?\s*(\d{1,3}(?:,\d{2,3})+|\d+(?:\.\d+)?)\s*/?-?\s*(lakhs?|lakh)?\s*/?-?\s*"
    r"(per\s+(?:annum|year|month)|p\.?\s?[am]\.?\b|pm\b|/\s*(?:year|month|annum)|each\s+year|per\s+student)",
    re.I,
)


def amount_from_text(text: str) -> tuple[str, int | None, str]:
    """Award amount stated with a period (per annum / per month). Returns (phrase, max_inr_per_year, evidence)."""
    best: tuple[str, int | None, str] = ("", None, "")
    for m in _PERIODIC.finditer(text):
        ctx = text[max(0, m.start() - 160): m.start()].lower()
        if re.search(r"income|ceiling|limit|not\s+exceed|salary|earning", ctx):
            continue
        value = money_to_inr(m.group(1), m.group(2))
        if not value or value < 200 or value > 30_00_000:
            continue
        period = m.group(3).lower()
        yearly = value * 12 if ("month" in period or re.match(r"p\.?\s?m|pm", period)) else value
        phrase = re.sub(r"\s+", " ", m.group(0)).strip()
        evidence = re.sub(r"\s+", " ", text[max(0, m.start() - 80): m.end() + 40]).strip()
        if best[1] is None or yearly > best[1]:
            best = (phrase, yearly, evidence)
    return best


def regex_rules(text: str) -> dict:
    flat = clean_text(text)
    out: dict = {}
    cap, ev = parse_income_cap(flat)
    if cap:
        out["income_cap_inr"], out["income_quote"] = cap, ev
    phrase, yearly, ev = amount_from_text(flat)
    if phrase:
        out["amount_text"], out["amount_inr_max"], out["amount_quote"] = phrase, yearly, ev
    marks, ev = parse_min_marks(flat)
    if marks:
        out["min_marks"], out["marks_quote"] = marks, ev
    levels = parse_levels(flat)
    if "ug" in levels and "class11-12" in levels:
        levels.remove("class11-12")  # "passed class 12" is a prerequisite, not a target level
    if "school" in levels and any(l in levels for l in ("diploma", "ug", "pg")):
        levels.remove("school")  # "class X marks" is a prerequisite too
    out["levels"] = levels
    return out


_LLM_SYSTEM = (
    "You extract scholarship eligibility facts from Indian government guideline text. "
    "Return ONLY JSON. Every value must be supported by a short quote copied EXACTLY from the text. "
    "If a fact is not in the text, use null. Never guess."
)
_LLM_PROMPT = """Scheme: {name}
Return JSON with keys:
"income_cap_inr": integer annual family income ceiling in rupees or null, "income_quote": exact quote or null,
"amount_text": short award amount phrase (e.g. "Rs 50,000 per annum") or null, "amount_quote": exact quote or null,
"min_marks": number percent or null, "marks_quote": exact quote or null,
"documents": list of up to 8 required documents mentioned in the text (short names), [] if none.

Text:
\"\"\"{text}\"\"\""""


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def quote_is_grounded(quote: str | None, text: str) -> bool:
    """True if `quote` (ignoring spacing/punctuation) appears in the source text."""
    q = _norm(quote or "")
    return len(q) >= 12 and q in _norm(text)


async def llm_rules(name: str, text: str) -> dict:
    snippet = text[:9000]
    res = await llm.complete(
        [{"role": "system", "content": _LLM_SYSTEM}, {"role": "user", "content": _LLM_PROMPT.format(name=name, text=snippet)}],
        budget_s=40.0,
        per_call_timeout_s=25.0,
        max_tokens=1200,
    )
    if not res or not res.data:
        return {}
    d, out = res.data, {"llm_model": res.model}
    if isinstance(d.get("income_cap_inr"), (int, float)) and quote_is_grounded(d.get("income_quote"), snippet):
        cap = int(d["income_cap_inr"])
        if 10_000 <= cap <= 5_00_00_000:
            out["income_cap_inr"], out["income_quote"] = cap, d["income_quote"]
    if d.get("amount_text") and quote_is_grounded(d.get("amount_quote"), snippet):
        out["amount_text"], out["amount_quote"] = str(d["amount_text"])[:80], d["amount_quote"]
    if isinstance(d.get("min_marks"), (int, float)) and quote_is_grounded(d.get("marks_quote"), snippet):
        if 30 <= float(d["min_marks"]) <= 99:
            out["min_marks"], out["marks_quote"] = float(d["min_marks"]), d["marks_quote"]
    docs = d.get("documents")
    if isinstance(docs, list):
        out["documents"] = [str(x)[:80] for x in docs if isinstance(x, str) and x.strip()][:8]
    return out


def _cache_path() -> Path:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return CACHE_DIR / "pdf_rules.json"


def _load_cache() -> dict:
    try:
        return json.loads(_cache_path().read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_cache(cache: dict) -> None:
    tmp = _cache_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=1))
    tmp.replace(_cache_path())


async def rules_for_pdf(client: httpx.AsyncClient, url: str, name: str, cache: dict, *, use_llm: bool) -> dict:
    try:
        data = await get_bytes(client, url, retries=1)
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("PDF fetch failed %s: %s", url, type(exc).__name__)
        return cache.get(url, {}).get("rules", {})
    digest = hashlib.sha1(data).hexdigest()
    cached = cache.get(url)
    if cached and cached.get("sha1") == digest and (cached.get("llm_done") or not use_llm):
        return cached["rules"]
    try:
        text = await asyncio.to_thread(pdf_to_text, data)
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("PDF parse failed %s: %s", url, type(exc).__name__)
        return {}
    rules = regex_rules(text)
    rules["rules_from"] = "pdf-regex"
    llm_done = False
    if use_llm and llm.is_configured():
        extra = await llm_rules(name, text)
        llm_done = bool(extra)
        for key, value in extra.items():
            if key == "documents" or key not in rules:
                rules[key] = value
                if key != "documents" and key != "llm_model":
                    rules["rules_from"] = "pdf-regex+llm"
    cache[url] = {"sha1": digest, "rules": rules, "llm_done": llm_done}
    return rules


def apply_pdf_rules(sch: Scholarship, rules: dict) -> None:
    if not rules:
        return
    if rules.get("income_cap_inr") and sch.max_family_income_inr is None:
        sch.max_family_income_inr = int(rules["income_cap_inr"])
        sch.evidence["income"] = rules.get("income_quote", "")
    if rules.get("amount_text") and not sch.amount_text:
        sch.amount_text = rules["amount_text"]
        sch.amount_inr_max = rules.get("amount_inr_max")
        if sch.amount_inr_max is None:
            m = _AMOUNT.search(rules["amount_text"])
            sch.amount_inr_max = money_to_inr(m.group(1), m.group(2)) if m else None
        sch.evidence["amount"] = rules.get("amount_quote", "")
    if rules.get("min_marks") and sch.min_marks_percent is None:
        sch.min_marks_percent = float(rules["min_marks"])
        sch.evidence["marks"] = rules.get("marks_quote", "")
    if not sch.levels and rules.get("levels"):
        sch.levels = list(rules["levels"])
    docs = rules.get("documents") or []
    for doc in docs:
        if _norm(doc) not in {_norm(d) for d in sch.documents}:
            sch.documents.append(doc)
    sch.rules_from = rules.get("rules_from", sch.rules_from)


async def enrich_from_pdfs(client: httpx.AsyncClient, records: list[Scholarship], *, use_llm: bool | None = None) -> None:
    if use_llm is None:
        use_llm = os.getenv("SCHOLARSNAP_PDF_LLM", "true").lower() not in {"0", "false", "no"}
    cache = _load_cache()
    by_url: dict[str, list[Scholarship]] = {}
    for r in records:
        if r.guideline_url.lower().endswith(".pdf"):
            by_url.setdefault(r.guideline_url, []).append(r)
    sem = asyncio.Semaphore(4)

    async def one(url: str, group: list[Scholarship]) -> None:
        async with sem:
            rules = await rules_for_pdf(client, url, group[0].name, cache, use_llm=use_llm)
        if len(group) > 1:
            # One PDF covers several schemes with different limits; numbers can't be
            # attributed to a single scheme safely, so only share documents/levels.
            shared = {k: v for k, v in rules.items() if k in {"documents", "levels", "rules_from"}}
            for sch in group:
                apply_pdf_rules(sch, shared)
                sch.conditions.append("Income limit and amount differ by scheme: see the official guidelines PDF")
        else:
            apply_pdf_rules(group[0], rules)

    await asyncio.gather(*(one(u, g) for u, g in by_url.items()))
    _save_cache(cache)
