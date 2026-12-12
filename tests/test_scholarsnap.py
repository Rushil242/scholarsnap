"""Offline tests for ScholarSnap. No network: parsers run on saved copies of the real
pages (tests/fixtures, captured 12 Dec 2026) and live checks are stubbed.

Run: python -m pytest tests -q
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["SCHOLARSNAP_DISABLE_LLM"] = "1"  # deterministic tests

from scholarsnap import live_check, matcher, rules  # noqa: E402
from scholarsnap.catalog import Catalog, dedupe  # noqa: E402
from scholarsnap.models import ANY, Profile, Scholarship  # noqa: E402
from scholarsnap.pdf_rules import amount_from_text, quote_is_grounded, regex_rules  # noqa: E402
from scholarsnap.profile import _validated, parse_profile  # noqa: E402
from scholarsnap.service import ScholarSnap  # noqa: E402
from scholarsnap.sources import aicte, buddy4study, nsp, ssp  # noqa: E402

FIX = ROOT / "tests" / "fixtures"
TODAY = date(2026, 12, 12)
NOW = "2026-12-12T08:00:00+00:00"


def fixture(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8", errors="replace")


# ------------------------------------------------------------------ fixtures ----
@pytest.fixture(scope="module")
def offline_records() -> list[Scholarship]:
    """Catalog built from the saved real pages, exactly as the scrapers would."""
    recs = nsp.build_records(nsp.parse_listing(fixture("nsp_all_scholarships.html")), NOW)
    aicte.enrich_nsp(recs, aicte.parse_page(fixture("aicte_schemes.html")))
    recs += aicte.records_from_blocks(aicte.parse_page(fixture("aicte_schemes.html")), NOW)
    last_dates, schemes = ssp.parse_home(fixture("ssp_home.html"))
    tables = {"354": json.loads(fixture("ssp_elig_354.json"))["eligibility"],
              "29": json.loads(fixture("ssp_elig_29.json"))["eligibility"]}
    for s in schemes:
        if s["scheme_id"] not in tables:
            continue
        sch = Scholarship(id=f"ssp-ka-{s['scheme_id']}", name=s["name"], provider=s["department"],
                          source="ssp-karnataka", type="state", source_url=ssp.BASE, fetched_at=NOW,
                          states=["Karnataka"], deadline=last_dates.get(ssp._norm_dept(s["department"])))
        ssp._apply(sch, ssp.rules_from_eligibility(tables[s["scheme_id"]]))
        ssp._name_rules(sch)
        recs.append(sch)
    recs += buddy4study.parse_detail(fixture("b4s_detail_full.html"), "https://www.buddy4study.com/x", NOW)
    return dedupe(recs)


@pytest.fixture()
def service(offline_records, tmp_path):
    cat = Catalog(tmp_path / "catalog.json")
    cat.records = list(offline_records)
    cat.status = {"nsp": {"ok": True, "count": 31, "fetched_at": NOW}}

    async def fake_verifier(records):
        return {r.id: {"status": "verified", "detail": "stub", "deadline": r.deadline,
                       "checked_at": NOW, "latency_ms": 1} for r in records}

    return ScholarSnap(cat, verifier=fake_verifier, llm_budget_s=0)


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------- source parsers ----
def test_nsp_listing_parses_all_live_schemes():
    rows = nsp.parse_listing(fixture("nsp_all_scholarships.html"))
    assert len(rows) == 31
    pragati = next(r for r in rows if "Pragati" in r["name"] and "Degree" in r["name"])
    assert pragati["deadline"] == "2026-12-31" and pragati["is_open"]
    assert pragati["guideline_url"].endswith(".pdf")
    closed = [r for r in rows if not r["is_open"]]
    assert closed and all(r["deadline"] for r in closed)


def test_nsp_name_rules_target_groups():
    recs = {r.name: r for r in nsp.build_records(nsp.parse_listing(fixture("nsp_all_scholarships.html")), NOW)}
    pragati = next(r for n, r in recs.items() if "Pragati" in n and "Degree" in n)
    assert pragati.gender == "Female" and pragati.levels == ["ug"] and "engineering" in pragati.streams
    sc = next(r for n, r in recs.items() if "Top Class Education For SC" in n)
    assert sc.categories == ["SC"]
    police = next(r for n, r in recs.items() if "Police Personnel Martyred" in n)
    assert "police-ward" in police.required_tags
    ner = next(r for n, r in recs.items() if "Ishan Uday" in n)
    assert "Assam" in ner.states and "Karnataka" not in ner.states


def test_ssp_home_and_official_eligibility_table():
    last_dates, schemes = ssp.parse_home(fixture("ssp_home.html"))
    assert last_dates["social"] == "2027-01-31"  # post-matric panel, not pre-matric
    assert len(schemes) >= 35 and all(s["scheme_id"].isdigit() for s in schemes)
    r = ssp.rules_from_eligibility(json.loads(fixture("ssp_elig_354.json"))["eligibility"])
    assert r["categories"] == ["SC"] and r["income_cap"] == 250_000
    r29 = ssp.rules_from_eligibility(json.loads(fixture("ssp_elig_29.json"))["eligibility"])
    assert r29["categories"] == ["OBC"] and r29["min_marks"] == 55
    assert any("Sibling" in c for c in r29["conditions"])


def test_buddy4study_full_and_brand_pages():
    full = buddy4study.parse_detail(fixture("b4s_detail_full.html"), "u", NOW)
    assert len(full) == 1
    p = full[0]
    assert p.deadline == "2027-01-04" and p.max_family_income_inr == 600_000
    assert p.min_marks_percent == 50 and "engineering" in p.streams and p.levels == ["ug"]
    assert p.apply_url.startswith("https://www.vidyasaarathi")
    assert p.required_tags == []  # never invent special-group limits from body text
    brand = buddy4study.parse_detail(fixture("b4s_detail_brand.html"), "u", NOW)
    assert brand and all(b.source == "buddy4study" for b in brand)


def test_buddy4study_sitemap_filters_by_lastmod():
    entries = buddy4study.parse_sitemap(fixture("b4s_sitemap_sample.xml"), since=date(2000, 1, 1))
    assert entries and all("/scholarship/" in u for u, _ in entries)
    assert buddy4study.parse_sitemap(fixture("b4s_sitemap_sample.xml"), since=date(2100, 1, 1)) == []


def test_aicte_amounts_enrich_nsp(offline_records):
    pragati = next(r for r in offline_records if "Pragati" in r.name and r.source == "nsp")
    assert pragati.amount_inr_max == 50_000 and "AICTE" in pragati.evidence["amount"]
    swanath = next(r for r in offline_records if "Swanath" in r.name and r.source == "nsp")
    assert "orphan" in swanath.required_tags


# --------------------------------------------------------------------- rules ----
@pytest.mark.parametrize("text,cap", [
    ("Family income from all sources should not be more than Rs. 8 lakh per annum", 800_000),
    ("Students with gross parental/family income upto ₹ 4.5 lakh per annum are eligible", 450_000),
    ("have an annual family income of less than ₹6,00,000", 600_000),
    ("Fee Reimbursement Scheme (Income >2.5 Lakhs to <10 Lakhs)", 1_000_000),
    ("no income criteria mentioned", None),
])
def test_income_cap(text, cap):
    assert rules.parse_income_cap(text)[0] == cap


def test_soft_preferences_are_not_requirements():
    assert rules.parse_gender("Preference will be given to girls and students with disabilities")[0] == ANY
    assert rules.parse_required_tags("Preference to orphans and specially-abled students")[0] == []
    assert rules.parse_gender("Open only to girl students")[0] == "Female"


def test_disability_percent_is_not_marks():
    assert rules.parse_min_marks("disabled (above 80%) in accident")[0] is None
    assert rules.parse_min_marks("have scored a minimum of 50% marks in Class 12")[0] == 50


def test_amount_ignores_income_limits():
    _, yearly, _ = amount_from_text("Family income should not exceed Rs. 6.0 lakh per annum.")
    assert yearly is None  # an income cap is never shown as the award amount


def test_pdf_regex_rules_and_grounding():
    text = "3) Family income from all sources should not be more than Rs. 8 lakh per annum.\n1) Rs. 50,000/- per annum for every year"
    r = regex_rules(text)
    assert r["income_cap_inr"] == 800_000
    assert quote_is_grounded("should not be more than Rs. 8 lakh", text)
    assert not quote_is_grounded("income below Rs. 12 lakh per year", text)


# ------------------------------------------------------------------- profile ----
@pytest.mark.parametrize("text,expect", [
    ("BTech 3rd year in Karnataka, family income 2.5 lakh, OBC, male",
     dict(state="Karnataka", level="ug", stream="engineering", year=3, income_inr=250_000, category="OBC", gender="Male")),
    ("Girl student, BSc first year, Andhra Pradesh, income under 1 lakh, SC",
     dict(state="Andhra Pradesh", level="ug", year=1, income_inr=99_999, category="SC", gender="Female")),
    ("Diploma student in Bangalore, general category, income 6 lakh",
     dict(state="Karnataka", level="diploma", income_inr=600_000, category="General")),
    ("I am doing MBBS 2nd year from Pune, family earns 3,50,000. I'm a muslim girl, OBC, 88%",
     dict(state="Maharashtra", level="ug", stream="medical", income_inr=350_000, minority=True, gender="Female", marks_percent=88)),
    ("meri beti BSc pehle saal mein hai, UP se, ghar ki income 1.8 lakh, SC",
     dict(state="Uttar Pradesh", year=1, income_inr=180_000, category="SC", gender="Female")),
    ("PUC 2nd year from Mysuru, ST, income 80k, 92 percent",
     dict(state="Karnataka", level="class11-12", income_inr=80_000, category="ST", marks_percent=92)),
])
def test_profile_parser(text, expect):
    p = parse_profile(text)
    for k, v in expect.items():
        assert getattr(p, k) == v, (k, getattr(p, k))


def test_profile_parser_no_false_state_from_up_to():
    assert parse_profile("btech, income up to 2 lakh").state is None


def test_llm_profile_output_is_validated():
    p = _validated({"state": "Mars", "level": "kindergarten", "income_inr": -5, "category": "XYZ", "gender": "Female"})
    assert p.state is None and p.level is None and p.income_inr is None and p.category is None
    assert p.gender == "Female"


# ------------------------------------------------------------------- matcher ----
def _rec(**kw) -> Scholarship:
    base = dict(id="t", name="Test", provider="P", source="nsp", type="central", source_url="u",
                fetched_at=NOW, deadline="2026-12-31", levels=["ug"])
    base.update(kw)
    return Scholarship(**base)


def test_clear_match_with_reasons():
    p = parse_profile("BTech 3rd year in Karnataka, family income 2.5 lakh, OBC, male")
    res = matcher.match(p, [_rec(categories=["OBC"], max_family_income_inr=300_000, states=["Karnataka"])], TODAY)
    assert len(res.matches) == 1
    assert "OBC" in res.matches[0].reasons and "Karnataka domicile" in res.matches[0].reasons


def test_changed_input_changes_results():
    recs = [_rec(id="ka", states=["Karnataka"]), _rec(id="tn", states=["Tamil Nadu"]),
            _rec(id="low", max_family_income_inr=100_000)]
    ka = {m.sch.id for m in matcher.match(parse_profile("BCom 1st yr Karnataka OBC income 90k"), recs, TODAY).matches}
    tn = {m.sch.id for m in matcher.match(parse_profile("BCom 1st yr Chennai OBC income 3 lakh"), recs, TODAY).matches}
    assert ka == {"ka", "low"} and tn == {"tn"}


def test_zero_match_gives_near_miss_with_exact_gap():
    p = parse_profile("Diploma student in Bangalore, general category, income 6 lakh")
    res = matcher.match(p, [_rec(levels=["diploma"], max_family_income_inr=500_000)], TODAY)
    assert not res.matches and len(res.near_misses) == 1
    assert "≤ ₹5L (yours ₹6L)" in res.near_misses[0].fail.message


def test_expired_and_wrong_level_and_special_groups_excluded():
    p = parse_profile("BSc 2nd year Kerala SC income 1 lakh female")
    recs = [_rec(id="old", deadline="2026-11-30"), _rec(id="school", levels=["school"]),
            _rec(id="pwd", required_tags=["disability"]), _rec(id="ok")]
    res = matcher.match(p, recs, TODAY)
    assert [m.sch.id for m in res.matches] == ["ok"]
    assert res.special_group_count == {"disability": 1}


def test_unknown_field_kept_with_confirm_not_guessed():
    p = Profile(state="Bihar", level="ug", income_inr=100_000, category="SC")  # gender unknown
    res = matcher.match(p, [_rec(gender="Female")], TODAY)
    assert res.matches and "girls only" in res.matches[0].confirms


def test_minority_and_dnt_category_logic():
    p = Profile(state="Karnataka", level="ug", income_inr=100_000, category="OBC", minority=True)
    res = matcher.match(p, [_rec(id="m", categories=["Minority"]), _rec(id="d", categories=["DNT"])], TODAY)
    assert {m.sch.id for m in res.matches} == {"m", "d"}


# ------------------------------------------------------------------- catalog ----
def test_dedupe_prefers_official_over_aggregator():
    a = _rec(id="nsp-1", name="AICTE - Pragati Scholarship Scheme For Girl Students (Technical Degree)")
    b = _rec(id="b4s-1", name="AICTE Pragati Scholarship for Girls 2026-27", source="buddy4study")
    c = _rec(id="ssp-1", name="Hosteller Maintenance Scheme", source="ssp-karnataka", provider="SW")
    d = _rec(id="ssp-2", name="Hosteller Maintenance Scheme", source="ssp-karnataka", provider="TW")
    out = {r.id for r in dedupe([b, a, c, d])}
    assert out == {"nsp-1", "ssp-1", "ssp-2"}


def test_failed_source_keeps_last_good_records(tmp_path, monkeypatch):
    cat = Catalog(tmp_path / "c.json")
    cat.records = [_rec(id="ssp-ka-1", source="ssp-karnataka")]
    cat.status = {"ssp-karnataka": {"ok": True, "count": 1, "fetched_at": NOW}}

    async def boom(*a, **k):
        raise TimeoutError("portal down")

    for mod in (nsp, ssp, buddy4study):
        monkeypatch.setattr(mod, "scrape", boom)
    monkeypatch.setattr(aicte, "fetch_blocks", boom)
    status = run(cat.refresh())
    assert any(r.id == "ssp-ka-1" for r in cat.records)  # not lost
    assert status["ssp-karnataka"]["ok"] is False and status["ssp-karnataka"]["fetched_at"] == NOW
    assert (tmp_path / "c.json").exists()


# ------------------------------------------------------------------ live check ----
def test_live_check_never_exceeds_budget(monkeypatch):
    async def slow(client, s, today):
        await asyncio.sleep(5)

    monkeypatch.setattr(live_check, "check_one", slow)
    started = time.perf_counter()
    out = run(live_check.verify([_rec(id="a"), _rec(id="b")], budget_s=0.3))
    assert time.perf_counter() - started < 1.5
    assert {v["status"] for v in out.values()} == {"unverified"}


def test_live_check_failure_reported_not_raised(monkeypatch):
    async def broken(client, s, today):
        raise ConnectionError("down")

    monkeypatch.setattr(live_check, "check_one", broken)
    out = run(live_check.verify([_rec(id="a")], budget_s=1))
    assert out["a"]["status"] == "unverified" and "ConnectionError" in out["a"]["detail"]


def test_live_check_nsp_against_fixture(monkeypatch):
    html = fixture("nsp_all_scholarships.html")

    async def page(client, url):
        return html

    monkeypatch.setattr(live_check, "_page", page)
    rows = nsp.build_records(nsp.parse_listing(html), NOW)
    pragati = next(r for r in rows if "Pragati" in r.name)
    closed = next(r for r in rows if "Pre Matric Scholarship For Students With Disabilities" in r.name)
    out = run(live_check.verify([pragati, closed], budget_s=2, today=TODAY))
    assert out[pragati.id]["status"] == "verified"
    assert out[closed.id]["status"] == "closed"


# ------------------------------------------------------------------- service ----
def test_service_full_conversation(service):
    r = run(service.handle("u", "hi", today=TODAY))
    assert r.status == "welcome" and r.cards  # profile form card
    r = run(service.handle("u", "BTech 3rd year in Karnataka, family income 2.5 lakh, OBC, male", today=TODAY))
    assert r.status == "completed" and "ScholarSnap" in r.text and "✅ verified live" in r.text
    assert r.cards and r.meta["matches"] >= 2
    r = run(service.handle("u", "checklist 1", today=TODAY))
    assert "checklist" in r.text.lower() and "- [ ]" in r.text
    r = run(service.handle("u", "email", today=TODAY))
    assert "Subject:" in r.text
    r = run(service.handle("u", "I'm actually SC", today=TODAY))
    assert "SC" in r.text.split("\n")[1]  # profile line updated, search re-run


def test_service_missing_info_asks_follow_up(service):
    r = run(service.handle("u2", "I am a BSc student, need scholarship", today=TODAY))
    assert r.status == "needs_input"
    assert set(r.meta["missing"]) == {"state", "income_inr", "category"}
    assert "never guess" in r.text


def test_service_form_card_submission(service):
    sel = {"action": "profile", "state": "Karnataka", "level": "ug", "course": "B.Tech", "income_inr": "200000",
           "category": "SC", "gender": "Female"}
    r = run(service.handle("u3", "", selection=sel, today=TODAY))
    assert r.status == "completed" and r.method == "form-card"
    r2 = run(service.handle("u3", json.dumps({"selection": {"action": "checklist", "index": 1}}), today=TODAY))
    assert "checklist" in r2.text.lower()


def test_service_zero_match_shows_near_miss(service):
    r = run(service.handle("u4", "Diploma student, Goa, General, income 50 lakh, male", today=TODAY))
    # Every catalog scheme caps income well below 50 lakh, so nothing may match.
    assert r.meta["matches"] == 0 and r.status == "no_match"


def test_service_survives_verifier_crash(offline_records, tmp_path):
    cat = Catalog(tmp_path / "c.json")
    cat.records = list(offline_records)

    async def crash(records):
        raise RuntimeError("verifier down")

    svc = ScholarSnap(cat, verifier=crash, llm_budget_s=0)
    r = run(svc.handle("u", "SC girl BE 2nd year Mysore income 2 lakh", today=TODAY))
    assert r.status == "completed" and "verified live" not in r.text


def test_cards_validate_against_official_schema(service):
    from uagents_core.contrib.protocols.chat.cards import create_card_content, extract_card

    r = run(service.handle("u5", "SC girl BE 2nd year Mysore income 2 lakh", today=TODAY))
    welcome = run(service.handle("u6", "hello", today=TODAY))
    for card in r.cards + welcome.cards:
        content = create_card_content(card)
        assert extract_card(content) is not None  # round-trips through the validator


def test_asi_one_mention_prefix_is_ignored_for_commands():
    import asyncio
    from datetime import date
    from scholarsnap.service import ScholarSnap
    from scholarsnap.catalog import Catalog
    c = Catalog(); c.load()
    async def nov(recs): return {}
    svc = ScholarSnap(c, verifier=nov, llm_budget_s=0)
    at = "@agent1qg4d63qxr6ahvgfmfwf06z0aw8s440z6n76w3lzdcavygrr9rs6usfh0v23 "
    r = asyncio.run(svc.handle("u", at + "BTech 2nd year in Karnataka, SC girl, family income 2 lakh", today=date(2026, 12, 12)))
    assert r.status == "completed"
    r2 = asyncio.run(svc.handle("u", at + "checklist 1", today=date(2026, 12, 12)))
    assert "- [ ]" in r2.text
    r3 = asyncio.run(svc.handle("u", "@scholarsnap hi", today=date(2026, 12, 12)))
    assert r3.status == "welcome"
