"""v3 multi-agent setup: ScholarSnap orchestrator + three specialist uAgents.

- Scout       : scrapes all sources on a schedule, writes the catalog snapshot and tells
                the orchestrator (CatalogUpdated) so it reloads.
- Verifier    : live re-check of shown results against the official sources.
- Drafter     : document checklist, deadline plan and email draft.

The orchestrator talks to specialists with request ids and futures. Every call has a
timeout and an in-process fallback, so a slow or dead specialist never breaks the
15-second reply. Agents run in one Bureau (one process) but are separate uAgents with
their own addresses and protocols.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from datetime import date

from uagents import Agent, Context, Model, Protocol

from . import live_check, render
from .catalog import Catalog
from .models import Profile, Scholarship

LOGGER = logging.getLogger("scholarsnap.agents")


# ------------------------------------------------------------------ messages ----
class VerifyRequest(Model):
    request_id: str
    records_json: str  # list[Scholarship.to_dict()]
    budget_s: float = 4.0


class VerifyResponse(Model):
    request_id: str
    results_json: str  # {id: result}


class DraftRequest(Model):
    request_id: str
    kind: str  # checklist | email
    scholarship_json: str
    profile_json: str
    today: str


class DraftResponse(Model):
    request_id: str
    markdown: str


class RefreshRequest(Model):
    reason: str = "manual"


class CatalogUpdated(Model):
    refreshed_at: str
    count: int


verify_proto = Protocol(name="ScholarSnapVerify", version="0.1.0")
draft_proto = Protocol(name="ScholarSnapDraft", version="0.1.0")
scout_proto = Protocol(name="ScholarSnapScout", version="0.1.0")


# ---------------------------------------------------------------- specialists ----
def make_verifier(seed: str) -> Agent:
    agent = Agent(name="scholarsnap-verifier", seed=seed + "-verifier")

    @verify_proto.on_message(VerifyRequest, replies=VerifyResponse)
    async def on_verify(ctx: Context, sender: str, msg: VerifyRequest):
        records = [Scholarship.from_dict(d) for d in json.loads(msg.records_json)]
        results = await live_check.verify(records, budget_s=msg.budget_s)
        await ctx.send(sender, VerifyResponse(request_id=msg.request_id, results_json=json.dumps(results)))

    agent.include(verify_proto)
    return agent


def make_drafter(seed: str) -> Agent:
    agent = Agent(name="scholarsnap-drafter", seed=seed + "-drafter")

    @draft_proto.on_message(DraftRequest, replies=DraftResponse)
    async def on_draft(ctx: Context, sender: str, msg: DraftRequest):
        s = Scholarship.from_dict(json.loads(msg.scholarship_json))
        p = Profile(**json.loads(msg.profile_json))
        today = date.fromisoformat(msg.today)
        md = render.email_markdown(s, p) if msg.kind == "email" else render.checklist_markdown(s, p, today)
        await ctx.send(sender, DraftResponse(request_id=msg.request_id, markdown=md))

    agent.include(draft_proto)
    return agent


def make_scout(seed: str, catalog_path, notify_address_getter, every_hours: float) -> Agent:
    agent = Agent(name="scholarsnap-scout", seed=seed + "-scout")
    catalog = Catalog(catalog_path)
    catalog.load()
    state = {"running": False}

    async def refresh(ctx: Context, reason: str):
        if state["running"]:
            return
        state["running"] = True
        try:
            ctx.logger.info("Scout refresh (%s)", reason)
            await catalog.refresh()
            target = notify_address_getter()
            if target:
                await ctx.send(target, CatalogUpdated(refreshed_at=catalog.refreshed_at or "", count=len(catalog.records)))
        except Exception as exc:  # noqa: BLE001
            ctx.logger.error("Scout refresh failed: %s", exc)
        finally:
            state["running"] = False

    @agent.on_interval(period=every_hours * 3600)
    async def scheduled(ctx: Context):
        # on_interval also fires at startup; skip if the snapshot is still fresh.
        catalog.load()
        if catalog.refreshed_at:
            from datetime import datetime, timezone

            age_h = (datetime.now(timezone.utc) - datetime.fromisoformat(catalog.refreshed_at)).total_seconds() / 3600
            if age_h < every_hours * 0.9:
                return
        # Run in the background so the agent loop stays responsive during a scrape.
        asyncio.create_task(refresh(ctx, "schedule"))

    @scout_proto.on_message(RefreshRequest)
    async def on_refresh(ctx: Context, sender: str, msg: RefreshRequest):
        asyncio.create_task(refresh(ctx, msg.reason))

    agent.include(scout_proto)
    return agent


# --------------------------------------------------------------- orchestrator ----
class SpecialistClient:
    """Request/response over uAgents messages (send_and_receive) with timeouts and fallbacks."""

    def __init__(self, verifier_address: str | None, drafter_address: str | None):
        self.verifier_address = verifier_address
        self.drafter_address = drafter_address
        self.stats = {"verify_remote": 0, "verify_fallback": 0, "draft_remote": 0, "draft_fallback": 0}

    async def _ask(self, ctx: Context, address: str, msg: Model, response_type: type[Model], timeout: float):
        """send_and_receive: the dispatcher hands the reply straight back to this await,
        so it works while the orchestrator is still inside its chat handler."""
        reply, status = await asyncio.wait_for(
            ctx.send_and_receive(address, msg, response_type, timeout=max(1, int(timeout))), timeout=timeout)
        if reply is None:
            raise TimeoutError(getattr(status, "detail", "no reply"))
        if getattr(reply, "request_id", msg.request_id) != msg.request_id:  # type: ignore[attr-defined]
            raise RuntimeError("mismatched reply")
        return reply

    def verifier_for(self, ctx: Context | None):
        async def verify(records: list[Scholarship]) -> dict[str, dict]:
            budget = float(os.getenv("VERIFY_BUDGET_SECONDS", "4"))
            if ctx is not None and self.verifier_address:
                try:
                    reply = await self._ask(ctx, self.verifier_address, VerifyRequest(
                        request_id=str(uuid.uuid4()), records_json=json.dumps([r.to_dict() for r in records]),
                        budget_s=budget), VerifyResponse, timeout=budget + 1.5)
                    self.stats["verify_remote"] += 1
                    results = json.loads(reply.results_json)
                    for r in results.values():
                        r["by"] = "verifier-agent"
                    return results
                except Exception as exc:  # noqa: BLE001
                    LOGGER.warning("Verifier agent unavailable (%s); checking in-process", type(exc).__name__)
            self.stats["verify_fallback"] += 1
            results = await live_check.verify(records, budget_s=budget)
            for r in results.values():
                r["by"] = "in-process"
            return results
        return verify

    def drafter_for(self, ctx: Context | None):
        async def draft(kind: str, s: Scholarship, p: Profile, today: date) -> tuple[str, str]:
            if ctx is not None and self.drafter_address:
                try:
                    reply = await self._ask(ctx, self.drafter_address, DraftRequest(
                        request_id=str(uuid.uuid4()), kind=kind, scholarship_json=json.dumps(s.to_dict()),
                        profile_json=json.dumps(p.to_dict()), today=today.isoformat()), DraftResponse, timeout=3.0)
                    self.stats["draft_remote"] += 1
                    return reply.markdown, "drafter-agent"
                except Exception as exc:  # noqa: BLE001
                    LOGGER.warning("Drafter agent unavailable (%s); drafting in-process", type(exc).__name__)
            self.stats["draft_fallback"] += 1
            md = render.email_markdown(s, p) if kind == "email" else render.checklist_markdown(s, p, today)
            return md, "drafter-fallback-in-process"
        return draft


def orchestrator_protocol(client: SpecialistClient, catalog: Catalog) -> Protocol:
    proto = Protocol(name="ScholarSnapOrchestrator", version="0.1.0")

    @proto.on_message(CatalogUpdated)
    async def on_catalog(ctx: Context, sender: str, msg: CatalogUpdated):
        if catalog.load():
            ctx.logger.info("Catalog reloaded from Scout: %d records (%s)", len(catalog.records), msg.refreshed_at)

    return proto
