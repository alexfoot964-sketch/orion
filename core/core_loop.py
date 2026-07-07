"""
core/core_loop.py — OrionCoreLoop: la boucle principale d'Orion.

observer → comprendre → choisir → agir → vérifier → mémoriser → améliorer

Le chat devient une INTERFACE vers cette boucle, pas Orion lui-même.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from .models import (
    ActionRequest, ActionResult, ActionType, LoopDecision,
    ManagedTask, RiskLevel, TaskStatus, VerificationSpec,
)
from .mission_state import MissionStateManager
from .task_lifecycle import TaskLifecycleManager
from .verification import VerificationEngine
from .tool_policy import ToolPolicyEngine
from .error_tracker import ErrorTracker

_log = logging.getLogger("orion.core_loop")


class OrionCoreLoop:
    """
    Boucle principale d'Orion.

    Chaque requête (chat, agent, automatique) passe par:
    1. OBSERVER  — collecter contexte (mémoire, état, mission)
    2. COMPRENDRE — classifier l'intention, trouver les procédures
    3. CHOISIR   — décider de l'action (via LLM ou règles)
    4. AGIR      — exécuter l'action avec policy check
    5. VÉRIFIER  — vérification obligatoire post-action
    6. MÉMORISER — stocker résultat, erreurs, procédures
    7. AMÉLIORER — détecter patterns, mettre à jour scores
    """

    def __init__(
        self,
        mission: MissionStateManager,
        lifecycle: TaskLifecycleManager,
        verifier: VerificationEngine,
        policy: ToolPolicyEngine,
        errors: ErrorTracker,
        # Callbacks injectés (pas de dépendance circulaire vers orion.py)
        observe_fn: Optional[Callable] = None,      # async (prompt) → context dict
        understand_fn: Optional[Callable] = None,    # async (prompt, context) → intent dict
        decide_fn: Optional[Callable] = None,        # async (prompt, context, intent) → ActionRequest
        execute_fn: Optional[Callable] = None,       # async (ActionRequest) → ActionResult
        memorize_fn: Optional[Callable] = None,      # async (prompt, result, context) → None
        improve_fn: Optional[Callable] = None,       # async (result, error_pattern) → None
        approval_fn: Optional[Callable] = None,      # async (action_desc) → bool
    ):
        self.mission = mission
        self.lifecycle = lifecycle
        self.verifier = verifier
        self.policy = policy
        self.errors = errors

        self._observe = observe_fn
        self._understand = understand_fn
        self._decide = decide_fn
        self._execute = execute_fn
        self._memorize = memorize_fn
        self._improve = improve_fn
        self._approval = approval_fn

        # Intelligence (injectés après init)
        self.model_router = None    # core.model_router.ModelRouter
        self.source_router = None   # core.source_router.SourceRouter
        self.dataset_collector = None  # core.dataset_collector.DatasetCollector

        # Métriques
        self._total_cycles = 0
        self._total_actions = 0
        self._total_verifications_passed = 0
        self._total_verifications_failed = 0
        self._last_cycle_ms = 0

    # ── Point d'entrée principal ─────────────────────────────────────────────

    async def process(self, prompt: str, session_id: str = "",
                      source: str = "chat") -> Dict[str, Any]:
        """
        Point d'entrée principal. Tout passe par ici.

        Returns:
            {
                "response": str,
                "action_taken": str,
                "verified": bool,
                "decision_reason": str,
                "task_id": Optional[str],
                "duration_ms": int,
            }
        """
        t0 = time.monotonic()
        self._total_cycles += 1

        result = {
            "response": "",
            "action_taken": "none",
            "verified": False,
            "decision_reason": "",
            "task_id": None,
            "duration_ms": 0,
            "source": source,
        }

        try:
            # 1. OBSERVER
            context = await self._step_observe(prompt, session_id)

            # 1b. MODEL SELECTION (si router disponible)
            model_decision = None
            if self.model_router is not None:
                try:
                    model_decision = self.model_router.route("general")
                    result["model_selected"] = model_decision.model_id
                    if self.mission.has_objective:
                        self.mission.state.model_selection = model_decision.model_id
                except Exception:
                    pass

            # 1c. SOURCE SELECTION (si router disponible et objectif actif)
            if self.source_router is not None and self.mission.has_objective:
                try:
                    topic = (self.mission.state.active_objective or "")[:100]
                    source_results = self.source_router.find_sources_for_mission(topic, max_results=5)
                    self.mission.state.source_selection = [s.url for s in source_results]
                    result["sources_selected"] = len(source_results)
                except Exception:
                    pass

            # 2. COMPRENDRE
            intent = await self._step_understand(prompt, context)

            # 3. CHOISIR
            action = await self._step_choose(prompt, context, intent)

            if action is None:
                # Pas d'action — réponse simple
                result["response"] = intent.get("response", "")
                result["action_taken"] = "respond_only"
                result["decision_reason"] = intent.get("reason", "réponse directe")
                return result

            result["decision_reason"] = f"{action.type.value}: {action.description[:80]}"

            # 4. Vérifier politique
            can_exec, policy_reason = self.policy.can_execute(
                action.type.value if isinstance(action.type, ActionType) else str(action.type)
            )
            if not can_exec:
                result["response"] = f"Action bloquée: {policy_reason}"
                result["action_taken"] = "blocked"
                return result

            # 5. Approbation si nécessaire
            if action.requires_approval or self.policy.needs_approval(action.type.value):
                if self._approval:
                    approved = await self._approval(action.description)
                    if not approved:
                        result["response"] = f"Action refusée: {action.description}"
                        result["action_taken"] = "refused"
                        return result

            # 6. AGIR
            action_result = await self._step_act(action)
            self._total_actions += 1

            # 7. VÉRIFIER
            verification = await self._step_verify(action, action_result)
            result["verified"] = verification.get("passed", False)

            if verification.get("passed"):
                self._total_verifications_passed += 1
            else:
                self._total_verifications_failed += 1

            # 8. MÉMORISER
            await self._step_memorize(prompt, action_result, context, verification)

            # 9. AMÉLIORER
            if not verification.get("passed") and action_result.error:
                pattern = self.errors.record(
                    error_type=action.type.value,
                    message=action_result.error,
                    source=source,
                    context=prompt[:200],
                )
                await self._step_improve(action_result, pattern)

            result["response"] = action_result.output
            result["action_taken"] = action.type.value

            # 10. DATASET — log si mission validée
            if self.dataset_collector is not None and verification.get("passed"):
                try:
                    model_used = model_decision.model_id if model_decision else "unknown"
                    sources_used = list(self.mission.state.source_selection) if self.mission.has_objective else []
                    self.dataset_collector.log_mission(
                        mission_id=result.get("task_id", ""),
                        goal=prompt[:500], result=action_result.output[:500],
                        model=model_used, sources=sources_used,
                    )
                    self.dataset_collector.log_model_routing(
                        task_type=action.type.value, selected_model=model_used,
                        reason=model_decision.reason if model_decision else "",
                        latency_ms=result.get("duration_ms", 0),
                        success=verification.get("passed", False),
                    )
                except Exception:
                    pass

            # 11. MAJ SCORES modèle/source après mission
            if self.model_router is not None and model_decision:
                try:
                    if verification.get("passed"):
                        self.model_router._record_success(model_decision.model_id)
                    else:
                        self.model_router._record_failure(model_decision.model_id)
                except Exception:
                    pass

        except Exception as e:
            _log.error("core_loop error: %s", e, exc_info=True)
            self.errors.record("core_loop", str(e), source="core_loop", context=prompt[:200])
            result["response"] = f"Erreur interne: {e}"
            result["action_taken"] = "error"

        finally:
            elapsed = int((time.monotonic() - t0) * 1000)
            result["duration_ms"] = elapsed
            self._last_cycle_ms = elapsed

        return result

    # ── Étapes de la boucle ──────────────────────────────────────────────────

    async def _step_observe(self, prompt: str, session_id: str) -> Dict[str, Any]:
        """1. OBSERVER — collecter tout le contexte."""
        context = {
            "prompt": prompt,
            "session_id": session_id,
            "mission": self.mission.state.model_dump(mode="json"),
            "active_tasks": [t.model_dump(mode="json") for t in self.lifecycle.list_active()],
            "active_errors": [p.model_dump(mode="json") for p in self.errors.get_active_patterns()],
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        if self._observe:
            try:
                extra = await asyncio.wait_for(self._observe(prompt), timeout=3.0)
                if isinstance(extra, dict):
                    context.update(extra)
            except Exception as e:
                _log.warning("observe step failed: %s", e)
        return context

    async def _step_understand(self, prompt: str, context: Dict) -> Dict[str, Any]:
        """2. COMPRENDRE — classifier l'intention."""
        intent = {"type": "chat", "response": "", "reason": ""}
        if self._understand:
            try:
                intent = await asyncio.wait_for(
                    self._understand(prompt, context), timeout=5.0
                )
                if not isinstance(intent, dict):
                    intent = {"type": "chat", "response": str(intent), "reason": ""}
            except Exception as e:
                _log.warning("understand step failed: %s", e)
        return intent

    async def _step_choose(self, prompt: str, context: Dict,
                           intent: Dict) -> Optional[ActionRequest]:
        """3. CHOISIR — décider de l'action."""
        if self._decide:
            try:
                action = await asyncio.wait_for(
                    self._decide(prompt, context, intent), timeout=5.0
                )
                return action
            except Exception as e:
                _log.warning("decide step failed: %s", e)
        return None

    async def _step_act(self, action: ActionRequest) -> ActionResult:
        """4. AGIR — exécuter l'action."""
        t0 = time.monotonic()
        try:
            if self._execute:
                result = await asyncio.wait_for(
                    self._execute(action), timeout=action.timeout_sec
                )
                result.duration_ms = int((time.monotonic() - t0) * 1000)
                return result
            return ActionResult(success=False, error="pas de execute_fn configuré")
        except asyncio.TimeoutError:
            return ActionResult(
                success=False,
                error=f"timeout ({action.timeout_sec}s)",
                duration_ms=int((time.monotonic() - t0) * 1000),
            )
        except Exception as e:
            return ActionResult(
                success=False,
                error=str(e),
                duration_ms=int((time.monotonic() - t0) * 1000),
            )

    async def _step_verify(self, action: ActionRequest,
                           result: ActionResult) -> Dict[str, Any]:
        """5. VÉRIFIER — vérification obligatoire."""
        try:
            return await asyncio.wait_for(
                self.verifier.verify(action.type, result, action.verification),
                timeout=15.0,
            )
        except Exception as e:
            _log.warning("verify step failed: %s", e)
            return {"passed": result.success, "detail": f"vérification échouée: {e}", "checks": []}

    async def _step_memorize(self, prompt: str, result: ActionResult,
                             context: Dict, verification: Dict):
        """6. MÉMORISER — stocker résultat."""
        if self._memorize:
            try:
                await asyncio.wait_for(
                    self._memorize(prompt, result, context),
                    timeout=5.0,
                )
            except Exception as e:
                _log.warning("memorize step failed: %s", e)

    async def _step_improve(self, result: ActionResult,
                            pattern: Optional[Any]):
        """7. AMÉLIORER — apprendre de l'erreur."""
        if self._improve and pattern:
            try:
                await asyncio.wait_for(
                    self._improve(result, pattern),
                    timeout=5.0,
                )
            except Exception as e:
                _log.warning("improve step failed: %s", e)

    # ── Gestion de tâches via la boucle ──────────────────────────────────────

    async def run_task(self, goal: str, plan: Optional[List[str]] = None,
                       session_id: str = "") -> ManagedTask:
        """Exécute une tâche complète à travers le lifecycle."""
        # Créer
        task = self.lifecycle.create(goal)
        self.mission.set_objective(goal, plan)

        try:
            # Planifier
            if plan:
                self.lifecycle.plan(task.id, plan)
            else:
                # Demander un plan au LLM
                plan_result = await self.process(
                    f"Crée un plan en étapes pour: {goal}",
                    session_id=session_id,
                    source="task_planner",
                )
                steps = self._extract_steps(plan_result.get("response", ""))
                if steps:
                    self.lifecycle.plan(task.id, steps)
                else:
                    self.lifecycle.plan(task.id, [goal])

            # Exécuter chaque étape
            self.lifecycle.start(task.id)
            task = self.lifecycle.get(task.id)

            for i, step in enumerate(task.plan):
                self.mission.update_state(
                    "running",
                    next_useful_action=step,
                    confidence=i / max(len(task.plan), 1),
                )

                step_result = await self.process(
                    step, session_id=session_id, source="task_step"
                )
                self.lifecycle.add_step_result(task.id, step_result.get("response", "")[:500])

                if not step_result.get("verified", True):
                    _log.warning("Étape %d échouée: %s", i + 1, step[:60])

            # Vérifier
            self.lifecycle.begin_verification(task.id)
            all_ok = all(
                r.get("passed", True)
                for r in (self.lifecycle.get(task.id).verification_results or [{}])
            )

            if all_ok:
                self.lifecycle.complete(task.id, evidence="toutes les étapes passées")
                self.mission.complete()
            else:
                self.lifecycle.fail(task.id, "vérifications échouées")
                self.mission.fail("vérifications échouées")

        except Exception as e:
            self.lifecycle.fail(task.id, str(e))
            self.mission.fail(str(e))
            _log.error("run_task failed: %s", e)

        # Apprendre
        task = self.lifecycle.get(task.id)
        lessons = []
        if task.status == TaskStatus.failed:
            lessons.append(f"Échec sur: {goal[:80]} — {task.error}")
        else:
            lessons.append(f"Réussi: {goal[:80]}")
        try:
            self.lifecycle.learn(task.id, lessons)
        except ValueError:
            pass  # transition invalide ignorée

        return task

    # ── Métriques ────────────────────────────────────────────────────────────

    def metrics(self) -> Dict[str, Any]:
        return {
            "total_cycles": self._total_cycles,
            "total_actions": self._total_actions,
            "verifications_passed": self._total_verifications_passed,
            "verifications_failed": self._total_verifications_failed,
            "last_cycle_ms": self._last_cycle_ms,
            "mission_state": self.mission.status_line,
            "active_tasks": len(self.lifecycle.list_active()),
            "error_patterns": len(self.errors.get_active_patterns()),
        }

    # ── Utilitaires ──────────────────────────────────────────────────────────

    @staticmethod
    def _extract_steps(plan_text: str) -> List[str]:
        """Extrait les étapes numérotées d'un texte de plan."""
        import re
        steps = []
        for line in plan_text.split("\n"):
            line = line.strip()
            m = re.match(r'^(\d+)[.)]\s*(.+)', line)
            if m:
                steps.append(m.group(2).strip())
        return steps
