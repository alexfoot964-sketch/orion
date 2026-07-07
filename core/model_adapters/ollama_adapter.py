"""Adapter Ollama — wraps llm.OllamaClient avec interface uniforme."""
from __future__ import annotations

import time
from typing import Any, AsyncGenerator, Dict, List, Optional

from .base import ModelAdapter, ModelResponse


class OllamaAdapter(ModelAdapter):
    """Adapter pour le client Ollama local."""

    provider = "ollama"

    def __init__(self, client):
        """client: instance de llm.OllamaClient déjà initialisée."""
        self._client = client

    async def generate(
        self, prompt: str, *, model: str = "",
        system: str = "", timeout: float = 30.0,
        options: Optional[Dict[str, Any]] = None,
    ) -> ModelResponse:
        t0 = time.monotonic()
        resp = ModelResponse(provider=self.provider, model=model)
        try:
            full_prompt = f"{system}\n\n{prompt}" if system else prompt
            text = await self._client.generate(
                model=model, prompt=full_prompt,
                timeout=int(timeout), options=options,
            )
            resp.text = text or ""
            resp.tokens_input = self._estimate_tokens(full_prompt)
            resp.tokens_output = self._estimate_tokens(resp.text)
        except Exception as e:
            resp.error = f"{type(e).__name__}: {e}"
        resp.latency_ms = int((time.monotonic() - t0) * 1000)
        return resp

    async def generate_stream(
        self, prompt: str, *, model: str = "",
        system: str = "", timeout: float = 60.0,
    ) -> AsyncGenerator[str, None]:
        full_prompt = f"{system}\n\n{prompt}" if system else prompt
        async for chunk in self._client.generate_stream(
            model=model, prompt=full_prompt, timeout=int(timeout),
        ):
            yield chunk

    async def chat_with_tools(
        self, messages: List[Dict], tools: List[Dict], *,
        model: str = "", timeout: float = 30.0,
    ) -> ModelResponse:
        t0 = time.monotonic()
        resp = ModelResponse(provider=self.provider, model=model)
        try:
            result = await self._client.chat_with_tools(
                model=model, messages=messages, tools=tools,
                timeout=int(timeout),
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
        try:
            return await self._client.list_models()
        except Exception:
            return []

    def is_available(self) -> bool:
        return self._client is not None

    def breaker_state(self) -> str:
        if hasattr(self._client, "_breaker"):
            return self._client._breaker.state()
        return "closed"
