"""Source Router — choisit les meilleures sources pour une mission."""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from .source_registry import SourceRecord, SourceRegistry

_log = logging.getLogger("orion.source_router")


class SourceRouteResult:
    """Résultat de routage source."""

    def __init__(self, source: SourceRecord, reason: str = ""):
        self.source_id = source.id
        self.url = source.url
        self.reason = reason
        self.global_score = source.global_score
        self.utility_score = source.utility_score
        self.last_checked = source.last_checked

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source_id": self.source_id,
            "url": self.url,
            "reason": self.reason,
            "global_score": round(self.global_score, 4),
            "utility_score": round(self.utility_score, 4),
            "last_checked": self.last_checked,
        }


class SourceRouter:
    """Routeur intelligent de sources d'information."""

    def __init__(self, registry: SourceRegistry):
        self._registry = registry

    def find_sources_for_mission(
        self, topic: str, *, network: Optional[str] = None,
        max_results: int = 10, category: str = "",
    ) -> List[SourceRouteResult]:
        """Trouve les meilleures sources pour un sujet."""
        candidates = self._registry.search_sources(
            topic=topic, category=category,
            network=network or "", limit=max_results * 3,
        )

        if not candidates:
            candidates = self._registry.search_sources(
                query=topic, limit=max_results * 2,
            )

        if not candidates:
            candidates = self._registry.list_sources(active_only=True, limit=max_results)

        scored = []
        for src in candidates:
            if not src.active and src.availability_score < 0.3:
                continue
            relevance = self._compute_relevance(src, topic, category)
            scored.append((relevance, src))

        scored.sort(key=lambda x: x[0], reverse=True)

        results = []
        for score, src in scored[:max_results]:
            reason = self._explain_choice(src, topic, score)
            results.append(SourceRouteResult(src, reason))

        return results

    def find_by_topic(self, topic: str, limit: int = 10) -> List[SourceRouteResult]:
        """Raccourci pour recherche par topic."""
        return self.find_sources_for_mission(topic, max_results=limit)

    def select_for_strategy(self, topic: str, source_hint: str,
                            max_sources: int = 3) -> List[SourceRouteResult]:
        """Sélection pilotée par le Brain via source_hint.

        source_hint: "research" | "trusted" | "minimal" | "" (general)
        """
        if source_hint == "minimal" or max_sources == 0:
            return []

        if source_hint == "trusted":
            # Ne prendre que les sources haute confiance
            all_sources = self.find_sources_for_mission(topic, max_results=max_sources * 2)
            return [s for s in all_sources if s.global_score >= 0.6][:max_sources]

        if source_hint == "research":
            return self.find_sources_for_mission(topic, max_results=max_sources)

        # Default: general
        return self.find_sources_for_mission(topic, max_results=max_sources)

    def _compute_relevance(self, src: SourceRecord, topic: str,
                           category: str) -> float:
        """Calcule un score de pertinence pour un topic donné."""
        score = src.global_score

        topic_lower = topic.lower()
        if src.topic and topic_lower in src.topic.lower():
            score += 0.3
        elif src.notes and topic_lower in src.notes.lower():
            score += 0.15
        elif src.url and topic_lower in src.url.lower():
            score += 0.10

        if category and src.category == category:
            score += 0.15

        if src.active:
            score += 0.05

        return score

    def _explain_choice(self, src: SourceRecord, topic: str,
                        score: float) -> str:
        parts = []
        if src.topic and topic.lower() in src.topic.lower():
            parts.append("topic match")
        parts.append(f"score={score:.2f}")
        parts.append(f"trust={src.trust_score:.2f}")
        if src.notes:
            parts.append(src.notes[:50])
        return ", ".join(parts)
