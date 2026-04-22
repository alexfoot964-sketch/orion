"""Fixtures partagées entre tous les tests Orion."""
import pytest
import sys
import importlib


@pytest.fixture(autouse=True)
def reset_circuit_breaker():
    """Réinitialise le circuit breaker Ollama entre chaque test.
    Évite que les échecs de connexion d'un test ouvrent le circuit pour les suivants."""
    try:
        import orion as orion_mod
    except ImportError:
        orion_mod = None
    if orion_mod is not None and hasattr(orion_mod, "_ollama_breaker"):
        orion_mod._ollama_breaker.record_success()
    yield
    if orion_mod is not None and hasattr(orion_mod, "_ollama_breaker"):
        orion_mod._ollama_breaker.record_success()
