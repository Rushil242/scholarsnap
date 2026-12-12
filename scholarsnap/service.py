"""ScholarSnap conversation service (framework-free, so it is testable offline).

One call = one user turn. Routing is deterministic (commands, card selections,
profile text); the LLM is only used to fill profile gaps. Verification and drafting
are pluggable so the v3 multi-agent setup can route them to specialist agents.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Awaitable, Callable

from . import AGENT_DISPLAY_NAME, live_check, profile as profile_mod
from .catalog import Catalog
from .matcher import Match, MatchResult, match
from .models import Profile, Scholarship
from . import render

LOGGER = logging.getLogger("scholarsnap.service")
PAGE_SIZE = 4
VERIFY_TOP = 4

Verifier = Callable[[list[Scholarship]], Awaitable[dict[str, dict]]]
Drafter = Callable[[str, Scholarship, Profile, date], Awaitable[tuple[str, str]]]


@dataclass
class Session:
    profile: Profile = field(default_factory=Profile)
    result: MatchResult | None = None
    shown_until: int = 0
    focus: int | None = None  # last result number the user asked about
    touched: float = field(default_factory=time.monotonic)


@dataclass
class Reply:
    text: str
    cards: list[Any] = field(default_factory=list)  # card payload objects
    status: str = "completed"
    method: str = "deterministic"
    meta: dict = field(default_factory=dict)


_GREETING = re.compile(r"^\s*(hi+|hello|hey|namaste|start|help|menu|\?|what can you do\??)\s*[!.]*\s*$", re.I)


class ScholarSnap:
    def __init__(self, catalog: Catalog, *, verifier: Verifier | None = None,
                 llm_budget_s: float = 4.0, verify_budget_s: float = 4.0, max_sessions: int = 500):
        self.catalog = catalog
        self.verifier = verifier
        self.llm_budget_s = llm_budget_s
        self.verify_budget_s = verify_budget_s
        self.sessions: OrderedDict[str, Session] = OrderedDict()
        self.max_sessions = max_sessions

    # --------------------------------------------------------------- sessions
    def session(self, sender: str) -> Session:
        s = self.sessions.get(sender)
        if s is None or time.monotonic() - s.touched > 3600:
            s = Session()
        s.touched = time.monotonic()
        self.sessions[sender] = s
        self.sessions.move_to_end(sender)
        while len(self.sessions) > self.max_sessions:
            self.sessions.popitem(last=False)
        return s

    # ---------------------------------------------------------------- routing
    async def handle(self, sender: str, text: str, *, selection: dict | None = None,
                     today: date | None = None, verifier: Verifier | None = None,
                     drafter: Drafter | None = None) -> Reply:
        today = today or date.today()
        tools = {"verifier": verifier or self.verifier, "drafter": drafter}
        sess = self.session(sender)
        # ASI:One prefixes messages with "@agent1q..." / "@handle"; drop leading mentions.
        text = _MENTION.sub("", (text or "").strip()).strip()
        if selection is None:
            selection = _selection_from_text(text)

        if selection:
            action = selection.get("action")
            if action == "profile" or any(k in selection for k in ("state", "income_inr", "level")):
                return await self._from_form(sess, selection, today, tools)
            if action in {"checklist", "email"}:
                return await self._detail(sess, int(selection.get("index") or sess.focus or 1), action, today, tools)

        low = text.lower()
        if not text or _GREETING.match(text):
            return self._welcome(sess)
        if re.fullmatch(r"(reset|start over|clear|new search)\W*", low):
            self.sessions[sender] = Session()
            return Reply("Cleared. Tell me about yourself in one line, e.g. "
                         "`BSc 1st year girl, Bihar, income 1.5 lakh, SC`.", status="reset")
        if re.fullmatch(r"(status|sources|health|ping)\W*", low):
            return self._status()
        m = re.match(r"^\s*(checklist|documents?|docs|plan|apply)\s*#?\s*(\d+)?\s*$", low)
        if m:
            return await self._detail(sess, int(m.group(2) or sess.focus or 1), "checklist", today, tools)
        m = re.match(r"^\s*(email|draft(?:\s+email)?|mail|letter)\s*#?\s*(\d+)?\s*$", low)
        if m:
            return await self._detail(sess, int(m.group(2) or sess.focus or 1), "email", today, tools)
        if re.fullmatch(r"(more|next|show more|aur)\W*", low):
            return await self._more(sess, today, tools)

        return await self._search(sess, text, today, tools)

    # ---------------------------------------------------------------- actions
    def _welcome(self, sess: Session) -> Reply:
        text = render.welcome_markdown(self.catalog.freshness_line(), len(self.catalog.live()))
        cards = [render.profile_form_card(sess.profile)] if render.cards_enabled() else []
        return Reply(text, cards, status="welcome")

    def _status(self) -> Reply:
        lines = [f"### {AGENT_DISPLAY_NAME} — status", ""]
        for key, label in render.SOURCE_LABELS.items():
            st = self.catalog.status.get(key, {})
            if st:
                ok = "✅" if st.get("ok") else "⚠️ stale"
                when = render.age_text(st["fetched_at"]) if st.get("fetched_at") else "never"
                lines.append(f"- {label}: {ok} · {st.get('count', 0)} schemes · scraped {when}"
                             + (f" · last error {st['error']}" if st.get("error") else ""))
        lines.append(f"- Open scholarships in catalog: {len(self.catalog.live())}")
        return Reply("\n".join(lines), status="status")

    async def _from_form(self, sess: Session, sel: dict, today: date, tools: dict) -> Reply:
        p = Profile()
        if sel.get("state"):
            from .vocab import canonical_state
            st = canonical_state(str(sel["state"]))
            p.state = st if st and st != "ANY" else None
        if sel.get("level") in {"class11-12", "diploma", "ug", "pg", "phd"}:
            p.level = sel["level"]
        if sel.get("course"):
            lvl, stream, label, _ = profile_mod.parse_course(str(sel["course"]))
            p.course, p.stream = label or str(sel["course"])[:30], stream
            p.level = p.level or lvl
        for key, cast in (("year", int), ("income_inr", int), ("marks_percent", float)):
            raw = str(sel.get(key) or "").strip().replace(",", "").rstrip("%")
            if not raw:
                continue
            try:
                setattr(p, key, cast(float(raw)))
            except ValueError:
                if key == "income_inr":  # "2.5 lakh", "80k", "2 LPA"
                    p.income_inr = profile_mod.parse_income(f"income {raw}")
                elif key == "year":
                    p.year = profile_mod.parse_profile(f"{raw} year").year
        if sel.get("category") in {"SC", "ST", "OBC", "EWS", "General"}:
            p.category = sel["category"]
        if sel.get("gender") in {"Female", "Male", "Other"}:
            p.gender = sel["gender"]
        if _truthy(sel.get("minority")):
            p.minority = True
        if _truthy(sel.get("disability")):
            p.tags = ["disability"]
        sess.profile = sess.profile.merge(p)
        return await self._run(sess, today, tools, method="form-card")

    async def _search(self, sess: Session, text: str, today: date, tools: dict) -> Reply:
        new, method = await profile_mod.extract_profile(text, llm_budget_s=self.llm_budget_s)
        if new.is_empty() and sess.profile.is_empty():
            # First contact with no student details ("what can you do?", "help me"): explain + show the form.
            return self._welcome(sess)
        core = sum(x is not None for x in (new.level, new.income_inr, new.category, new.state, new.gender))
        if core >= 2:
            # A fresh description of a student: start clean, never carry an old state/income over.
            sess.profile = new
        else:
            if new.level and new.level != sess.profile.level:
                # A different course: old course name/stream/year no longer apply.
                sess.profile.course = sess.profile.stream = sess.profile.year = None
            sess.profile = sess.profile.merge(new)
        return await self._run(sess, today, tools, method=method)

    async def _run(self, sess: Session, today: date, tools: dict, *, method: str) -> Reply:
        p = sess.profile
        missing = p.missing_required()
        if missing:
            cards = [render.profile_form_card(p)] if render.cards_enabled() else []
            return Reply(render.ask_missing_markdown(p, missing), cards, status="needs_input", method=method,
                         meta={"missing": missing})
        started = time.perf_counter()
        res = match(p, self.catalog.live(today), today)
        shown = res.matches[:PAGE_SIZE]
        verify_stats = await self._verify(shown, tools["verifier"])
        # Drop anything the live check found closed, and pull the next result in.
        if any(m.verify and m.verify["status"] == "closed" for m in shown):
            res.matches = [m for m in res.matches if not (m.verify and m.verify["status"] == "closed")]
            shown = res.matches[:PAGE_SIZE]
        sess.result, sess.shown_until, sess.focus = res, len(shown), 1 if shown else None
        text = render.results_markdown(p, res, shown, today=today, freshness=self.catalog.freshness_line())
        cards = [render.results_card(shown, 1, today)] if (shown and render.cards_enabled()) else []
        if render.cards_enabled():
            cards.append(render.profile_form_card(Profile(), title="Search again for someone else"))
        return Reply(text, cards, status="completed" if shown else "no_match", method=method,
                     meta={"matches": len(res.matches), "near_misses": len(res.near_misses),
                           "match_ms": int((time.perf_counter() - started) * 1000), **verify_stats})

    async def _verify(self, shown: list[Match], verifier: Verifier | None) -> dict:
        targets = [m.sch for m in shown[:VERIFY_TOP]]
        if not targets:
            return {}
        try:
            if verifier is not None:
                results = await verifier(targets)
            else:
                results = await live_check.verify(targets, budget_s=self.verify_budget_s)
        except Exception as exc:  # noqa: BLE001 - verification is best-effort
            LOGGER.warning("verifier failed: %s", exc)
            results = {}
        for m in shown:
            m.verify = results.get(m.sch.id)
        counts: dict[str, int] = {}
        for r in results.values():
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        by = sorted({r.get("by", "in-process") for r in results.values()})
        return {"verified": counts, "verified_by": ",".join(by)}

    async def _more(self, sess: Session, today: date, tools: dict) -> Reply:
        if not sess.result:
            return Reply("Tell me about yourself first, e.g. `BCom 2nd year, Tamil Nadu, income 2 lakh, OBC`.",
                         status="needs_input")
        start = sess.shown_until
        shown = sess.result.matches[start: start + PAGE_SIZE]
        if not shown:
            return Reply("That's all the open matches for your profile. Reply `checklist 1` for the top one.",
                         status="completed")
        await self._verify(shown, tools["verifier"])
        sess.shown_until = start + len(shown)
        text = render.results_markdown(sess.profile, sess.result, shown, today=today, start=start + 1,
                                       freshness=self.catalog.freshness_line())
        cards = [render.results_card(shown, start + 1, today)] if render.cards_enabled() else []
        return Reply(text, cards)

    async def _detail(self, sess: Session, idx: int, kind: str, today: date, tools: dict) -> Reply:
        if not sess.result or not sess.result.matches:
            return Reply("Search first: tell me your course, state, family income and category.", status="needs_input")
        if not 1 <= idx <= len(sess.result.matches):
            return Reply(f"Pick a number between 1 and {len(sess.result.matches)}.", status="needs_input")
        sess.focus = idx
        s = sess.result.matches[idx - 1].sch
        if tools.get("drafter") is not None:
            md, engine = await tools["drafter"](kind, s, sess.profile, today)
            return Reply(md, status="completed", method=engine)
        if kind == "email":
            return Reply(render.email_markdown(s, sess.profile), status="completed")
        return Reply(render.checklist_markdown(s, sess.profile, today), status="completed")


_MENTION = re.compile(r"^(?:@[\w.\-]+[\s,:]*)+")


def _truthy(v: Any) -> bool:
    return v is True or str(v).lower() in {"true", "1", "yes", "on"}


def _selection_from_text(text: str) -> dict | None:
    """Some ASI:One clients send card selections as JSON text."""
    t = text.strip()
    if not (t.startswith("{") and t.endswith("}")):
        return None
    try:
        data = json.loads(t)
    except json.JSONDecodeError:
        return None
    if isinstance(data, dict):
        inner = data.get("selection")
        return inner if isinstance(inner, dict) else data
    return None
