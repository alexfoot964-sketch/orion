"""
core/learning_loop.py — Boucle d'apprentissage post-exécution.

Après chaque cycle Brain:
- Met à jour les poids du model_router (succès/échec)
- Met à jour les scores des sources utilisées
- Ajuste les poids de la strategy_engine
- Traque les patterns (model×strategy → success_rate)
- Deltas adaptatifs selon confiance et historique
- Log pour le dataset

C'est ICI que Orion devient intelligent avec le temps.
"""
from __future__ import annotations

import json
import logging
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_log = logging.getLogger("orion.learning")

_LOG_PATH = Path(__file__).resolve().parent.parent / "data" / "brain" / "learning_log.jsonl"
_PATTERNS_PATH = Path(__file__).resolve().parent.parent / "data" / "brain" / "patterns.json"


class LearningLoop:
    """Apprentissage post-exécution avec patterns et deltas adaptatifs."""

    def __init__(
        self,
        model_router=None,       # core.model_router.ModelRouter
        source_scoring=None,     # core.source_scoring.SourceScoring
        strategy_engine=None,    # core.strategy_engine.StrategyEngine
        dataset_collector=None,  # core.dataset_collector.DatasetCollector
        log_path: Optional[Path] = None,
        patterns_path: Optional[Path] = None,
    ):
        self._model_router = model_router
        self._source_scoring = source_scoring
        self._strategy_engine = strategy_engine
        self._dataset = dataset_collector
        self._log_path = log_path or _LOG_PATH
        self._log_path.parent.mkdir(parents=True, exist_ok=True)
        self._patterns_path = patterns_path or _PATTERNS_PATH

        # Compteurs session
        self._total_updates = 0
        self._total_successes = 0
        self._total_failures = 0

        # Pattern tracking: (model, strategy) → {successes, failures, total_ms}
        self._patterns: Dict[str, Dict[str, Any]] = {}
        self._load_patterns()

        # Historique récent pour calcul de deltas adaptatifs (derniers 50)
        self._recent: List[Dict[str, Any]] = []

    def update(
        self,
        model_id: str,
        source_ids: List[str],
        strategy: str,
        success: bool,
        confidence: float = 0.5,
        latency_ms: int = 0,
        prompt: str = "",
        response: str = "",
        reason: str = "",
    ):
        """Point d'entrée principal — appelé par le Brain après chaque cycle."""
        self._total_updates += 1

        # Calculer le delta adaptatif
        delta = self._adaptive_delta(strategy, confidence, success)

        if success:
            self._total_successes += 1
            self._on_success(model_id, source_ids, strategy, confidence, latency_ms, delta)
        else:
            self._total_failures += 1
            self._on_failure(model_id, source_ids, strategy, reason, delta)

        # Pattern tracking
        self._track_pattern(model_id, strategy, success, latency_ms, confidence)

        # Historique récent
        self._recent.append({
            "model": model_id, "strategy": strategy,
            "success": success, "confidence": confidence,
        })
        if len(self._recent) > 50:
            self._recent.pop(0)

        # Dataset logging
        if self._dataset and success:
            try:
                self._dataset.log_model_routing(
                    task_type=strategy,
                    selected_model=model_id,
                    reason=reason,
                    latency_ms=latency_ms,
                    success=success,
                )
            except Exception:
                pass

        # Persist log
        self._log_entry({
            "model": model_id,
            "sources": source_ids,
            "strategy": strategy,
            "success": success,
            "confidence": round(confidence, 4),
            "latency_ms": latency_ms,
            "delta": round(delta, 4),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })

    # ── Delta adaptatif ─────────────────────────────────────────────────────

    def _adaptive_delta(self, strategy: str, confidence: float, success: bool) -> float:
        """Calcule un delta proportionnel à la confiance et à l'historique.

        - Haute confiance + succès → gros renforcement
        - Basse confiance + échec → petit ajustement
        - Contre-courant (premier échec après série de succès) → delta plus fort
        """
        # Base delta proportionnel à la confiance
        base = 0.005 + confidence * 0.025  # 0.005 → 0.03

        # Streak bonus: si on va contre le courant, delta plus fort
        recent_same = [r for r in self._recent[-10:] if r["strategy"] == strategy]
        if recent_same:
            recent_rate = sum(1 for r in recent_same if r["success"]) / len(recent_same)
            if success and recent_rate < 0.5:
                # Succès après série d'échecs → signal fort
                base *= 1.5
            elif not success and recent_rate > 0.8:
                # Échec après série de succès → signal d'alerte
                base *= 2.0

        return base if success else -base

    # ── Succès / Échec ──────────────────────────────────────────────────────

    def _on_success(self, model_id: str, source_ids: List[str],
                    strategy: str, confidence: float, latency_ms: int,
                    delta: float):
        # 1. Modèle
        if self._model_router and model_id:
            try:
                self._model_router._record_success(model_id)
            except Exception:
                pass

        # 2. Sources — delta proportionnel
        if self._source_scoring:
            for sid in source_ids:
                try:
                    fast = latency_ms < 5000
                    self._source_scoring.update_after_usage(
                        sid, useful=True, found_relevant=True, fast=fast,
                    )
                except Exception:
                    pass

        # 3. Stratégie — delta adaptatif
        if self._strategy_engine:
            self._reinforce_strategy(strategy, delta)

    def _on_failure(self, model_id: str, source_ids: List[str],
                    strategy: str, reason: str, delta: float):
        # 1. Modèle
        if self._model_router and model_id:
            try:
                self._model_router._record_failure(model_id)
            except Exception:
                pass

        # 2. Sources
        if self._source_scoring:
            for sid in source_ids:
                try:
                    self._source_scoring.update_after_usage(
                        sid, useful=False, found_relevant=False, fast=False,
                    )
                except Exception:
                    pass

        # 3. Stratégie — delta négatif adaptatif
        if self._strategy_engine:
            self._reinforce_strategy(strategy, delta)  # delta already negative

    def _reinforce_strategy(self, strategy: str, delta: float):
        """Ajuste les poids de la strategy_engine avec delta adaptatif."""
        adjustments: Dict[str, float] = {}

        if strategy == "chat":
            adjustments["chat_speed_bonus"] = delta
        elif strategy == "code":
            adjustments["code_local_bonus"] = delta * 0.5
        elif strategy == "research":
            adjustments["research_source_count"] = delta * 10  # echelle count
        elif strategy == "system":
            # Pour system, ajuster le seuil de sécurité
            adjustments["system_safety_threshold"] = -delta * 0.3  # inversé: succès → moins strict
        elif strategy == "mission":
            adjustments["mission_timeout_multiplier"] = delta * 5  # echelle timeout

        if adjustments and self._strategy_engine:
            current = self._strategy_engine.weights
            for key, adj in adjustments.items():
                if key in current:
                    new_val = current[key] + adj
                    if "count" in key:
                        new_val = max(1.0, min(10.0, new_val))
                    elif "threshold" in key:
                        new_val = max(0.1, min(0.9, new_val))
                    elif "multiplier" in key:
                        new_val = max(1.0, min(10.0, new_val))
                    else:
                        new_val = max(-0.5, min(1.0, new_val))
                    self._strategy_engine.update_weight(key, round(new_val, 4))

    # ── Pattern tracking ────────────────────────────────────────────────────

    def _track_pattern(self, model_id: str, strategy: str,
                       success: bool, latency_ms: int, confidence: float):
        """Traque les combinaisons model×strategy pour détecter les meilleurs couples."""
        key = f"{model_id}|{strategy}"
        if key not in self._patterns:
            self._patterns[key] = {
                "model": model_id, "strategy": strategy,
                "successes": 0, "failures": 0,
                "total_ms": 0, "total_confidence": 0.0,
                "count": 0,
            }
        p = self._patterns[key]
        p["count"] += 1
        p["total_ms"] += latency_ms
        p["total_confidence"] += confidence
        if success:
            p["successes"] += 1
        else:
            p["failures"] += 1

        # Sauver périodiquement (tous les 10 updates)
        if self._total_updates % 10 == 0:
            self._save_patterns()

    def best_model_for_strategy(self, strategy: str) -> Optional[str]:
        """Retourne le meilleur modèle pour une stratégie selon l'historique."""
        candidates: List[Tuple[float, str]] = []
        for key, p in self._patterns.items():
            if p["strategy"] != strategy or p["count"] < 3:
                continue
            rate = p["successes"] / p["count"]
            avg_conf = p["total_confidence"] / p["count"]
            # Score composite: succès rate * confidence moyenne
            score = rate * 0.7 + avg_conf * 0.3
            candidates.append((score, p["model"]))
        if not candidates:
            return None
        candidates.sort(reverse=True)
        return candidates[0][1]

    def pattern_report(self) -> List[Dict[str, Any]]:
        """Rapport des patterns observés."""
        report = []
        for key, p in sorted(self._patterns.items(),
                              key=lambda x: x[1]["count"], reverse=True):
            count = p["count"]
            if count == 0:
                continue
            report.append({
                "model": p["model"],
                "strategy": p["strategy"],
                "count": count,
                "success_rate": round(p["successes"] / count, 4),
                "avg_latency_ms": round(p["total_ms"] / count),
                "avg_confidence": round(p["total_confidence"] / count, 4),
            })
        return report

    def _load_patterns(self):
        if self._patterns_path.exists():
            try:
                self._patterns = json.loads(
                    self._patterns_path.read_text(encoding="utf-8")
                )
            except Exception:
                pass

    def _save_patterns(self):
        try:
            self._patterns_path.parent.mkdir(parents=True, exist_ok=True)
            self._patterns_path.write_text(
                json.dumps(self._patterns, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception:
            pass

    def _log_entry(self, entry: Dict[str, Any]):
        try:
            with open(self._log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception:
            pass

    # ── Stats ───────────────────────────────────────────────────────────────

    def stats(self) -> Dict[str, Any]:
        total_log = 0
        if self._log_path.exists():
            try:
                total_log = sum(1 for _ in open(self._log_path, encoding="utf-8"))
            except Exception:
                pass
        return {
            "session_updates": self._total_updates,
            "session_successes": self._total_successes,
            "session_failures": self._total_failures,
            "success_rate": (
                round(self._total_successes / self._total_updates, 4)
                if self._total_updates > 0 else 0.0
            ),
            "total_log_entries": total_log,
            "patterns_tracked": len(self._patterns),
            "top_patterns": self.pattern_report()[:5],
        }
