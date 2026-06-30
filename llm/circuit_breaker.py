"""
llm/circuit_breaker.py — Circuit breaker générique pour les clients LLM.

Paramétrable : FAIL_THRESHOLD et RESET_SEC passés au constructeur.
Utilisé par OllamaClient (3 fails/30s) et GroqCloudClient (5 fails/300s).
"""
from __future__ import annotations

import time


class CircuitBreaker:
    """Fail-fast quand un endpoint LLM est down — évite d'attendre le timeout complet."""

    def __init__(self, fail_threshold: int, reset_sec: int):
        self.fail_threshold = fail_threshold
        self.reset_sec = reset_sec
        self._failures: int = 0
        self._opened_at: float | None = None

    @property
    def is_open(self) -> bool:
        if self._opened_at is None:
            return False
        return (time.monotonic() - self._opened_at) < self.reset_sec

    def record_success(self) -> None:
        self._failures = 0
        self._opened_at = None

    def record_failure(self) -> None:
        self._failures += 1
        if self._failures >= self.fail_threshold:
            # Ré-ouvre (ou maintient ouvert) à chaque seuil — couvre aussi half-open → open
            self._opened_at = time.monotonic()

    def state(self) -> str:
        if self._opened_at is None:
            return "closed"
        remaining = self.reset_sec - (time.monotonic() - self._opened_at)
        return f"open({remaining:.0f}s)" if remaining > 0 else "half-open"
