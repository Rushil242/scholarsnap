"""Reply rendering: scannable markdown (always) + ASI:One Interactive Cards (optional).

Markdown is the source of truth; cards are an enhancement. If a client can't render
a card it falls back to the text, so every card's content is also in the text.
"""

from __future__ import annotations

import os
from datetime import date

from . import AGENT_DISPLAY_NAME
from .catalog import SOURCE_LABELS, age_text
from .drafter import checklist, deadline_plan, email_draft
from .matcher import LEVEL_LABEL, TAG_LABEL, Match, MatchResult, NearMiss, lakh
from .models import Profile, Scholarship
from .state_portals import portal_line
from .vocab import STATES

VERIFY_BADGE = {
    "verified": "✅ verified live",
    "changed": "⚠️ changed on source",
    "closed": "⛔ closed on source",
    "unverified": "⏳ not re-checked",
}
FIELD_LABEL = {"state": "your state", "level": "your course (e.g. B.Tech, BSc, Diploma, PUC)",
               "income_inr": "annual family income", "category": "category (SC/ST/OBC/EWS/General)"}


def cards_enabled() -> bool:
    return os.getenv("SCHOLARSNAP_CARDS", "true").lower() not in {"0", "false", "no"}


def profile_line(p: Profile) -> str:
    bits = []
    if p.course or p.level:
        bits.append((p.course or LEVEL_LABEL.get(p.level, p.level)) + (f" yr {p.year}" if p.year else ""))
    if p.state:
        bits.append(p.state)
    if p.category:
        bits.append(p.category + (" · minority" if p.minority else ""))
    elif p.minority:
        bits.append("minority")
    if p.income_inr is not None:
        bits.append(f"income {lakh(p.income_inr)}")
    if p.gender:
        bits.append(p.gender.lower())
    if p.marks_percent:
        bits.append(f"{p.marks_percent:g}%")
    bits += [TAG_LABEL.get(t, t) for t in p.tags]
    return " · ".join(bits) or "—"


def deadline_text(s: Scholarship, today: date) -> str:
    d = s.deadline_date()
    if d is None:
        return s.deadline_note or "no fixed deadline"
    days = (d - today).days
    urgency = "🔥 " if days <= 7 else ""
    return f"{urgency}apply by {d.strftime('%d %b %Y')} ({days} day{'s' if days != 1 else ''} left)"


def source_label(s: Scholarship) -> str:
    return SOURCE_LABELS.get(s.source, s.source)


def match_block(i: int, m: Match, today: date) -> str:
    s = m.sch
    amount = s.amount_text or "amount: see official page"
    verify = ""
    if m.verify:
        verify = f" · {VERIFY_BADGE.get(m.verify['status'], '')} {age_text(m.verify['checked_at'])}"
        if m.verify["status"] in {"changed", "closed"} and m.verify.get("detail"):
            verify += f" ({m.verify['detail']})"
    lines = [f"**{i}. {s.name}** — {amount}",
             f"   {deadline_text(s, today)}{verify}",
             f"   ✔ Why you match: {', '.join(m.reasons) if m.reasons else 'open to all college students'}"]
    checks = list(m.confirms) + [c for c in s.conditions if not c.startswith("Listed on")][:2]
    if checks:
        lines.append(f"   ☐ Check: {'; '.join(c if len(c) <= 110 else c[:107] + '...' for c in checks[:3])}")
    lines.append(f"   🔗 Apply: {s.apply_url or s.source_url}  _(source: {source_label(s)})_")
    detail = details_link(s)
    if detail:
        lines.append(f"   📄 {detail}")
    return "\n".join(lines)


def details_link(s: Scholarship) -> str:
    """The most scheme-specific official page we have, if it differs from the apply link."""
    if s.guideline_url:
        return f"Official guidelines for this scheme: {s.guideline_url}"
    if s.source == "ssp-karnataka":
        return "Scheme list and eligibility on SSP: https://ssp.karnataka.gov.in/Schemes"
    if s.source_url and s.source_url != s.apply_url and "buddy4study" in s.source_url:
        return f"Full details: {s.source_url}"
    return ""


def near_miss_line(n: NearMiss) -> str:
    return f"- **{n.sch.name}** — {n.fail.message}"


def results_markdown(p: Profile, res: MatchResult, shown: list[Match], *, today: date, start: int = 1,
                     freshness: str = "", footer: str = "") -> str:
    total = len(res.matches)
    out = []
    if total:
        out.append(f"### 🎓 {AGENT_DISPLAY_NAME} — {total} open scholarship{'s' if total != 1 else ''} you may qualify for")
    else:
        out.append(f"### 🎓 {AGENT_DISPLAY_NAME} — no open scholarship matches you fully yet")
    out.append(f"_Your profile: {profile_line(p)}_")
    out.append("")
    for i, m in enumerate(shown, start=start):
        out.append(match_block(i, m, today))
        out.append("")
    if res.near_misses:
        out.append("**Near misses** (you miss only one rule):")
        out += [near_miss_line(n) for n in res.near_misses]
        out.append("")
    if not total and not res.near_misses:
        out.append("I checked every open scheme from the live sources and none fits this profile. "
                   "Try correcting a detail (e.g. stream or income), or ask your college scholarship cell about institute-level aid.")
        out.append("")
    state_line = portal_line(p.state)
    if state_line:
        out.append(state_line)
        out.append("")
    if res.special_group_count:
        groups = ", ".join(f"{TAG_LABEL.get(t, t)} ({n})" for t, n in sorted(res.special_group_count.items(), key=lambda x: -x[1])[:4])
        out.append(f"ℹ️ Also open for special groups: {groups}. Tell me if any applies to you.")
        out.append("")
    nxt = []
    if shown:
        nxt.append(f"`checklist {start}` for documents + deadline plan")
        nxt.append(f"`email {start}` to draft a note to your scholarship cell")
    if total > start - 1 + len(shown):
        nxt.append("`more` for the next results")
    nxt.append("or correct me (e.g. \"I'm SC\", \"income is 3 lakh\")")
    out.append("**Next:** " + " · ".join(nxt))
    if freshness:
        out.append("")
        out.append(f"_Live data: {freshness}_")
    if footer:
        out.append(footer)
    return "\n".join(out)


def ask_missing_markdown(p: Profile, missing: list[str]) -> str:
    asks = ", ".join(FIELD_LABEL.get(f, f) for f in missing)
    have = profile_line(p)
    return (
        f"### 🎓 {AGENT_DISPLAY_NAME}\n\n"
        f"To match you accurately I need: **{asks}**.\n\n"
        + (f"_So far: {have}_\n\n" if have != "—" else "")
        + "Reply in one line, for example:\n"
        "`BTech 3rd year in Karnataka, family income 2.5 lakh, OBC, male`\n\n"
        "_I never guess eligibility details: a wrong guess could hide a scholarship you deserve._"
    )


def welcome_markdown(freshness: str, count: int) -> str:
    return (
        f"### 🎓 Hi! I'm {AGENT_DISPLAY_NAME}: I find the scholarships you qualify for\n\n"
        "Scholarships in India are scattered across the National Scholarship Portal, state portals, AICTE and "
        f"private trusts. I check **{count} open scholarships** from these official sources and show only the ones "
        "you can apply for, with the amount, live-checked deadline, documents and official apply link.\n\n"
        "**👇 Fill the short form below and tap _Find my scholarships_.**\n\n"
        "Don't see a form? Just type it in one line, e.g.\n"
        "`BTech 2nd year in Karnataka, SC girl, family income 2 lakh`\n\n"
        "Type **hi** any time to get the form again."
        + (f"\n\n_Live data: {freshness}_" if freshness else "")
    )


def checklist_markdown(s: Scholarship, p: Profile, today: date) -> str:
    items = checklist(s, p)
    out = [f"### 📋 {AGENT_DISPLAY_NAME} — checklist for {s.name}", ""]
    out += [f"- [ ] {doc} _({why})_" for doc, why in items]
    out += ["", "**Deadline plan**"]
    out += [f"- {step}" for step in deadline_plan(s, today)]
    if s.evidence:
        out += ["", "**Why I'm confident** (quoted from the source)"]
        for k, v in list(s.evidence.items())[:3]:
            if v:
                out.append(f"- {k}: “{v[:160]}”")
    detail = details_link(s)
    out += ["", f"🔗 Apply: {s.apply_url or s.source_url}"] + ([f"📄 {detail}"] if detail else []) + [ "", "Reply `email` to draft a note to your college scholarship cell."]
    return "\n".join(out)


def email_markdown(s: Scholarship, p: Profile) -> str:
    return (f"### ✉️ {AGENT_DISPLAY_NAME} — email draft for your scholarship cell\n\n"
            f"```\n{email_draft(s, p)}\n```\n\nFill in the [brackets] and send it from your college email.")


# ------------------------------------------------------------------ cards ----
def results_card(shown: list[Match], start: int, today: date):
    """Carousel of results; each item's button asks for its checklist."""
    from uagents_core.contrib.protocols.chat.cards import CarouselBadge, CarouselCardPayload, CarouselItem, CtaAction

    items = []
    for i, m in enumerate(shown, start=start):
        s = m.sch
        badges = [CarouselBadge(label=deadline_text(s, today).replace("🔥 ", "")[:40],
                                variant="warning" if (m.days_left is not None and m.days_left <= 7) else "info")]
        if m.verify and m.verify["status"] == "verified":
            badges.append(CarouselBadge(label="verified live", variant="success"))
        items.append(CarouselItem(
            id=s.id[:60],
            title=s.name[:90],
            subtitle=(s.amount_text or "see official page")[:80],
            badges=badges,
            secondary_text=("Why: " + ", ".join(m.reasons))[:160] if m.reasons else None,
            primary_cta=CtaAction(label="Checklist & plan", selection={"action": "checklist", "index": i}),
        ))
    return CarouselCardPayload(title="Scholarships you can apply for", items=items)


def profile_form_card(p: Profile, title: str = "Pick your details (20 seconds)"):
    from uagents_core.contrib.protocols.chat.cards import CtaAction, FormCardPayload, FormField, FormFieldOption

    def opts(pairs):
        return [FormFieldOption(value=v, label=l) for v, l in pairs]

    return FormCardPayload(
        title=title,
        fields=[
            FormField(name="state", kind="select", label="State of domicile", required=True,
                      options=opts([(s, s) for s in STATES])),
            FormField(name="level", kind="select", label="Course level", required=True,
                      options=opts([("class11-12", "Class 11/12 (PUC)"), ("diploma", "Diploma / ITI"),
                                    ("ug", "Undergraduate"), ("pg", "Postgraduate"), ("phd", "PhD")])),
            FormField(name="course", kind="text", label="Course (e.g. B.Tech, BSc, MBBS)", placeholder="B.Tech"),
            FormField(name="year", kind="text", label="Year of study (e.g. 2)", placeholder="Type your year, e.g. 2"),
            FormField(name="income_inr", kind="text", label="Annual family income (e.g. 2.5 lakh)", required=True,
                      placeholder="Type it, e.g. 2.5 lakh or 250000"),
            FormField(name="category", kind="select", label="Category", required=True,
                      options=opts([(c, c) for c in ("General", "OBC", "SC", "ST", "EWS")])),
            FormField(name="gender", kind="select", label="Gender",
                      options=opts([("Female", "Female"), ("Male", "Male"), ("Other", "Other")])),
            FormField(name="marks_percent", kind="text", label="Last exam marks % (optional)", placeholder="e.g. 78"),
            FormField(name="minority", kind="checkbox", label="Religious minority (Muslim, Christian, Sikh, ...)"),
            FormField(name="disability", kind="checkbox", label="Student with disability"),
        ],
        submit_cta=CtaAction(label="Find my scholarships", selection={"action": "profile"}, primary=True),
    )
