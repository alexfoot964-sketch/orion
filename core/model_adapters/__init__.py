"""Model adapters — interface uniforme pour tous les providers LLM."""
from .base import ModelAdapter, ModelResponse
from .ollama_adapter import OllamaAdapter
from .groq_adapter import GroqAdapter
from .cerebras_adapter import CerebrasAdapter

__all__ = [
    "ModelAdapter", "ModelResponse",
    "OllamaAdapter", "GroqAdapter", "CerebrasAdapter",
]
