"""Shared LLM client with explicit degradation.

Every agent calls through :class:`LLMClient` so that:
  * provider selection, timeouts and retries live in one place;
  * the "no key configured" path is a first-class, reported outcome rather than
    a silent fallback to keyword matching that looks like reasoning;
  * responses are parsed as JSON when a schema is requested, with one repair
    attempt, because agent prompts return structured decisions.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Optional

import httpx

from omicsflow.config import get_settings

logger = logging.getLogger("omicsflow.llm")

_JSON_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


@dataclass
class LLMResult:
    ok: bool
    text: str = ""
    data: Optional[dict] = None
    provider: str = "none"
    error: str = ""
    degraded: bool = False

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "text": self.text,
            "provider": self.provider,
            "error": self.error,
            "degraded": self.degraded,
        }


class LLMClient:
    """Thin async wrapper over the Anthropic / OpenAI chat APIs."""

    def __init__(self) -> None:
        self._client: Optional[httpx.AsyncClient] = None

    @property
    def configured(self) -> bool:
        s = get_settings()
        return bool(s.anthropic_api_key or s.openai_api_key)

    def _resolve(self) -> tuple[Optional[str], Optional[str], str]:
        s = get_settings()
        if s.anthropic_api_key:
            return "anthropic", s.anthropic_api_key, s.ai_model
        if s.openai_api_key:
            return "openai", s.openai_api_key, s.ai_model
        return None, None, s.ai_model

    async def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            s = get_settings()
            self._client = httpx.AsyncClient(timeout=s.ai_timeout)
        return self._client

    async def complete(
        self,
        prompt: str,
        system: str,
        expect_json: bool = False,
        max_tokens: Optional[int] = None,
    ) -> LLMResult:
        provider, key, model = self._resolve()
        if not provider:
            return LLMResult(
                ok=False,
                provider="none",
                degraded=True,
                error="No LLM API key configured (set ANTHROPIC_API_KEY or OPENAI_API_KEY).",
            )

        settings = get_settings()
        try:
            text = await self._call(provider, key, model, system, prompt, max_tokens or settings.ai_max_tokens)
        except Exception as exc:  # noqa: BLE001 - reported, never propagated as 500
            logger.warning("LLM call failed: %s", exc)
            return LLMResult(ok=False, provider=provider, degraded=True, error=str(exc))

        result = LLMResult(ok=True, text=text, provider=provider)
        if expect_json:
            parsed = _extract_json(text)
            if parsed is None:
                # one repair attempt: models occasionally wrap JSON in prose
                repair = await self._try(
                    provider,
                    key,
                    model,
                    "Return ONLY the JSON object, no prose, no code fences.",
                    text,
                    512,
                )
                parsed = _extract_json(repair) if repair else None
            if parsed is None:
                result.ok = False
                result.degraded = True
                result.error = "Model response was not valid JSON."
            else:
                result.data = parsed
        return result

    async def _try(self, provider, key, model, system, prompt, max_tokens) -> str:
        try:
            return await self._call(provider, key, model, system, prompt, max_tokens)
        except Exception:  # noqa: BLE001
            return ""

    async def _call(self, provider, key, model, system, prompt, max_tokens) -> str:
        client = await self._http()
        if provider == "anthropic":
            resp = await client.post(
                "https://api.anthropic.com/v1/messages",
                headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
                json={
                    "model": model,
                    "max_tokens": max_tokens,
                    "system": system,
                    "messages": [{"role": "user", "content": prompt}],
                },
            )
            resp.raise_for_status()
            return resp.json()["content"][0]["text"]

        resp = await client.post(
            "https://api.openai.com/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json={
                "model": model,
                "max_tokens": max_tokens,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": prompt},
                ],
            },
        )
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"]

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None


def _extract_json(text: str) -> Optional[dict]:
    if not text:
        return None
    candidate = text.strip()
    fence = _JSON_FENCE.search(candidate)
    if fence:
        candidate = fence.group(1).strip()
    try:
        parsed = json.loads(candidate)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        pass
    # last resort: first balanced {...}
    start = candidate.find("{")
    if start == -1:
        return None
    depth = 0
    for idx in range(start, len(candidate)):
        if candidate[idx] == "{":
            depth += 1
        elif candidate[idx] == "}":
            depth -= 1
            if depth == 0:
                try:
                    parsed = json.loads(candidate[start : idx + 1])
                    return parsed if isinstance(parsed, dict) else None
                except json.JSONDecodeError:
                    return None
    return None


_llm_client_singleton = None


def get_llm_client():
    """Lazily construct the service.

    Module-level instantiation ran at import time, which could touch the
    filesystem or read settings the caller had not configured yet.
    """
    global _llm_client_singleton
    if _llm_client_singleton is None:
        _llm_client_singleton = LLMClient()
    return _llm_client_singleton


def __getattr__(name: str):
    if name == 'llm_client':
        return get_llm_client()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

