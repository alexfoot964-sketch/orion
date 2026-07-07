"""
core/mission_state.py — État central persistant d'Orion.

Orion doit TOUJOURS savoir:
- objectif actif
- sous-objectifs
- état actuel
- dernier blocage
- prochaine action utile
- niveau de confiance
- ce qui attend approbation
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .models import MissionState, SubObjective, TaskStatus

_log = logging.getLogger("orion.mission")


class MissionStateManager:
    """Gestionnaire de l'état central d'Orion — persisté sur disque."""

    def __init__(self, state_file: Path):
        self._path = state_file
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._state = self._load()

    # ── Accès ────────────────────────────────────────────────────────────────

    @property
    def state(self) -> MissionState:
        return self._state

    @property
    def is_idle(self) -> bool:
        return self._state.current_state == "idle"

    @property
    def is_blocked(self) -> bool:
        return self._state.current_state == "blocked"

    @property
    def has_objective(self) -> bool:
        return self._state.active_objective is not None

    @property
    def status_line(self) -> str:
        return self._state.to_status_line()

    # ── Mutations ────────────────────────────────────────────────────────────

    def set_objective(self, objective: str, sub_objectives: Optional[List[str]] = None):
        """Définit un nouvel objectif avec sous-objectifs optionnels."""
        _log.info("Nouvel objectif: %s (subs=%d)", objective[:60],
                  len(sub_objectives or []))
        self._state.set_objective(objective, sub_objectives)
        self._save()

    def update_state(self, state: str, **kwargs):
        """Met à jour l'état courant."""
        self._state.current_state = state
        for k, v in kwargs.items():
            if hasattr(self._state, k):
                setattr(self._state, k, v)
        self._state._touch()
        self._save()

    def set_next_action(self, action: str):
        self._state.next_useful_action = action
        self._state._touch()
        self._save()

    def set_confidence(self, level: float):
        self._state.confidence = max(0.0, min(1.0, level))
        self._state._touch()
        self._save()

    def set_blocker(self, blocker: str):
        _log.warning("Blocage: %s", blocker[:80])
        self._state.set_blocker(blocker)
        self._save()

    def clear_blocker(self):
        self._state.clear_blocker()
        self._save()

    def request_approval(self, what: str):
        self._state.waiting_approval = what
        self._state.current_state = "waiting_approval"
        self._state._touch()
        self._save()

    def approval_received(self):
        self._state.waiting_approval = None
        self._state.current_state = "running"
        self._state._touch()
        self._save()

    def complete(self, result: str = ""):
        _log.info("Objectif complété: %s", (result or self._state.active_objective or "")[:80])
        self._state.complete(result)
        self._save()

    def fail(self, reason: str):
        _log.error("Objectif échoué: %s", reason[:80])
        self._state.fail(reason)
        self._save()

    def reset(self):
        """Retour à idle."""
        self._state = MissionState()
        self._save()

    def update_sub_objective(self, sub_id: str, status: TaskStatus,
                             result: Optional[str] = None):
        self._state.update_sub(sub_id, status, result)
        # Recalculer la confiance basée sur la progression
        total = len(self._state.sub_objectives)
        if total > 0:
            done = sum(1 for s in self._state.sub_objectives if s.status.is_terminal)
            self._state.confidence = done / total
        self._save()

    # ── Snapshot pour injection dans les prompts ─────────────────────────────

    def get_context_block(self) -> str:
        """Retourne un bloc de contexte pour injection dans les prompts LLM."""
        s = self._state
        if not s.active_objective:
            return ""
        lines = [
            "## État Mission Orion",
            f"Objectif: {s.active_objective}",
            f"État: {s.current_state}",
            f"Confiance: {s.confidence:.0%}",
        ]
        if s.sub_objectives:
            lines.append("Sous-objectifs:")
            for sub in s.sub_objectives:
                marker = "✓" if sub.status.is_terminal else "→" if sub.status == TaskStatus.running else "○"
                lines.append(f"  {marker} {sub.description} [{sub.status.value}]")
        if s.last_blocker:
            lines.append(f"BLOQUÉ: {s.last_blocker}")
        if s.next_useful_action:
            lines.append(f"Prochaine action: {s.next_useful_action}")
        if s.waiting_approval:
            lines.append(f"EN ATTENTE D'APPROBATION: {s.waiting_approval}")
        return "\n".join(lines)

    def to_dict(self) -> Dict[str, Any]:
        return self._state.model_dump(mode="json")

    # ── Persistance ──────────────────────────────────────────────────────────

    def _load(self) -> MissionState:
        if self._path.exists():
            try:
                data = json.loads(self._path.read_text(encoding="utf-8"))
                return MissionState.model_validate(data)
            except Exception as e:
                _log.warning("mission_state load failed: %s — reset", e)
        return MissionState()

    def _save(self):
        try:
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(self._state.model_dump(mode="json"), ensure_ascii=False, indent=2),
                encoding="utf-8"
            )
            tmp.replace(self._path)
        except Exception as e:
            _log.error("mission_state save failed: %s", e)
