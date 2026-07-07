"""
core/strategy_engine.py — Décide COMMENT Orion pense.

Le Brain demande au StrategyEngine quelle approche adopter.
Le StrategyEngine ne fait PAS l'exécution — il produit un StrategyPlan.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional

from .intent_parser import ParsedIntent

_log = logging.getLogger("orion.strategy")


class StrategyType(str, Enum):
    CHAT = "chat"
    CODE = "code"
    RESEARCH = "research"
    SYSTEM = "system"
    ANALYSIS = "analysis"
    MISSION = "mission"
    HYBRID = "hybrid"


@dataclass(slots=True)
class StrategyPlan:
    """Plan de stratégie décidé par le moteur."""
    strategy: StrategyType = StrategyType.CHAT
    model_hint: str = ""          # "fast" | "code" | "reasoning" | "safe" | ""
    needs_sources: bool = False
    source_hint: str = ""         # "research" | "trusted" | "minimal" | ""
    max_sources: int = 3
    needs_tools: bool = False
    needs_verification: bool = False
    risk_level: int = 0           # 0-5
    timeout_sec: float = 30.0
    prefer_local: bool = False
    prefer_fast: bool = False
    reason: str = ""


# ── Poids appris (mis à jour par LearningLoop) ─────────────────────────────

_WEIGHTS_PATH = Path(__file__).resolve().parent.parent / "data" / "brain" / "strategy_weights.json"

_DEFAULT_WEIGHTS: Dict[str, float] = {
    # Bonus/malus par stratégie — ajustés par l'apprentissage
    "chat_speed_bonus": 0.2,
    "code_local_bonus": 0.1,
    "research_source_count": 5.0,
    "system_safety_threshold": 0.3,
    "mission_timeout_multiplier": 3.0,
    "hybrid_threshold": 2.0,  # combien de types à >= 2 matches pour déclencher HYBRID
}


class StrategyEngine:
    """Moteur de décision stratégique."""

    def __init__(self, weights_path: Optional[Path] = None):
        self._weights_path = weights_path or _WEIGHTS_PATH
        self._weights = dict(_DEFAULT_WEIGHTS)
        self._load_weights()

    def decide(self, intent: ParsedIntent, context: Optional[Dict[str, Any]] = None) -> StrategyPlan:
        """Décide la stratégie globale basée sur l'intent parsé."""
        ctx = context or {}
        plan = StrategyPlan()

        # 1. Mapper intent.type → StrategyType
        strategy = self._map_type(intent, ctx)
        plan.strategy = strategy

        # 2. Configurer selon la stratégie
        if strategy == StrategyType.CHAT:
            plan.model_hint = "fast"
            plan.prefer_fast = True
            plan.needs_sources = False
            plan.source_hint = "minimal"
            plan.max_sources = 0
            plan.timeout_sec = 15.0
            plan.reason = "conversation simple → modèle rapide"

        elif strategy == StrategyType.CODE:
            plan.model_hint = "code"
            plan.prefer_local = bool(self._weights.get("code_local_bonus", 0) > 0)
            plan.needs_tools = True
            plan.needs_verification = True
            plan.timeout_sec = 45.0
            plan.reason = "tâche code → modèle code + vérification"

        elif strategy == StrategyType.RESEARCH:
            plan.model_hint = "reasoning"
            plan.needs_sources = True
            plan.needs_tools = True  # web_search requires tool-calling
            plan.source_hint = "research"
            plan.max_sources = int(self._weights.get("research_source_count", 5))
            plan.timeout_sec = 60.0
            plan.reason = "recherche → modèle raisonnement + sources + tools"

        elif strategy == StrategyType.SYSTEM:
            plan.model_hint = "safe"
            plan.needs_tools = True
            plan.needs_verification = True
            plan.risk_level = max(2, int(intent.risk * 5))
            plan.timeout_sec = 30.0
            plan.reason = "opération système → modèle sûr + vérification"

        elif strategy == StrategyType.ANALYSIS:
            plan.model_hint = "reasoning"
            plan.needs_sources = intent.needs_sources
            plan.source_hint = "trusted"
            plan.max_sources = 3
            plan.timeout_sec = 45.0
            plan.reason = "analyse → modèle raisonnement"

        elif strategy == StrategyType.MISSION:
            plan.model_hint = "reasoning"
            plan.needs_sources = True
            plan.source_hint = "research"
            plan.max_sources = int(self._weights.get("research_source_count", 5))
            plan.needs_tools = True
            plan.needs_verification = True
            base_timeout = 60.0
            plan.timeout_sec = base_timeout * self._weights.get("mission_timeout_multiplier", 3.0)
            plan.risk_level = max(1, int(intent.risk * 5))
            plan.reason = "mission complexe → full pipeline"

        elif strategy == StrategyType.HYBRID:
            plan.model_hint = "reasoning"
            plan.needs_sources = intent.needs_sources
            plan.source_hint = "research" if intent.needs_sources else "minimal"
            plan.max_sources = 3
            plan.needs_tools = intent.needs_tools
            plan.needs_verification = intent.needs_tools
            plan.timeout_sec = 60.0
            plan.reason = "multi-domaine → approche hybride"

        # 2b. Propager needs_tools de l'intent (le parser détecte "ouvre", "lance", etc.)
        if intent.needs_tools and not plan.needs_tools:
            plan.needs_tools = True
            # Ajuster timeout si trop court pour du tool-calling
            if plan.timeout_sec < 30.0:
                plan.timeout_sec = 30.0

        # 3. Ajuster par le contexte mission
        if ctx.get("mission_active"):
            plan.needs_verification = True
            if plan.strategy not in (StrategyType.MISSION, StrategyType.HYBRID):
                plan.reason += " (mission active)"

        # 4. Ajuster risque si danger détecté
        if intent.risk > self._weights.get("system_safety_threshold", 0.3):
            plan.risk_level = max(plan.risk_level, 3)
            plan.needs_verification = True

        return plan

    def _map_type(self, intent: ParsedIntent, ctx: Dict[str, Any]) -> StrategyType:
        """Mappe l'intent parsé vers un StrategyType."""
        # Mission en cours → priorité mission
        if ctx.get("mission_active") and intent.type in ("code", "system"):
            return StrategyType.MISSION

        # Vérifier si HYBRID (plusieurs domaines forts)
        strong_domains = sum(1 for k in intent.keywords if k in (
            "code", "research", "system", "analysis", "mission"
        ))
        if strong_domains >= self._weights.get("hybrid_threshold", 2):
            return StrategyType.HYBRID

        # Mapping direct
        mapping = {
            "chat": StrategyType.CHAT,
            "code": StrategyType.CODE,
            "research": StrategyType.RESEARCH,
            "system": StrategyType.SYSTEM,
            "analysis": StrategyType.ANALYSIS,
            "mission": StrategyType.MISSION,
        }
        return mapping.get(intent.type, StrategyType.CHAT)

    # ── Poids persistants ───────────────────────────────────────────────────

    @property
    def weights(self) -> Dict[str, float]:
        return dict(self._weights)

    def update_weight(self, key: str, value: float):
        """Met à jour un poids et persiste."""
        self._weights[key] = value
        self._save_weights()

    def update_weights(self, updates: Dict[str, float]):
        """Batch update de poids."""
        self._weights.update(updates)
        self._save_weights()

    def _load_weights(self):
        if self._weights_path.exists():
            try:
                data = json.loads(self._weights_path.read_text(encoding="utf-8"))
                self._weights.update(data)
            except Exception:
                pass

    def _save_weights(self):
        self._weights_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._weights_path.write_text(
                json.dumps(self._weights, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception as e:
            _log.warning("save weights failed: %s", e)
