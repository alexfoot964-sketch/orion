"""
agent/recovery.py — Recovery Manager.

Si une action échoue:
1. diagnostic
2. fallback
3. retry limité
4. message clair
5. apprentissage
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable, Dict, List, Optional

from core.models import ActionRequest, ActionResult, ActionType, ErrorPattern

_log = logging.getLogger("orion.recovery")


class RecoveryStrategy:
    """Stratégie de récupération pour un type d'échec."""

    def __init__(
        self,
        name: str,
        condition: Callable[[ActionResult], bool],
        action: Callable,  # async (original_action, result) → ActionResult
        description: str = "",
    ):
        self.name = name
        self.condition = condition
        self.action = action
        self.description = description
        self.attempts: int = 0
        self.successes: int = 0


class RecoveryManager:
    """Gère la récupération après échec."""

    def __init__(
        self,
        max_retries: int = 2,
        execute_fn: Optional[Callable] = None,
        on_recovery: Optional[Callable] = None,
    ):
        self._max_retries = max_retries
        self._execute = execute_fn
        self._on_recovery = on_recovery
        self._strategies: List[RecoveryStrategy] = []
        self._register_defaults()

    # ── Enregistrement ───────────────────────────────────────────────────────

    def register_strategy(self, strategy: RecoveryStrategy):
        self._strategies.append(strategy)

    # ── Récupération ─────────────────────────────────────────────────────────

    async def recover(self, action: ActionRequest, result: ActionResult,
                      context: Optional[Dict] = None) -> Dict[str, Any]:
        """
        Tente de récupérer d'un échec.

        Returns:
            {
                "recovered": bool,
                "strategy": str,
                "result": ActionResult,
                "diagnosis": str,
                "attempts": int,
            }
        """
        # 1. Diagnostic
        diagnosis = self._diagnose(action, result)
        _log.info("Recovery diagnostic: %s", diagnosis)

        # 2. Chercher une stratégie applicable
        for strategy in self._strategies:
            try:
                if strategy.condition(result):
                    _log.info("Tentative recovery: %s", strategy.name)
                    strategy.attempts += 1

                    if asyncio.iscoroutinefunction(strategy.action):
                        new_result = await asyncio.wait_for(
                            strategy.action(action, result),
                            timeout=action.timeout_sec,
                        )
                    else:
                        new_result = strategy.action(action, result)

                    if isinstance(new_result, ActionResult) and new_result.success:
                        strategy.successes += 1
                        _log.info("Recovery réussie: %s", strategy.name)
                        if self._on_recovery:
                            try:
                                await self._on_recovery(strategy.name, action, new_result)
                            except Exception:
                                pass
                        return {
                            "recovered": True,
                            "strategy": strategy.name,
                            "result": new_result,
                            "diagnosis": diagnosis,
                            "attempts": 1,
                        }
            except Exception as e:
                _log.warning("Strategy %s failed: %s", strategy.name, e)

        # 3. Retry simple si autorisé
        retries = 0
        last_result = result
        while retries < self._max_retries and self._execute:
            retries += 1
            _log.info("Retry %d/%d pour %s", retries, self._max_retries, action.description[:50])
            try:
                last_result = await asyncio.wait_for(
                    self._execute(action),
                    timeout=action.timeout_sec,
                )
                if last_result.success:
                    return {
                        "recovered": True,
                        "strategy": "retry",
                        "result": last_result,
                        "diagnosis": diagnosis,
                        "attempts": retries,
                    }
            except Exception as e:
                _log.warning("Retry %d failed: %s", retries, e)

            # Back-off court entre retries
            await asyncio.sleep(min(1.0 * retries, 3.0))

        # 4. Échec final
        return {
            "recovered": False,
            "strategy": "none",
            "result": last_result,
            "diagnosis": diagnosis,
            "attempts": retries,
        }

    def format_error(self, action: ActionRequest, result: ActionResult,
                     recovery_result: Dict) -> str:
        """Formate un message d'erreur lisible."""
        lines = [
            f"Échec: {action.description}",
            f"Cause probable: {recovery_result.get('diagnosis', 'inconnue')}",
        ]
        if recovery_result.get("strategy") != "none":
            lines.append(f"Recovery tentée: {recovery_result['strategy']}")
        if recovery_result.get("attempts", 0) > 0:
            lines.append(f"Tentatives: {recovery_result['attempts']}")
        lines.append(f"Résultat: {'récupéré' if recovery_result.get('recovered') else 'échec définitif'}")
        if result.error:
            lines.append(f"Détail: {result.error[:200]}")
        return "\n".join(lines)

    # ── Diagnostic ───────────────────────────────────────────────────────────

    @staticmethod
    def _diagnose(action: ActionRequest, result: ActionResult) -> str:
        """Diagnostic rapide de la cause d'échec."""
        error = (result.error or "").lower()

        if "timeout" in error or "timed out" in error:
            return "Timeout — l'opération a pris trop de temps"
        if "permission" in error or "denied" in error or "forbidden" in error:
            return "Permission refusée — droits insuffisants"
        if "not found" in error or "no such" in error:
            return "Ressource introuvable — fichier/commande/URL manquant"
        if "connection" in error or "network" in error or "unreachable" in error:
            return "Erreur réseau — connexion impossible"
        if "memory" in error or "oom" in error:
            return "Mémoire insuffisante"
        if "syntax" in error or "parse" in error:
            return "Erreur de syntaxe dans le code ou la commande"
        if "rate limit" in error or "429" in error:
            return "Rate limit atteint — trop de requêtes"
        if "api" in error and ("key" in error or "auth" in error):
            return "Erreur d'authentification API"
        if result.error:
            return f"Erreur: {result.error[:100]}"
        return "Cause inconnue"

    # ── Stratégies par défaut ────────────────────────────────────────────────

    def _register_defaults(self):
        """Enregistre les stratégies de récupération par défaut."""

        # Timeout → réduire le scope et réessayer
        self.register_strategy(RecoveryStrategy(
            name="reduce_timeout",
            condition=lambda r: "timeout" in (r.error or "").lower(),
            action=self._strategy_extend_timeout,
            description="Augmenter le timeout et réessayer",
        ))

        # Rate limit → attendre et réessayer
        self.register_strategy(RecoveryStrategy(
            name="rate_limit_wait",
            condition=lambda r: "rate limit" in (r.error or "").lower() or "429" in (r.error or ""),
            action=self._strategy_wait_and_retry,
            description="Attendre 5s puis réessayer (rate limit)",
        ))

    async def _strategy_extend_timeout(self, action: ActionRequest,
                                       result: ActionResult) -> ActionResult:
        """Augmente le timeout et réessaye."""
        if self._execute:
            action.timeout_sec = min(action.timeout_sec * 2, 120.0)
            return await self._execute(action)
        return ActionResult(success=False, error="pas d'execute_fn")

    async def _strategy_wait_and_retry(self, action: ActionRequest,
                                       result: ActionResult) -> ActionResult:
        """Attend puis réessaye (rate limit)."""
        await asyncio.sleep(5.0)
        if self._execute:
            return await self._execute(action)
        return ActionResult(success=False, error="pas d'execute_fn")

    # ── Stats ────────────────────────────────────────────────────────────────

    def stats(self) -> Dict[str, Any]:
        return {
            "strategies": [
                {
                    "name": s.name,
                    "description": s.description,
                    "attempts": s.attempts,
                    "successes": s.successes,
                    "success_rate": s.successes / s.attempts if s.attempts > 0 else 0.0,
                }
                for s in self._strategies
            ],
            "max_retries": self._max_retries,
        }
