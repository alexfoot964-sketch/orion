"""Base adapter — contrat uniforme pour tous les providers LLM."""
from __future__ import annotations

import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, AsyncGenerator, Dict, List, Optional


@dataclass
class ModelResponse:
    """Format de retour uniforme pour tous les adapters."""
    text: str = ""
    provider: str = ""
    model: str = ""
    latency_ms: int = 0
    tokens_input: int = 0
    tokens_output: int = 0
    error: Optional[str] = None
    tool_calls: List[Dict[str, Any]] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.error is None and bool(self.text or self.tool_calls)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "text": self.text,
            "provider": self.provider,
            "model": self.model,
            "latency_ms": self.latency_ms,
            "tokens_input": self.tokens_input,
            "tokens_output": self.tokens_output,
            "error": self.error,
            "tool_calls": self.tool_calls,
        }


class ModelAdapter(ABC):
    """Interface commune pour tous les providers LLM."""

    provider: str = "unknown"

    @abstractmethod
    async def generate(
        self, prompt: str, *, model: str = "",
        system: str = "", timeout: float = 30.0,
        options: Optional[Dict[str, Any]] = None,
    ) -> ModelResponse:
        ...

    @abstractmethod
    async def chat_with_tools(
        self, messages: List[Dict], tools: List[Dict], *,
        model: str = "", timeout: float = 30.0,
    ) -> ModelResponse:
        ...

    async def generate_stream(
        self, prompt: str, *, model: str = "",
        system: str = "", timeout: float = 60.0,
    ) -> AsyncGenerator[str, None]:
        resp = await self.generate(prompt, model=model, system=system, timeout=timeout)
        yield resp.text

    @abstractmethod
    async def list_models(self) -> List[str]:
        ...

    @abstractmethod
    def is_available(self) -> bool:
        ...

    def breaker_state(self) -> str:
        return "closed"

    def _estimate_tokens(self, text: str) -> int:
        return max(1, len(text) // 4)
