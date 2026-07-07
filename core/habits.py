"""
core/habits.py — Habitudes automatiques d'Orion.

Exemples:
- au démarrage: health + git status + erreurs récentes
- après modification code: compile + smoke test
- après timeout vision: réduire image + réessayer
- après échec outil: essayer fallback connu
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

_log = logging.getLogger("orion.habits")


class Habit:
    """Une habitude = trigger + actions + conditions."""

    def __init__(
        self,
        name: str,
        trigger: str,
        actions: List[Callable],
        condition: Optional[Callable] = None,
        cooldown_sec: float = 0,
        description: str = "",
    ):
        self.name = name
        self.trigger = trigger
        self.actions = actions
        self.condition = condition
        self.cooldown_sec = cooldown_sec
        self.description = description
        self.last_run: Optional[datetime] = None
        self.run_count: int = 0
        self.enabled: bool = True

    def can_run(self) -> bool:
        if not self.enabled:
            return False
        if self.cooldown_sec > 0 and self.last_run:
            elapsed = (datetime.now(timezone.utc) - self.last_run).total_seconds()
            if elapsed < self.cooldown_sec:
                return False
        return True

    def mark_run(self):
        self.last_run = datetime.now(timezone.utc)
        self.run_count += 1


class HabitEngine:
    """Moteur d'habitudes — exécute des actions automatiques sur triggers."""

    def __init__(self):
        self._habits: Dict[str, List[Habit]] = {}  # trigger → [habits]
        self._all: Dict[str, Habit] = {}  # name → habit

    # ── Enregistrement ───────────────────────────────────────────────────────

    def register(self, habit: Habit):
        """Enregistre une habitude."""
        self._all[habit.name] = habit
        if habit.trigger not in self._habits:
            self._habits[habit.trigger] = []
        self._habits[habit.trigger].append(habit)
        _log.debug("Habitude enregistrée: %s → %s", habit.trigger, habit.name)

    def register_simple(self, name: str, trigger: str, action: Callable,
                        cooldown_sec: float = 0, description: str = ""):
        """Raccourci pour enregistrer une habitude simple."""
        self.register(Habit(
            name=name,
            trigger=trigger,
            actions=[action],
            cooldown_sec=cooldown_sec,
            description=description,
        ))

    # ── Exécution ────────────────────────────────────────────────────────────

    async def trigger(self, trigger_name: str, context: Optional[Dict] = None) -> List[Dict]:
        """Déclenche toutes les habitudes associées à un trigger."""
        habits = self._habits.get(trigger_name, [])
        results = []

        for habit in habits:
            if not habit.can_run():
                continue

            # Vérifier condition
            if habit.condition:
                try:
                    if asyncio.iscoroutinefunction(habit.condition):
                        ok = await habit.condition(context or {})
                    else:
                        ok = habit.condition(context or {})
                    if not ok:
                        continue
                except Exception as e:
                    _log.warning("Condition habitude %s échouée: %s", habit.name, e)
                    continue

            # Exécuter les actions
            _log.debug("Exécution habitude: %s", habit.name)
            action_results = []
            for action in habit.actions:
                try:
                    if asyncio.iscoroutinefunction(action):
                        r = await asyncio.wait_for(action(context or {}), timeout=30.0)
                    else:
                        r = action(context or {})
                    action_results.append({"ok": True, "result": str(r)[:200] if r else ""})
                except Exception as e:
                    action_results.append({"ok": False, "error": str(e)})
                    _log.warning("Action habitude %s échouée: %s", habit.name, e)

            habit.mark_run()
            results.append({
                "habit": habit.name,
                "trigger": trigger_name,
                "actions": action_results,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            })

        return results

    # ── Introspection ────────────────────────────────────────────────────────

    def list_habits(self) -> List[Dict]:
        return [
            {
                "name": h.name,
                "trigger": h.trigger,
                "description": h.description,
                "enabled": h.enabled,
                "run_count": h.run_count,
                "last_run": h.last_run.isoformat() if h.last_run else None,
                "cooldown_sec": h.cooldown_sec,
            }
            for h in self._all.values()
        ]

    def list_triggers(self) -> List[str]:
        return list(self._habits.keys())

    def get_habit(self, name: str) -> Optional[Habit]:
        return self._all.get(name)

    def enable(self, name: str):
        if name in self._all:
            self._all[name].enabled = True

    def disable(self, name: str):
        if name in self._all:
            self._all[name].enabled = False

    def stats(self) -> Dict[str, Any]:
        return {
            "total": len(self._all),
            "enabled": sum(1 for h in self._all.values() if h.enabled),
            "triggers": len(self._habits),
            "total_runs": sum(h.run_count for h in self._all.values()),
        }


# ── Triggers prédéfinis ──────────────────────────────────────────────────────

TRIGGER_STARTUP = "startup"
TRIGGER_AFTER_CHAT = "after_chat"
TRIGGER_AFTER_CODE_CHANGE = "after_code_change"
TRIGGER_AFTER_TOOL_FAIL = "after_tool_fail"
TRIGGER_AFTER_COMMAND = "after_command"
TRIGGER_AFTER_VISION_TIMEOUT = "after_vision_timeout"
TRIGGER_BEFORE_MODIFY_SELF = "before_modify_self"
TRIGGER_AFTER_MODIFY_SELF = "after_modify_self"
TRIGGER_DAILY = "daily"
TRIGGER_AFTER_ERROR = "after_error"
