"""
core/tool_policy.py — Politique d'outils: permissions, risque, vérification, fallback.

Chaque outil a:
- permissions
- niveau de risque
- préconditions
- résultat attendu
- méthode de vérification
- fallback si échec
"""
from __future__ import annotations

import logging
from typing import Dict, List, Optional

from .models import RiskLevel, ToolPolicy, VerificationType

_log = logging.getLogger("orion.policy")


# ── Politiques par défaut ────────────────────────────────────────────────────

_DEFAULT_POLICIES: Dict[str, ToolPolicy] = {
    # Niveau 0 — Lecture seule
    "health_check": ToolPolicy(
        name="health_check", risk_level=RiskLevel.read_only,
        expected_result="status OK",
        verification_method=VerificationType.http_status,
        timeout_sec=5.0,
    ),
    "memory_search": ToolPolicy(
        name="memory_search", risk_level=RiskLevel.read_only,
        expected_result="résultats de recherche mémoire",
        timeout_sec=5.0,
    ),
    "read_file": ToolPolicy(
        name="read_file", risk_level=RiskLevel.read_only,
        preconditions=["fichier existe"],
        expected_result="contenu du fichier",
        verification_method=VerificationType.content_check,
        timeout_sec=10.0,
    ),
    "screenshot": ToolPolicy(
        name="screenshot", risk_level=RiskLevel.read_only,
        expected_result="capture d'écran",
        timeout_sec=5.0,
    ),
    "read_current_page": ToolPolicy(
        name="read_current_page", risk_level=RiskLevel.read_only,
        expected_result="contenu page navigateur",
        timeout_sec=10.0,
    ),

    # Niveau 1 — Recherche web
    "web_search": ToolPolicy(
        name="web_search", risk_level=RiskLevel.web_search,
        expected_result="résultats de recherche web",
        fallback_tool="browse_web",
        timeout_sec=15.0,
    ),
    "browse_web": ToolPolicy(
        name="browse_web", risk_level=RiskLevel.web_search,
        expected_result="contenu page web",
        timeout_sec=20.0,
    ),
    "browse_tor": ToolPolicy(
        name="browse_tor", risk_level=RiskLevel.web_search,
        expected_result="contenu page .onion",
        fallback_tool="browse_web",
        timeout_sec=30.0,
    ),

    # Niveau 2 — Écriture projet
    "write_file": ToolPolicy(
        name="write_file", risk_level=RiskLevel.write_project,
        preconditions=["chemin valide", "pas fichier système"],
        expected_result="fichier écrit",
        verification_method=VerificationType.file_exists,
        fallback_tool=None,
        timeout_sec=10.0,
    ),
    "run_code": ToolPolicy(
        name="run_code", risk_level=RiskLevel.write_project,
        expected_result="code exécuté avec sortie",
        verification_method=VerificationType.command_exit_code,
        timeout_sec=30.0,
    ),
    "git": ToolPolicy(
        name="git", risk_level=RiskLevel.write_project,
        expected_result="opération git réussie",
        verification_method=VerificationType.command_exit_code,
        timeout_sec=15.0,
    ),

    # Niveau 3 — Commande shell
    "run_command": ToolPolicy(
        name="run_command", risk_level=RiskLevel.shell_command,
        expected_result="commande exécutée",
        verification_method=VerificationType.command_exit_code,
        max_retries=1,
        timeout_sec=30.0,
    ),
    "run_shell": ToolPolicy(
        name="run_shell", risk_level=RiskLevel.shell_command,
        expected_result="shell exécuté",
        verification_method=VerificationType.command_exit_code,
        timeout_sec=30.0,
    ),
    "open_app": ToolPolicy(
        name="open_app", risk_level=RiskLevel.shell_command,
        expected_result="application ouverte",
        timeout_sec=10.0,
    ),
    "desktop_action": ToolPolicy(
        name="desktop_action", risk_level=RiskLevel.shell_command,
        expected_result="action bureau exécutée",
        timeout_sec=10.0,
    ),

    # Niveau 4 — Modifier Orion
    "modify_self": ToolPolicy(
        name="modify_self", risk_level=RiskLevel.modify_orion,
        requires_approval=True,
        preconditions=["backup créé", "test de compilation"],
        expected_result="modification appliquée, health OK",
        verification_method=VerificationType.compile_success,
        max_retries=0,
        timeout_sec=60.0,
    ),
    "create_tool": ToolPolicy(
        name="create_tool", risk_level=RiskLevel.modify_orion,
        requires_approval=True,
        expected_result="outil créé et chargé",
        timeout_sec=30.0,
    ),

    # Niveau 5 — Destructif/Externe
    "send_message": ToolPolicy(
        name="send_message", risk_level=RiskLevel.destructive,
        requires_approval=True,
        expected_result="message envoyé avec confirmation API",
        verification_method=VerificationType.api_response,
        timeout_sec=15.0,
    ),
    "email": ToolPolicy(
        name="email", risk_level=RiskLevel.destructive,
        requires_approval=True,
        expected_result="email envoyé",
        timeout_sec=15.0,
    ),
    "purchase_item": ToolPolicy(
        name="purchase_item", risk_level=RiskLevel.destructive,
        requires_approval=True,
        expected_result="achat confirmé",
        timeout_sec=30.0,
    ),
    "crypto_trade": ToolPolicy(
        name="crypto_trade", risk_level=RiskLevel.destructive,
        requires_approval=True,
        expected_result="trade exécuté",
        timeout_sec=30.0,
    ),
}


class ToolPolicyEngine:
    """Moteur de politique d'outils — contrôle permissions et risque."""

    def __init__(self, require_approval_above: RiskLevel = RiskLevel.shell_command,
                 safe_mode: bool = False):
        self._policies: Dict[str, ToolPolicy] = dict(_DEFAULT_POLICIES)
        self._approval_threshold = require_approval_above
        self._safe_mode = safe_mode

    # ── Configuration ────────────────────────────────────────────────────────

    def set_safe_mode(self, enabled: bool):
        """Active/désactive le mode SAFE."""
        self._safe_mode = enabled
        _log.info("Mode SAFE: %s", "activé" if enabled else "désactivé")

    def set_approval_threshold(self, level: RiskLevel):
        self._approval_threshold = level

    def register_policy(self, policy: ToolPolicy):
        """Enregistre ou met à jour une politique d'outil."""
        self._policies[policy.name] = policy

    # ── Vérification ─────────────────────────────────────────────────────────

    def can_execute(self, tool_name: str) -> tuple[bool, str]:
        """Vérifie si un outil peut être exécuté. Retourne (allowed, reason)."""
        policy = self._policies.get(tool_name)

        if policy is None:
            # Outil inconnu → risque moyen par défaut
            if self._safe_mode:
                return False, f"mode SAFE: outil inconnu '{tool_name}' bloqué"
            return True, "outil sans politique — autorisé par défaut"

        if not policy.enabled:
            return False, f"outil '{tool_name}' désactivé"

        if self._safe_mode and policy.risk_level.value >= RiskLevel.write_project.value:
            return False, f"mode SAFE: '{tool_name}' (risque {policy.risk_level.name}) bloqué"

        return True, "autorisé"

    def needs_approval(self, tool_name: str) -> bool:
        """Vérifie si un outil nécessite une approbation humaine."""
        policy = self._policies.get(tool_name)
        if policy is None:
            return False
        if policy.requires_approval:
            return True
        return policy.risk_level.value >= self._approval_threshold.value

    def get_policy(self, tool_name: str) -> Optional[ToolPolicy]:
        return self._policies.get(tool_name)

    def get_risk_level(self, tool_name: str) -> RiskLevel:
        policy = self._policies.get(tool_name)
        return policy.risk_level if policy else RiskLevel.shell_command

    def get_fallback(self, tool_name: str) -> Optional[str]:
        policy = self._policies.get(tool_name)
        return policy.fallback_tool if policy else None

    def get_timeout(self, tool_name: str) -> float:
        policy = self._policies.get(tool_name)
        return policy.timeout_sec if policy else 30.0

    # ── Introspection ────────────────────────────────────────────────────────

    def list_policies(self) -> List[Dict]:
        """Liste toutes les politiques pour le dashboard."""
        return [
            {
                "name": p.name,
                "risk_level": p.risk_level.value,
                "risk_name": p.risk_level.name,
                "requires_approval": p.requires_approval or self.needs_approval(p.name),
                "enabled": p.enabled,
                "fallback": p.fallback_tool,
                "timeout": p.timeout_sec,
            }
            for p in sorted(self._policies.values(), key=lambda p: (p.risk_level.value, p.name))
        ]

    def blocked_in_safe_mode(self) -> List[str]:
        """Liste les outils bloqués en mode SAFE."""
        return [
            p.name for p in self._policies.values()
            if p.risk_level.value >= RiskLevel.write_project.value
        ]

    def summary(self) -> Dict:
        """Résumé pour le dashboard."""
        by_risk: Dict[str, int] = {}
        for p in self._policies.values():
            k = p.risk_level.name
            by_risk[k] = by_risk.get(k, 0) + 1
        return {
            "total_tools": len(self._policies),
            "safe_mode": self._safe_mode,
            "approval_threshold": self._approval_threshold.name,
            "by_risk_level": by_risk,
        }
