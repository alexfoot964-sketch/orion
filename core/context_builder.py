"""
core/context_builder.py — Construit le contexte de décision.

La mémoire doit répondre à 4 questions:
1. Qu'est-ce qu'on essaie de faire ?
2. Qu'est-ce qui a déjà échoué ?
3. Quelle procédure marche ?
4. Quelle est la prochaine action sûre ?

Si elle ne change pas la décision, elle est décorative.
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Dict, List, Optional

_log = logging.getLogger("orion.context_builder")


class DecisionContext:
    """Contexte structuré pour la prise de décision."""

    __slots__ = (
        "objective", "sub_objectives", "confidence", "blocker",
        "past_failures", "known_procedures", "next_safe_action",
        "active_tasks", "error_patterns", "capabilities",
        "autonomy_mode", "risk_budget", "extra",
    )

    def __init__(self):
        self.objective: Optional[str] = None
        self.sub_objectives: List[str] = []
        self.confidence: float = 0.0
        self.blocker: Optional[str] = None
        self.past_failures: List[Dict[str, str]] = []
        self.known_procedures: List[Dict[str, Any]] = []
        self.next_safe_action: Optional[str] = None
        self.active_tasks: List[Dict[str, Any]] = []
        self.error_patterns: List[Dict[str, Any]] = []
        self.capabilities: Dict[str, float] = {}
        self.autonomy_mode: str = "chat"  # chat | copilot | agent
        self.risk_budget: int = 3         # max risk level autorisé
        self.extra: Dict[str, Any] = {}

    def to_prompt_block(self) -> str:
        """Convertit en bloc texte injectable dans un prompt LLM."""
        lines = []

        if self.objective:
            lines.append(f"## Objectif actuel\n{self.objective}")
            if self.sub_objectives:
                for s in self.sub_objectives[:5]:
                    lines.append(f"  - {s}")

        if self.blocker:
            lines.append(f"\n## BLOQUÉ\n{self.blocker}")

        if self.past_failures:
            lines.append("\n## Échecs récents")
            for f in self.past_failures[:5]:
                lines.append(f"  - [{f.get('type', '?')}] {f.get('message', '')[:80]}")

        if self.known_procedures:
            lines.append("\n## Procédures connues")
            for p in self.known_procedures[:3]:
                steps = " → ".join(p.get("steps", [])[:5])
                lines.append(f"  - \"{p.get('trigger', '?')}\": {steps}")

        if self.next_safe_action:
            lines.append(f"\n## Prochaine action sûre\n{self.next_safe_action}")

        lines.append(f"\n## Mode: {self.autonomy_mode.upper()} | Confiance: {self.confidence:.0%} | Risque max: {self.risk_budget}")

        return "\n".join(lines) if lines else ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "objective": self.objective,
            "sub_objectives": self.sub_objectives,
            "confidence": self.confidence,
            "blocker": self.blocker,
            "past_failures": self.past_failures,
            "known_procedures_count": len(self.known_procedures),
            "next_safe_action": self.next_safe_action,
            "active_tasks": len(self.active_tasks),
            "error_patterns": len(self.error_patterns),
            "autonomy_mode": self.autonomy_mode,
            "risk_budget": self.risk_budget,
        }


class ContextBuilder:
    """
    Construit le DecisionContext à partir des modules mémoire.

    Chaque source est un callback optionnel — pas de dépendance directe
    vers orion.py ou les modules mémoire.
    """

    def __init__(
        self,
        get_mission_fn: Optional[Callable] = None,         # () → dict
        get_failures_fn: Optional[Callable] = None,         # (prompt) → list[dict]
        get_procedures_fn: Optional[Callable] = None,       # (prompt) → list[dict]
        get_tasks_fn: Optional[Callable] = None,            # () → list[dict]
        get_errors_fn: Optional[Callable] = None,           # () → list[dict]
        get_capabilities_fn: Optional[Callable] = None,     # () → dict[str, float]
        get_memory_context_fn: Optional[Callable] = None,   # async (session_id, prompt) → str
    ):
        self._get_mission = get_mission_fn
        self._get_failures = get_failures_fn
        self._get_procedures = get_procedures_fn
        self._get_tasks = get_tasks_fn
        self._get_errors = get_errors_fn
        self._get_capabilities = get_capabilities_fn
        self._get_memory_context = get_memory_context_fn

    def build(self, prompt: str, autonomy_mode: str = "chat") -> DecisionContext:
        """Construit le contexte de décision pour un prompt donné."""
        ctx = DecisionContext()
        ctx.autonomy_mode = autonomy_mode

        # 1. Qu'est-ce qu'on essaie de faire ?
        if self._get_mission:
            try:
                m = self._get_mission()
                ctx.objective = m.get("active_objective")
                ctx.confidence = m.get("confidence", 0.0)
                ctx.blocker = m.get("last_blocker")
                ctx.next_safe_action = m.get("next_useful_action")
                ctx.sub_objectives = [
                    s.get("description", "") for s in m.get("sub_objectives", [])
                ]
            except Exception as e:
                _log.warning("get_mission failed: %s", e)

        # 2. Qu'est-ce qui a déjà échoué ?
        if self._get_failures:
            try:
                ctx.past_failures = self._get_failures(prompt)[:10]
            except Exception as e:
                _log.warning("get_failures failed: %s", e)

        if self._get_errors:
            try:
                ctx.error_patterns = self._get_errors()[:10]
            except Exception as e:
                _log.warning("get_errors failed: %s", e)

        # 3. Quelle procédure marche ?
        if self._get_procedures:
            try:
                ctx.known_procedures = self._get_procedures(prompt)[:5]
            except Exception as e:
                _log.warning("get_procedures failed: %s", e)

        # 4. Tâches actives
        if self._get_tasks:
            try:
                ctx.active_tasks = self._get_tasks()[:10]
            except Exception as e:
                _log.warning("get_tasks failed: %s", e)

        # 5. Capacités
        if self._get_capabilities:
            try:
                ctx.capabilities = self._get_capabilities()
            except Exception as e:
                _log.warning("get_capabilities failed: %s", e)

        # Risk budget based on mode
        if autonomy_mode == "chat":
            ctx.risk_budget = 1
        elif autonomy_mode == "copilot":
            ctx.risk_budget = 3
        else:
            ctx.risk_budget = 5

        return ctx
