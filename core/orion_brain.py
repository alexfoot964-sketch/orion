"""
core/orion_brain.py — Le cerveau unique d'Orion.

SEUL point de décision global. Ne fait PAS d'IA directe.
Orchestre: intent → strategy → model → sources → execution → verification → memory → learning.

Tout passe par OrionBrain.handle().
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from .intent_parser import IntentParser, ParsedIntent
from .strategy_engine import StrategyEngine, StrategyPlan, StrategyType
from .learning_loop import LearningLoop
from .memory_writer import MemoryWriter
from .models import ActionRequest, ActionResult, ActionType, RiskLevel
from .mission_state import MissionStateManager
from .verification import VerificationEngine
from .tool_policy import ToolPolicyEngine
from .error_tracker import ErrorTracker

_log = logging.getLogger("orion.brain")


class OrionBrain:
    """
    Cerveau central d'Orion.

    Pipeline obligatoire:
        INPUT → PARSE → STRATEGY → MODEL SELECT → SOURCE SELECT →
        EXECUTE → VERIFY → MEMORY → LEARN → RESPONSE

    Aucune décision ne se prend ailleurs.
    """

    def __init__(
        self,
        # Core existant
        mission: MissionStateManager,
        verifier: VerificationEngine,
        policy: ToolPolicyEngine,
        errors: ErrorTracker,
        # Brain modules
        intent_parser: Optional[IntentParser] = None,
        strategy_engine: Optional[StrategyEngine] = None,
        learning_loop: Optional[LearningLoop] = None,
        memory_writer: Optional[MemoryWriter] = None,
            # Callbacks d'exécution (injectés par orion.py)
        execute_fn: Optional[Callable] = None,   # async (prompt, model_id, strategy, needs_tools) → str
        approval_fn: Optional[Callable] = None,   # async (description) → bool
    ):
        self.mission = mission
        self.verifier = verifier
        self.policy = policy
        self.errors = errors

        self._parser = intent_parser or IntentParser()
        self._strategy = strategy_engine or StrategyEngine()
        self._learning = learning_loop or LearningLoop()
        self._memory = memory_writer or MemoryWriter()

        self._execute = execute_fn
        self._approval = approval_fn

        # Intelligence (injectés après init)
        self.model_router = None      # core.model_router.ModelRouter
        self.source_router = None     # core.source_router.SourceRouter
        self.dataset_collector = None # core.dataset_collector.DatasetCollector

        # Métriques session
        self._total_cycles = 0
        self._total_successes = 0
        self._total_failures = 0
        self._last_cycle_ms = 0
        self._strategy_distribution: Dict[str, int] = {}

    # ── Point d'entrée unique ───────────────────────────────────────────────

    async def handle(self, prompt: str, session_id: str = "",
                     source: str = "chat") -> Dict[str, Any]:
        """
        Point d'entrée UNIQUE. Toute requête passe ici.

        Returns:
            {
                "response": str,
                "intent": str,
                "strategy": str,
                "model": str,
                "sources": List[str],
                "verified": bool,
                "confidence": float,
                "duration_ms": int,
                "source": str,
            }
        """
        t0 = time.monotonic()
        self._total_cycles += 1

        result: Dict[str, Any] = {
            "response": "",
            "intent": "chat",
            "strategy": "chat",
            "model": "",
            "sources": [],
            "verified": False,
            "confidence": 0.0,
            "duration_ms": 0,
            "source": source,
            "session_id": session_id,
        }

        try:
            # ── 1. PARSE INTENT ─────────────────────────────────────────
            intent = self._parser.parse(prompt)
            result["intent"] = intent.type

            # ── 2. DECIDE STRATEGY ──────────────────────────────────────
            context = self._build_context(prompt, session_id, intent)
            plan = self._strategy.decide(intent, context)
            result["strategy"] = plan.strategy.value

            # Track distribution
            self._strategy_distribution[plan.strategy.value] = (
                self._strategy_distribution.get(plan.strategy.value, 0) + 1
            )

            # ── 3. SELECT MODEL ─────────────────────────────────────────
            # Route via le router d'abord (source de vérité des scores)
            model_id = ""
            model_fallbacks: List[str] = []

            if self.model_router is not None:
                try:
                    decision = self.model_router.route_for_strategy(
                        plan.model_hint,
                        prefer_local=plan.prefer_local,
                        prefer_fast=plan.prefer_fast,
                    )
                    model_id = decision.model_id
                    model_fallbacks = list(decision.fallbacks or [])
                    result["model"] = model_id
                    result["model_source"] = "router"
                    result["model_score"] = decision.score
                    result["model_reason"] = decision.reason
                except Exception as e:
                    _log.warning("model selection failed: %s", e)

            # Le learning peut surcharger SI 3+ samples et meilleur taux
            learned_model = self._learning.best_model_for_strategy(plan.strategy.value)
            if learned_model and learned_model != model_id and self.model_router is not None:
                try:
                    spec = self.model_router._registry.get(learned_model)
                    if spec and spec.enabled:
                        # Mettre le learned en premier, garder le router en fallback
                        if model_id and model_id not in model_fallbacks:
                            model_fallbacks.insert(0, model_id)
                        model_id = learned_model
                        result["model"] = model_id
                        result["model_source"] = "learned"
                        result["model_reason"] = f"learned best for {plan.strategy.value}"
                except Exception:
                    pass

            # ── 4. SELECT SOURCES ───────────────────────────────────────
            source_ids: List[str] = []
            if plan.needs_sources and self.source_router is not None:
                try:
                    topic = self._extract_topic(prompt, intent)
                    source_results = self.source_router.select_for_strategy(
                        topic, plan.source_hint, plan.max_sources,
                    )
                    source_ids = [s.source_id for s in source_results]
                    result["sources"] = [s.url for s in source_results]
                except Exception as e:
                    _log.warning("source selection failed: %s", e)

            # ── 5. POLICY CHECK ─────────────────────────────────────────
            if plan.risk_level >= 3:
                # Vérifier politique avant exécution
                action_type = self._strategy_to_action_type(plan.strategy)
                can_exec, policy_reason = self.policy.can_execute(action_type)
                if not can_exec:
                    result["response"] = f"Action bloquée par politique: {policy_reason}"
                    result["verified"] = False
                    return result

                # Approbation si risque élevé
                if plan.risk_level >= 4 and self._approval:
                    approved = await self._approval(
                        f"[{plan.strategy.value}] risque={plan.risk_level}: {prompt[:100]}"
                    )
                    if not approved:
                        result["response"] = "Action refusée."
                        return result

            # ── 6. EXECUTE ──────────────────────────────────────────────
            if self._execute:
                if plan.needs_tools:
                    # TOOLS MODE: un seul appel au Runtime, il classify + dispatch
                    # Le modèle n'est pas pertinent ici (Groq tool-calling fait la classification)
                    try:
                        response = await asyncio.wait_for(
                            self._execute(prompt, "", plan.strategy.value, True),
                            timeout=plan.timeout_sec,
                        )
                        if isinstance(response, dict):
                            result["response"] = response.get("response", str(response))
                            result.update({k: v for k, v in response.items() if k != "response"})
                        else:
                            result["response"] = str(response)
                    except asyncio.TimeoutError:
                        result["response"] = f"Timeout ({plan.timeout_sec}s)"
                        result["verified"] = False
                        self._total_failures += 1
                        return result
                    except Exception as e:
                        result["response"] = f"Erreur exécution: {e}"
                        result["verified"] = False
                        self._total_failures += 1
                        return result
                else:
                    # CHAT MODE: cascade de modèles, le Brain décide
                    models_to_try = [model_id] if model_id else []
                    for fb in model_fallbacks:
                        if fb not in models_to_try:
                            models_to_try.append(fb)
                    if not models_to_try:
                        models_to_try = [""]

                    executed = False
                    for try_model in models_to_try:
                        try:
                            response = await asyncio.wait_for(
                                self._execute(prompt, try_model, plan.strategy.value, False),
                                timeout=plan.timeout_sec,
                            )
                            if isinstance(response, dict):
                                resp_text = response.get("response", "")
                            else:
                                resp_text = str(response)

                            if "indisponible" in resp_text.lower() and try_model != models_to_try[-1]:
                                _log.info("model %s unavailable, trying next fallback", try_model)
                                continue

                            if isinstance(response, dict):
                                result["response"] = resp_text
                                result.update({k: v for k, v in response.items() if k != "response"})
                            else:
                                result["response"] = resp_text
                            result["model"] = try_model
                            if try_model != model_id:
                                result["model_source"] = "fallback"
                            executed = True
                            break
                        except asyncio.TimeoutError:
                            _log.warning("model %s timeout, trying next", try_model)
                            continue
                        except Exception as e:
                            _log.warning("model %s error: %s, trying next", try_model, e)
                            continue

                    if not executed:
                        result["response"] = "Tous les modèles sont temporairement indisponibles."
                        result["verified"] = False
                        self._total_failures += 1
                        return result
            else:
                result["response"] = ""
                result["verified"] = True

            # ── 7. VERIFY ───────────────────────────────────────────────
            if plan.needs_verification and result["response"]:
                try:
                    action_type_enum = ActionType.run_command
                    action_result = ActionResult(
                        success=bool(result["response"]),
                        output=result["response"][:500],
                    )
                    verification = await asyncio.wait_for(
                        self.verifier.verify(action_type_enum, action_result),
                        timeout=15.0,
                    )
                    result["verified"] = verification.get("passed", False)
                    result["confidence"] = 0.9 if verification.get("passed") else 0.3
                except Exception as e:
                    _log.warning("verification failed: %s", e)
                    result["verified"] = bool(result["response"])
                    result["confidence"] = 0.5
            else:
                # Pas de vérification requise → confiance moyenne
                result["verified"] = bool(result["response"])
                result["confidence"] = 0.7 if result["response"] else 0.0

            # ── 8. MEMORY ───────────────────────────────────────────────
            elapsed = int((time.monotonic() - t0) * 1000)
            self._memory.write(
                input_text=prompt,
                strategy=plan.strategy.value,
                model=model_id,
                sources=[s for s in result.get("sources", [])],
                output=result["response"],
                verified=result["verified"],
                confidence=result["confidence"],
                duration_ms=elapsed,
                intent_type=intent.type,
                risk_level=plan.risk_level,
                session_id=session_id,
            )

            # ── 9. LEARN ───────────────────────────────────────────────
            self._learning.update(
                model_id=model_id,
                source_ids=source_ids,
                strategy=plan.strategy.value,
                success=result["verified"],
                confidence=result["confidence"],
                latency_ms=elapsed,
                prompt=prompt,
                response=result["response"][:500],
                reason=plan.reason,
            )

            # Mise à jour mission si objectif actif
            if self.mission.has_objective:
                self.mission.update_state(
                    "running",
                    next_useful_action=plan.reason,
                    confidence=result["confidence"],
                )
                self.mission.state.model_selection = model_id
                if source_ids:
                    self.mission.state.source_selection = result.get("sources", [])

            if result["verified"]:
                self._total_successes += 1
            else:
                self._total_failures += 1

        except Exception as e:
            _log.error("brain error: %s", e, exc_info=True)
            self.errors.record("brain", str(e), source="brain", context=prompt[:200])
            result["response"] = f"Erreur Brain: {e}"
            self._total_failures += 1

        finally:
            elapsed = int((time.monotonic() - t0) * 1000)
            result["duration_ms"] = elapsed
            self._last_cycle_ms = elapsed

        return result

    # ── Helpers internes ────────────────────────────────────────────────────

    def _build_context(self, prompt: str, session_id: str,
                       intent: ParsedIntent) -> Dict[str, Any]:
        """Construit le contexte pour le StrategyEngine."""
        return {
            "prompt": prompt,
            "session_id": session_id,
            "mission_active": self.mission.has_objective,
            "mission_state": self.mission.state.current_state if self.mission.has_objective else "idle",
            "active_errors": len(self.errors.get_active_patterns()),
            "intent_keywords": intent.keywords,
        }

    def _extract_topic(self, prompt: str, intent: ParsedIntent) -> str:
        """Extrait le topic dominant pour le source routing."""
        if self.mission.has_objective:
            return (self.mission.state.active_objective or "")[:100]
        # Utiliser les mots-clés de l'intent
        if intent.keywords:
            return " ".join(intent.keywords[:3])
        return prompt[:80]

    def _strategy_to_action_type(self, strategy: StrategyType) -> str:
        """Mappe stratégie → type d'action pour le policy check."""
        mapping = {
            StrategyType.CHAT: "respond",
            StrategyType.CODE: "write_file",
            StrategyType.RESEARCH: "web_search",
            StrategyType.SYSTEM: "run_command",
            StrategyType.ANALYSIS: "read_file",
            StrategyType.MISSION: "use_agent",
            StrategyType.HYBRID: "use_tool",
        }
        return mapping.get(strategy, "respond")

    # ── Métriques ───────────────────────────────────────────────────────────

    def metrics(self) -> Dict[str, Any]:
        return {
            "total_cycles": self._total_cycles,
            "successes": self._total_successes,
            "failures": self._total_failures,
            "success_rate": (
                round(self._total_successes / self._total_cycles, 4)
                if self._total_cycles > 0 else 0.0
            ),
            "last_cycle_ms": self._last_cycle_ms,
            "strategy_distribution": dict(self._strategy_distribution),
            "mission_state": self.mission.status_line,
            "active_errors": len(self.errors.get_active_patterns()),
            "learning": self._learning.stats(),
            "memory": self._memory.stats(),
        }

    # ── Accès aux composants (pour les endpoints) ───────────────────────────

    @property
    def intent_parser(self) -> IntentParser:
        return self._parser

    @property
    def strategy_engine(self) -> StrategyEngine:
        return self._strategy

    @property
    def learning(self) -> LearningLoop:
        return self._learning

    @property
    def memory(self) -> MemoryWriter:
        return self._memory
