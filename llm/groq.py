"""
llm/groq.py — Client Groq Cloud pour Orion.

API OpenAI-compatible, modèle llama-3.3-70b-versatile.
Requiert GROQ_API_KEY.

Routes qui restent sur Ollama local (pas Groq) :
    _GROQ_OLLAMA_ONLY = {"fast", "lightweight"}
"""
from __future__ import annotations

import json
from typing import Any, AsyncGenerator, Dict, List, Optional

import httpx

from .circuit_breaker import CircuitBreaker

# Routes qui ne passent PAS par Groq Cloud (restent sur Ollama local)
GROQ_OLLAMA_ONLY = {"fast", "lightweight"}


class GroqCloudClient:
    """Client Groq Cloud API (OpenAI-compatible).

    Modèle : llama-3.3-70b-versatile (gratuit avec GROQ_API_KEY).
    Circuit breaker : 5 fails / 300s (plus tolérant qu'Ollama — API externe).
    """

    BASE_URL = "https://api.groq.com/openai/v1/chat/completions"
    MODEL = "llama-3.3-70b-versatile"

    def __init__(self, api_key: str, breaker: Optional[CircuitBreaker] = None):
        self.api_key = api_key
        self._breaker = breaker or CircuitBreaker(fail_threshold=5, reset_sec=300)

    def breaker_state(self) -> str:
        return self._breaker.state()

    @staticmethod
    def _build_messages(
        prompt: str,
        system: str,
        history_pairs: Optional[List[Dict[str, str]]] = None,
    ) -> List[Dict[str, str]]:
        messages: List[Dict[str, str]] = []
        if system:
            messages.append({"role": "system", "content": system})
        for pair in (history_pairs or []):
            if pair.get("user"):
                messages.append({"role": "user", "content": pair["user"]})
            if pair.get("assistant"):
                messages.append({"role": "assistant", "content": pair["assistant"]})
        messages.append({"role": "user", "content": prompt})
        return messages

    async def generate(
        self,
        prompt: str,
        system: str = "",
        history_pairs: Optional[List[Dict[str, str]]] = None,
        timeout: float = 30.0,
    ) -> str:
        if self._breaker.is_open:
            raise httpx.ConnectError(
                f"Circuit ouvert — Groq inaccessible ({self._breaker.state()})"
            )
        messages = self._build_messages(prompt, system, history_pairs)
        try:
            async with httpx.AsyncClient(timeout=timeout) as c:
                r = await c.post(
                    self.BASE_URL,
                    headers={
                        "Authorization": f"Bearer {self.api_key}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": self.MODEL,
                        "messages": messages,
                        "max_tokens": 2048,
                        "temperature": 0.7,
                    },
                )
                r.raise_for_status()
                result = r.json()["choices"][0]["message"]["content"].strip()
            self._breaker.record_success()
            return result
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 429:
                # Rate-limited: treat as transient, do NOT trip the circuit breaker
                retry_after = e.response.headers.get("retry-after", "")
                raise httpx.HTTPStatusError(
                    f"Groq rate-limited (429) — retry-after: {retry_after or 'unknown'}",
                    request=e.request,
                    response=e.response,
                )
            self._breaker.record_failure()
            raise
        except (httpx.ConnectError, httpx.TimeoutException):
            self._breaker.record_failure()
            raise

    async def generate_stream(
        self,
        prompt: str,
        system: str = "",
        history_pairs: Optional[List[Dict[str, str]]] = None,
        timeout: float = 30.0,
    ) -> AsyncGenerator[str, None]:
        if self._breaker.is_open:
            raise httpx.ConnectError(
                f"Circuit ouvert — Groq inaccessible ({self._breaker.state()})"
            )
        messages = self._build_messages(prompt, system, history_pairs)
        try:
            async with httpx.AsyncClient(timeout=timeout) as c:
                async with c.stream(
                    "POST",
                    self.BASE_URL,
                    headers={
                        "Authorization": f"Bearer {self.api_key}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": self.MODEL,
                        "messages": messages,
                        "max_tokens": 2048,
                        "temperature": 0.7,
                        "stream": True,
                    },
                ) as r:
                    r.raise_for_status()
                    async for line in r.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            break
                        try:
                            chunk = json.loads(data)
                            token = chunk["choices"][0]["delta"].get("content", "")
                            if token:
                                yield token
                        except Exception:
                            continue
            self._breaker.record_success()
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 429:
                retry_after = e.response.headers.get("retry-after", "")
                raise httpx.HTTPStatusError(
                    f"Groq rate-limited (429) — retry-after: {retry_after or 'unknown'}",
                    request=e.request,
                    response=e.response,
                )
            self._breaker.record_failure()
            raise
        except (httpx.ConnectError, httpx.TimeoutException):
            self._breaker.record_failure()
            raise
