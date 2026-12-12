# ScholarSnap 🎓

![tag:innovationlab](https://img.shields.io/badge/innovationlab-3D8BD3)
![tag:hackathon](https://img.shields.io/badge/hackathon-5F43F1)

**Indian college students miss scholarships buried across portals. ScholarSnap finds yours in seconds, inside an ASI:One chat.**

- **Agent name:** ScholarSnap
- **Agent address:** `agent1qg4d63qxr6ahvgfmfwf06z0aw8s440z6n76w3lzdcavygrr9rs6usfh0v23`
- **Agentverse profile:** https://agentverse.ai/agents/details/agent1qg4d63qxr6ahvgfmfwf06z0aw8s440z6n76w3lzdcavygrr9rs6usfh0v23/profile
- **Chat on ASI:One:** `https://asi1.ai/ai/<handle>`

## What it does

Tell it about yourself in plain words, Hinglish works too:

> BTech 2nd year in Mysuru, SC girl, family income 2 lakh

Within a few seconds you get the scholarships you're eligible for, ranked by fit. Each one shows:

- amount, deadline (✅ re-checked live on the official portal) and the official apply link
- **why you match**, quoting the official eligibility text
- what to double-check

Follow-ups:

- `checklist 2`: the document checklist with a deadline plan
- `email 2`: a draft email to your college scholarship cell
- `more`, `status`, `reset`, or simply "I'm actually OBC" to update your profile

If nothing matches, it shows near-misses and what's missing ("income ≤ ₹2.5L, yours ₹3L"). If key facts are missing, it asks for them instead of guessing. In ASI:One, the profile form and results come as interactive cards.

## Why it's not a chatbot wrapper

```
ASI:One ──ACP──► Orchestrator (ack immediately, 15 s SLA guard, telemetry)
                   │ 1. profile: deterministic parser (+ LLM only for missing fields, validated)
                   │ 2. matcher: pure-Python hard rules + scoring over the live catalog
                   ├──► Verifier agent: re-checks top deadlines on the official portal (4 s box)
                   └──► Drafter agent: document checklist + email draft
Scout agent ──every 6 h──► live scrape: NSP · Karnataka SSP (official eligibility API)
                           · AICTE · Buddy4Study  ──► catalog (last-good kept per source)
```

- **Live data, not a static list.** The Scout scrapes the official portals on a schedule, and the Verifier re-checks the deadlines of the results you're shown at reply time.
- **The LLM never decides eligibility.** Rules come from official tables, NSP guideline PDFs (regex, plus an optional LLM pass whose quotes must appear verbatim in the PDF) and scheme names. Every rule keeps its evidence quote.
- **Never invents.** An unknown amount shows as "check official page". Unknown profile facts become "confirm" items, never guesses. Aggregator listings are dropped when an official copy exists.
- **Multi-agent (uAgents Bureau).** The Scout, Verifier and Drafter are separate agents talking over messages. If one is slow, the orchestrator falls back in-process, so a reply always arrives within 15 s.

## Run it

```bash
cp .env.example .env            # set AGENT_SEED (keep it stable), OPENROUTER_API_KEY or NEBIUS_*
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

python3 scripts/refresh_catalog.py          # first live scrape (~15 s)
python3 agent.py --local-test "BCom 1st year Karnataka OBC income 1 lakh"
python3 register_stub.py                    # prints agent address + profile URL
python3 agent.py                            # runs the 4-agent Bureau with mailbox
```

LLM: Nebius Token Factory if `NEBIUS_API_KEY` + `NEBIUS_MODEL_ID` are set, otherwise free OpenRouter models, then Groq or OpenAI. The LLM is optional: with `SCHOLARSNAP_DISABLE_LLM=true` everything still works. See `.env.example` for all settings.

Deploy: `Dockerfile` included (Render / Railway / Fly.io). Set the same env vars on the host.

## Tests

```bash
python -m pytest tests -q -p no:asyncio     # offline: parsers on saved real pages, matcher, service, cards
python3 test_smoke.py                        # starter checks: ACK path, SLA guard, telemetry
python tests/integration_bureau.py           # live 4-agent Bureau round-trip (local, no mailbox)
```

The offline tests run on real portal pages saved on 12 Dec 2026 (`tests/fixtures/`). Results in tests are simulated: live checks are stubbed.

## Data sources

- National Scholarship Portal: scholarships.gov.in
- Karnataka SSP: ssp.karnataka.gov.in
- AICTE student schemes: aicte.gov.in
- Buddy4Study: labelled as an aggregator, so confirm on the provider's page

Always apply on the official link shown.
