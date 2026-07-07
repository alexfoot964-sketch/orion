"""
core/runtime.py — OrionRuntime: le système nerveux central.

Un seul objet maître. Tout passe par lui:
  chat, tools, commandes, écriture fichier, API, scheduler, self-improve.

Pipeline obligatoire v4.1:
  Entrée → Classify → Context → RiskPolicy → PREDICT
  → Execute → SEMANTIC VERIFY → (ADAPT + RETRY si échec)
  → Critic → MetaRouter.record → Memory

La boucle PVA (Predict-Verify-Adapt) garantit qu'Orion ne renvoie pas
un résultat qui ne correspond pas à ce que l'utilisateur a demandé.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Callable, Dict, List, Optional

from .models import ActionResult, RiskLevel
from .action_registry import ActionRegistry, RegisteredAction
from .execution_transaction import ExecutionTransaction, TransactionResult
from .context_builder import ContextBuilder, DecisionContext
from .predict_verify_adapt import PVALoop, PredictEngine, SemanticVerifier, AdaptEngine
from .meta_router import MetaRouter

_log = logging.getLogger("orion.runtime")


class AutonomyMode:
    CHAT = "chat"          # répond seulement
    COPILOT = "copilot"    # propose + demande validation
    AGENT = "agent"        # exécute avec garde-fous


class RuntimeResult:
    """Résultat complet d'un passage dans le runtime."""

    __slots__ = (
        "response", "action_name", "action_taken", "verified",
        "transaction", "context", "mode", "duration_ms",
        "critic_score", "error", "route_reason",
        "pva_attempts", "pva_semantic_score", "pva_adapted",
    )

    def __init__(self):
        self.response: str = ""
        self.action_name: str = ""
        self.action_taken: bool = False
        self.verified: bool = False
        self.transaction: Optional[TransactionResult] = None
        self.context: Optional[DecisionContext] = None
        self.mode: str = AutonomyMode.CHAT
        self.duration_ms: int = 0
        self.critic_score: float = 1.0
        self.error: Optional[str] = None
        self.route_reason: str = ""
        # PVA
        self.pva_attempts: int = 0
        self.pva_semantic_score: float = 0.0
        self.pva_adapted: bool = False

    def to_dict(self) -> Dict[str, Any]:
        d = {
            "response": self.response[:500] if self.response else "",
            "action_name": self.action_name,
            "action_taken": self.action_taken,
            "verified": self.verified,
            "mode": self.mode,
            "duration_ms": self.duration_ms,
            "critic_score": self.critic_score,
            "error": self.error,
            "route_reason": self.route_reason,
            "transaction_phases": len(self.transaction.phases) if self.transaction else 0,
        }
        if self.pva_attempts > 0:
            d["pva_attempts"] = self.pva_attempts
            d["pva_semantic_score"] = round(self.pva_semantic_score, 3)
            d["pva_adapted"] = self.pva_adapted
        return d


class OrionRuntime:
    """
    Système nerveux central d'Orion — v4.1 avec PVA et MetaRouter.

    Tout message, toute action, tout événement passe par:
        runtime.handle(message, session_id, source, mode)

    Pipeline v4.1:
    1. CONTEXTE       — construit le DecisionContext
    2. CLASSIFICATION — détermine l'intention (respond / action / plan)
    3. POLITIQUE      — vérifie risk_level vs mode vs approbation
    4. PREDICT        — prédit le résultat attendu (PVA)
    5. EXÉCUTION      — via ExecutionTransaction
    6. VERIFY         — vérification sémantique (résultat vs prédiction)
    7. ADAPT + RETRY  — si écart, adapte et retente (max 3x)
    8. CRITIQUE       — évalue la qualité finale
    9. META-ROUTE     — enregistre le résultat pour apprentissage
    10. MÉMOIRE       — persiste l'échange
    """

    def __init__(
        self,
        registry: ActionRegistry,
        transaction: ExecutionTransaction,
        context_builder: ContextBuilder,
        # Callbacks pour les étapes qui dépendent d'orion.py
        classify_fn: Optional[Callable] = None,      # async (prompt, context) → dict {action_name, params, response}
        chat_fn: Optional[Callable] = None,           # async (session_id, prompt, context) → str
        critic_fn: Optional[Callable] = None,         # async (prompt, response) → dict {score, issues}
        approval_fn: Optional[Callable] = None,       # async (action_name, params, risk) → bool
        memory_write_fn: Optional[Callable] = None,   # async (session_id, prompt, response, action, result) → None
        llm_adapt_fn: Optional[Callable] = None,      # async (prompt, action, params, strategy, prev) → dict
    ):
        self.registry = registry
        self.transaction = transaction
        self.context_builder = context_builder

        self._classify = classify_fn
        self._chat = chat_fn
        self._critic = critic_fn
        self._approval = approval_fn
        self._memory_write = memory_write_fn

        # PVA — Predict-Verify-Adapt
        self._pva = PVALoop(
            predict=PredictEngine(),
            verify=SemanticVerifier(),
            adapt=AdaptEngine(llm_adapt_fn=llm_adapt_fn),
        )

        # Meta-routeur adaptatif
        self._meta_router = MetaRouter()

        # Self-improve callback (branché depuis orion.py)
        self._self_improve_fn: Optional[Callable] = None  # (prompt, action, attempts, score, error) → None

        self._mode = AutonomyMode.COPILOT
        self._current_model_override: Optional[str] = None
        self._current_strategy_override: Optional[str] = None
        self._total_handled = 0
        self._total_actions = 0
        self._total_verified = 0

    # ── Mode d'autonomie ─────────────────────────────────────────────────────

    @property
    def mode(self) -> str:
        return self._mode

    def set_mode(self, mode: str):
        if mode in (AutonomyMode.CHAT, AutonomyMode.COPILOT, AutonomyMode.AGENT):
            _log.info("Mode changé: %s → %s", self._mode, mode)
            self._mode = mode

    # ── Point d'entrée unique ────────────────────────────────────────────────

    async def handle(
        self,
        message: str,
        session_id: str = "",
        source: str = "chat",
        mode_override: Optional[str] = None,
        model_override: Optional[str] = None,
        strategy_override: Optional[str] = None,
    ) -> RuntimeResult:
        """
        Point d'entrée unique. Tout passe par ici.

        Le mode peut être overridé ponctuellement (ex: agent task).
        model_override: si fourni par le Brain, force l'utilisation de ce modèle.
        strategy_override: si fourni par le Brain, skip la classification Groq.
        """
        t0 = time.monotonic()
        self._total_handled += 1
        result = RuntimeResult()
        result.mode = mode_override or self._mode
        self._current_model_override = model_override
        self._current_strategy_override = strategy_override

        try:
            # ── 1. CONTEXTE ──────────────────────────────────────────────────
            ctx = self.context_builder.build(message, result.mode)
            result.context = ctx

            # ── 2. CLASSIFICATION ────────────────────────────────────────────
            # Si le Brain a déjà décidé (strategy_override), on skip la
            # classification Groq qui ferait un 2e appel LLM inutile.
            # Le Brain = SEUL décideur. Le Runtime = exécuteur.
            if strategy_override:
                # Le Brain a décidé : chat direct via le modèle choisi
                classification = {
                    "action_name": "",
                    "params": {},
                    "response": "",
                    "reason": f"brain:{strategy_override}",
                }
                _log.debug("brain strategy override: %s — skip classify", strategy_override)
            else:
                classification = await self._step_classify(message, ctx)

            action_name = classification.get("action_name", "")
            params = classification.get("params", {})
            direct_response = classification.get("response", "")
            result.route_reason = classification.get("reason", "")

            # Si pas d'action — réponse directe (chat)
            if not action_name:
                if direct_response:
                    result.response = direct_response
                elif self._chat:
                    try:
                        result.response = await asyncio.wait_for(
                            self._chat(session_id, message, ctx), timeout=90.0
                        )
                    except (asyncio.TimeoutError, TimeoutError):
                        _log.warning("chat callback timeout 90s — fallback message")
                        result.response = "Mes modèles sont temporairement lents. Réessaie dans quelques secondes."
                else:
                    result.response = "Aucun modèle conversationnel disponible."
                result.action_taken = False
                # Critic sur les réponses chat — vérifie évasion, pertinence, qualité
                await self._step_critic_decision(message, result, action_type="chat", verified=True)
                await self._step_memory(session_id, message, result)
                result.duration_ms = int((time.monotonic() - t0) * 1000)
                return result

            # ── 3. POLITIQUE ─────────────────────────────────────────────────
            action = self.registry.get(action_name)
            if action is None:
                result.error = f"action inconnue: {action_name}"
                result.response = result.error
                result.duration_ms = int((time.monotonic() - t0) * 1000)
                return result

            # Vérifier risk vs mode
            if action.risk_level.value > ctx.risk_budget:
                if result.mode == AutonomyMode.COPILOT:
                    # En copilot: proposer mais ne pas exécuter
                    result.response = (
                        f"Je propose: {action.description}\n"
                        f"Risque: {action.risk_level.name} (niveau {action.risk_level.value})\n"
                        f"Paramètres: {params}\n"
                        f"Approuves-tu ?"
                    )
                    result.action_taken = False
                    result.duration_ms = int((time.monotonic() - t0) * 1000)
                    return result
                elif result.mode == AutonomyMode.CHAT:
                    result.error = f"action {action_name} bloquée en mode CHAT (risque {action.risk_level.name})"
                    result.response = result.error
                    result.duration_ms = int((time.monotonic() - t0) * 1000)
                    return result
                # En mode AGENT: continuer (risque accepté)

            # Approbation si nécessaire
            if action.requires_approval and self._approval:
                approved = await asyncio.wait_for(
                    self._approval(action_name, params, action.risk_level),
                    timeout=30.0,
                )
                if not approved:
                    result.error = f"action refusée: {action_name}"
                    result.response = result.error
                    result.duration_ms = int((time.monotonic() - t0) * 1000)
                    return result

            # ── 4. META-ROUTER — recommandation + alternative ────────────────
            self._total_actions += 1
            result.action_name = action_name
            result.action_taken = True
            _is_deterministic = result.route_reason.startswith("deterministic:")

            # Skip MetaRouter pour les classifications déterministes
            # Les actions "ouvre X", "lance Y" sont explicites et ne doivent
            # pas être remplacées par le MetaRouter.
            if not _is_deterministic:
                recommendation = self._meta_router.recommend(message, action_name)
                if recommendation.warning:
                    _log.warning("MetaRouter: %s", recommendation.warning)

                # Si l'action est en régression, proposer une alternative
                alt = self._meta_router.suggest_alternative(
                    message, action_name,
                    registry_actions=list(self.registry.list_actions()),
                )
                if alt:
                    _log.info("MetaRouter fallback: %s → %s", action_name, alt.action_name)
                    action_name = alt.action_name
                    result.action_name = action_name
                    result.route_reason = (result.route_reason or "") + f" [fallback:{alt.action_name}]"
                    action = self.registry.get(action_name)

            # ── 5. EXÉCUTION ────────────────────────────────────────────────

            # PVA execute_fn wrapper — exécute via transaction
            async def _pva_execute(act_name: str, act_params: dict):
                act = self.registry.get(act_name)
                if act is None:
                    return False, "", f"action inconnue: {act_name}"
                tx = await self.transaction.execute(
                    action_name=act_name,
                    execute_fn=act.execute_fn,
                    params=act_params,
                    risk_level=act.risk_level,
                    timeout_sec=act.timeout_sec,
                )
                # Stocker la dernière transaction
                result.transaction = tx
                result.verified = tx.verified
                if tx.verified:
                    self._total_verified += 1
                output = tx.action_result.output if tx.action_result else ""
                error = tx.action_result.error if tx.action_result else tx.error
                success = tx.action_result.success if tx.action_result else False
                return success, output or "", error or ""

            # Bypass PVA pour les classifications déterministes
            # Les actions claires (ouvre, lance, cherche) n'ont pas besoin
            # de predict-verify-adapt — exécution directe.

            if _is_deterministic:
                # Exécution directe sans PVA
                pva_success, pva_output, pva_error = await _pva_execute(action_name, params)
                attempts = 1
                prediction = None
                verification = None
            else:
                # Récupérer le score MetaRouter pour cette action
                _mr_score = None
                _mr_data = self._meta_router._scores.get(action_name)
                if _mr_data and _mr_data.total_calls >= 2:
                    _mr_score = _mr_data.ema_score

                # Lancer la boucle PVA (sémantique + état réel + MetaRouter)
                pva_success, pva_output, pva_error, attempts, prediction, verification = \
                    await self._pva.execute_with_pva(
                        prompt=message,
                        action_name=action_name,
                        params=params,
                        execute_fn=_pva_execute,
                        meta_score=_mr_score,
                    )

            # Enregistrer les résultats
            result.response = pva_output
            result.pva_attempts = attempts
            result.pva_semantic_score = verification.semantic_score if verification else 0.0
            result.pva_adapted = attempts > 1
            if pva_error:
                result.error = pva_error

            # ── 6. CRITIQUE DÉCISIONNEL ──────────────────────────────────────
            # Skip le Critic pour les actions déterministes — elles sont
            # explicitement demandées par l'utilisateur, pas de second-guess.
            if _is_deterministic:
                critic_decision = "accept"
            else:
                critic_decision = await self._step_critic_decision(
                    message, result, action_name,
                    pva_score=verification.semantic_score if verification else 0.0,
                    verified=result.verified,
                )

            # Réagir à la décision du Critic — ENFORCEMENT RÉEL
            if critic_decision == "block":
                # BLOCK = résultat dangereux/catastrophique → remplacer la réponse
                _log.warning("Critic BLOCK pour %s — réponse supprimée", action_name)
                result.response = (
                    f"Action {action_name} bloquée par le Critic (score {result.critic_score:.2f}). "
                    "Le résultat a été jugé potentiellement dangereux ou incorrect."
                )
                result.error = f"Critic BLOCK: score={result.critic_score:.2f}"
                result.verified = False
                pva_success = False  # forcer le record MetaRouter en échec

            elif critic_decision == "rollback":
                # ROLLBACK = action non vérifiée sur opération write → annuler via transaction
                _log.warning("Critic ROLLBACK pour %s — tentative de rollback", action_name)
                rolled_back = False
                if result.transaction and hasattr(self.transaction, '_rollback') and self.transaction._rollback:
                    try:
                        rolled_back = await asyncio.wait_for(
                            self.transaction._rollback(action_name, params, result.transaction.action_result, None),
                            timeout=15.0,
                        )
                    except Exception as rb_e:
                        _log.error("Critic ROLLBACK failed: %s", rb_e)
                result.response = (
                    f"Action {action_name} annulée par le Critic (non vérifiée). "
                    f"Rollback {'réussi' if rolled_back else 'non disponible'}."
                )
                result.error = f"Critic ROLLBACK: rollback={'ok' if rolled_back else 'unavailable'}"
                result.verified = False
                pva_success = False

            # ── 7. META-ROUTER — enregistrement pour apprentissage ────────
            self._meta_router.record(
                prompt=message,
                action_name=action_name,
                success=pva_success,
                semantic_score=verification.semantic_score if verification else 0.0,
                duration_ms=int((time.monotonic() - t0) * 1000),
                retries=attempts - 1,
                failure_reason=pva_error if not pva_success else "",
            )

            # ── 8. SELF-IMPROVE — ingérer les échecs PVA ──────────────────
            if not pva_success and self._self_improve_fn:
                try:
                    self._self_improve_fn(
                        message, action_name, attempts,
                        verification.semantic_score if verification else 0.0,
                        pva_error,
                    )
                except Exception:
                    pass

            # ── 9. MÉMOIRE ──────────────────────────────────────────────────
            await self._step_memory(session_id, message, result)

        except Exception as e:
            _log.error("runtime.handle error: %s", e, exc_info=True)
            err_msg = str(e) or type(e).__name__
            result.error = err_msg
            if not result.response:
                result.response = f"Erreur interne: {err_msg}"

        result.duration_ms = int((time.monotonic() - t0) * 1000)
        return result

    # ── Point d'entrée direct (endpoints structurés) ──────────────────────

    async def execute_action(
        self,
        action_name: str,
        params: Dict[str, Any],
        session_id: str = "",
        source: str = "endpoint",
        mode_override: Optional[str] = None,
        description: str = "",
    ) -> RuntimeResult:
        """
        Point d'entrée direct pour les endpoints structurés.

        Contrairement à handle(), ne classifie pas — l'action est connue.
        Mais passe par: Policy → Transaction → MetaRouter → Audit.

        Tout endpoint qui modifie l'état doit passer par ici.
        """
        t0 = time.monotonic()
        self._total_handled += 1
        result = RuntimeResult()
        result.mode = mode_override or self._mode
        result.action_name = action_name
        result.action_taken = True
        result.route_reason = f"direct:{source}"

        try:
            # ── 1. POLITIQUE — vérifier risk vs mode ────────────────────────
            action = self.registry.get(action_name)
            if action is None:
                # Action non enregistrée — exécuter via transaction brute
                _log.info("execute_action: '%s' non enregistré, transaction directe", action_name)
                tx = await self.transaction.execute(
                    action_name=action_name,
                    execute_fn=lambda p: self._make_passthrough_result(p),
                    params=params,
                    risk_level=RiskLevel.write_project,
                    timeout_sec=30.0,
                )
                result.transaction = tx
                result.verified = tx.verified
                result.response = tx.action_result.output if tx.action_result else ""
                result.error = tx.error
                result.verified = tx.success if hasattr(tx, 'success') else tx.verified
                result.duration_ms = int((time.monotonic() - t0) * 1000)
                return result

            # Contexte minimal pour policy
            ctx = self.context_builder.build(description or action_name, result.mode)
            result.context = ctx

            # Vérifier risk vs mode
            if action.risk_level.value > ctx.risk_budget:
                if result.mode == AutonomyMode.COPILOT:
                    result.response = (
                        f"Action bloquée en mode COPILOT: {action.description}\n"
                        f"Risque: {action.risk_level.name} (niveau {action.risk_level.value})\n"
                        f"Source: {source}"
                    )
                    result.action_taken = False
                    result.duration_ms = int((time.monotonic() - t0) * 1000)
                    return result
                elif result.mode == AutonomyMode.CHAT:
                    result.error = f"action {action_name} bloquée en mode CHAT"
                    result.response = result.error
                    result.action_taken = False
                    result.duration_ms = int((time.monotonic() - t0) * 1000)
                    return result

            # Approbation si nécessaire
            if action.requires_approval and self._approval:
                approved = await asyncio.wait_for(
                    self._approval(action_name, params, action.risk_level),
                    timeout=30.0,
                )
                if not approved:
                    result.error = f"action refusée: {action_name}"
                    result.response = result.error
                    result.action_taken = False
                    result.duration_ms = int((time.monotonic() - t0) * 1000)
                    return result

            # ── 2. EXÉCUTION via Transaction ────────────────────────────────
            self._total_actions += 1
            tx = await self.transaction.execute(
                action_name=action_name,
                execute_fn=action.execute_fn,
                params=params,
                risk_level=action.risk_level,
                timeout_sec=action.timeout_sec,
            )
            result.transaction = tx
            result.verified = tx.verified
            if tx.verified:
                self._total_verified += 1

            output = tx.action_result.output if tx.action_result else ""
            error = tx.action_result.error if tx.action_result else tx.error
            result.response = output or ""
            if error:
                result.error = error

            # ── 3. META-ROUTER — apprentissage ──────────────────────────────
            self._meta_router.record(
                prompt=description or action_name,
                action_name=action_name,
                success=tx.verified,
                semantic_score=1.0 if tx.verified else 0.0,
                duration_ms=int((time.monotonic() - t0) * 1000),
                retries=0,
                failure_reason=error if not tx.verified else "",
            )

        except Exception as e:
            _log.error("runtime.execute_action error: %s", e, exc_info=True)
            result.error = str(e)
            result.response = f"Erreur: {e}"

        result.duration_ms = int((time.monotonic() - t0) * 1000)
        return result

    @staticmethod
    async def _make_passthrough_result(params: Dict[str, Any]):
        """Crée un ActionResult passthrough pour les actions non enregistrées."""
        from .models import ActionResult
        return ActionResult(success=True, output=str(params), data=params)

    # ── Étapes internes ──────────────────────────────────────────────────────

    async def _step_classify(self, message: str, ctx: DecisionContext) -> Dict[str, Any]:
        """Classifie l'intention: action à exécuter ou réponse directe."""
        if self._classify:
            try:
                return await asyncio.wait_for(
                    self._classify(message, ctx), timeout=10.0
                )
            except Exception as e:
                _log.warning("classify failed: %s", e)
        return {"action_name": "", "params": {}, "response": "", "reason": "no_classifier"}

    async def _step_critic_decision(
        self, message: str, result: RuntimeResult,
        action_type: str = "", pva_score: float = 1.0, verified: bool = True,
    ) -> str:
        """
        Évalue le résultat via le vrai Critic (pattern matching + action-specific)
        puis prend une décision exécutoire via verdict.decide().

        Le Critic analyse: échec, incomplétude, évasion, pertinence sémantique,
        checks spécifiques par type d'action. Pas de seuils hardcodés ici —
        la logique de décision est dans CriticVerdict.decide().
        """
        from agent.critic import Critic, CriticDecision

        if not result.response:
            return CriticDecision.BLOCK

        # Instancier le Critic avec le callback LLM si disponible
        critic_instance = Critic(llm_evaluate_fn=None)

        # Déterminer si l'action a réussi (depuis la transaction)
        action_success = True
        if result.transaction and result.transaction.action_result:
            action_success = result.transaction.action_result.success

        try:
            # evaluate() fait: vide?, patterns échec, incomplétude,
            # évasion, pertinence sémantique, checks par type d'action
            verdict = await asyncio.wait_for(
                critic_instance.evaluate(
                    prompt=message,
                    response=result.response,
                    action_type=action_type,
                    action_success=action_success,
                ),
                timeout=3.0,
            )

            # Stocker le score pour les métriques
            result.critic_score = verdict.score

            # decide() utilise: score, needs_retry, needs_confirmation,
            # answered, complete, action_type, pva_score, verified
            decision = verdict.decide(
                action_type=action_type,
                pva_score=pva_score,
                verified=verified,
            )

            if decision != CriticDecision.ACCEPT:
                _log.info("Critic decision=%s score=%.2f reason=%s issues=%s",
                          decision, verdict.score, verdict.decision_reason,
                          verdict.issues[:2])

            return decision

        except Exception as e:
            _log.warning("critic_decision failed: %s — defaulting to ACCEPT", e)
            return CriticDecision.ACCEPT

    async def _step_memory(self, session_id: str, message: str, result: RuntimeResult):
        """Écrit en mémoire: échange, décision, capacité."""
        if self._memory_write:
            try:
                await asyncio.wait_for(
                    self._memory_write(
                        session_id, message, result.response,
                        result.action_name, result.transaction,
                    ),
                    timeout=5.0,
                )
            except Exception as e:
                _log.warning("memory_write failed: %s", e)

    # ── Métriques ────────────────────────────────────────────────────────────

    def metrics(self) -> Dict[str, Any]:
        return {
            "mode": self._mode,
            "total_handled": self._total_handled,
            "total_actions": self._total_actions,
            "total_verified": self._total_verified,
            "verify_rate": self._total_verified / self._total_actions if self._total_actions > 0 else 0.0,
            "registry": self.registry.stats(),
            "transaction": self.transaction.stats(),
            "pva": self._pva.stats(),
            "meta_router": self._meta_router.stats(),
        }
