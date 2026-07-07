"""
core/task_lifecycle.py — Gestion du cycle de vie strict des tâches.

Chaque tâche passe par: created → planned → running → verifying → done/failed → learned
Pas de raccourci. Pas de skip.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .models import ManagedTask, TaskStatus, TaskEvent

_log = logging.getLogger("orion.lifecycle")


class TaskLifecycleManager:
    """Gère le cycle de vie de toutes les tâches Orion."""

    def __init__(self, tasks_dir: Path, on_transition: Optional[Callable] = None):
        self._dir = tasks_dir
        self._dir.mkdir(parents=True, exist_ok=True)
        self._tasks: Dict[str, ManagedTask] = {}
        self._on_transition = on_transition
        self._load_active()

    # ── Création ─────────────────────────────────────────────────────────────

    def create(self, goal: str) -> ManagedTask:
        """Crée une nouvelle tâche en état 'created'."""
        task = ManagedTask(goal=goal)
        self._tasks[task.id] = task
        self._save(task)
        _log.info("Tâche créée: %s — %s", task.id, goal[:60])
        return task

    # ── Transitions ──────────────────────────────────────────────────────────

    def plan(self, task_id: str, steps: List[str]) -> ManagedTask:
        """Transition created → planned avec un plan."""
        task = self._get(task_id)
        task.plan = steps
        task.transition(TaskStatus.planned, reason=f"{len(steps)} étapes planifiées")
        self._save(task)
        self._notify(task, "planned")
        return task

    def start(self, task_id: str) -> ManagedTask:
        """Transition planned → running."""
        task = self._get(task_id)
        task.transition(TaskStatus.running, reason="exécution démarrée")
        self._save(task)
        self._notify(task, "running")
        return task

    def request_approval(self, task_id: str, what: str) -> ManagedTask:
        """Transition → waiting_approval."""
        task = self._get(task_id)
        task.transition(TaskStatus.waiting_approval, reason=f"approbation requise: {what}")
        self._save(task)
        self._notify(task, "waiting_approval")
        return task

    def approve(self, task_id: str) -> ManagedTask:
        """Transition waiting_approval → running."""
        task = self._get(task_id)
        task.transition(TaskStatus.running, reason="approbation reçue")
        self._save(task)
        self._notify(task, "running")
        return task

    def begin_verification(self, task_id: str) -> ManagedTask:
        """Transition running → verifying."""
        task = self._get(task_id)
        task.transition(TaskStatus.verifying, reason="vérification en cours")
        self._save(task)
        self._notify(task, "verifying")
        return task

    def complete(self, task_id: str, evidence: str = "") -> ManagedTask:
        """Transition verifying → done."""
        task = self._get(task_id)
        task.transition(TaskStatus.done, reason="vérification passée", evidence=evidence)
        self._save(task)
        self._notify(task, "done")
        return task

    def fail(self, task_id: str, reason: str) -> ManagedTask:
        """Transition → failed."""
        task = self._get(task_id)
        task.error = reason
        task.transition(TaskStatus.failed, reason=reason)
        self._save(task)
        self._notify(task, "failed")
        return task

    def learn(self, task_id: str, lessons: List[str]) -> ManagedTask:
        """Transition done/failed → learned."""
        task = self._get(task_id)
        task.lessons_learned = lessons
        task.transition(TaskStatus.learned, reason=f"{len(lessons)} leçons extraites")
        self._save(task)
        self._notify(task, "learned")
        return task

    def retry(self, task_id: str, new_plan: List[str]) -> ManagedTask:
        """Transition failed → planned pour retry."""
        task = self._get(task_id)
        task.plan = new_plan
        task.current_step = 0
        task.results = []
        task.error = None
        task.transition(TaskStatus.planned, reason="retry avec nouveau plan")
        self._save(task)
        self._notify(task, "planned")
        return task

    def add_step_result(self, task_id: str, result: str):
        """Ajoute un résultat d'étape."""
        task = self._get(task_id)
        task.add_result(result)
        self._save(task)

    def add_verification(self, task_id: str, check: Dict[str, Any]):
        """Ajoute un résultat de vérification."""
        task = self._get(task_id)
        task.verification_results.append(check)
        self._save(task)

    # ── Requêtes ─────────────────────────────────────────────────────────────

    def get(self, task_id: str) -> Optional[ManagedTask]:
        return self._tasks.get(task_id)

    def list_active(self) -> List[ManagedTask]:
        return [t for t in self._tasks.values() if t.status.is_active]

    def list_recent(self, limit: int = 20) -> List[ManagedTask]:
        tasks = sorted(self._tasks.values(), key=lambda t: t.updated_at, reverse=True)
        return tasks[:limit]

    def stats(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for t in self._tasks.values():
            counts[t.status.value] = counts.get(t.status.value, 0) + 1
        return counts

    # ── Interne ──────────────────────────────────────────────────────────────

    def _get(self, task_id: str) -> ManagedTask:
        task = self._tasks.get(task_id)
        if task is None:
            task = self._load_one(task_id)
        if task is None:
            raise ValueError(f"Tâche inconnue: {task_id}")
        return task

    def _notify(self, task: ManagedTask, new_status: str):
        if self._on_transition:
            try:
                self._on_transition(task, new_status)
            except Exception as e:
                _log.warning("on_transition callback failed: %s", e)

    def _save(self, task: ManagedTask):
        try:
            path = self._dir / f"{task.id}.json"
            tmp = path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(task.model_dump(mode="json"), ensure_ascii=False, indent=2),
                encoding="utf-8"
            )
            tmp.replace(path)
        except Exception as e:
            _log.error("save task %s failed: %s", task.id, e)

    def _load_one(self, task_id: str) -> Optional[ManagedTask]:
        path = self._dir / f"{task_id}.json"
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            task = ManagedTask.model_validate(data)
            self._tasks[task.id] = task
            return task
        except Exception as e:
            _log.warning("load task %s failed: %s", task_id, e)
            return None

    def _load_active(self):
        """Charge les tâches actives au démarrage."""
        count = 0
        for p in self._dir.glob("*.json"):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                task = ManagedTask.model_validate(data)
                if task.status.is_active:
                    self._tasks[task.id] = task
                    count += 1
            except Exception:
                continue
        if count > 0:
            _log.info("Chargé %d tâches actives", count)
