"""Deterministic eligibility matcher. No LLM, no network; every decision has a reason.

- Hard rules: course level, domicile state, stream, category, gender, income cap,
  minimum marks, special groups (disability, orphan, ...), open deadline.
- Unknown profile field: the scheme is kept but scored lower, with "confirm X".
- Near-miss: fails only an income or marks rule (things a student can check or that
  change year to year), reported with the exact gap.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import date

from .models import ANY, Profile, Scholarship

OFFICIAL = {"nsp", "ssp-karnataka", "aicte"}
LEVEL_LABEL = {"school": "Class 1–10", "class11-12": "Class 11–12", "diploma": "Diploma", "ug": "UG",
               "pg": "PG", "phd": "PhD"}
TAG_LABEL = {
    "disability": "students with disability", "orphan": "orphans", "police-ward": "wards of police personnel",
    "defence-ward": "wards of defence personnel", "railway-ward": "wards of RPF/RPSF personnel",
    "worker-ward": "children of specific worker groups", "farmer-ward": "farmers' children",
    "single-girl-child": "single girl child", "covid-affected": "children who lost parents to Covid",
    "hiv-leprosy": "families affected by HIV/leprosy", "transgender": "transgender students",
    "special-category": "SSP 'special category' students", "community-brahmin": "Brahmin community",
    "community-aryavysya": "Arya Vysya community",
}


def lakh(v: int | None) -> str:
    if v is None:
        return "?"
    if v >= 1_00_000:
        x = v / 1_00_000
        return f"₹{x:.1f}L".replace(".0L", "L")
    return f"₹{v:,}"


@dataclass
class Fail:
    field: str
    message: str
    gap: float = 0.0  # relative distance, for ranking near-misses


@dataclass
class Match:
    sch: Scholarship
    score: float
    reasons: list[str] = field(default_factory=list)
    confirms: list[str] = field(default_factory=list)
    days_left: int | None = None
    verify: dict | None = None  # filled by live check


@dataclass
class NearMiss:
    sch: Scholarship
    fail: Fail


@dataclass
class MatchResult:
    matches: list[Match]
    near_misses: list[NearMiss]
    special_group_count: dict[str, int]
    considered: int


def evaluate(p: Profile, s: Scholarship, today: date) -> tuple[list[str], list[Fail], list[str], bool]:
    """Return (reasons, fails, confirms, excluded_outright)."""
    reasons: list[str] = []
    fails: list[Fail] = []
    confirms: list[str] = []

    d = s.deadline_date()
    if d is not None and d < today:
        return reasons, fails, confirms, True

    # Course level: school schemes never shown to college students and vice versa.
    if s.levels:
        if p.level:
            if p.level not in s.levels:
                return reasons, [Fail("level", f"for {', '.join(LEVEL_LABEL[l] for l in s.levels)} students")], confirms, True
            reasons.append(p.course or LEVEL_LABEL.get(p.level, p.level))
        else:
            confirms.append(f"course level is {', '.join(LEVEL_LABEL[l] for l in s.levels)}")
    elif p.level == "school":
        return reasons, fails, confirms, True

    if s.required_tags:
        if not set(s.required_tags) & set(p.tags):
            return reasons, [Fail("special", "only for " + " / ".join(TAG_LABEL.get(t, t) for t in s.required_tags))], confirms, True
        reasons.append(TAG_LABEL.get(next(iter(set(s.required_tags) & set(p.tags))), "special group"))

    if s.states and s.states != [ANY]:
        if p.state:
            if p.state not in s.states:
                return reasons, [Fail("state", f"only for {', '.join(s.states[:3])} domicile")], confirms, True
            reasons.append(f"{p.state} domicile")
        else:
            confirms.append(f"you are domiciled in {', '.join(s.states[:3])}")

    if s.streams and s.streams != [ANY]:
        if p.stream:
            if p.stream not in s.streams:
                return reasons, [Fail("stream", f"only for {', '.join(s.streams[:3])} courses")], confirms, True
            reasons.append(p.stream.replace("-", " ").title())
        else:
            confirms.append(f"your course is {', '.join(s.streams[:3])}")

    if s.categories and s.categories != [ANY]:
        cats = set(s.categories)
        ok = (p.category in cats) or (p.minority and "Minority" in cats) or (p.category == "OBC" and "DNT" in cats)
        if p.category is None and p.minority is None:
            confirms.append(f"category is {'/'.join(sorted(cats))}")
        elif ok:
            reasons.append("Minority" if (p.minority and "Minority" in cats and p.category not in cats) else p.category)
        else:
            return reasons, [Fail("category", f"only for {'/'.join(sorted(cats))} students")], confirms, True

    if s.gender != ANY:
        if p.gender is None:
            confirms.append(f"{'girls' if s.gender == 'Female' else 'boys'} only")
        elif p.gender != s.gender:
            return reasons, [Fail("gender", f"{'girls' if s.gender == 'Female' else 'boys'} only")], confirms, True
        else:
            reasons.append("girl student" if s.gender == "Female" else "male student")

    if s.max_family_income_inr:
        if p.income_inr is None:
            confirms.append(f"family income ≤ {lakh(s.max_family_income_inr)}")
        elif p.income_inr > s.max_family_income_inr:
            gap = (p.income_inr - s.max_family_income_inr) / s.max_family_income_inr
            fails.append(Fail("income", f"needs family income ≤ {lakh(s.max_family_income_inr)} (yours {lakh(p.income_inr)})", gap))
        else:
            reasons.append(f"income {lakh(p.income_inr)} ≤ {lakh(s.max_family_income_inr)}")
        ev = s.evidence.get("income", "")
        if re.search(r"categor|for\s+students\s+studying|courses", ev, re.I) and re.search(r"\d.*\d", ev):
            confirms.append("income limit varies: " + ev.split(":", 1)[-1].strip()[:110])

    if s.min_marks_percent:
        if p.marks_percent is None:
            confirms.append(f"marks ≥ {s.min_marks_percent:g}%")
        elif p.marks_percent < s.min_marks_percent:
            gap = (s.min_marks_percent - p.marks_percent) / s.min_marks_percent
            fails.append(Fail("marks", f"needs ≥ {s.min_marks_percent:g}% marks (yours {p.marks_percent:g}%)", gap))
        else:
            reasons.append(f"marks {p.marks_percent:g}% ≥ {s.min_marks_percent:g}%")

    return reasons, fails, confirms, False


def score(p: Profile, s: Scholarship, reasons: list[str], confirms: list[str], today: date) -> tuple[float, int | None]:
    sc = 50.0
    if s.source in OFFICIAL:
        sc += 15
    if s.rules_from == "official-structured":
        sc += 5
    if s.categories != [ANY]:
        sc += 10  # targeted schemes: less competition
    if s.gender != ANY:
        sc += 6
    if s.states != [ANY]:
        sc += 8
    if s.streams != [ANY]:
        sc += 5
    if s.amount_inr_max:
        sc += min(15.0, 3.0 * math.log10(max(s.amount_inr_max, 1000) / 1000) * 2)
    sc -= 12 * len(confirms)
    sc -= min(8, 2 * len([c for c in s.conditions if not c.startswith("Listed on")]))
    if any("not a fee scholarship" in c for c in s.conditions):
        sc -= 15
    if not s.levels:
        sc -= 8
    has_rules = s.levels or s.categories != [ANY] or s.max_family_income_inr or s.streams != [ANY] or s.gender != ANY
    if not has_rules or "could not be fetched" in " ".join(s.conditions):
        sc -= 15
    days_left = None
    d = s.deadline_date()
    if d is not None:
        days_left = (d - today).days
        if days_left <= 30:
            sc += 4
    else:
        sc -= 3
    return sc, days_left


def match(p: Profile, records: list[Scholarship], today: date | None = None, *, top_k: int = 5) -> MatchResult:
    today = today or date.today()
    matches: list[Match] = []
    near: list[NearMiss] = []
    special: dict[str, int] = {}
    considered = 0
    for s in records:
        reasons, fails, confirms, excluded = evaluate(p, s, today)
        if excluded:
            if fails and fails[0].field == "special" and (not s.levels or p.level in s.levels):
                for t in s.required_tags:
                    special[t] = special.get(t, 0) + 1
            continue
        considered += 1
        if not fails:
            sc, days = score(p, s, reasons, confirms, today)
            matches.append(Match(s, sc, reasons, confirms, days))
        elif len(fails) == 1 and fails[0].field in {"income", "marks"} and fails[0].gap <= 1.0:
            near.append(NearMiss(s, fails[0]))
    matches.sort(key=lambda m: (-m.score, m.days_left if m.days_left is not None else 9999))
    near.sort(key=lambda n: n.fail.gap)
    return MatchResult(matches, near[:3], special, considered)
