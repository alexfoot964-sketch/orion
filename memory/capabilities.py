"""
memory/capabilities.py — Mémoire des capacités: ce qu'Orion sait vraiment faire.

Score par domaine + limitations connues + tâches d'amélioration.
Orion doit savoir dire "je ne suis pas encore bon à ça".
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.models import CapabilityScore

_log = logging.getLogger("orion.memory.capabilities")


class CapabilityMemory:
    """Traque les capacités d'Orion et leur fiabilité."""

    def __init__(self, data_file: Path):
        self._path = data_file
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._capabilities: Dict[str, CapabilityScore] = self._load()

    # ── Enregistrement ───────────────────────────────────────────────────────

    def record_attempt(self, domain: str, success: bool,
                       detail: str = "") -> CapabilityScore:
        """Enregistre une tentative dans un domaine."""
        if domain not in self._capabilities:
            self._capabilities[domain] = CapabilityScore(domain=domain)

        cap = self._capabilities[domain]
        cap.record(success)

        if not success and detail:
            if detail not in cap.known_limitations:
                cap.known_limitations.append(detail)
                if len(cap.known_limitations) > 10:
                    cap.known_limitations = cap.known_limitations[-8:]

        self._save()
        return cap

    def add_limitation(self, domain: str, limitation: str):
        if domain not in self._capabilities:
            self._capabilities[domain] = CapabilityScore(domain=domain)
        cap = self._capabilities[domain]
        if limitation not in cap.known_limitations:
            cap.known_limitations.append(limitation)
        self._save()

    def add_improvement_task(self, domain: str, task: str):
        if domain not in self._capabilities:
            self._capabilities[domain] = CapabilityScore(domain=domain)
        cap = self._capabilities[domain]
        if task not in cap.improvement_tasks:
            cap.improvement_tasks.append(task)
        self._save()

    # ── Requêtes ─────────────────────────────────────────────────────────────

    def get_score(self, domain: str) -> float:
        cap = self._capabilities.get(domain)
        return cap.score if cap else 0.5

    def is_capable(self, domain: str, min_score: float = 0.6) -> bool:
        """Orion est-il compétent dans ce domaine?"""
        return self.get_score(domain) >= min_score

    def get_capability(self, domain: str) -> Optional[CapabilityScore]:
        return self._capabilities.get(domain)

    def all_scores(self) -> Dict[str, float]:
        return {d: c.score for d, c in sorted(self._capabilities.items())}

    def weak_areas(self, threshold: float = 0.5) -> List[CapabilityScore]:
        """Domaines où Orion est faible."""
        return [
            c for c in self._capabilities.values()
            if c.score < threshold and c.total_attempts >= 3
        ]

    def strong_areas(self, threshold: float = 0.8) -> List[CapabilityScore]:
        return [
            c for c in self._capabilities.values()
            if c.score >= threshold and c.total_attempts >= 3
        ]

    # ── Contexte ─────────────────────────────────────────────────────────────

    def get_context_block(self) -> str:
        """Bloc de contexte pour les prompts."""
        caps = sorted(self._capabilities.values(),
                      key=lambda c: c.total_attempts, reverse=True)
        if not caps:
            return ""
        lines = ["## Capacités Orion"]
        for c in caps[:10]:
            emoji = "●" if c.score >= 0.8 else "◐" if c.score >= 0.5 else "○"
            lines.append(f"  {emoji} {c.domain}: {c.score:.0%} ({c.total_attempts} tests)")
            if c.known_limitations:
                lines.append(f"    Limites: {', '.join(c.known_limitations[:2])}")
        return "\n".join(lines)

    def get_honest_assessment(self, domain: str) -> str:
        """Évaluation honnête d'une capacité."""
        cap = self._capabilities.get(domain)
        if cap is None:
            return f"Je n'ai pas encore testé ma capacité en '{domain}'."
        if cap.total_attempts < 3:
            return f"Trop peu de données pour '{domain}' ({cap.total_attempts} tests)."
        if cap.score >= 0.9:
            return f"Je suis fiable sur '{domain}' ({cap.score:.0%}, {cap.total_attempts} tests)."
        if cap.score >= 0.7:
            return f"Je suis correct sur '{domain}' ({cap.score:.0%}) mais pas parfait."
        if cap.score >= 0.5:
            return f"Je suis moyen sur '{domain}' ({cap.score:.0%}). {', '.join(cap.known_limitations[:2]) if cap.known_limitations else ''}"
        return f"Je ne suis pas encore bon sur '{domain}' ({cap.score:.0%}). Il faut améliorer ça."

    # ── Stats ────────────────────────────────────────────────────────────────

    def stats(self) -> Dict[str, Any]:
        total = len(self._capabilities)
        tested = sum(1 for c in self._capabilities.values() if c.total_attempts > 0)
        strong = len(self.strong_areas())
        weak = len(self.weak_areas())
        return {
            "total_domains": total,
            "tested": tested,
            "strong": strong,
            "weak": weak,
            "improvement_tasks": sum(
                len(c.improvement_tasks) for c in self._capabilities.values()
            ),
        }

    # ── Persistance ──────────────────────────────────────────────────────────

    def _load(self) -> Dict[str, CapabilityScore]:
        if not self._path.exists():
            return {}
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            return {
                d: CapabilityScore.model_validate(c)
                for d, c in data.items()
            }
        except Exception as e:
            _log.warning("load capabilities failed: %s", e)
            return {}

    def _save(self):
        try:
            tmp = self._path.with_suffix(".tmp")
            data = {d: c.model_dump(mode="json") for d, c in self._capabilities.items()}
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self._path)
        except Exception as e:
            _log.error("save capabilities failed: %s", e)
