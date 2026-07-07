"""
core/action_registry.py — Registre d'actions unifié.

Chaque action qu'Orion peut effectuer est déclarée ici avec:
- name, description, risk_level
- input_schema (paramètres attendus)
- execute() — exécution réelle
- verify() — vérification post-action
- rollback() — annulation si échec
- requires_approval, timeout
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable, Dict, List, Optional

from .models import ActionResult, RiskLevel

_log = logging.getLogger("orion.action_registry")


class RegisteredAction:
    """Une action déclarée dans le registre."""

    __slots__ = (
        "name", "description", "risk_level", "input_schema",
        "execute_fn", "verify_fn", "rollback_fn",
        "requires_approval", "timeout_sec", "enabled",
        "_call_count", "_success_count",
    )

    def __init__(
        self,
        name: str,
        description: str,
        execute_fn: Callable,                   # async (params) → ActionResult
        risk_level: RiskLevel = RiskLevel.read_only,
        input_schema: Optional[Dict] = None,    # {"param": "description", ...}
        verify_fn: Optional[Callable] = None,   # async (params, result) → bool
        rollback_fn: Optional[Callable] = None, # async (params, result) → bool
        requires_approval: bool = False,
        timeout_sec: float = 30.0,
        enabled: bool = True,
    ):
        self.name = name
        self.description = description
        self.risk_level = risk_level
        self.input_schema = input_schema or {}
        self.execute_fn = execute_fn
        self.verify_fn = verify_fn
        self.rollback_fn = rollback_fn
        self.requires_approval = requires_approval
        self.timeout_sec = timeout_sec
        self.enabled = enabled
        self._call_count = 0
        self._success_count = 0

    @property
    def reliability(self) -> float:
        if self._call_count == 0:
            return 0.5
        return self._success_count / self._call_count

    async def execute(self, params: Dict[str, Any]) -> ActionResult:
        """Exécute l'action avec timeout."""
        self._call_count += 1
        try:
            result = await asyncio.wait_for(
                self.execute_fn(params),
                timeout=self.timeout_sec,
            )
            if result.success:
                self._success_count += 1
            return result
        except asyncio.TimeoutError:
            return ActionResult(success=False, error=f"timeout ({self.timeout_sec}s)")
        except Exception as e:
            return ActionResult(success=False, error=str(e))

    async def verify(self, params: Dict[str, Any], result: ActionResult) -> bool:
        """Vérifie le résultat. True si pas de verify_fn."""
        if self.verify_fn is None:
            return result.success
        try:
            return await asyncio.wait_for(
                self.verify_fn(params, result),
                timeout=15.0,
            )
        except Exception as e:
            _log.warning("verify failed for %s: %s", self.name, e)
            return False

    async def rollback(self, params: Dict[str, Any], result: ActionResult) -> bool:
        """Rollback si possible. True si pas de rollback_fn."""
        if self.rollback_fn is None:
            return False
        try:
            return await asyncio.wait_for(
                self.rollback_fn(params, result),
                timeout=15.0,
            )
        except Exception as e:
            _log.warning("rollback failed for %s: %s", self.name, e)
            return False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "risk_level": self.risk_level.name,
            "input_schema": self.input_schema,
            "requires_approval": self.requires_approval,
            "timeout_sec": self.timeout_sec,
            "enabled": self.enabled,
            "has_verify": self.verify_fn is not None,
            "has_rollback": self.rollback_fn is not None,
            "call_count": self._call_count,
            "success_count": self._success_count,
            "reliability": round(self.reliability, 3),
        }


class ActionRegistry:
    """Registre centralisé de toutes les actions qu'Orion peut effectuer."""

    def __init__(self):
        self._actions: Dict[str, RegisteredAction] = {}

    def register(self, action: RegisteredAction):
        """Enregistre une action."""
        self._actions[action.name] = action
        _log.debug("Action enregistrée: %s (risk=%s)", action.name, action.risk_level.name)

    def get(self, name: str) -> Optional[RegisteredAction]:
        return self._actions.get(name)

    def can_execute(self, name: str) -> tuple[bool, str]:
        """Vérifie si une action peut être exécutée."""
        action = self._actions.get(name)
        if action is None:
            return False, f"action inconnue: {name}"
        if not action.enabled:
            return False, f"action désactivée: {name}"
        return True, "ok"

    def list_all(self) -> List[Dict[str, Any]]:
        return [a.to_dict() for a in self._actions.values()]

    def list_by_risk(self, max_risk: RiskLevel) -> List[RegisteredAction]:
        return [a for a in self._actions.values()
                if a.enabled and a.risk_level.value <= max_risk.value]

    def list_actions(self) -> List[str]:
        """Retourne les noms de toutes les actions enregistrées."""
        return list(self._actions.keys())

    def list_requiring_approval(self) -> List[str]:
        return [a.name for a in self._actions.values() if a.requires_approval]

    def stats(self) -> Dict[str, Any]:
        total = len(self._actions)
        enabled = sum(1 for a in self._actions.values() if a.enabled)
        with_verify = sum(1 for a in self._actions.values() if a.verify_fn is not None)
        with_rollback = sum(1 for a in self._actions.values() if a.rollback_fn is not None)
        by_risk: Dict[str, int] = {}
        for a in self._actions.values():
            by_risk[a.risk_level.name] = by_risk.get(a.risk_level.name, 0) + 1
        return {
            "total": total,
            "enabled": enabled,
            "with_verify": with_verify,
            "with_rollback": with_rollback,
            "by_risk": by_risk,
            "total_calls": sum(a._call_count for a in self._actions.values()),
            "total_successes": sum(a._success_count for a in self._actions.values()),
        }
