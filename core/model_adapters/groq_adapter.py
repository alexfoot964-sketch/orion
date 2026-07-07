"""Adapter Groq Cloud — wraps llm.GroqCloudClient avec interface uniforme."""
from __future__ import annotations

import time
from typing import Any, AsyncGenerator, Dict, List, Optional

from .base import ModelAdapter, ModelResponse


class GroqAdapter(ModelAdapter):
    """Adapter pour Groq Cloud (llama-3.3-70b, etc.)."""

    provider = "groq"

    def __init__(self, client):
        """client: instance de llm.GroqCloudClient déjà initialisée."""
        self._client = client

    async def generate(
        self, prompt: str, *, model: str = "",
        system: str = "", timeout: float = 30.0,
        options: Optional[Dict[str, Any]] = None,
    ) -> ModelResponse:
        t0 = time.monotonic()
        resp = ModelResponse(provider=self.provider, model=model or "llama-3.3-70b-versatile")
        try:
            text = await self._client.generate(
                prompt=prompt, system=system, timeout=timeout,
            )
            resp.text = text or ""
            resp.tokens_input = self._estimate_tokens(f"{system} {prompt}")
            resp.tokens_output = self._estimate_tokens(resp.text)
        except Exception as e:
            resp.error = f"{type(e).__name__}: {e}"
        resp.latency_ms = int((time.monotonic() - t0) * 1000)
        return resp

    async def generate_stream(
        self, prompt: str, *, model: str = "",
        system: str = "", timeout: float = 60.0,
    ) -> AsyncGenerator[str, None]:
        async for chunk in self._client.generate_stream(
            prompt=prompt, system=system, timeout=timeout,
        ):
            yield chunk

    async def chat_with_tools(
        self, messages: List[Dict], tools: List[Dict], *,
        model: str = "", timeout: float = 30.0,
    ) -> ModelResponse:
        t0 = time.monotonic()
        resp = ModelResponse(provider=self.provider, model=model or "llama-3.3-70b-versatile")
        try:
            result = await self._client.chat_with_tools(
                messages=messages, tools=tools, timeout=timeout,
            )
            resp.text = result.get("content", "")
            resp.tool_calls = result.get("tool_calls", [])
            input_text = " ".join(m.get("content", "") for m in messages)
            resp.tokens_input = self._estimate_tokens(input_text)
            resp.tokens_output = self._estimate_tokens(resp.text)
        except Exception as e:
            resp.error = f"{type(e).__name__}: {e}"
        resp.latency_ms = int((time.monotonic() - t0) * 1000)
        return resp

    async def list_models(self) -> List[str]:
        return ["llama-3.3-70b-versatile", "llama-3.1-8b-instant"]

    def is_available(self) -> bool:
        return self._client is not None

    def breaker_state(self) -> str:
        if hasattr(self._client, "_breaker"):
            return self._client._breaker.state()
        return "closed"
