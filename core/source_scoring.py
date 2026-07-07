"""Source Scoring — calcul et mise à jour des scores de sources."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .source_registry import SourceRegistry

_log = logging.getLogger("orion.source_scoring")

_USAGE_PATH = Path(__file__).resolve().parent.parent / "data" / "sources" / "source_usage.jsonl"

# Poids de la formule globale
_WEIGHTS = {
    "utility": 0.35,
    "trust": 0.25,
    "freshness": 0.15,
    "availability": 0.15,
    "noise": -0.10,
}


def compute_global_score(
    utility: float, trust: float, freshness: float,
    availability: float, noise: float,
) -> float:
    """Calcule le score global d'une source."""
    score = (
        utility * _WEIGHTS["utility"]
        + trust * _WEIGHTS["trust"]
        + freshness * _WEIGHTS["freshness"]
        + availability * _WEIGHTS["availability"]
        + noise * _WEIGHTS["noise"]
    )
    return max(0.0, min(1.0, score))


class SourceScoring:
    """Gère le scoring et l'apprentissage des sources."""

    def __init__(self, registry: SourceRegistry, usage_path: Optional[Path] = None):
        self._registry = registry
        self._usage_path = usage_path or _USAGE_PATH
        self._usage_path.parent.mkdir(parents=True, exist_ok=True)

    def recalculate_score(self, source_id: str) -> Optional[float]:
        """Recalcule le score global d'une source."""
        src = self._registry.get_source(source_id)
        if not src:
            return None
        score = compute_global_score(
            src.utility_score, src.trust_score, src.freshness_score,
            src.availability_score, src.noise_score,
        )
        self._registry.update_source(source_id, global_score=round(score, 4))
        return score

    def recalculate_all(self) -> int:
        """Recalcule tous les scores globaux."""
        sources = self._registry.list_sources(limit=10000)
        count = 0
        for src in sources:
            self.recalculate_score(src.id)
            count += 1
        return count

    def log_usage(self, source_id: str, mission_id: str = "",
                  topic: str = "", useful: bool = True,
                  found_relevant: bool = True, latency_ms: int = 0):
        """Enregistre une utilisation de source."""
        entry = {
            "source_id": source_id,
            "mission_id": mission_id,
            "topic": topic,
            "useful": useful,
            "found_relevant_info": found_relevant,
            "latency_ms": latency_ms,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        try:
            with open(self._usage_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def update_after_usage(self, source_id: str, useful: bool = True,
                           found_relevant: bool = True, fast: bool = True):
        """Met à jour les scores après utilisation."""
        src = self._registry.get_source(source_id)
        if not src:
            return

        delta = 0.02
        updates = {}

        if useful:
            updates["utility_score"] = min(1.0, src.utility_score + delta)
        else:
            updates["utility_score"] = max(0.0, src.utility_score - delta)

        if found_relevant:
            updates["trust_score"] = min(1.0, src.trust_score + delta * 0.5)

        if fast:
            updates["availability_score"] = min(1.0, src.availability_score + delta * 0.3)

        self._registry.update_source(source_id, **updates)
        self.recalculate_score(source_id)

    def update_after_check(self, source_id: str, alive: bool,
                           latency_ms: int = 0):
        """Met à jour les scores après vérification de disponibilité."""
        src = self._registry.get_source(source_id)
        if not src:
            return

        updates: Dict[str, Any] = {
            "last_checked": datetime.now(timezone.utc).isoformat(),
        }

        if alive:
            updates["last_seen_alive"] = updates["last_checked"]
            updates["availability_score"] = min(1.0, src.availability_score + 0.01)
            updates["freshness_score"] = min(1.0, src.freshness_score + 0.01)
            updates["active"] = 1
        else:
            updates["availability_score"] = max(0.0, src.availability_score - 0.05)
            if src.availability_score < 0.15:
                updates["active"] = 0

        self._registry.update_source(source_id, **updates)
        self.recalculate_score(source_id)

    def mark_noisy(self, source_id: str):
        """Marque une source comme bruitée."""
        src = self._registry.get_source(source_id)
        if src:
            self._registry.update_source(
                source_id,
                noise_score=min(1.0, src.noise_score + 0.05),
            )
            self.recalculate_score(source_id)

    def get_usage_stats(self, source_id: str, limit: int = 100) -> Dict[str, Any]:
        """Statistiques d'utilisation d'une source."""
        if not self._usage_path.exists():
            return {"source_id": source_id, "uses": 0}
        entries = []
        try:
            for line in self._usage_path.read_text(encoding="utf-8").strip().splitlines():
                entry = json.loads(line)
                if entry.get("source_id") == source_id:
                    entries.append(entry)
        except Exception:
            pass
        entries = entries[-limit:]
        if not entries:
            return {"source_id": source_id, "uses": 0}
        useful = sum(1 for e in entries if e.get("useful"))
        relevant = sum(1 for e in entries if e.get("found_relevant_info"))
        return {
            "source_id": source_id,
            "uses": len(entries),
            "useful_rate": round(useful / len(entries), 4),
            "relevance_rate": round(relevant / len(entries), 4),
        }
