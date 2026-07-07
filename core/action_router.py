"""
core/action_router.py — Routeur intelligent d'actions.

Remplace le routage par mots-clés. Décide:
- répondre seulement
- chercher web
- lire fichier
- exécuter commande
- utiliser agent
- demander confirmation
- refuser car dangereux
- créer un plan
"""
from __future__ import annotations

import logging
import re
from typing import Any, Callable, Dict, List, Optional

from .models import ActionRequest, ActionType, RiskLevel, VerificationSpec, VerificationType

_log = logging.getLogger("orion.action_router")


# ── Patterns de détection ────────────────────────────────────────────────────

_WEB_PATTERNS = re.compile(
    r'\b(cherche|search|google|prix|price|météo|weather|actualité|news|combien coûte|'
    r'trouve.*(en ligne|sur le web|sur internet)|compare|acheter|buy)\b', re.I
)

_FILE_PATTERNS = re.compile(
    r'\b(lis|read|ouvre|open|montre|show|cat|affiche)\s+(le\s+)?(fichier|file|contenu)\b|'
    r'\.(py|js|json|md|txt|yaml|toml|cfg|html|css|log)\b', re.I
)

_COMMAND_PATTERNS = re.compile(
    r'\b(lance|run|exécute|execute|installe|install|compile|build|test|'
    r'redémarre|restart|kill|stop|start|pip|npm|git|docker|systemctl|'
    r'curl|wget|apt|sudo)\b', re.I
)

_WRITE_PATTERNS = re.compile(
    r'\b(écris|write|crée|create|modifie|modify|ajoute|add|génère|generate|'
    r'sauvegarde|save)\s+(un\s+|le\s+|dans\s+)?(fichier|file|code|script)\b', re.I
)

_AGENT_PATTERNS = re.compile(
    r'\b(fais|do|réalise|accomplish|planifie|plan|organise|organize|'
    r'étapes|steps|processus|process|workflow|pipeline)\b.*'
    r'\b(puis|then|ensuite|after|et|and|finalement|finally)\b', re.I | re.DOTALL
)

_DANGEROUS_PATTERNS = re.compile(
    r'\b(rm\s+-rf|sudo\s+rm|drop\s+table|format|fdisk|mkfs|dd\s+if=|'
    r'shutdown|reboot|poweroff|kill\s+-9\s+1\b|:(){:|'
    r'supprimer?\s+(tout|all|system|orion))\b', re.I
)

_DESKTOP_PATTERNS = re.compile(
    r'\b(clique|click|scroll|défile|tape|type|capture|screenshot|écran|screen|'
    r'souris|mouse|fenêtre|window|minimise|maximize|desktop)\b', re.I
)

_MESSAGE_PATTERNS = re.compile(
    r'\b(envoie|send|message|telegram|discord|slack|email|mail)\b', re.I
)

_BROWSE_PATTERNS = re.compile(
    r'\b(ouvre|open|va sur|go to|navigate|browse|visite|visit)\s+(https?://|www\.)', re.I
)

_PLAN_PATTERNS = re.compile(
    r'\b(planifie|plan|stratégie|strategy|roadmap|comment\s+(faire|réaliser|accomplir)|'
    r'étapes pour|steps to|how to)\b', re.I
)

_RESPOND_ONLY_PATTERNS = re.compile(
    r'^(salut|bonjour|hello|hi|hey|merci|thanks|ok|oui|non|'
    r'comment (ça va|vas-tu)|qui es-tu|qu.?est-ce que tu fais|'
    r'c.?est quoi|explique|explain|why|pourquoi|raconte|dis-moi)\b', re.I
)


class ActionRouter:
    """Routeur intelligent — analyse le prompt et décide de l'action optimale."""

    def __init__(self, llm_classify_fn: Optional[Callable] = None):
        """
        Args:
            llm_classify_fn: async (prompt, context) → ActionType
                Si fourni, utilisé pour les cas ambigus.
        """
        self._llm_classify = llm_classify_fn

    async def route(self, prompt: str, context: Optional[Dict[str, Any]] = None) -> ActionRequest:
        """Analyse le prompt et retourne l'action à exécuter."""
        prompt_stripped = prompt.strip()

        # 1. Dangereux → refuser
        if _DANGEROUS_PATTERNS.search(prompt_stripped):
            return ActionRequest(
                type=ActionType.refuse_dangerous,
                description=f"Commande dangereuse détectée: {prompt_stripped[:80]}",
                risk_level=RiskLevel.destructive,
            )

        # 2. Message externe → approbation
        if _MESSAGE_PATTERNS.search(prompt_stripped):
            channel = self._extract_channel(prompt_stripped)
            return ActionRequest(
                type=ActionType.send_message,
                description=f"Envoi message via {channel}",
                parameters={"channel": channel, "prompt": prompt_stripped},
                risk_level=RiskLevel.destructive,
                requires_approval=True,
            )

        # 3. Navigation web directe
        if _BROWSE_PATTERNS.search(prompt_stripped):
            url = self._extract_url(prompt_stripped)
            return ActionRequest(
                type=ActionType.browse_web,
                description=f"Navigation: {url}",
                parameters={"url": url},
                risk_level=RiskLevel.web_search,
            )

        # 4. Recherche web
        if _WEB_PATTERNS.search(prompt_stripped):
            return ActionRequest(
                type=ActionType.web_search,
                description=f"Recherche web: {prompt_stripped[:60]}",
                parameters={"query": prompt_stripped},
                risk_level=RiskLevel.web_search,
                timeout_sec=15.0,
            )

        # 5. Lecture fichier
        if _FILE_PATTERNS.search(prompt_stripped):
            path = self._extract_path(prompt_stripped)
            return ActionRequest(
                type=ActionType.read_file,
                description=f"Lecture: {path}",
                parameters={"path": path},
                risk_level=RiskLevel.read_only,
                verification=VerificationSpec(
                    type=VerificationType.file_exists,
                    target=path,
                ),
            )

        # 6. Écriture fichier
        if _WRITE_PATTERNS.search(prompt_stripped):
            return ActionRequest(
                type=ActionType.write_file,
                description=f"Écriture fichier: {prompt_stripped[:60]}",
                parameters={"prompt": prompt_stripped},
                risk_level=RiskLevel.write_project,
            )

        # 7. Action desktop
        if _DESKTOP_PATTERNS.search(prompt_stripped):
            return ActionRequest(
                type=ActionType.desktop_action,
                description=f"Action desktop: {prompt_stripped[:60]}",
                parameters={"prompt": prompt_stripped},
                risk_level=RiskLevel.shell_command,
            )

        # 8. Commande shell
        if _COMMAND_PATTERNS.search(prompt_stripped):
            return ActionRequest(
                type=ActionType.run_command,
                description=f"Commande: {prompt_stripped[:60]}",
                parameters={"prompt": prompt_stripped},
                risk_level=RiskLevel.shell_command,
                verification=VerificationSpec(
                    type=VerificationType.command_exit_code,
                    target="",  # sera rempli par l'exécuteur
                ),
            )

        # 9. Tâche multi-étapes → agent
        if _AGENT_PATTERNS.search(prompt_stripped) or len(prompt_stripped) > 300:
            return ActionRequest(
                type=ActionType.use_agent,
                description=f"Tâche agent: {prompt_stripped[:60]}",
                parameters={"goal": prompt_stripped},
                risk_level=RiskLevel.shell_command,
                timeout_sec=900.0,
            )

        # 10. Demande de plan
        if _PLAN_PATTERNS.search(prompt_stripped):
            return ActionRequest(
                type=ActionType.create_plan,
                description=f"Création plan: {prompt_stripped[:60]}",
                parameters={"prompt": prompt_stripped},
                risk_level=RiskLevel.read_only,
            )

        # 11. Réponse simple (smalltalk, questions, explications)
        if _RESPOND_ONLY_PATTERNS.search(prompt_stripped) or len(prompt_stripped) < 50:
            return ActionRequest(
                type=ActionType.respond,
                description="Réponse conversationnelle",
                parameters={"prompt": prompt_stripped},
                risk_level=RiskLevel.read_only,
            )

        # 12. Cas ambigu → LLM si disponible, sinon respond
        if self._llm_classify:
            try:
                action_type = await self._llm_classify(prompt_stripped, context or {})
                if isinstance(action_type, ActionType):
                    return ActionRequest(
                        type=action_type,
                        description=f"LLM classifié: {prompt_stripped[:60]}",
                        parameters={"prompt": prompt_stripped},
                        risk_level=self._infer_risk(action_type),
                    )
            except Exception as e:
                _log.warning("LLM classify failed: %s", e)

        # Fallback: répondre
        return ActionRequest(
            type=ActionType.respond,
            description="Réponse par défaut",
            parameters={"prompt": prompt_stripped},
            risk_level=RiskLevel.read_only,
        )

    # ── Extraction ───────────────────────────────────────────────────────────

    @staticmethod
    def _extract_url(text: str) -> str:
        m = re.search(r'(https?://\S+)', text)
        return m.group(1) if m else ""

    @staticmethod
    def _extract_path(text: str) -> str:
        m = re.search(r'((?:/|~/)\S+\.\w+)', text)
        if m:
            return m.group(1)
        m = re.search(r'(\S+\.\w{1,5})\b', text)
        return m.group(1) if m else ""

    @staticmethod
    def _extract_channel(text: str) -> str:
        for ch in ("telegram", "discord", "slack", "email"):
            if ch in text.lower():
                return ch
        return "telegram"

    @staticmethod
    def _infer_risk(action_type: ActionType) -> RiskLevel:
        _map = {
            ActionType.respond: RiskLevel.read_only,
            ActionType.web_search: RiskLevel.web_search,
            ActionType.read_file: RiskLevel.read_only,
            ActionType.write_file: RiskLevel.write_project,
            ActionType.run_command: RiskLevel.shell_command,
            ActionType.use_agent: RiskLevel.shell_command,
            ActionType.ask_approval: RiskLevel.read_only,
            ActionType.refuse_dangerous: RiskLevel.read_only,
            ActionType.create_plan: RiskLevel.read_only,
            ActionType.use_tool: RiskLevel.shell_command,
            ActionType.browse_web: RiskLevel.web_search,
            ActionType.send_message: RiskLevel.destructive,
            ActionType.desktop_action: RiskLevel.shell_command,
        }
        return _map.get(action_type, RiskLevel.shell_command)
