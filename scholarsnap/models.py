"""Data models shared by scrapers, matcher and renderer."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Any

# Course levels, lowest to highest. "school" (class 1-10) is out of scope but kept so
# pre-matric schemes can be recognised and excluded.
LEVELS = ("school", "class11-12", "diploma", "ug", "pg", "phd")
CATEGORIES = ("SC", "ST", "OBC", "EWS", "General")
ANY = "ANY"


@dataclass
class Scholarship:
    id: str
    name: str
    provider: str
    source: str  # nsp | ssp-karnataka | aicte | buddy4study
    type: str  # central | state | private
    source_url: str
    fetched_at: str  # ISO timestamp of the scrape that produced this record
    apply_url: str = ""
    guideline_url: str = ""
    states: list[str] = field(default_factory=lambda: [ANY])  # domicile; [ANY] = all India
    levels: list[str] = field(default_factory=list)  # empty = unknown
    streams: list[str] = field(default_factory=lambda: [ANY])
    categories: list[str] = field(default_factory=lambda: [ANY])  # may include "Minority"
    gender: str = ANY  # ANY | Female | Male
    max_family_income_inr: int | None = None
    min_marks_percent: float | None = None
    required_tags: list[str] = field(default_factory=list)  # any-of, e.g. disability, orphan
    conditions: list[str] = field(default_factory=list)  # soft conditions shown to the user
    amount_text: str = ""
    amount_inr_max: int | None = None
    deadline: str | None = None  # ISO date
    deadline_note: str = ""
    documents: list[str] = field(default_factory=list)
    eligibility_text: str = ""  # raw official text (evidence)
    evidence: dict[str, str] = field(default_factory=dict)  # rule -> quoted source text
    rules_from: str = ""  # official-structured | official-text | pdf-regex | pdf-llm | aggregator

    def deadline_date(self) -> date | None:
        if not self.deadline:
            return None
        try:
            return date.fromisoformat(self.deadline[:10])
        except ValueError:
            return None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Scholarship":
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass
class Profile:
    state: str | None = None
    level: str | None = None
    stream: str | None = None
    course: str | None = None  # human text, e.g. "B.Tech"
    year: int | None = None
    income_inr: int | None = None
    category: str | None = None  # SC | ST | OBC | EWS | General
    minority: bool | None = None
    gender: str | None = None  # Female | Male | Other
    marks_percent: float | None = None
    tags: list[str] = field(default_factory=list)

    REQUIRED = ("state", "level", "income_inr", "category")

    def missing_required(self) -> list[str]:
        return [f for f in self.REQUIRED if getattr(self, f) in (None, "")]

    def merge(self, newer: "Profile") -> "Profile":
        """Fields set in `newer` override; tags are unioned."""
        merged = Profile(**asdict(self))
        for key, value in asdict(newer).items():
            if key == "tags":
                merged.tags = sorted(set(self.tags) | set(value))
            elif value not in (None, ""):
                setattr(merged, key, value)
        return merged

    def is_empty(self) -> bool:
        return all(v in (None, "", []) for v in asdict(self).values())

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
