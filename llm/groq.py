"""
llm/groq.py — Client Groq Cloud pour Orion.

API OpenAI-compatible, modèles:
  - llama-3.3-70b-versatile  : tool calling, réponses structurées
  - qwen/qwen3-32b : raisonnement chaîne-de-pensée (planning, analyse)
  - llama-3.1-8b-instant     : fallback 429

Toutes les routes passent par Groq Cloud (GROQ_OLLAMA_ONLY vide).
Ollama reste disponible comme fallback.
"""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple

import httpx

from .circuit_breaker import CircuitBreaker

# Toutes les routes passent par Groq Cloud (Ollama = fallback uniquement)
GROQ_OLLAMA_ONLY: set = set()

# Regex pour extraire le contenu hors blocs <think>...</think> de DeepSeek R1
_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)


def _strip_think(text: str) -> str:
    """Supprime les blocs <think>...</think> et retourne la réponse finale."""
    return _THINK_RE.sub("", text).strip()


def _extract_think(text: str) -> str:
    """Retourne uniquement le contenu du dernier bloc <think>...</think>."""
    m = list(_THINK_RE.finditer(text))
    if not m:
        return ""
    return m[-1].group(0)[7:-8].strip()  # retire <think> et </think>


class GroqCloudClient:
    """Client Groq Cloud API (OpenAI-compatible).

    Modèle primaire (tool calling) : llama-3.3-70b-versatile.
    Modèle raisonnement           : qwen/qwen3-32b.
    Fallback 429                  : llama-3.1-8b-instant.
    Circuit breaker : 5 fails / 300s.
    """

    BASE_URL = "https://api.groq.com/openai/v1/chat/completions"
    MODEL = "llama-3.3-70b-versatile"
    MODEL_REASONING = "qwen/qwen3-32b"  # raisonnement chaîne-de-pensée
    MODEL_FALLBACK = "llama-3.1-8b-instant"  # quota séparé, active si 70B rate-limited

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

    async def _generate_with_model(
        self,
        model: str,
        messages: List[Dict[str, str]],
        timeout: float,
        max_retries: int = 2,
    ) -> str:
        last_exc: Exception = RuntimeError("no attempt")
        for attempt in range(max_retries + 1):
            try:
                async with httpx.AsyncClient(timeout=timeout) as c:
                    r = await c.post(
                        self.BASE_URL,
                        headers={
                            "Authorization": f"Bearer {self.api_key}",
                            "Content-Type": "application/json",
                        },
                        json={
                            "model": model,
                            "messages": messages,
                            "max_tokens": 4096,
                            "temperature": 0.7,
                        },
                    )
                    r.raise_for_status()
                    return r.json()["choices"][0]["message"]["content"].strip()
            except httpx.HTTPStatusError as e:
                if e.response.status_code == 429:
                    raise  # laisse le caller gérer le fallback
                self._breaker.record_failure()
                raise
            except (httpx.ConnectError, httpx.TimeoutException) as e:
                last_exc = e
                if attempt < max_retries:
                    await asyncio.sleep(0.3 * (2 ** attempt))
        self._breaker.record_failure()
        raise last_exc

    async def generate(
        self,
        prompt: str,
        system: str = "",
        history_pairs: Optional[List[Dict[str, str]]] = None,
        timeout: float = 30.0,
        _max_retries: int = 2,
    ) -> str:
        if self._breaker.is_open:
            raise httpx.ConnectError(
                f"Circuit ouvert — Groq inaccessible ({self._breaker.state()})"
            )
        messages = self._build_messages(prompt, system, history_pairs)
        try:
            result = await self._generate_with_model(self.MODEL, messages, timeout, _max_retries)
            self._breaker.record_success()
            return result
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 429:
                # Quota journalier épuisé sur le modèle primaire → fallback 8b
                try:
                    result = await self._generate_with_model(
                        self.MODEL_FALLBACK, messages, timeout, 1
                    )
                    self._breaker.record_success()
                    return result
                except Exception:
                    pass
                raise httpx.HTTPStatusError(
                    f"Groq rate-limited (429) sur {self.MODEL} et {self.MODEL_FALLBACK}",
                    request=e.request, response=e.response,
                )
            raise

    async def generate_with_reasoning(
        self,
        prompt: str,
        system: str = "",
        history_pairs: Optional[List[Dict[str, str]]] = None,
        timeout: float = 60.0,
        return_thinking: bool = False,
    ) -> str | tuple[str, str]:
        """Génère une réponse avec chaîne-de-pensée via DeepSeek R1.

        DeepSeek R1 produit des blocs <think>...</think> avant sa réponse finale.
        La pensée est supprimée par défaut — seule la réponse nette est retournée.

        Si return_thinking=True, retourne (réponse, pensée) sous forme de tuple.
        Fallback : llama-3.3-70b si R1 rate-limited ou indisponible.
        """
        if self._breaker.is_open:
            raise httpx.ConnectError(
                f"Circuit ouvert — Groq inaccessible ({self._breaker.state()})"
            )
        messages = self._build_messages(prompt, system, history_pairs)
        try:
            raw = await self._generate_with_model(self.MODEL_REASONING, messages, timeout, 1)
            self._breaker.record_success()
            thinking = _extract_think(raw)
            answer = _strip_think(raw)
            return (answer, thinking) if return_thinking else answer
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 429:
                # Quota R1 → fallback sur 70B versatile
                try:
                    raw = await self._generate_with_model(self.MODEL, messages, timeout, 1)
                    self._breaker.record_success()
                    answer = _strip_think(raw)
                    return (answer, "") if return_thinking else answer
                except Exception:
                    pass
                raise httpx.HTTPStatusError(
                    f"Groq rate-limited (429) sur {self.MODEL_REASONING} et {self.MODEL}",
                    request=e.request, response=e.response,
                )
            raise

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
                    r = await c.post(
                        self.BASE_URL,
                        headers={
                            "Authorization": f"Bearer {self.api_key}",
                            "Content-Type": "application/json",
                        },
                        json={
                            "model": model,
                            "messages": messages,
                            "tools": tools,
                            "tool_choice": "auto",
                            "max_tokens": 1024,
                            "temperature": 0,
                        },
                    )
                    r.raise_for_status()
                    msg = r.json()["choices"][0]["message"]
                return {
                    "content": msg.get("content") or "",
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
        timeout: float = 10.0,
        _max_retries: int = 1,
    ) -> Dict[str, Any]:
        """Tool calling via l'API Groq (OpenAI-compatible).

        Retourne {"content": str, "tool_calls": list} — même shape qu'OllamaClient.
        Fallback automatique sur llama-3.1-8b-instant si 70B rate-limited.
        """
        if self._breaker.is_open:
            raise httpx.ConnectError(
                f"Circuit ouvert — Groq inaccessible ({self._breaker.state()})"
            )
        try:
            result = await self._chat_with_tools_model(
                self.MODEL, messages, tools, timeout, _max_retries
            )
            self._breaker.record_success()
            return result
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 429:
                # Quota épuisé → fallback modèle 8B
                try:
                    result = await self._chat_with_tools_model(
                        self.MODEL_FALLBACK, messages, tools, timeout, 0
                    )
                    self._breaker.record_success()
                    return result
                except Exception:
                    pass
                raise httpx.HTTPStatusError(
                    f"Groq rate-limited (429) sur {self.MODEL} et {self.MODEL_FALLBACK}",
                    request=e.request, response=e.response,
                )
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
                        "max_tokens": 4096,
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
