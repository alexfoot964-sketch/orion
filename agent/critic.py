"""
agent/critic.py — Module critique décisionnel.

Juge chaque résultat ET prend une décision:
- ACCEPT  — résultat bon, continuer
- RETRY   — retenter avec stratégie différente
- ASK_USER — besoin de clarification humaine
- BLOCK   — résultat dangereux ou faux, stopper
- ROLLBACK — annuler ce qui a été fait
- ESCALATE — nécessite validation ROOT

Le Critic ne se contente plus d'observer — il gouverne.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Callable, Dict, List, Optional

_log = logging.getLogger("orion.critic")


class CriticDecision:
    """Décisions possibles du Critic."""
    ACCEPT = "accept"
    RETRY = "retry"
    ASK_USER = "ask_user"
    BLOCK = "block"
    ROLLBACK = "rollback"
    ESCALATE = "escalate"


# ── Patterns d'échec ─────────────────────────────────────────────────────────

_FAILURE_PATTERNS = [
    re.compile(r'\b(error|erreur|failed|échoué|exception|traceback|crash)\b', re.I),
    re.compile(r'\b(not found|introuvable|manquant|missing|absent)\b', re.I),
    re.compile(r'\b(permission denied|accès refusé|unauthorized|forbidden)\b', re.I),
    re.compile(r'\b(timeout|timed out|délai dépassé)\b', re.I),
    re.compile(r'\b(cannot|impossible|unable|ne peut pas|incapable)\b', re.I),
]

_INCOMPLETE_PATTERNS = [
    re.compile(r'\b(TODO|FIXME|HACK|XXX|à faire|à compléter)\b', re.I),
    re.compile(r'\b(partial|partiel|incomplet|incomplete)\b', re.I),
    re.compile(r'\.\.\.$'),  # ends with ellipsis
]

_EVASION_PATTERNS = [
    re.compile(r'\b(je ne (peux|sais) pas|I (can\'t|cannot|don\'t know))\b', re.I),
    re.compile(r'\b(malheureusement|unfortunately|désolé|sorry)\b', re.I),
    re.compile(r'\b(en théorie|theoretically|normalement|should work)\b', re.I),
]


class CriticVerdict:
    """Verdict du critique — score + décision exécutoire."""

    def __init__(self):
        self.answered: bool = True       # répond à la question?
        self.succeeded: bool = True      # action réussie?
        self.complete: bool = True       # rien ne manque?
        self.needs_confirmation: bool = False  # faut-il confirmer?
        self.needs_retry: bool = False   # faut-il retenter?
        self.retry_hint: str = ""        # comment retenter
        self.issues: List[str] = []
        self.suggestions: List[str] = []
        self.confidence: float = 1.0     # 0.0 à 1.0
        self.score: float = 1.0          # note globale 0.0 à 1.0
        self.semantic_match: float = 1.0 # correspondance sémantique prompt ↔ réponse
        # Décision exécutoire
        self.decision: str = CriticDecision.ACCEPT
        self.decision_reason: str = ""

    def is_acceptable(self) -> bool:
        return self.score >= 0.6 and self.decision in (CriticDecision.ACCEPT, CriticDecision.ASK_USER)

    def decide(self, action_type: str = "", pva_score: float = 1.0,
               verified: bool = True) -> str:
        """
        Prend une décision basée sur le score, le PVA et l'état.
        Modifie self.decision et retourne la décision.
        """
        # BLOCK — résultat dangereux ou score catastrophique
        if self.score < 0.2 or (not self.succeeded and not self.answered):
            self.decision = CriticDecision.BLOCK
            self.decision_reason = "score trop bas ou échec total"
            return self.decision

        # ROLLBACK — action exécutée mais vérification échouée
        if not verified and action_type in ("write_file", "run_command", "modify_self"):
            self.decision = CriticDecision.ROLLBACK
            self.decision_reason = f"action {action_type} non vérifiée — rollback recommandé"
            return self.decision

        # ESCALATE — action sensible avec confirmation requise
        if self.needs_confirmation and action_type in ("send_message", "modify_self", "destructive"):
            self.decision = CriticDecision.ESCALATE
            self.decision_reason = "action sensible nécessite validation ROOT"
            return self.decision

        # RETRY — échec récupérable
        if self.needs_retry and self.score >= 0.2:
            self.decision = CriticDecision.RETRY
            self.decision_reason = self.retry_hint or "retry recommandé"
            return self.decision

        # ASK_USER — réponse évasive ou incomplète
        if not self.answered or (not self.complete and pva_score < 0.5):
            self.decision = CriticDecision.ASK_USER
            self.decision_reason = "clarification requise"
            return self.decision

        # ACCEPT — tout est bon
        if self.score >= 0.6:
            self.decision = CriticDecision.ACCEPT
            self.decision_reason = "résultat acceptable"
            return self.decision

        # Défaut: RETRY si score entre 0.2 et 0.6
        self.decision = CriticDecision.RETRY
        self.decision_reason = f"score insuffisant ({self.score:.0%})"
        return self.decision

    def summary(self) -> str:
        parts = [f"Score: {self.score:.0%}", f"Decision: {self.decision.upper()}"]
        if self.decision_reason:
            parts.append(self.decision_reason)
        if not self.answered:
            parts.append("NE RÉPOND PAS")
        if not self.succeeded:
            parts.append("ÉCHEC")
        if not self.complete:
            parts.append("INCOMPLET")
        if self.issues:
            parts.append(f"Problèmes: {', '.join(self.issues[:3])}")
        return " | ".join(parts)


class Critic:
    """Module critique — évalue la qualité des résultats."""

    def __init__(self, llm_evaluate_fn: Optional[Callable] = None):
        """
        Args:
            llm_evaluate_fn: async (prompt, response) → Dict avec
                {answered, quality, missing_steps, needs_confirmation}
        """
        self._llm_evaluate = llm_evaluate_fn

    async def evaluate(self, prompt: str, response: str,
                       action_type: str = "",
                       action_success: bool = True) -> CriticVerdict:
        """Évalue un résultat. Retourne un CriticVerdict."""
        verdict = CriticVerdict()

        # 1. Vérification de base — réponse non vide
        if not response or len(response.strip()) < 5:
            verdict.answered = False
            verdict.issues.append("réponse vide ou trop courte")
            verdict.score = 0.1
            verdict.needs_retry = True
            verdict.retry_hint = "résultat vide — retenter avec params différents"
            return verdict

        # 2. Détection d'échec dans la réponse
        fail_count = sum(1 for p in _FAILURE_PATTERNS if p.search(response))
        if fail_count > 0 or not action_success:
            verdict.succeeded = False
            verdict.issues.append(f"{fail_count} indicateurs d'échec détectés")
            verdict.score -= 0.3
            if fail_count >= 2 or not action_success:
                verdict.needs_retry = True
                verdict.retry_hint = "échec détecté — adapter la stratégie"

        # 3. Détection d'incomplétude
        incomplete_count = sum(1 for p in _INCOMPLETE_PATTERNS if p.search(response))
        if incomplete_count > 0:
            verdict.complete = False
            verdict.issues.append("résultat incomplet")
            verdict.score -= 0.2
            verdict.suggestions.append("compléter les parties manquantes")

        # 4. Détection d'évasion (LLM qui évite de répondre)
        evasion_count = sum(1 for p in _EVASION_PATTERNS if p.search(response))
        if evasion_count > 1:
            verdict.answered = False
            verdict.issues.append("réponse évasive")
            verdict.score -= 0.3
            verdict.needs_retry = True
            verdict.retry_hint = "réponse évasive — reformuler la requête"

        # 5. Vérification sémantique — la réponse correspond-elle au prompt?
        prompt_words = set(prompt.lower().split())
        response_words = set(response.lower().split())
        key_words = {w for w in prompt_words if len(w) > 3}
        if key_words:
            overlap = key_words & response_words
            relevance = len(overlap) / len(key_words) if key_words else 1.0
            verdict.semantic_match = relevance
            if relevance < 0.2 and len(prompt) > 20:
                verdict.issues.append("réponse possiblement hors sujet")
                verdict.score -= 0.15
                # Détection hors sujet fort
                if relevance < 0.1:
                    verdict.needs_retry = True
                    verdict.retry_hint = "résultat hors sujet — reformuler"

        # 6. Vérification spécifique par type d'action
        if action_type:
            _type_check = self._check_action_specific(action_type, prompt, response)
            if _type_check:
                for issue in _type_check.get("issues", []):
                    verdict.issues.append(issue)
                verdict.score -= _type_check.get("penalty", 0)
                if _type_check.get("retry"):
                    verdict.needs_retry = True
                    verdict.retry_hint = _type_check.get("retry_hint", "")

        # 7. Longueur appropriée
        if len(prompt) > 100 and len(response) < 20:
            verdict.issues.append("réponse trop courte pour une question détaillée")
            verdict.score -= 0.1

        # 8. Actions dangereuses → confirmation
        if action_type in ("send_message", "write_file", "run_command", "modify_self"):
            if any(w in response.lower() for w in ("supprimé", "deleted", "envoyé", "sent", "modifié")):
                verdict.needs_confirmation = True

        # 9. Score LLM si disponible et score bas
        if self._llm_evaluate and verdict.score < 0.8:
            try:
                llm_eval = await self._llm_evaluate(prompt, response)
                if isinstance(llm_eval, dict):
                    if not llm_eval.get("answered", True):
                        verdict.answered = False
                        verdict.score -= 0.2
                    if llm_eval.get("missing_steps"):
                        verdict.complete = False
                        verdict.suggestions.extend(llm_eval["missing_steps"])
                    if llm_eval.get("needs_confirmation"):
                        verdict.needs_confirmation = True
                    if llm_eval.get("needs_retry"):
                        verdict.needs_retry = True
                        verdict.retry_hint = llm_eval.get("retry_hint", "LLM recommande retry")
                    llm_quality = llm_eval.get("quality", 0.7)
                    verdict.score = 0.4 * verdict.score + 0.6 * llm_quality
            except Exception as e:
                _log.warning("LLM evaluate failed: %s", e)

        # Clamp score
        verdict.score = max(0.0, min(1.0, verdict.score))
        verdict.confidence = 0.7 if not self._llm_evaluate else 0.85

        return verdict

    @staticmethod
    def _check_action_specific(action_type: str, prompt: str, response: str) -> Optional[Dict]:
        """Vérifications spécifiques par type d'action."""
        low_resp = response.lower()
        low_prompt = prompt.lower()
        result: Dict[str, Any] = {"issues": [], "penalty": 0.0, "retry": False, "retry_hint": ""}

        if action_type == "play_media":
            # Vérifier que la lecture a démarré
            if not any(w in low_resp for w in ("lecture", "audio", "playing", "pid")):
                result["issues"].append("pas de confirmation de lecture média")
                result["penalty"] = 0.3
                result["retry"] = True
                result["retry_hint"] = "média non lancé — essayer format/source différent"
            # Vérifier que c'est le bon contenu
            prompt_keywords = [w for w in low_prompt.split() if len(w) > 3]
            if prompt_keywords and not any(kw in low_resp for kw in prompt_keywords[:3]):
                result["issues"].append("le média joué ne semble pas correspondre à la demande")
                result["penalty"] = 0.15

        elif action_type == "web_search":
            if len(response.strip()) < 50:
                result["issues"].append("résultat de recherche trop court")
                result["penalty"] = 0.2
                result["retry"] = True
                result["retry_hint"] = "reformuler la recherche"
            if not any(w in low_resp for w in ("http", "www", "source", "résultat", "trouvé")):
                result["issues"].append("pas de sources dans le résultat")
                result["penalty"] = 0.1

        elif action_type == "run_command":
            if "command not found" in low_resp:
                result["issues"].append("commande introuvable")
                result["penalty"] = 0.4
                result["retry"] = True
                result["retry_hint"] = "commande introuvable — chercher alternative"
            elif "permission denied" in low_resp:
                result["issues"].append("permission refusée")
                result["penalty"] = 0.3
                result["retry"] = True
                result["retry_hint"] = "permission denied — essayer avec sudo"

        elif action_type == "read_file":
            if "no such file" in low_resp or "introuvable" in low_resp:
                result["issues"].append("fichier introuvable")
                result["penalty"] = 0.4
                result["retry"] = True
                result["retry_hint"] = "fichier introuvable — chercher le bon chemin"

        if not result["issues"]:
            return None
        return result

    async def quick_check(self, response: str) -> bool:
        """Vérification rapide — la réponse est-elle acceptable?"""
        if not response or len(response.strip()) < 5:
            return False
        fail_count = sum(1 for p in _FAILURE_PATTERNS if p.search(response))
        evasion_count = sum(1 for p in _EVASION_PATTERNS if p.search(response))
        return fail_count < 2 and evasion_count < 2
