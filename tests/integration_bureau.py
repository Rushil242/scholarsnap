"""Live integration test of the 4-agent Bureau (no Agentverse needed).

A local 'ASI:One-like' client agent joins the Bureau, sends chat messages and a card
selection to ScholarSnap, and checks: ack arrives, replies arrive < 15 s, the reply
carries a card, and the Verifier/Drafter specialist agents answered over messages.

Run: python tests/integration_bureau.py   (needs network for live checks)
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
os.environ.setdefault("AGENT_SEED", "integration-test-seed-not-for-production-0001")
os.environ["AGENT_MAILBOX"] = "false"
os.environ["MULTI_AGENT"] = "true"
os.environ["REFRESH_HOURS"] = "1000"  # don't scrape during the test
os.environ.setdefault("SCHOLARSNAP_DISABLE_LLM", "1")
for k in ("MS_PROJECT_ID", "MS_INGEST_KEY"):
    os.environ.pop(k, None)  # never send telemetry from tests

from uagents import Agent, Context  # noqa: E402
from uagents_core.contrib.protocols.chat import (  # noqa: E402
    ChatAcknowledgement, ChatMessage, MetadataContent, TextContent,
)
from uagents_core.contrib.protocols.chat.cards import create_card_response_content, extract_card  # noqa: E402

import agent as app  # noqa: E402

SCRIPT = [
    ("text", "BTech 3rd year in Karnataka, family income 2.5 lakh, OBC, male"),
    ("card", {"action": "checklist", "index": 1}),
    ("text", "email 2"),
]
results: dict = {"acks": 0, "replies": [], "errors": []}


def main() -> int:
    bureau, scholarsnap = app.create_uagent()
    loop = bureau._loop  # noqa: SLF001
    client = Agent(name="test-client", seed="integration-test-client-seed-0001")
    state = {"step": 0, "sent_at": 0.0}

    async def send_step(ctx: Context):
        kind, payload = SCRIPT[state["step"]]
        content = [TextContent(type="text", text=payload)] if kind == "text" else [
            create_card_response_content(selection=payload)]
        state["sent_at"] = time.perf_counter()
        await ctx.send(str(scholarsnap.address), ChatMessage(timestamp=datetime.now(timezone.utc), msg_id=uuid4(), content=content))

    @client.on_event("startup")
    async def start(ctx: Context):
        await asyncio.sleep(1.0)
        await send_step(ctx)

    @client.on_message(ChatAcknowledgement)
    async def on_ack(ctx: Context, sender: str, msg: ChatAcknowledgement):
        results["acks"] += 1

    @client.on_message(ChatMessage)
    async def on_reply(ctx: Context, sender: str, msg: ChatMessage):
        took = time.perf_counter() - state["sent_at"]
        text = next((c.text for c in msg.content if isinstance(c, TextContent)), "")
        cards = [extract_card(c) for c in msg.content if isinstance(c, MetadataContent)]
        results["replies"].append({"step": state["step"], "seconds": round(took, 2), "text": text, "cards": [c for c in cards if c]})
        await ctx.send(sender, ChatAcknowledgement(timestamp=datetime.now(timezone.utc), acknowledged_msg_id=msg.msg_id))
        state["step"] += 1
        if state["step"] < len(SCRIPT):
            await send_step(ctx)
        else:
            finish()

    def finish():
        loop.call_later(0.2, loop.stop)

    bureau.add(client)

    async def watchdog():
        await asyncio.sleep(60)
        results["errors"].append("timeout: not all replies arrived in 60 s")
        os._exit(report())

    loop = bureau._loop  # noqa: SLF001 - the loop the Bureau bound its agents to
    asyncio.set_event_loop(loop)
    loop.create_task(watchdog())
    try:
        loop.run_until_complete(bureau.run_async())
    except RuntimeError:
        pass  # loop.stop() from finish()
    return report()


def report() -> int:
    ok = True
    print(f"acks received: {results['acks']}")
    for r in results["replies"]:
        print(f"--- step {r['step']} reply in {r['seconds']} s, cards={len(r['cards'])}")
        print("\n".join(r["text"].splitlines()[:6]))
        print("   ...", r["text"].splitlines()[-1])
    checks = {
        "3 replies": len(results["replies"]) == len(SCRIPT),
        "acks for every message": results["acks"] >= len(SCRIPT),
        "all replies < 15 s": all(r["seconds"] < 15 for r in results["replies"]),
        "results carry a carousel card": bool(results["replies"] and results["replies"][0]["cards"]),
        "card selection -> checklist": len(results["replies"]) > 1 and "checklist" in results["replies"][1]["text"].lower(),
        "checklist came from Drafter agent": len(results["replies"]) > 1 and "drafter-agent" in results["replies"][1]["text"],
        "email came from Drafter agent": len(results["replies"]) > 2 and "Subject:" in results["replies"][2]["text"],
        "verifier agent answered": bool(results["replies"]) and "verified live" in results["replies"][0]["text"],
        "no fallbacks used": not any("fallback" in r["text"] for r in results["replies"]),
    }
    for name, passed in checks.items():
        print(("PASS " if passed else "FAIL ") + name)
        ok &= passed
    for e in results["errors"]:
        print("ERROR", e)
    return 0 if ok and not results["errors"] else 1


if __name__ == "__main__":
    sys.exit(main())
