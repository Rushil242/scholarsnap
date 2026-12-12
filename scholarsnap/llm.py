"""Async LLM helper with a provider/model fallback chain and a hard time budget.

Order: Nebius Token Factory (NEBIUS_API_KEY + NEBIUS_MODEL_ID) -> OpenRouter free models
(OPENROUTER_API_KEY, OPENROUTER_MODELS) -> Groq (GROQ_API_KEY) -> OpenAI (OPENAI_API_KEY).
The LLM is never on the eligibility decision path; callers must work when it returns None.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from dataclasses import dataclass

import httpx

LOGGER = logging.getLogger("scholarsnap.llm")

DEFAULT_OPENROUTER_MODELS = (
    "meta/muse-ember-1.1:free,nvidia/nemotron-3.5-super-vl:free,"
    "google/gemma-4-31b-it:free,google/gemma-4-26b-a4b-it:free"
)
_PLACEHOLDERS = {"your-nebius-api-key", "your-active-nebius-model-id", "your-openai-api-key"}


@dataclass
class Endpoint:
    provider: str
    base_url: str
    api_key: str
    model: str


def _env(name: str, default: str = "") -> str:
    val = os.getenv(name, "").strip()
    return default if not val or val in _PLACEHOLDERS else val


def endpoints() -> list[Endpoint]:
    eps: list[Endpoint] = []
    if _env("NEBIUS_API_KEY") and _env("NEBIUS_MODEL_ID"):
        eps.append(Endpoint("nebius", _env("NEBIUS_BASE_URL", "https://api.tokenfactory.nebius.com/v1"),
                            _env("NEBIUS_API_KEY"), _env("NEBIUS_MODEL_ID")))
    if _env("OPENROUTER_API_KEY"):
        for model in _env("OPENROUTER_MODELS", DEFAULT_OPENROUTER_MODELS).split(","):
            if model.strip():
                eps.append(Endpoint("openrouter", "https://openrouter.ai/api/v1", _env("OPENROUTER_API_KEY"), model.strip()))
    if _env("GROQ_API_KEY"):
        eps.append(Endpoint("groq", "https://api.groq.com/openai/v1", _env("GROQ_API_KEY"),
                            _env("GROQ_MODEL", "llama-3.1-8b-instant")))
    if _env("OPENAI_API_KEY"):
        eps.append(Endpoint("openai", _env("OPENAI_BASE_URL", "https://api.openai.com/v1"),
                            _env("OPENAI_API_KEY"), _env("OPENAI_MODEL", "gpt-4o-mini")))
    if os.getenv("SCHOLARSNAP_DISABLE_LLM", "").lower() in {"1", "true", "yes"}:
        return []
    return eps


def is_configured() -> bool:
    return bool(endpoints())


def extract_json(text: str) -> dict | None:
    if not text:
        return None
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            try:
                data = json.loads(m.group(0))
                return data if isinstance(data, dict) else None
            except json.JSONDecodeError:
                return None
    return None


@dataclass
class LLMResult:
    data: dict | None
    text: str
    model: str
    provider: str
    latency_ms: int


async def _call(client: httpx.AsyncClient, ep: Endpoint, messages: list[dict], max_tokens: int) -> str:
    body: dict = {"model": ep.model, "messages": messages, "temperature": 0, "max_tokens": max_tokens}
    if ep.provider == "openrouter":
        body["reasoning"] = {"effort": "low", "exclude": True}
    resp = await client.post(
        f"{ep.base_url.rstrip('/')}/chat/completions",
        json=body,
        headers={"Authorization": f"Bearer {ep.api_key}"},
    )
    resp.raise_for_status()
    choices = resp.json().get("choices") or []
    return ((choices[0].get("message") or {}).get("content") or "").strip() if choices else ""


async def complete(
    messages: list[dict],
    *,
    budget_s: float = 8.0,
    want_json: bool = True,
    max_tokens: int = 900,
    per_call_timeout_s: float | None = None,
) -> LLMResult | None:
    """Try endpoints in order until one answers (with valid JSON if `want_json`) or budget runs out."""
    eps = endpoints()
    if not eps:
        return None
    started = time.perf_counter()
    async with httpx.AsyncClient(timeout=httpx.Timeout(per_call_timeout_s or budget_s, connect=4.0)) as client:
        for ep in eps:
            remaining = budget_s - (time.perf_counter() - started)
            if remaining < 0.8:
                break
            try:
                text = await asyncio.wait_for(_call(client, ep, messages, max_tokens), timeout=remaining)
            except Exception as exc:  # noqa: BLE001 - any provider failure moves to the next one
                LOGGER.info("LLM %s/%s failed: %s", ep.provider, ep.model, type(exc).__name__)
                continue
            data = extract_json(text) if want_json else None
            if want_json and data is None:
                LOGGER.info("LLM %s/%s returned non-JSON", ep.provider, ep.model)
                continue
            return LLMResult(data, text, ep.model, ep.provider, int((time.perf_counter() - started) * 1000))
    return None
