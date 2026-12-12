"""Application helper: document checklist, deadline plan and an email draft.

Deterministic. The checklist is built from the scheme's own document list plus the
documents its rules imply (income cap -> income certificate, category -> caste
certificate, ...), so nothing is listed without a reason.
"""

from __future__ import annotations

from datetime import date, timedelta

from .matcher import LEVEL_LABEL, lakh
from .models import ANY, Profile, Scholarship


def _dedupe(items: list[str]) -> list[str]:
    seen, out = set(), []
    for item in items:
        key = "".join(ch for ch in item.lower() if ch.isalnum())[:40]
        if key and key not in seen:
            seen.add(key)
            out.append(item)
    return out


def checklist(s: Scholarship, p: Profile) -> list[tuple[str, str]]:
    """Return [(document, why)]."""
    docs: list[tuple[str, str]] = []
    if s.max_family_income_inr:
        docs.append(("Income certificate (current financial year, from Tahsildar/competent authority)",
                     f"income cap {lakh(s.max_family_income_inr)}"))
    if s.categories != [ANY]:
        label = "Minority/community declaration" if s.categories == ["Minority"] else "Caste certificate"
        docs.append((label, f"scheme is for {'/'.join(s.categories)}"))
    if s.states != [ANY]:
        docs.append(("Domicile / residence certificate", f"for {', '.join(s.states[:2])} residents"))
    if s.min_marks_percent:
        docs.append(("Previous exam marks card", f"minimum {s.min_marks_percent:g}% marks"))
    if "disability" in s.required_tags:
        docs.append(("Disability certificate / UDID card", "for students with disability"))
    if s.gender == "Female":
        docs.append(("Aadhaar showing gender (or school certificate)", "girls-only scheme"))
    for d in s.documents:
        docs.append((d, "listed by the provider"))
    docs.append(("Bonafide / admission certificate from your institute", "proof you are enrolled"))
    docs.append(("Bank passbook (account in student's name, Aadhaar-seeded)", "scholarship is paid by DBT"))
    keep = set(_dedupe([d for d, _ in docs]))
    out, used = [], set()
    for d, why in docs:
        if d in keep and d not in used:
            used.add(d)
            out.append((d, why))
    return out


def deadline_plan(s: Scholarship, today: date | None = None) -> list[str]:
    today = today or date.today()
    d = s.deadline_date()
    if d is None:
        return [f"No fixed deadline listed ({s.deadline_note or 'check the official page'})."]
    days = (d - today).days
    steps = []
    if days > 10:
        steps.append(f"By {(today + timedelta(days=min(5, days // 3))).strftime('%d %b')}: collect income/caste certificates (these take the longest).")
        steps.append(f"By {(d - timedelta(days=5)).strftime('%d %b')}: submit the application online.")
    else:
        steps.append("Deadline is close: apply in the next 2 days with the documents you already have.")
    steps.append(f"{d.strftime('%d %b %Y')}: last date ({days} days left). Keep the acknowledgement/application ID.")
    if s.source in {"nsp", "ssp-karnataka"}:
        steps.append("After submitting: your institute must verify the application on the portal. Remind the scholarship cell.")
    return steps


def email_draft(s: Scholarship, p: Profile, student_name: str = "[Your name]") -> str:
    course = p.course or LEVEL_LABEL.get(p.level or "", "")
    year = f", year {p.year}" if p.year else ""
    deadline = s.deadline_date()
    by = f" before the last date ({deadline.strftime('%d %B %Y')})" if deadline else ""
    verify_line = (" Since this scheme needs institute verification on the portal, could you please confirm"
                   " who in the office handles it and when verification will be done?") if s.source in {"nsp", "ssp-karnataka"} else ""
    return (
        f"Subject: Request for help applying to {s.name}\n\n"
        f"Dear Sir/Madam,\n\n"
        f"I am {student_name}, a {course}{year} student (Roll/USN: [number]). I am eligible for the "
        f"{s.name} offered by {s.provider}, and I plan to apply{by}.\n\n"
        f"Could you please issue my bonafide certificate and fee receipt for this academic year?{verify_line}\n\n"
        f"Official details: {s.apply_url or s.source_url}\n\n"
        f"Thank you,\n{student_name}\n[Phone] · [Email]"
    )
