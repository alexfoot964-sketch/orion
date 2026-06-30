"""
llm/ollama.py — Client HTTP Ollama pour Orion.

Transport pur : generate, generate_stream, chat_with_tools, list_models.
La construction du prompt (build_prompt) appartient à Orion, pas au transport.

Dépendances injectées au constructeur pour testabilité :
    base_url        : URL de base Ollama (ex. http://127.0.0.1:11434)
    read_timeout    : timeout lecture en secondes
    connect_timeout : timeout connexion en secondes
    semaphore       : asyncio.Semaphore contrôlant le nombre d'appels simultanés
    cache           : instance OrionResponseCache (ou None)
    breaker         : CircuitBreaker instance
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any, AsyncGenerator, Dict, List, Optional

import httpx

from .circuit_breaker import CircuitBreaker


class OllamaClient:

    def __init__(
        self,
        base_url: str,
        read_timeout: int,
        connect_timeout: int,
        semaphore: Optional[asyncio.Semaphore] = None,
        cache: Any = None,
        breaker: Optional[CircuitBreaker] = None,
        max_concurrency: int = 4,
    ):
        self._base = base_url
        self._read_timeout = read_timeout
        self._connect_timeout = connect_timeout
        self._sem: Optional[asyncio.Semaphore] = semaphore
        self._max_concurrency = max_concurrency
        self._cache = cache
        self._breaker = breaker or CircuitBreaker(fail_threshold=3, reset_sec=30)
        self._model_cache: List[str] = []
        self._cache_ts: float = 0.0
        self._http: Optional[httpx.AsyncClient] = None

    def set_semaphore(self, sem: asyncio.Semaphore) -> None:
        """Permet d'injecter le sémaphore après construction (ordre d'init)."""
        self._sem = sem

    def _http_client(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            self._http = httpx.AsyncClient(
                base_url=self._base,
                timeout=httpx.Timeout(self._read_timeout, connect=self._connect_timeout),
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
            )
        return self._http

    async def aclose(self) -> None:
        if self._http is not None and not self._http.is_closed:
            await self._http.aclose()

    def breaker_state(self) -> str:
        return self._breaker.state()

    async def generate(
        self,
        model: str,
        prompt: str,
        timeout: int = 60,
        options: Optional[Dict[str, Any]] = None,
    ) -> str:
        if self._breaker.is_open:
            raise httpx.ConnectError(
                f"Circuit ouvert — Ollama inaccessible ({self._breaker.state()})"
            )
        use_cache = options is None and self._cache is not None
        if use_cache:
            cached = await self._cache.get(model, prompt)
            if cached is not None:
                return cached

        http = self._http_client()
        payload: Dict[str, Any] = {"model": model, "prompt": prompt, "stream": False, "keep_alive": -1}
        if options:
            payload["options"] = options
        sem = self._sem or asyncio.Semaphore(self._max_concurrency)
        try:
            async with sem:
                r = await http.post("/api/generate", timeout=timeout, json=payload)
                r.raise_for_status()
                result = (r.json().get("response") or "").strip() or "Erreur"
            self._breaker.record_success()
        except (httpx.ConnectError, httpx.TimeoutException):
            self._breaker.record_failure()
            raise

        if use_cache:
            await self._cache.set(model, prompt, result)
        return result

    async def chat_with_tools(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        tools: List[Dict[str, Any]],
        timeout: int = 60,
        options: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Appel /api/chat avec tool-calling natif Ollama (streaming interne).

        Ollama ≤0.14 retourne un body vide en mode stream:false avec tool-calls.
        On utilise stream:true et on agrège les chunks pour contourner ce bug.
        """
        if self._breaker.is_open:
            raise httpx.ConnectError(
                f"Circuit ouvert — Ollama inaccessible ({self._breaker.state()})"
            )
        http = self._http_client()
        payload: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "tools": tools,
            "stream": True,
            "keep_alive": -1,
        }
        if options:
            payload["options"] = options

        content_parts: List[str] = []
        tool_calls: List[Any] = []
        sem = self._sem or asyncio.Semaphore(self._max_concurrency)
        try:
            async with sem:
                async with http.stream("POST", "/api/chat", timeout=timeout, json=payload) as resp:
                    resp.raise_for_status()
                    async for raw_line in resp.aiter_lines():
                        if not raw_line:
                            continue
                        try:
                            chunk = json.loads(raw_line)
                        except Exception:
                            continue
                        msg = chunk.get("message") or {}
                        c = msg.get("content") or ""
                        if c:
                            content_parts.append(c)
                        tc = msg.get("tool_calls")
                        if tc:
                            tool_calls.extend(tc)
            self._breaker.record_success()
        except (httpx.ConnectError, httpx.TimeoutException):
            self._breaker.record_failure()
            raise

        return {"content": "".join(content_parts), "tool_calls": tool_calls}

    async def generate_stream(
        self,
        model: str,
        prompt: str,
        timeout: int = 120,
        options: Optional[Dict[str, Any]] = None,
    ) -> AsyncGenerator[str, None]:
        if self._breaker.is_open:
            raise httpx.ConnectError(
                f"Circuit ouvert — Ollama inaccessible ({self._breaker.state()})"
            )
        http = self._http_client()
        payload: Dict[str, Any] = {"model": model, "prompt": prompt, "stream": True, "keep_alive": -1}
        if options:
            payload["options"] = options
        sem = self._sem or asyncio.Semaphore(self._max_concurrency)
        try:
            async with sem:
                async with http.stream("POST", "/api/generate", timeout=timeout, json=payload) as resp:
                    resp.raise_for_status()
                    async for line in resp.aiter_lines():
                        if not line:
                            continue
                        try:
                            data = json.loads(line)
                        except Exception:
                            continue
                        token = data.get("response", "")
                        if token:
                            yield token
                        if data.get("done"):
                            break
            self._breaker.record_success()
        except (httpx.ConnectError, httpx.TimeoutException):
            self._breaker.record_failure()
            raise

    async def list_models(self, force_refresh: bool = False) -> List[str]:
        now = time.monotonic()
        if not force_refresh and now - self._cache_ts < 300 and self._model_cache:
            return self._model_cache
        try:
            http = self._http_client()
            r = await http.get("/api/tags", timeout=3)
            r.raise_for_status()
            names = [m["name"] for m in r.json().get("models", [])]
            self._model_cache = names
            self._cache_ts = now
            return names
        except Exception:
            return []
