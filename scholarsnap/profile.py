"""Student profile extraction: deterministic parser first, LLM only to fill gaps.

The regex parser handles the common one-liners in ~1 ms and is what tests pin down.
The LLM (time-boxed) is only asked for fields the parser could not find, and every
value it returns is validated against the same vocab before use.
"""

from __future__ import annotations

import re

from . import llm
from .models import Profile
from .rules import money_to_inr
from .vocab import STATES, canonical_state, find_states, find_streams

# ------------------------------------------------------------------ state ----
_UPPER_SHORT = {"UP": "Uttar Pradesh", "AP": "Andhra Pradesh", "MP": "Madhya Pradesh", "TN": "Tamil Nadu",
                "KA": "Karnataka", "WB": "West Bengal", "HP": "Himachal Pradesh", "UK": "Uttarakhand",
                "JK": "Jammu and Kashmir", "J&K": "Jammu and Kashmir"}


def parse_state(text: str) -> str | None:
    states = find_states(text)
    if states:
        return states[0]
    for short, state in _UPPER_SHORT.items():
        if re.search(r"(?<![A-Za-z])" + re.escape(short) + r"(?![A-Za-z])", text):
            return state
    return None


# ----------------------------------------------------------------- income ----
_INCOME_RE = re.compile(
    r"(?P<prefix>under|below|less\s+than|upto|up\s+to|within|<|max(?:imum)?|around|about|approx\.?|~)?\s*"
    r"(?:rs\.?|inr|₹)?\s*(?P<num>\d{1,3}(?:,\d{2,3})+|\d+(?:\.\d+)?)\s*"
    r"(?P<unit>lakhs?|lacs?|lakh|lpa|l\b|k\b|thousand|crores?)?",
    re.I,
)


def parse_income(text: str) -> int | None:
    lower = text.lower()
    best: int | None = None
    for m in _INCOME_RE.finditer(text):
        unit = (m.group("unit") or "").lower()
        num = m.group("num")
        ctx = lower[max(0, m.start() - 40): m.end() + 25]
        if not unit and re.match(r"\s*(st|nd|rd|th)\b|\s*(yr|year|sem)", lower[m.end(): m.end() + 6]):
            continue  # "1st yr", "2 year" are not money
        if not unit and not re.search(r"income|earn|salary|aay|kamai", ctx):
            continue
        if not unit and "," not in num and float(num) < 1000:
            # "income 2.5" (lakh implied) is common; "3rd year 85%" is not income.
            if re.search(r"income|aay", ctx) and float(num) <= 50 and "%" not in lower[m.end(): m.end() + 2]:
                unit = "lakh"
            else:
                continue
        if unit == "lpa":
            unit = "lakh"
        if re.search(r"%|percent|cgpa|marks", lower[m.end(): m.end() + 10]):
            continue
        value = money_to_inr(num, unit)
        if value is None or value < 5_000 or value > 10_00_00_000:
            continue
        if m.group("prefix") and m.group("prefix").lower().strip() in {"under", "below", "less than", "<"}:
            value -= 1
        # Prefer the number next to the word "income".
        if re.search(r"income|aay|earn|salary", ctx):
            return value
        best = best if best is not None else value
    return best


# --------------------------------------------------------------- category ----
def parse_category(text: str) -> tuple[str | None, bool | None]:
    category = None
    t = f" {text} "
    if re.search(r"\b(sc|s\.c\.|scheduled\s+caste|dalit)\b", t, re.I):
        category = "SC"
    elif re.search(r"\b(st|s\.t\.|scheduled\s+tribe|tribal|adivasi)\b", t, re.I) and not re.search(r"\d\s*st\b", t, re.I):
        category = "ST"
    elif re.search(r"\b(obc|bc|ebc|mbc|backward\s+class|obc-ncl|category\s*(1|2a|2b|3a|3b|i|ii))\b", t, re.I):
        category = "OBC"
    elif re.search(r"\b(ews|economically\s+weaker)\b", t, re.I):
        category = "EWS"
    elif re.search(r"\b(general|gen|gm|open|unreserved|ur|oc|forward\s+caste|brahmin|no\s+caste\s+category)\b", t, re.I):
        category = "General"
    minority = True if re.search(r"\b(minority|muslim|christian|sikh|buddhist|jain|parsi|zoroastrian)\b", t, re.I) else None
    if minority and category is None:
        category = None  # religion alone doesn't tell caste category; ask only if needed
    return category, minority


# ----------------------------------------------------------------- gender ----
def parse_gender(text: str) -> str | None:
    if re.search(r"\b(girl|female|woman|women|daughter|beti|ladki|she|her|lady)\b", text, re.I):
        return "Female"
    if re.search(r"\b(boy|male|man|son|beta|ladka|he|his)\b", text, re.I):
        return "Male"
    if re.search(r"\b(transgender|trans|non-binary|nonbinary)\b", text, re.I):
        return "Other"
    return None


# ------------------------------------------------------------------ course ----
_COURSES = [
    # (regex, level, stream, label)
    (r"\bph\.?\s?d\b|doctorate|research\s+scholar", "phd", None, "PhD"),
    (r"\bm\.?\s?tech\b|\bm\.e\.?(?=\s|$|,)|(?-i:\bME\b)", "pg", "engineering", "M.Tech"),
    (r"\bmba\b|\bpgdm\b", "pg", "management", "MBA"),
    (r"\bmca\b", "pg", "computer-applications", "MCA"),
    (r"\bm\.?\s?sc\b", "pg", "science", "M.Sc"),
    (r"\bm\.?\s?com\b", "pg", "commerce", "M.Com"),
    (r"\bm\.?\s?pharm\b", "pg", "pharmacy", "M.Pharm"),
    (r"\bllm\b", "pg", "law", "LLM"),
    (r"(?-i:\bM\.A\b|\bMA\b)|\bm\.a\.", "pg", "arts", "M.A"),
    (r"\bmd\b|\bms\s+(ortho|surgery)", "pg", "medical", "MD/MS"),
    (r"\bb\.?\s?tech\b|\bb\.?e\.?\b(?=\s|$|,)|\bengineering\b", "ug", "engineering", "B.Tech/B.E."),
    (r"\bmbbs\b", "ug", "medical", "MBBS"),
    (r"\bbds\b|\bbams\b|\bbhms\b|\bnursing\b|\bb\.?\s?sc\s+nursing\b", "ug", "medical", "Medical/Nursing"),
    (r"\bb\.?\s?pharm\b", "ug", "pharmacy", "B.Pharm"),
    (r"\bb\.?\s?arch\b", "ug", "architecture", "B.Arch"),
    (r"\bbca\b", "ug", "computer-applications", "BCA"),
    (r"\bbba\b|\bbms\b", "ug", "management", "BBA"),
    (r"\bllb\b|\bla[wx]\b", "ug", "law", "LLB"),
    (r"\bb\.?\s?sc\b(?!\s+nursing)|\bbsc\b", "ug", "science", "B.Sc"),
    (r"\bb\.?\s?com\b", "ug", "commerce", "B.Com"),
    (r"\bb\.?\s?ed\b", "ug", "education", "B.Ed"),
    (r"(?-i:\bB\.A\b|\bBA\b)|\bb\.a\.", "ug", "arts", "B.A"),
    (r"\bdiploma\b|\bpolytechnic\b|\biti\b", "diploma", None, "Diploma"),
    (r"\b(puc|pre[\s-]?university|intermediate|class\s*(11|12|xi|xii)|1[12]th|plus\s*(one|two)|\+\s*[12])\b", "class11-12", None, "Class 11/12"),
    (r"\b(class\s*([1-9]|10)|[5-9]th\s+class|10th|sslc)\b", "school", None, "School"),
    (r"\b(post[\s-]?grad\w*|pg|masters?)\b", "pg", None, "PG"),
    (r"\b(under[\s-]?grad\w*|ug|graduation|degree|college|bachelor\w*)\b", "ug", None, "UG"),
]

_ORDINALS = {"first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3, "fourth": 4, "4th": 4,
             "fifth": 5, "5th": 5, "pehla": 1, "pehle": 1, "doosra": 2, "dusra": 2, "teesra": 3, "tisra": 3}


def parse_course(text: str) -> tuple[str | None, str | None, str | None, int | None]:
    level = stream = label = None
    for pattern, lvl, strm, lab in _COURSES:
        if re.search(pattern, text, re.I):
            level, stream, label = lvl, strm, lab
            break
    if stream is None:
        streams = find_streams(text)
        stream = streams[0] if streams else None
    year = None
    m = re.search(r"\b(first|second|third|fourth|fifth|1st|2nd|3rd|4th|5th|pehl[ae]|doosra|dusra|teesra|tisra)\s*(year|yr|saal|sal)\b", text, re.I)
    if m:
        year = _ORDINALS[m.group(1).lower()]
    else:
        m = re.search(r"\b(?:year|yr)\s*([1-5])\b", text, re.I)
        if m:
            year = int(m.group(1))
        else:
            m = re.search(r"\b(?:sem(?:ester)?)\s*([1-9]|10)\b", text, re.I)
            if m:
                year = (int(m.group(1)) + 1) // 2
    if level == "class11-12" and year is None:
        m = re.search(r"\b(11|12)(th)?\b", text)
        if m:
            year = 1 if m.group(1) == "11" else 2
    return level, stream, label, year


def parse_marks(text: str) -> float | None:
    m = re.search(r"(\d{2}(?:\.\d+)?)\s*(%|percent|percentage)", text, re.I)
    if m and 30 <= float(m.group(1)) <= 100:
        return float(m.group(1))
    m = re.search(r"(\d(?:\.\d+)?)\s*(cgpa|gpa|sgpa|pointer)", text, re.I) or re.search(r"(?:cgpa|gpa)\s*(?:of|is|:)?\s*(\d(?:\.\d+)?)", text, re.I)
    if m and 3 <= float(m.group(1)) <= 10:
        return round(float(m.group(1)) * 9.5, 1)
    return None


def parse_tags(text: str) -> list[str]:
    tags = []
    if re.search(r"\b(disabled|disability|pwd|differently[\s-]?abled|specially[\s-]?abled|handicap\w*|divyang|blind|deaf)\b", text, re.I):
        tags.append("disability")
    if re.search(r"\borphan\b", text, re.I):
        tags.append("orphan")
    if re.search(r"\b(ex-?servicem\w*|army|navy|air\s*force|defen[cs]e\s+personnel|soldier|jawan)\b", text, re.I):
        tags.append("defence-ward")
    if re.search(r"\bsingle\s+girl\s+child\b", text, re.I):
        tags.append("single-girl-child")
    if re.search(r"\b(farmer|kisan|raitha)\b", text, re.I):
        tags.append("farmer-ward")
    if re.search(r"\b(construction\s+worker|beedi|labou?rer|weaver|fisherm[ae]n|taxi\s+driver)\b", text, re.I):
        tags.append("worker-ward")
    if re.search(r"\b(covid|pm\s*cares)\b", text, re.I):
        tags.append("covid-affected")
    if re.search(r"\b(hiv|leprosy)\b", text, re.I):
        tags.append("hiv-leprosy")
    if re.search(r"\b(transgender|trans\s+woman|trans\s+man)\b", text, re.I):
        tags.append("transgender")
    return tags


def parse_profile(text: str) -> Profile:
    level, stream, label, year = parse_course(text)
    category, minority = parse_category(text)
    return Profile(
        state=parse_state(text),
        level=level,
        stream=stream,
        course=label,
        year=year,
        income_inr=parse_income(text),
        category=category,
        minority=minority,
        gender=parse_gender(text),
        marks_percent=parse_marks(text),
        tags=parse_tags(text),
    )


# ------------------------------------------------------------- LLM gap fill ----
_LLM_PROMPT = """A student described themselves (may be Hinglish or informal):
\"\"\"{text}\"\"\"
Return ONLY JSON with these keys (null if not stated, never guess):
{{"state": Indian state name, "level": one of ["class11-12","diploma","ug","pg","phd"],
"stream": one of ["engineering","medical","pharmacy","agriculture","law","management","computer-applications","science","commerce","arts","architecture","education"],
"year": integer, "income_inr": annual family income in rupees (integer), "category": one of ["SC","ST","OBC","EWS","General"],
"gender": one of ["Female","Male","Other"], "marks_percent": number}}"""


def _validated(data: dict) -> Profile:
    p = Profile()
    state = canonical_state(str(data.get("state") or ""))
    if state and state != "ANY" and state in STATES:
        p.state = state
    if data.get("level") in {"class11-12", "diploma", "ug", "pg", "phd"}:
        p.level = data["level"]
    if isinstance(data.get("stream"), str) and data["stream"] in {
        "engineering", "medical", "pharmacy", "agriculture", "law", "management", "computer-applications",
        "science", "commerce", "arts", "architecture", "education"}:
        p.stream = data["stream"]
    if isinstance(data.get("year"), int) and 1 <= data["year"] <= 6:
        p.year = data["year"]
    if isinstance(data.get("income_inr"), (int, float)) and 1_000 <= data["income_inr"] <= 10_00_00_000:
        p.income_inr = int(data["income_inr"])
    if data.get("category") in {"SC", "ST", "OBC", "EWS", "General"}:
        p.category = data["category"]
    if data.get("gender") in {"Female", "Male", "Other"}:
        p.gender = data["gender"]
    if isinstance(data.get("marks_percent"), (int, float)) and 30 <= data["marks_percent"] <= 100:
        p.marks_percent = float(data["marks_percent"])
    return p


async def extract_profile(text: str, *, llm_budget_s: float = 4.0) -> tuple[Profile, str]:
    """Return (profile, method). method is 'parser' or 'parser+llm:<model>'."""
    profile = parse_profile(text)
    missing = profile.missing_required()
    if not missing or llm_budget_s <= 0 or not llm.is_configured():
        return profile, "parser"
    res = await llm.complete(
        [{"role": "user", "content": _LLM_PROMPT.format(text=text[:600])}],
        budget_s=llm_budget_s, max_tokens=500,
    )
    if not res or not res.data:
        return profile, "parser"
    filled = _validated(res.data)
    for field in ("state", "level", "stream", "year", "income_inr", "category", "gender", "marks_percent"):
        if getattr(profile, field) in (None, "") and getattr(filled, field) not in (None, ""):
            setattr(profile, field, getattr(filled, field))
    return profile, f"parser+llm:{res.model}"
