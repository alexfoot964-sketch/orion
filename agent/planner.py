"""
agent/planner.py — Planificateur strict.

Le plan doit être: court, exécutable, vérifiable.
Pas de plans flous ou interminables.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Callable, Dict, List, Optional

_log = logging.getLogger("orion.planner")

# Limite stricte
MAX_PLAN_STEPS = 12
MIN_PLAN_STEPS = 1


class PlanStep:
    """Une étape de plan."""
    __slots__ = ("index", "action", "description", "verification", "depends_on", "done")

    def __init__(self, index: int, action: str, description: str,
                 verification: str = "", depends_on: Optional[int] = None):
        self.index = index
        self.action = action  # RUN, READ, WRITE, TOOL, CHAT, ASK, VERIFY
        self.description = description
        self.verification = verification
        self.depends_on = depends_on
        self.done = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "index": self.index,
            "action": self.action,
            "description": self.description,
            "verification": self.verification,
            "depends_on": self.depends_on,
            "done": self.done,
        }


class Plan:
    """Plan structuré avec étapes et vérifications."""

    def __init__(self, goal: str, steps: List[PlanStep]):
        self.goal = goal
        self.steps = steps
        self.current = 0

    @property
    def progress(self) -> str:
        done = sum(1 for s in self.steps if s.done)
        return f"{done}/{len(self.steps)}"

    @property
    def is_complete(self) -> bool:
        return all(s.done for s in self.steps)

    @property
    def current_step(self) -> Optional[PlanStep]:
        if self.current < len(self.steps):
            return self.steps[self.current]
        return None

    def advance(self):
        if self.current < len(self.steps):
            self.steps[self.current].done = True
            self.current += 1

    def to_text(self) -> str:
        lines = [f"Plan: {self.goal}", f"Progression: {self.progress}", ""]
        for step in self.steps:
            marker = "✓" if step.done else "→" if step.index == self.current else "○"
            lines.append(f"  {marker} {step.index + 1}. [{step.action}] {step.description}")
            if step.verification:
                lines.append(f"      Vérifier: {step.verification}")
        return "\n".join(lines)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "goal": self.goal,
            "steps": [s.to_dict() for s in self.steps],
            "current": self.current,
            "progress": self.progress,
            "complete": self.is_complete,
        }


class StrictPlanner:
    """Planificateur strict — plans courts, exécutables, vérifiables."""

    def __init__(self, llm_plan_fn: Optional[Callable] = None):
        """
        Args:
            llm_plan_fn: async (goal, context) → str (plan texte numéroté)
        """
        self._llm_plan = llm_plan_fn

    async def create_plan(self, goal: str, context: str = "",
                          max_steps: int = MAX_PLAN_STEPS) -> Plan:
        """Crée un plan pour un objectif."""
        raw_plan = ""

        if self._llm_plan:
            try:
                raw_plan = await self._llm_plan(goal, context)
            except Exception as e:
                _log.warning("LLM plan failed: %s — fallback basique", e)

        if raw_plan:
            steps = self._parse_plan(raw_plan, max_steps)
        else:
            steps = self._basic_plan(goal)

        # Ajouter une étape de vérification finale si absente
        if steps and not any("vérif" in s.description.lower() or s.action == "VERIFY" for s in steps):
            steps.append(PlanStep(
                index=len(steps),
                action="VERIFY",
                description=f"Vérifier que l'objectif est atteint: {goal[:60]}",
                verification="résultat conforme à l'objectif",
            ))

        plan = Plan(goal=goal, steps=steps)
        _log.info("Plan créé: %s — %d étapes", goal[:50], len(steps))
        return plan

    def validate_plan(self, plan: Plan) -> List[str]:
        """Valide un plan. Retourne la liste des problèmes."""
        issues = []

        if len(plan.steps) == 0:
            issues.append("Plan vide")
        if len(plan.steps) > MAX_PLAN_STEPS:
            issues.append(f"Plan trop long: {len(plan.steps)} étapes (max {MAX_PLAN_STEPS})")

        for step in plan.steps:
            if not step.description.strip():
                issues.append(f"Étape {step.index + 1}: description vide")
            if step.action not in ("RUN", "READ", "WRITE", "TOOL", "CHAT", "ASK", "VERIFY"):
                issues.append(f"Étape {step.index + 1}: action inconnue '{step.action}'")
            if len(step.description) > 500:
                issues.append(f"Étape {step.index + 1}: description trop longue")

        return issues

    # ── Parsing ──────────────────────────────────────────────────────────────

    def _parse_plan(self, raw: str, max_steps: int) -> List[PlanStep]:
        """Parse un plan texte en PlanSteps."""
        steps = []

        for line in raw.split("\n"):
            line = line.strip()
            if not line:
                continue

            # Format "N. ACTION: description" ou "N. description"
            m = re.match(r'^(\d+)[.)]\s*(?:\[?(RUN|READ|WRITE|TOOL|CHAT|ASK|VERIFY)\]?:?\s*)?(.+)',
                         line, re.I)
            if m:
                action = (m.group(2) or self._infer_action(m.group(3))).upper()
                desc = m.group(3).strip()
                # Extraire vérification si présente
                verif = ""
                vm = re.search(r'\[vérif(?:ier|ication)?:?\s*(.+?)\]', desc, re.I)
                if vm:
                    verif = vm.group(1)
                    desc = desc[:vm.start()].strip()

                steps.append(PlanStep(
                    index=len(steps),
                    action=action,
                    description=desc,
                    verification=verif,
                ))

                if len(steps) >= max_steps:
                    break

        return steps

    def _basic_plan(self, goal: str) -> List[PlanStep]:
        """Plan basique quand le LLM n'est pas disponible."""
        return [
            PlanStep(0, "CHAT", f"Analyser l'objectif: {goal[:80]}"),
            PlanStep(1, "RUN", f"Exécuter: {goal[:80]}"),
            PlanStep(2, "VERIFY", f"Vérifier le résultat"),
        ]

    @staticmethod
    def _infer_action(description: str) -> str:
        """Infère le type d'action depuis la description."""
        desc_lower = description.lower()
        if any(w in desc_lower for w in ("exécute", "lance", "run", "commande", "install", "compile")):
            return "RUN"
        if any(w in desc_lower for w in ("lis", "read", "vérifie", "check", "regarde")):
            return "READ"
        if any(w in desc_lower for w in ("écris", "write", "crée", "create", "modifie")):
            return "WRITE"
        if any(w in desc_lower for w in ("cherche", "search", "browse", "navigate")):
            return "TOOL"
        if any(w in desc_lower for w in ("demande", "ask", "confirme", "confirm")):
            return "ASK"
        if any(w in desc_lower for w in ("vérif", "verify", "test", "assure")):
            return "VERIFY"
        return "CHAT"
