"""
llm/cerebras.py — Client Cerebras Cloud pour Orion.

API OpenAI-compatible, modèle llama-3.3-70b — quota séparé de Groq.
Très rapide (~2000 tokens/sec sur WSE-3).
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, List, Optional

import httpx

from .circuit_breaker import CircuitBreaker


class CerebrasClient:
    """Client Cerebras Cloud API (OpenAI-compatible).

    Modèle principal  : llama-3.3-70b (tool calling, réponses rapides).
    Fallback 429      : llama-3.1-8b (quota séparé).
    Circuit breaker   : 5 fails / 300s.
    """

    BASE_URL = "https://api.cerebras.ai/v1/chat/completions"
    MODEL = "gpt-oss-120b"   # reasoning model (~180ms, très rapide)
    MODEL_FALLBACK = "gpt-oss-120b"  # même modèle (seul dispo)

    def __init__(self, api_key: str, breaker: Optional[CircuitBreaker] = None):
        self.api_key = api_key
        self._breaker = breaker or CircuitBreaker(fail_threshold=5, reset_sec=300)

    def breaker_state(self) -> str:
        return self._breaker.state()

    async def _chat_with_tools_model(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        tools: List[Dict[str, Any]],
        timeout: float,
        max_retries: int = 1,
    ) -> Dict[str, Any]:
        last_exc: Exception = RuntimeError("no attempt")
        for attempt in range(max_retries + 1):
            try:
                async with httpx.AsyncClient(timeout=timeout) as c:
                    payload: Dict[str, Any] = {
                        "model": model,
                        "messages": messages,
                        "max_tokens": 4096,  # reasoning model: budget large pour reasoning+content
                    }
                    if tools:
                        payload["tools"] = tools
                        payload["tool_choice"] = "auto"
                    r = await c.post(
                        self.BASE_URL,
                        headers={
                            "Authorization": f"Bearer {self.api_key}",
                            "Content-Type": "application/json",
                        },
                        json=payload,
                    )
                    r.raise_for_status()
                    msg = r.json()["choices"][0]["message"]
                    # gpt-oss-120b est un reasoning model : la réponse
                    # peut arriver dans "reasoning" quand "content" est None.
                    content = msg.get("content") or ""
                    if not content:
                        content = msg.get("reasoning") or ""
                    return {
                        "content": content,
                        "tool_calls": msg.get("tool_calls") or [],
                    }
            except httpx.HTTPStatusError as e:
                if e.response.status_code == 429:
                    raise  # caller handles fallback
                self._breaker.record_failure()
                raise
            except (httpx.ConnectError, httpx.TimeoutException) as e:
                last_exc = e
                if attempt < max_retries:
                    await asyncio.sleep(0.3 * (2 ** attempt))
        self._breaker.record_failure()
        raise last_exc

    async def chat_with_tools(
        self,
        messages: List[Dict[str, Any]],
        tools: List[Dict[str, Any]],
        timeout: float = 15.0,
        _max_retries: int = 1,
    ) -> Dict[str, Any]:
        """Tool calling via l'API Cerebras (OpenAI-compatible).

        Retourne {"content": str, "tool_calls": list}.
        Fallback automatique sur llama-3.1-8b si llama-3.3-70b rate-limited.
        """
        if self._breaker.is_open:
            raise httpx.ConnectError(
                f"Circuit ouvert — Cerebras inaccessible ({self._breaker.state()})"
            )
        try:
            result = await self._chat_with_tools_model(
                self.MODEL, messages, tools, timeout, _max_retries
            )
            self._breaker.record_success()
            return result
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 429:
                try:
                    result = await self._chat_with_tools_model(
                        self.MODEL_FALLBACK, messages, tools, timeout, 0
                    )
                    self._breaker.record_success()
                    return result
                except Exception:
                    pass
                raise httpx.HTTPStatusError(
                    f"Cerebras rate-limited (429) sur {self.MODEL} et {self.MODEL_FALLBACK}",
                    request=e.request, response=e.response,
                )
            raise
