"""
ScholarSnap — live Indian scholarship matcher on ASI:One (built on the Merry Shipmas starter).

Flow per message: ack immediately -> profile (parser, LLM only for gaps) -> deterministic
matcher over the live-scraped catalog -> live re-check of the top results on the
official sites -> markdown + Interactive Cards. Hard 15 s SLA guard around all of it.

v3 runs four uAgents in one Bureau: ScholarSnap (orchestrator, registered on
Agentverse) + Scout (scraper) + Verifier (live checks) + Drafter (checklists/emails).

Starter features kept:
- Immediate ChatAcknowledgement on every inbound ChatMessage
- Non-blocking Merry Shipmas telemetry via fetch_users_ping.track_shipmas_user(sender)
  (only on non-empty user text messages, never on empty session control frames)
- Hard 15-second SLA guard (asyncio.wait_for) with clean structured fallback
- Bounded in-memory multi-turn conversation history per sender
- Structured ASI:One response helper showing live model + latency proof
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
from pathlib import Path
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Awaitable, Callable, Sequence
from uuid import uuid4

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

from fetch_users_ping import track_shipmas_user
from scholarsnap import AGENT_DISPLAY_NAME
from scholarsnap.catalog import Catalog
from scholarsnap.service import ScholarSnap

logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(name)s: %(message)s")
LOGGER = logging.getLogger("shipmas.fetch_agent")

_PLACEHOLDER_SEEDS = {
    "",
    "replace-with-a-unique-random-seed-phrase",
    "replace-with-a-random-seed-phrase",
    "shipmas-dev-seed-change-me",
}

_MAX_HISTORY_TURNS = 4
_MAX_HISTORY_SENDERS = 256
_HISTORY_TTL_SECONDS = 1800.0
_CONVERSATION_HISTORY: OrderedDict[str, tuple[float, list[dict[str, str]]]] = OrderedDict()


def _float_env(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        parsed = float(raw)
        return parsed if parsed > 0 else default
    except ValueError:
        return default


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        parsed = int(raw)
        return parsed if parsed > 0 else default
    except ValueError:
        return default


def is_placeholder_seed(seed: str) -> bool:
    cleaned = (seed or "").strip()
    return cleaned in _PLACEHOLDER_SEEDS or cleaned.startswith("replace-with-")


def _get_history(sender: str) -> list[dict[str, str]]:
    now = time.monotonic()
    entry = _CONVERSATION_HISTORY.get(sender)
    if not entry:
        return []
    ts, turns = entry
    if now - ts > _HISTORY_TTL_SECONDS:
        _CONVERSATION_HISTORY.pop(sender, None)
        return []
    _CONVERSATION_HISTORY.move_to_end(sender)
    return list(turns)


def _append_history(sender: str, user_text: str, reply_text: str) -> None:
    if not sender:
        return
    now = time.monotonic()
    turns = _get_history(sender)
    turns.append({"role": "user", "content": user_text[:600]})
    turns.append({"role": "assistant", "content": reply_text[:600]})
    turns = turns[-(2 * _MAX_HISTORY_TURNS) :]
    _CONVERSATION_HISTORY[sender] = (now, turns)
    _CONVERSATION_HISTORY.move_to_end(sender)
    while len(_CONVERSATION_HISTORY) > _MAX_HISTORY_SENDERS:
        _CONVERSATION_HISTORY.popitem(last=False)


def reset_history() -> None:
    _CONVERSATION_HISTORY.clear()


def extract_user_text(content_items: Sequence[object]) -> str:
    """Extract non-empty text parts while ignoring session control frames."""
    text_parts: list[str] = []
    for item in content_items:
        item_type = getattr(item, "type", "")
        text = getattr(item, "text", None)
        if item_type == "text" and isinstance(text, str) and text.strip():
            text_parts.append(text.strip())
    return "\n".join(text_parts).strip()


def format_structured_reply(
    *,
    title: str,
    summary: str,
    actions: Sequence[str] = (),
    model: str = "unconfigured",
    latency_ms: int = 0,
    status: str = "completed",
) -> str:
    """Build a crisp structured reply readable in ASI:One chat cards."""
    lines = [
        f"### {title}",
        "",
        summary.strip(),
    ]
    if actions:
        lines.append("")
        lines.append("**Next actions:**")
        for idx, action in enumerate(actions, start=1):
            lines.append(f"{idx}. {action}")
    lines.append("")
    lines.append(f"`status: {status} | model: {model} | latency: {latency_ms} ms`")
    return "\n".join(lines)


_SERVICE: ScholarSnap | None = None
_CATALOG: Catalog | None = None


def get_catalog() -> Catalog:
    global _CATALOG
    if _CATALOG is None:
        _CATALOG = Catalog()
        if not _CATALOG.load():
            LOGGER.warning("No catalog snapshot yet; run `python scripts/refresh_catalog.py` or wait for the Scout.")
    return _CATALOG


def get_service() -> ScholarSnap:
    global _SERVICE
    if _SERVICE is None:
        _SERVICE = ScholarSnap(
            get_catalog(),
            llm_budget_s=min(_float_env("LLM_TIMEOUT_SECONDS", 12.0), _float_env("PROFILE_LLM_BUDGET_SECONDS", 4.0)),
            verify_budget_s=_float_env("VERIFY_BUDGET_SECONDS", 4.0),
        )
    return _SERVICE


def reset_service() -> None:
    global _SERVICE, _CATALOG
    _SERVICE, _CATALOG = None, None


def _engine_label(method: str) -> str:
    if method.startswith("parser+llm:"):
        return "parser + " + method.split(":", 1)[1]
    return method


async def run_specialist_task(
    user_text: str,
    *,
    history: list[dict[str, str]] | None = None,
    sender: str = "local-tester",
    selection: dict | None = None,
    verifier=None,
    drafter=None,
) -> dict:
    """ScholarSnap's real workflow: profile -> live-scraped catalog match -> live verification."""
    started = time.perf_counter()
    reply = await get_service().handle(sender, user_text, selection=selection, verifier=verifier, drafter=drafter)
    engine = _engine_label(reply.method)
    if reply.meta.get("verified_by"):
        engine += f" + live check ({reply.meta['verified_by']})"
    return {
        "text": reply.text,
        "cards": reply.cards,
        "status": reply.status,
        "model": engine,
        "latency_ms": int((time.perf_counter() - started) * 1000),
        "meta": reply.meta,
    }


def _footer(status: str, model: str, latency_ms: int) -> str:
    return f"\n\n`{AGENT_DISPLAY_NAME} · status: {status} | engine: {model} | latency: {latency_ms} ms`"


async def handle_user_message(
    user_text: str,
    *,
    sender: str = "local-tester",
    sla_seconds: float | None = None,
    worker: Callable[[str], Awaitable[dict]] | None = None,
    track_usage: bool = True,
    selection: dict | None = None,
    verifier=None,
    drafter=None,
) -> tuple[str, list]:
    """Core handler: hard SLA guard, telemetry, history. Returns (markdown, card payloads)."""
    clean_text = (user_text or "").strip()
    if not clean_text and not selection:
        return "", []

    if track_usage:
        track_shipmas_user(sender)

    deadline = _float_env("AGENT_SLA_SECONDS", 15.0) if sla_seconds is None else sla_seconds
    started = time.perf_counter()
    history = _get_history(sender)

    try:
        if worker is not None:
            result = await asyncio.wait_for(worker(clean_text), timeout=deadline)
        else:
            result = await asyncio.wait_for(
                run_specialist_task(clean_text, history=history, sender=sender, selection=selection,
                                    verifier=verifier, drafter=drafter),
                timeout=deadline,
            )
        text = str(result.get("text", "")).strip()
        _append_history(sender, clean_text or "[card]", text)
        latency = int((time.perf_counter() - started) * 1000)
        return (
            text + _footer(str(result.get("status", "completed")), str(result.get("model", "deterministic")), latency),
            list(result.get("cards") or []),
        )
    except asyncio.TimeoutError:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        LOGGER.warning("SLA timeout after %d ms (deadline=%.1fs)", elapsed_ms, deadline)
        text = (
            f"### 🎓 {AGENT_DISPLAY_NAME} — taking too long\n\n"
            "A live source was slow, so I stopped instead of keeping you waiting.\n\n"
            "**Next:** send the same message again (results are cached now), or `status` to see source health."
        )
        return text + _footer("fallback_timeout", "timeout-guard", elapsed_ms), []
    except Exception as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        LOGGER.error("Specialist task failed after %d ms: %s: %s", elapsed_ms, type(exc).__name__, exc)
        text = (
            f"### 🎓 {AGENT_DISPLAY_NAME} — temporary error\n\n"
            f"Something went wrong on my side ({type(exc).__name__}). Please try again in a few seconds."
        )
        return text + _footer("fallback_error", "error-guard", elapsed_ms), []


async def handle_user_query(
    user_text: str,
    *,
    sender: str = "local-tester",
    sla_seconds: float | None = None,
    worker: Callable[[str], Awaitable[dict]] | None = None,
    track_usage: bool = True,
) -> str:
    """Text-only wrapper (local tests and CLI)."""
    text, _cards = await handle_user_message(
        user_text, sender=sender, sla_seconds=sla_seconds, worker=worker, track_usage=track_usage
    )
    return text


def _card_contents(cards: list) -> list:
    try:
        from uagents_core.contrib.protocols.chat.cards import create_card_content
    except ImportError:
        return []
    out = []
    for card in cards:
        try:
            out.append(create_card_content(card, card_id=uuid4()))
        except Exception as exc:  # noqa: BLE001 - a bad card must never block the text reply
            LOGGER.warning("Dropping invalid card: %s", exc)
    return out


def extract_selection(content_items: Sequence[object]) -> dict | None:
    """Card responses arrive as MetadataContent; return the selection dict if any."""
    try:
        from uagents_core.contrib.protocols.chat import MetadataContent
        from uagents_core.contrib.protocols.chat.cards import extract_card_response
    except ImportError:
        return None
    for item in content_items:
        if isinstance(item, MetadataContent):
            resp = extract_card_response(item)
            if resp and not resp.cancelled and resp.selection:
                return dict(resp.selection)
    return None


def create_uagent():
    """Build the Bureau: ScholarSnap orchestrator (Agentverse mailbox) + Scout, Verifier, Drafter."""
    from uagents import Agent, Bureau, Context, Protocol
    from uagents_core.contrib.protocols.chat import (
        ChatAcknowledgement,
        ChatMessage,
        EndSessionContent,
        StartSessionContent,
        TextContent,
        chat_protocol_spec,
    )

    from scholarsnap.agents import (
        RefreshRequest,
        SpecialistClient,
        make_drafter,
        make_scout,
        make_verifier,
        orchestrator_protocol,
    )

    seed = os.getenv("AGENT_SEED", "").strip()
    if is_placeholder_seed(seed) and os.getenv("ALLOW_DEV_SEED", "").lower() != "true":
        raise ValueError(
            "Set a unique AGENT_SEED in .env so your agent does not collide on Agentverse. "
            'Generate one with: python3 -c "import secrets; print(secrets.token_hex(24))"'
        )
    seed = seed or "shipmas-dev-seed-change-me"

    agent = Agent(
        name=os.getenv("AGENT_NAME", "scholarsnap"),
        seed=seed,
        port=_int_env("AGENT_PORT", 8001),
        mailbox=os.getenv("AGENT_MAILBOX", "true").lower() == "true",
        readme_path=str(Path(__file__).with_name("AGENTVERSE_README.md")),
        description=("Finds the Indian scholarships you qualify for in seconds: say hi, pick your state, course, "
                     "category and income, and get open scholarships with live-verified deadlines and official apply links."),
        publish_agent_details=True,
    )

    multi = os.getenv("MULTI_AGENT", "true").lower() == "true"
    catalog = get_catalog()
    specialists = []
    client = SpecialistClient(None, None)
    if multi:
        verifier = make_verifier(seed)
        drafter = make_drafter(seed)
        scout = make_scout(seed, catalog.path, lambda: str(agent.address), _float_env("REFRESH_HOURS", 6.0))
        specialists = [verifier, drafter, scout]
        client = SpecialistClient(str(verifier.address), str(drafter.address))
        agent.include(orchestrator_protocol(client, catalog))

        @agent.on_event("startup")
        async def kick_scout(ctx: Context):
            stale = not catalog.records
            if catalog.refreshed_at:
                from datetime import datetime as _dt

                age_h = (_dt.now(timezone.utc) - _dt.fromisoformat(catalog.refreshed_at)).total_seconds() / 3600
                stale = stale or age_h > _float_env("REFRESH_HOURS", 6.0)
            if stale:
                await ctx.send(str(scout.address), RefreshRequest(reason="startup: catalog stale"))
            ctx.logger.info("Specialists: verifier=%s drafter=%s scout=%s", verifier.address, drafter.address, scout.address)

    chat_proto = Protocol(spec=chat_protocol_spec)

    @chat_proto.on_message(ChatMessage)
    async def on_chat_message(ctx: Context, sender: str, msg: ChatMessage):
        # 1. Immediate acknowledgement so ASI:One knows the agent is alive
        await ctx.send(
            sender,
            ChatAcknowledgement(
                timestamp=datetime.now(timezone.utc),
                acknowledged_msg_id=msg.msg_id,
            ),
        )

        # 2. Inspect session lifecycle frames, user text and card responses
        for item in msg.content:
            if isinstance(item, StartSessionContent):
                ctx.logger.info("Chat session started (msg_id=%s)", msg.msg_id)
            elif isinstance(item, EndSessionContent):
                ctx.logger.info("Chat session ended (msg_id=%s)", msg.msg_id)

        user_text = extract_user_text(msg.content)
        selection = extract_selection(msg.content)
        if not user_text and not selection:
            return

        # 3. Non-blocking Merry Shipmas usage ping (only for real user turns)
        track_shipmas_user(sender)
        ctx.logger.info("Handling inbound turn (%d chars, card=%s)", len(user_text), bool(selection))

        # 4. Run the workflow under the hard <15s SLA guard; specialists via messages
        reply_text, cards = await handle_user_message(
            user_text,
            sender=sender,
            track_usage=False,  # Already tracked in step 3
            selection=selection,
            verifier=client.verifier_for(ctx) if multi else None,
            drafter=client.drafter_for(ctx) if multi else None,
        )

        await ctx.send(
            sender,
            ChatMessage(
                timestamp=datetime.now(timezone.utc),
                msg_id=uuid4(),
                content=[TextContent(type="text", text=reply_text), *_card_contents(cards)],
            ),
        )

    @chat_proto.on_message(ChatAcknowledgement)
    async def on_ack(ctx: Context, sender: str, msg: ChatAcknowledgement):
        ctx.logger.debug("Ack for %s", msg.acknowledged_msg_id)

    agent.include(chat_proto, publish_manifest=True)

    if not specialists:
        return agent, agent
    # Hosts like Render give the public port in $PORT; the Bureau serves the inspector/health there.
    bureau = Bureau(agents=[agent, *specialists], port=_int_env("PORT", 8000))
    return bureau, agent


def main() -> None:
    parser = argparse.ArgumentParser(description="ScholarSnap uAgent (Merry Shipmas 2026)")
    parser.add_argument(
        "--local-test",
        type=str,
        default=None,
        help="Run a single query locally and print the reply without starting uAgents.",
    )
    args = parser.parse_args()

    if args.local_test is not None:
        output = asyncio.run(handle_user_query(args.local_test, track_usage=False))
        print(output)
        return

    runner, agent = create_uagent()
    print(f"Starting Fetch.ai agent: {agent.name}")
    print(f"Agentverse address: {agent.address}")
    print(f"Agentverse profile: https://agentverse.ai/agents/details/{agent.address}/profile")
    port = int(os.getenv("AGENT_PORT", "8000") or 8000) if runner is agent else 8000
    print(f"Agent Inspector (open this, click Connect -> Mailbox): "
          f"https://agentverse.ai/inspect/?uri=http%3A//127.0.0.1%3A{port}&address={agent.address}")
    runner.run()


if __name__ == "__main__":
    main()
