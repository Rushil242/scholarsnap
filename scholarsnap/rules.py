"""Turn official eligibility text into structured rules, with the quoted evidence.

Pure functions, no network. Every parser returns the value plus the exact text it
came from, so a rule is never stated without its source.
"""

from __future__ import annotations

import html
import re

from .models import ANY

_WS = re.compile(r"\s+")


def clean_text(raw: str | None) -> str:
    """Strip HTML tags/entities and collapse whitespace."""
    if not raw:
        return ""
    text = re.sub(r"<\s*(br|/p|/li|/div|/h\d)[^>]*>", ". ", raw, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text).replace("\xa0", " ")
    text = _WS.sub(" ", text).strip()
    return re.sub(r"(\.\s*){2,}", ". ", text)


def _sentence_around(text: str, start: int, end: int, width: int = 90) -> str:
    left = max(0, start - width)
    right = min(len(text), end + width)
    return _WS.sub(" ", text[left:right]).strip(" .,;")


# ------------------------------------------------------------------ amounts --
_NUM = r"(\d{1,3}(?:,\d{2,3})+|\d+(?:\.\d+)?)"
_UNIT = r"(lakhs?|lacs?|lakh|l\b|crores?|k\b|thousand)?"


def money_to_inr(number: str, unit: str | None) -> int | None:
    try:
        value = float(number.replace(",", ""))
    except ValueError:
        return None
    unit = (unit or "").lower()
    if unit.startswith(("lakh", "lac")) or unit == "l":
        value *= 100_000
    elif unit.startswith("crore"):
        value *= 10_000_000
    elif unit in {"k", "thousand"}:
        value *= 1_000
    return int(round(value))


# ------------------------------------------------------------------- income --
_INCOME_CAP = re.compile(
    r"income[^.;:]{0,90}?"
    r"(?:not\s+(?:be\s+)?(?:more|exceed\w*|above|greater)\s*(?:than)?|less\s+than|lower\s+than|below|"
    r"up\s*to|upto|<=|≤|<|under|within|maximum\s+of|max\.?|ceiling\s+of|does\s+not\s+exceed|should\s+not\s+exceed|"
    r"not\s+exceeding|of\s+less\s+than|of\s+up\s*to|limit\s+of|is\s+less\s+than|is\s+below)"
    r"[^\d₹]{0,25}(?:rs\.?|inr|₹)?\s*/?-?\s*" + _NUM + r"\s*/?-?\s*" + _UNIT,
    re.I,
)
_INCOME_RANGE = re.compile(
    r"income\s*(?:of\s*)?(?:between\s*)?(?:rs\.?|₹)?\s*>?\s*" + _NUM + r"\s*" + _UNIT
    + r"\s*(?:to|-|and)\s*(?:rs\.?|₹)?\s*<?\s*" + _NUM + r"\s*" + _UNIT,
    re.I,
)


def parse_income_cap(text: str) -> tuple[int | None, str]:
    """Largest family-income ceiling stated in `text` (lenient when several apply)."""
    caps: list[tuple[int, str]] = []
    for m in _INCOME_CAP.finditer(text):
        value = money_to_inr(m.group(1), m.group(2))
        if value is None:
            continue
        if value < 100 and not m.group(2):  # "2.5" with the unit missing; only trust if lakh nearby
            if re.search(r"lakh|lac", text[m.end(): m.end() + 12], re.I):
                value *= 100_000
            else:
                continue
        if 10_000 <= value <= 5_00_00_000:
            caps.append((value, _sentence_around(text, m.start(), m.end())))
    for m in _INCOME_RANGE.finditer(text):
        hi = money_to_inr(m.group(3), m.group(4) or m.group(2))
        if hi and 10_000 <= hi <= 5_00_00_000:
            caps.append((hi, _sentence_around(text, m.start(), m.end())))
    if not caps:
        return None, ""
    best = max(caps, key=lambda c: c[0])
    return best


# ---------------------------------------------------------------- categories --
# (case-sensitive abbreviations, case-insensitive long forms)
_CAT_PATTERNS = {
    "SC": (r"\bSCs?\b|\bSC/ST\b|\bScs\b", r"scheduled\s+castes?\b|\bdalit"),
    "ST": (r"\bSTs?\b|\bSC/ST\b", r"scheduled\s+tribes?\b|\btribal\s+(students|communit)|\badivasi"),
    "OBC": (r"\bOBCs?\b|\bEBCs?\b|\bBCs?\b", r"other\s+backward\s+class|\bbackward\s+classes\s+(students|communit)"),
    "EWS": (r"\bEWS\b", r"economically\s+weaker\s+section"),
    "Minority": (r"(?!x)x", r"\bminorit(?:y|ies)\b|\bmuslim|\bchristian|\bsikh\b|\bbuddhist|\bjain\b|\bparsi\b"),
    "DNT": (r"\bDNTs?\b|\bNT/SNT\b|\bNTSNT\b", r"de-?notified|nomadic"),
}


def parse_categories(text: str) -> tuple[list[str], str]:
    found: list[str] = []
    evidence = ""
    for cat, (short, long) in _CAT_PATTERNS.items():
        m = re.search(short, text) or re.search(long, text, re.I)
        if m:
            found.append(cat)
            evidence = evidence or _sentence_around(text, m.start(), m.end(), 60)
    if "DNT" in found and "OBC" not in found:
        found.append("OBC")  # DNT schemes on NSP are run with OBC/EBC
    if not found or re.search(r"(without|irrespective of|no)\s+(any\s+)?(caste|category)", text, re.I):
        return [ANY], evidence
    if re.search(r"\b(all|any)\s+categor(y|ies)\b|\bgeneral\s+category\b", text, re.I) and len(found) == 0:
        return [ANY], evidence
    return found, evidence


# ------------------------------------------------------------------- gender --
_SOFT = re.compile(r"preferen|priorit|encourag|weightage|special\s+consideration|reserved|seats\s+for|% of", re.I)


def _is_soft(text: str, start: int, end: int) -> bool:
    """True when the match sits in a 'preference to ...' clause rather than a requirement."""
    window = text[max(0, start - 70): end + 10]
    return bool(_SOFT.search(window))


def parse_gender(text: str) -> tuple[str, str]:
    m = next((m for m in re.finditer(r"\b(girls?|women|female|daughters?|girl\s+child|mahila|beti)\b", text, re.I)
              if not _is_soft(text, m.start(), m.end())), None)
    if not m:
        return ANY, ""
    if re.search(r"boys?\s+(and|&|or)\s+girls?|girls?\s+(and|&|or)\s+boys?|both\s+(male|boys)|for\s+all", text, re.I):
        return ANY, ""
    return "Female", _sentence_around(text, m.start(), m.end(), 60)


# -------------------------------------------------------------------- marks --
_MARKS = re.compile(
    r"(?:minimum|at\s+least|not\s+less\s+than|scored?|securing|secured|with|above|of)\s*(?:of\s*)?"
    r"(\d{2}(?:\.\d+)?)\s*%\s*(?:marks|aggregate|in|or\s+above|and\s+above)?",
    re.I,
)


_MARKS_SUFFIX = re.compile(r"(\d{2}(?:\.\d+)?)\s*%\s*(?:marks|aggregate|for\s+\w+|in\s+(?:class|the|previous|12|10))", re.I)


def parse_min_marks(text: str) -> tuple[float | None, str]:
    values = []
    for m in list(_MARKS.finditer(text)) + list(_MARKS_SUFFIX.finditer(text)):
        v = float(m.group(1))
        around = text[max(0, m.start() - 60): m.end() + 40].lower()
        if not 30 <= v <= 99 or re.search(r"disab|handicap|percentile|reserv|seats|slots|attendance", around):
            continue
        if not re.search(r"mark|aggregate|percentage|scored|cgpa|grade", around):
            continue
        values.append((v, _sentence_around(text, m.start(), m.end(), 60)))
    if not values:
        return None, ""
    return min(values, key=lambda x: x[0])  # lenient: lowest bar stated


# ------------------------------------------------------------------- levels --
_LEVEL_PATTERNS = [
    ("phd", r"\bph\.?\s?d\b|doctoral|\bjrf\b|\bsrf\b|research\s+fellow"),
    ("pg", r"post[\s-]?graduat|\bPG\b|master|\bm\.?\s?tech\b|\bm\.?\s?sc\b|\bmba\b|\bmca\b|\bm\.?\s?a\b|\bm\.?e\.|\bllm\b|\bm\.?\s?pharm"),
    ("ug", r"under[\s-]?graduat|\bUG\b|graduation|degree|bachelor|\bb\.?\s?tech\b|\bb\.?e\.|\bmbbs\b|\bb\.?\s?sc\b|\bb\.?\s?com\b|\bbca\b|\bbba\b|\bllb\b|\bb\.?\s?pharm|college\s+and\s+university|\bb\.?\s?a\b"),
    ("diploma", r"diploma|polytechnic|\biti\b"),
    ("class11-12", r"class\s*(xi|xii|11|12)|\b(11th|12th)\b|puc\b|pre[\s-]?university|higher\s+secondary|intermediate"),
    ("school", r"class\s*(?:[1-9]|10)\b(?!\s*%)|pre[\s-]?matric|\bschool\s+students|\bclasses?\s+[1-9]"),
]


def parse_levels(text: str) -> list[str]:
    found = [lvl for lvl, pat in _LEVEL_PATTERNS if re.search(pat, text, re.I)]
    if re.search(r"post[\s-]?matric", text, re.I):
        found = sorted(set(found) | {"class11-12", "diploma", "ug", "pg", "phd"} - {"school"})
    if re.search(r"college\s+and\s+universit", text, re.I):
        found = sorted(set(found) | {"ug", "pg"})
    if re.search(r"higher\s+education|college\s+students|class\s*11\s+and\s+above", text, re.I):
        found = sorted(set(found) | {"class11-12", "diploma", "ug", "pg"} if "11" in text else set(found) | {"ug", "pg"})
    order = ["school", "class11-12", "diploma", "ug", "pg", "phd"]
    return [lvl for lvl in order if lvl in set(found)]


# --------------------------------------------------------------------- tags --
_TAGS = {
    "disability": r"disabilit|differently[\s-]?abled|specially[\s-]?abled|\bPwD\b|divyang|handicap|benchmark\s+disab",
    "orphan": r"\borphans?\b",
    "police-ward": r"police\s+personnel|armed\s+police|\bCAPF\b|assam\s+rifles|para[\s-]?military",
    "defence-ward": r"ex-?servicem|armed\s+forces|defen[cs]e\s+(personnel|students)|\bsainik\b|\bwards\s+of\s+(army|navy|air)",
    "railway-ward": r"railway\s+protection|ministry\s+of\s+railways|\bRPF\b|\bRPSF\b",
    "worker-ward": r"beedi|cine\s+workers|\biomc\b|\blsdm\b|construction\s+workers|unclean\s+occupation|taxi\s+drivers|weavers|fishermen|meenugarara|agri(?:cultural)?\s+labou?r",
    "farmer-ward": r"farmers?['’]?\s+(children|wards)|raitha",
    "single-girl-child": r"single\s+girl\s+child",
    "covid-affected": r"covid|pm\s+cares",
    "hiv-leprosy": r"\bhiv\b|lepros|leprasy",
    "transgender": r"transgender",
}


def parse_required_tags(text: str) -> tuple[list[str], str]:
    tags, evidence = [], ""
    for tag, pattern in _TAGS.items():
        m = next((m for m in re.finditer(pattern, text, re.I) if not _is_soft(text, m.start(), m.end())), None)
        if m:
            tags.append(tag)
            evidence = evidence or _sentence_around(text, m.start(), m.end(), 60)
    return tags, evidence


# -------------------------------------------------------------------- dates --
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}


def parse_date(text: str) -> str | None:
    """Parse dd-mm-yyyy, dd/mm/yyyy, '31 December 2026', 'December 31, 2026' to ISO."""
    if not text:
        return None
    m = re.search(r"(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})", text)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", text)
    if m:
        return m.group(0)
    m = re.search(r"(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3,9})[,\s]+(\d{4})", text)
    if m and m.group(2)[:3].lower() in _MONTHS:
        return f"{int(m.group(3)):04d}-{_MONTHS[m.group(2)[:3].lower()]:02d}-{int(m.group(1)):02d}"
    m = re.search(r"([A-Za-z]{3,9})\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})", text)
    if m and m.group(1)[:3].lower() in _MONTHS:
        return f"{int(m.group(3)):04d}-{_MONTHS[m.group(1)[:3].lower()]:02d}-{int(m.group(2)):02d}"
    return None


# ------------------------------------------------------------------ amounts --
_AMOUNT = re.compile(r"(?:rs\.?|inr|₹)\s*/?-?\s*" + _NUM + r"\s*/?-?\s*" + _UNIT, re.I)


def parse_amount_max(text: str) -> int | None:
    values = []
    for m in _AMOUNT.finditer(text):
        v = money_to_inr(m.group(1), m.group(2))
        # Ignore numbers that are income limits rather than awards.
        context = text[max(0, m.start() - 150): m.start()].lower()
        if v and 500 <= v <= 50_00_000 and not re.search(r"income|ceiling|limit|not exceed", context):
            values.append(v)
    return max(values) if values else None


def first_amount_phrase(text: str) -> str:
    """Short human phrase around the first award amount, e.g. 'Rs. 50,000 per annum'."""
    for m in _AMOUNT.finditer(text):
        context = text[max(0, m.start() - 150): m.start()].lower()
        if re.search(r"income|ceiling|limit|not exceed", context):
            continue
        tail = text[m.end(): m.end() + 40]
        per = re.match(r"\s*/?-?\s*(per\s+(annum|year|month)|p\.?\s?[am]\.?|/\s*(year|month|annum)|each\s+year|for\s+\d\s+years?)", tail, re.I)
        return _WS.sub(" ", (m.group(0) + (per.group(0) if per else "")).strip())
    return ""


def apply_text_rules(sch, text: str, *, rules_from: str) -> None:
    """Fill any rule fields of `sch` still at their defaults from free text."""
    text = clean_text(text)
    if not text:
        return
    if sch.max_family_income_inr is None:
        cap, ev = parse_income_cap(text)
        if cap:
            sch.max_family_income_inr, sch.evidence["income"] = cap, ev
    if sch.categories == [ANY]:
        cats, ev = parse_categories(text)
        if cats != [ANY]:
            sch.categories, sch.evidence["category"] = cats, ev
    if sch.gender == ANY:
        g, ev = parse_gender(text)
        if g != ANY:
            sch.gender, sch.evidence["gender"] = g, ev
    if sch.min_marks_percent is None:
        mk, ev = parse_min_marks(text)
        if mk:
            sch.min_marks_percent, sch.evidence["marks"] = mk, ev
    if not sch.levels:
        sch.levels = parse_levels(text)
    if not sch.required_tags:
        tags, ev = parse_required_tags(text)
        if tags:
            sch.required_tags, sch.evidence["special"] = tags, ev
    if sch.amount_inr_max is None:
        sch.amount_inr_max = parse_amount_max(text)
    if not sch.amount_text:
        sch.amount_text = first_amount_phrase(text)
    if not sch.rules_from:
        sch.rules_from = rules_from
