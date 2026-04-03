"""
agent/task.py — Modèle de tâche agent et persistance JSON.
"""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


# ── Modèle ────────────────────────────────────────────────────────────────────

@dataclass
class AgentTask:
    id:           str        = field(default_factory=lambda: str(uuid.uuid4())[:8])
    goal:         str        = ""
    steps:        List[str]  = field(default_factory=list)
    current_step: int        = 0
    results:      List[str]  = field(default_factory=list)
    status:       str        = "pending"   # pending / running / done / failed / stopped
    retries:      int        = 0
    max_retries:  int        = 3
    created_at:   str        = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    updated_at:   str        = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    error:        Optional[str] = None
    error_history: List[Dict[str, Any]] = field(default_factory=list)
    done_criteria: List[str] = field(default_factory=list)
    done_verified: Optional[bool] = None
    done_evidence: str = ""
    max_duration_sec: int = 900
    max_steps_total: int = 80
    max_replans: int = 3

    # Statuts terminaux
    TERMINAL = {"done", "failed", "stopped"}

    @property
    def is_terminal(self) -> bool:
        return self.status in self.TERMINAL

    @property
    def progress(self) -> str:
        if not self.steps:
            return "0/0"
        return f"{self.current_step}/{len(self.steps)}"

    def touch(self):
        self.updated_at = datetime.now(timezone.utc).isoformat()

    def to_dict(self) -> Dict:
        return {
            "id":           self.id,
            "goal":         self.goal,
            "steps":        self.steps,
            "current_step": self.current_step,
            "results":      self.results,
            "status":       self.status,
            "retries":      self.retries,
            "max_retries":  self.max_retries,
            "created_at":   self.created_at,
            "updated_at":   self.updated_at,
            "error":        self.error,
            "error_history": self.error_history,
            "done_criteria": self.done_criteria,
            "done_verified": self.done_verified,
            "done_evidence": self.done_evidence,
            "max_duration_sec": self.max_duration_sec,
            "max_steps_total": self.max_steps_total,
            "max_replans": self.max_replans,
            "progress":     self.progress,
        }

    @classmethod
    def from_dict(cls, d: Dict) -> "AgentTask":
        fields = {
            "id", "goal", "steps", "current_step", "results",
                "status", "retries", "max_retries", "created_at", "updated_at", "error",
                "error_history", "done_criteria", "done_verified", "done_evidence",
                "max_duration_sec", "max_steps_total", "max_replans",
        }
        return cls(**{k: v for k, v in d.items() if k in fields})


# ── Persistance ───────────────────────────────────────────────────────────────

class TaskStore:
    """Stockage JSON des tâches agent (une par fichier dans tasks/)."""

    def __init__(self, tasks_dir: Path):
        self._dir = tasks_dir
        self._dir.mkdir(parents=True, exist_ok=True)

    def _path(self, task_id: str) -> Path:
        return self._dir / f"{task_id}.json"

    def save(self, task: AgentTask):
        task.touch()
        tmp = self._path(task.id).with_suffix(".tmp")
        tmp.write_text(json.dumps(task.to_dict(), ensure_ascii=False, indent=2),
                       encoding="utf-8")
        tmp.replace(self._path(task.id))

    def load(self, task_id: str) -> Optional[AgentTask]:
        p = self._path(task_id)
        if not p.exists():
            return None
        try:
            return AgentTask.from_dict(json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            return None

    def list_all(self, limit: int = 50) -> List[Dict]:
        tasks = []
        for p in sorted(self._dir.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True)[:limit]:
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                tasks.append({k: d.get(k) for k in
                               ("id", "goal", "status", "progress", "created_at", "updated_at")})
            except Exception:
                pass
        return tasks

    def delete(self, task_id: str) -> bool:
        p = self._path(task_id)
        if p.exists():
            p.unlink()
            return True
        return False
