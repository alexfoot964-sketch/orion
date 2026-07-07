"""
core/meta_router.py — Meta-routeur adaptatif.

Apprend quel modèle/action fonctionne le mieux pour quel type de requête.
Persist les scores dans un fichier JSONL pour survie entre restarts.

Fonctionnalités:
  - Track success/failure par action + par pattern de requête
  - Calcule des scores EMA (exponential moving average) par action
  - Recommande l'action la plus fiable pour un type de requête donné
  - Détecte les actions qui régressent (score en baisse)
  - Propose des améliorations basées sur les patterns d'échec
"""
from __future__ import annotations

import json
import logging
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_log = logging.getLogger("orion.meta_router")

_ROUTER_FILE = Path("data/meta_router.json")
_ROUTER_LOG = Path("data/meta_router_log.jsonl")

# EMA decay factor — plus récent = plus de poids
_EMA_ALPHA = 0.3


@dataclass
class ActionScore:
    """Score d'une action — appris de l'historique."""
    action_name: str = ""
    total_calls: int = 0
    total_success: int = 0
    total_retries: int = 0
    ema_score: float = 0.5          # moyenne mobile exponentielle du score
    ema_duration_ms: float = 5000   # durée moyenne
    last_failure_reason: str = ""
    last_used: float = 0.0
    # Par pattern de requête
    pattern_scores: Dict[str, float] = field(default_factory=dict)  # pattern → ema_score
    # Détection régression
    recent_scores: List[float] = field(default_factory=list)  # 10 derniers scores


@dataclass
class RouteRecommendation:
    """Recommandation du meta-routeur."""
    action_name: str = ""
    confidence: float = 0.5
    expected_duration_ms: int = 5000
    warning: str = ""               # alerte si action en régression


class MetaRouter:
    """Meta-routeur adaptatif — apprend des succès et échecs."""

    def __init__(self):
        self._scores: Dict[str, ActionScore] = {}
        self._load()

    def _load(self):
        """Charge les scores persistés."""
        try:
            if _ROUTER_FILE.exists():
                data = json.loads(_ROUTER_FILE.read_text())
                for name, d in data.items():
                    s = ActionScore(action_name=name)
                    s.total_calls = d.get("total_calls", 0)
                    s.total_success = d.get("total_success", 0)
                    s.total_retries = d.get("total_retries", 0)
                    s.ema_score = d.get("ema_score", 0.5)
                    s.ema_duration_ms = d.get("ema_duration_ms", 5000)
                    s.last_failure_reason = d.get("last_failure_reason", "")
                    s.last_used = d.get("last_used", 0)
                    s.pattern_scores = d.get("pattern_scores", {})
                    s.recent_scores = d.get("recent_scores", [])
                    self._scores[name] = s
                _log.info("MetaRouter: chargé %d actions", len(self._scores))
        except Exception as e:
            _log.warning("MetaRouter load failed: %s", e)

    def _save(self):
        """Persiste les scores."""
        try:
            _ROUTER_FILE.parent.mkdir(parents=True, exist_ok=True)
            data = {}
            for name, s in self._scores.items():
                data[name] = {
                    "total_calls": s.total_calls,
                    "total_success": s.total_success,
                    "total_retries": s.total_retries,
                    "ema_score": round(s.ema_score, 4),
                    "ema_duration_ms": round(s.ema_duration_ms),
                    "last_failure_reason": s.last_failure_reason,
                    "last_used": s.last_used,
                    "pattern_scores": {k: round(v, 4) for k, v in s.pattern_scores.items()},
                    "recent_scores": [round(x, 3) for x in s.recent_scores[-10:]],
                }
            _ROUTER_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2))
        except Exception as e:
            _log.warning("MetaRouter save failed: %s", e)

    def _classify_pattern(self, prompt: str) -> str:
        """Classifie le prompt en pattern de requête."""
        low = prompt.lower()
        if any(w in low for w in ("joue", "play", "musique", "vidéo", "video", "music")):
            return "media"
        if any(w in low for w in ("cherche", "search", "trouve", "google")):
            return "search"
        if any(w in low for w in ("ouvre", "lance", "open", "démarre")):
            return "open"
        if any(w in low for w in ("lis", "lire", "read", "montre", "affiche")):
            return "read"
        if any(w in low for w in ("exécute", "execute", "run", "lance", "commande")):
            return "command"
        if any(w in low for w in ("calcule", "compute", "code", "python")):
            return "code"
        if len(low.split()) <= 4:
            return "short"
        return "general"

    def record(
        self,
        prompt: str,
        action_name: str,
        success: bool,
        semantic_score: float,
        duration_ms: int,
        retries: int = 0,
        failure_reason: str = "",
    ):
        """Enregistre le résultat d'une action pour apprentissage."""
        if action_name not in self._scores:
            self._scores[action_name] = ActionScore(action_name=action_name)
        s = self._scores[action_name]

        s.total_calls += 1
        if success:
            s.total_success += 1
        s.total_retries += retries
        s.last_used = time.time()

        # EMA du score
        s.ema_score = _EMA_ALPHA * semantic_score + (1 - _EMA_ALPHA) * s.ema_score
        s.ema_duration_ms = _EMA_ALPHA * duration_ms + (1 - _EMA_ALPHA) * s.ema_duration_ms

        if not success and failure_reason:
            s.last_failure_reason = failure_reason

        # Recent scores pour détection régression
        s.recent_scores.append(semantic_score)
        if len(s.recent_scores) > 10:
            s.recent_scores = s.recent_scores[-10:]

        # Score par pattern
        pattern = self._classify_pattern(prompt)
        old_ps = s.pattern_scores.get(pattern, 0.5)
        s.pattern_scores[pattern] = _EMA_ALPHA * semantic_score + (1 - _EMA_ALPHA) * old_ps

        # Log
        try:
            _ROUTER_LOG.parent.mkdir(parents=True, exist_ok=True)
            with open(_ROUTER_LOG, "a") as f:
                f.write(json.dumps({
                    "ts": time.time(),
                    "action": action_name,
                    "pattern": pattern,
                    "success": success,
                    "score": round(semantic_score, 3),
                    "duration_ms": duration_ms,
                    "retries": retries,
                }, ensure_ascii=False) + "\n")
        except Exception:
            pass

        self._save()

    def recommend(self, prompt: str, action_name: str) -> RouteRecommendation:
        """Recommandation pour une action — score attendu, alertes."""
        rec = RouteRecommendation(action_name=action_name)
        s = self._scores.get(action_name)

        if not s or s.total_calls < 3:
            rec.confidence = 0.5
            rec.expected_duration_ms = 5000
            return rec

        pattern = self._classify_pattern(prompt)
        pattern_score = s.pattern_scores.get(pattern, s.ema_score)

        rec.confidence = pattern_score
        rec.expected_duration_ms = int(s.ema_duration_ms)

        # Détection régression — 3 derniers scores en baisse
        if len(s.recent_scores) >= 3:
            last3 = s.recent_scores[-3:]
            if all(last3[i] < last3[i - 1] for i in range(1, len(last3))):
                rec.warning = f"{action_name} en régression (scores: {[round(x, 2) for x in last3]})"
                _log.warning("MetaRouter: %s", rec.warning)

        return rec

    def get_best_action(self, prompt: str, candidates: List[str]) -> str:
        """Parmi les actions candidates, retourne la meilleure pour ce prompt."""
        if not candidates:
            return ""
        pattern = self._classify_pattern(prompt)
        best_name = candidates[0]
        best_score = -1.0

        for name in candidates:
            s = self._scores.get(name)
            if not s:
                continue
            score = s.pattern_scores.get(pattern, s.ema_score)
            if score > best_score:
                best_score = score
                best_name = name

        return best_name

    def suggest_alternative(self, prompt: str, action_name: str,
                            registry_actions: List[str] = ()) -> Optional[RouteRecommendation]:
        """
        Si l'action primaire est en régression ou a un score bas,
        propose une alternative plus fiable.

        Retourne None si l'action primaire est OK.
        """
        s = self._scores.get(action_name)
        if not s or s.total_calls < 3:
            return None  # Pas assez de données

        pattern = self._classify_pattern(prompt)
        pattern_score = s.pattern_scores.get(pattern, s.ema_score)

        # Action fiable — pas besoin d'alternative
        if pattern_score >= 0.6 and s.ema_score >= 0.5:
            return None

        # Chercher une meilleure action parmi les candidates
        candidates = [a for a in registry_actions if a != action_name]
        if not candidates:
            return None

        best = self.get_best_action(prompt, candidates)
        if not best:
            return None

        best_s = self._scores.get(best)
        if not best_s or best_s.ema_score <= s.ema_score:
            return None  # Pas mieux

        rec = RouteRecommendation(
            action_name=best,
            confidence=best_s.ema_score,
            expected_duration_ms=int(best_s.ema_duration_ms),
            warning=f"Fallback: {action_name} (score {s.ema_score:.2f}) → {best} (score {best_s.ema_score:.2f})",
        )
        _log.info("MetaRouter suggest_alternative: %s → %s (%.2f → %.2f)",
                   action_name, best, s.ema_score, best_s.ema_score)
        return rec

    def is_action_reliable(self, action_name: str, min_score: float = 0.5) -> bool:
        """Retourne True si l'action est fiable (score EMA >= seuil)."""
        s = self._scores.get(action_name)
        if not s or s.total_calls < 3:
            return True  # Pas assez de données, présumer fiable
        return s.ema_score >= min_score

    def detect_regressions(self) -> List[Dict[str, Any]]:
        """Détecte toutes les actions en régression."""
        regressions = []
        for name, s in self._scores.items():
            if len(s.recent_scores) < 5:
                continue
            last5 = s.recent_scores[-5:]
            avg_last5 = sum(last5) / 5
            if avg_last5 < 0.5 and s.ema_score < 0.6:
                regressions.append({
                    "action": name,
                    "ema_score": round(s.ema_score, 3),
                    "recent_avg": round(avg_last5, 3),
                    "total_calls": s.total_calls,
                    "success_rate": round(s.total_success / s.total_calls, 3) if s.total_calls > 0 else 0,
                    "last_failure": s.last_failure_reason,
                })
        return regressions

    def stats(self) -> Dict[str, Any]:
        """Métriques globales du meta-routeur."""
        total_calls = sum(s.total_calls for s in self._scores.values())
        total_success = sum(s.total_success for s in self._scores.values())
        return {
            "total_actions_tracked": len(self._scores),
            "total_calls": total_calls,
            "total_success": total_success,
            "global_success_rate": round(total_success / total_calls, 3) if total_calls > 0 else 0,
            "regressions": self.detect_regressions(),
            "actions": {
                name: {
                    "ema_score": round(s.ema_score, 3),
                    "calls": s.total_calls,
                    "success_rate": round(s.total_success / s.total_calls, 3) if s.total_calls > 0 else 0,
                }
                for name, s in self._scores.items()
            },
        }
