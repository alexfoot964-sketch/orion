"""
llm/ — Clients LLM d'Orion.

Modules:
    circuit_breaker : CircuitBreaker générique (fail-fast)
    ollama          : OllamaClient (transport HTTP Ollama)
    groq            : GroqCloudClient (transport Groq Cloud OpenAI-compatible)
"""
from .circuit_breaker import CircuitBreaker
from .ollama import OllamaClient
from .groq import GroqCloudClient

__all__ = ["CircuitBreaker", "OllamaClient", "GroqCloudClient"]
