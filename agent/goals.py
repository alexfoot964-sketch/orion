"""
agent/goals.py — Objectifs long-terme persistants.

Un Goal regroupe plusieurs AgentTask et suit une progression globale.
Persistance : ROOT/data/agent/goals.json
"""
from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

HOME_DIR = Path.home().resolve()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class Goal:
    id:            str
    title:         str
    description:   str
    status:        str = "active"      # active / done / paused
    progress_pct:  int = 0
    linked_tasks:  List[str] = field(default_factory=list)
    notes:         List[str] = field(default_factory=list)
    created_at:    str = field(default_factory=_now)
    updated_at:    str = field(default_factory=_now)
    deadline_iso:  Optional[str] = None  # ISO 8601, ex: "2026-07-01T00:00:00+00:00"

    def touch(self):
        self.updated_at = _now()

    def to_dict(self) -> Dict:
        return {
            "id":           self.id,
            "title":        self.title,
            "description":  self.description,
            "status":       self.status,
            "progress_pct": self.progress_pct,
            "linked_tasks": self.linked_tasks,
            "notes":        self.notes,
            "created_at":   self.created_at,
            "updated_at":   self.updated_at,
            "deadline_iso": self.deadline_iso,
        }

    @classmethod
    def from_dict(cls, d: Dict) -> "Goal":
        return cls(
            id           = d.get("id", str(uuid.uuid4())),
            title        = d.get("title", ""),
            description  = d.get("description", ""),
            status       = d.get("status", "active"),
            progress_pct = int(d.get("progress_pct", 0)),
            linked_tasks = d.get("linked_tasks", []),
            notes        = d.get("notes", []),
            created_at   = d.get("created_at", _now()),
            updated_at   = d.get("updated_at", _now()),
            deadline_iso = d.get("deadline_iso"),
        )


class GoalStore:
    def __init__(self, path: Path):
        self._path = path
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()
        self._goals: Dict[str, Goal] = {}
        self._load()

    def _load(self):
        if not self._path.exists():
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            for d in data.get("goals", []):
                g = Goal.from_dict(d)
                self._goals[g.id] = g
        except Exception:
            pass

    def _save(self):
        tmp = self._path.with_suffix(".tmp")
        try:
            tmp.write_text(
                json.dumps(
                    {"goals": [g.to_dict() for g in self._goals.values()]},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            tmp.replace(self._path)
        except Exception:
            pass

    # ── API ───────────────────────────────────────────────────────────────────

    async def add(self, title: str, description: str, deadline_iso: Optional[str] = None) -> Goal:
        g = Goal(id=str(uuid.uuid4()), title=title, description=description, deadline_iso=deadline_iso)
        async with self._lock:
            self._goals[g.id] = g
            self._save()
        return g

    def get(self, goal_id: str) -> Optional[Goal]:
        return self._goals.get(goal_id)

    async def update(
        self,
        goal_id: str,
        title:        Optional[str] = None,
        description:  Optional[str] = None,
        status:       Optional[str] = None,
        progress_pct: Optional[int] = None,
    ) -> Optional[Goal]:
        g = self._goals.get(goal_id)
        if g is None:
            return None
        async with self._lock:
            if title        is not None: g.title        = title
            if description  is not None: g.description  = description
            if status       is not None: g.status       = status
            if progress_pct is not None: g.progress_pct = max(0, min(100, progress_pct))
            g.touch()
            self._save()
        return g

    async def delete(self, goal_id: str) -> bool:
        async with self._lock:
            if goal_id not in self._goals:
                return False
            del self._goals[goal_id]
            self._save()
        return True

    async def link_task(self, goal_id: str, task_id: str) -> Optional[Goal]:
        g = self._goals.get(goal_id)
        if g is None:
            return None
        async with self._lock:
            if task_id not in g.linked_tasks:
                g.linked_tasks.append(task_id)
            g.touch()
            self._save()
        return g

    async def add_note(self, goal_id: str, note: str) -> Optional[Goal]:
        g = self._goals.get(goal_id)
        if g is None:
            return None
        async with self._lock:
            g.notes.append(f"[{_now()[:10]}] {note[:500]}")
            g.notes = g.notes[-50:]  # max 50 notes
            g.touch()
            self._save()
        return g

    def list_all(self) -> List[Dict]:
        return [g.to_dict() for g in sorted(
            self._goals.values(),
            key=lambda x: x.updated_at, reverse=True,
        )]

    def get_overdue_goals(self) -> List[Dict]:
        """Retourne les goals dont la deadline est passée et dont la progression est < 100%."""
        now = _now()
        overdue = []
        for g in self._goals.values():
            if g.status in ("done", "paused"):
                continue
            if not g.deadline_iso:
                continue
            if g.deadline_iso < now and g.progress_pct < 100:
                overdue.append(g.to_dict())
        return overdue

    async def on_task_done(self, task_id: str, task_store: Optional[Any] = None):
        """Appelé quand une AgentTask passe en 'done' — met à jour les Goals liés."""
        for g in list(self._goals.values()):
            if task_id not in g.linked_tasks or g.status == "done":
                continue
            total = len(g.linked_tasks)
            if total == 0:
                continue
            async with self._lock:
                if task_store is not None:
                    # Compte les tâches réellement terminées
                    done_count = 0
                    for tid in g.linked_tasks:
                        try:
                            t = task_store.load(tid)
                            if t is not None and getattr(t, "status", "") == "done":
                                done_count += 1
                        except Exception:
                            pass
                    g.progress_pct = min(100, int(done_count * 100 / total))
                else:
                    # Fallback heuristique si task_store indisponible
                    increment = max(1, 100 // total)
                    g.progress_pct = min(100, g.progress_pct + increment)
                if g.progress_pct >= 100:
                    g.status = "done"
                g.touch()
                self._save()
