"""
agent/projects.py — Mode projet vivant.

Orion suit les projets comme des entités vivantes:
- objectif
- fichiers
- décisions
- prochaines actions
- blocages
- historique utile
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.models import ProjectState

_log = logging.getLogger("orion.projects")


class ProjectManager:
    """Gère les projets vivants d'Orion."""

    def __init__(self, data_dir: Path):
        self._dir = data_dir
        self._dir.mkdir(parents=True, exist_ok=True)
        self._projects: Dict[str, ProjectState] = self._load_all()

    # ── CRUD ─────────────────────────────────────────────────────────────────

    def create(self, name: str, objective: str = "",
               files: Optional[List[str]] = None) -> ProjectState:
        project = ProjectState(
            name=name,
            objective=objective,
            files=files or [],
        )
        self._projects[project.id] = project
        self._save(project)
        _log.info("Projet créé: %s — %s", name, objective[:60])
        return project

    def get(self, project_id: str) -> Optional[ProjectState]:
        return self._projects.get(project_id)

    def get_by_name(self, name: str) -> Optional[ProjectState]:
        name_lower = name.lower()
        for p in self._projects.values():
            if p.name.lower() == name_lower:
                return p
        return None

    def update(self, project_id: str, **kwargs) -> Optional[ProjectState]:
        project = self._projects.get(project_id)
        if project is None:
            return None
        for k, v in kwargs.items():
            if hasattr(project, k):
                setattr(project, k, v)
        project.updated_at = datetime.now(timezone.utc)
        self._save(project)
        return project

    def delete(self, project_id: str) -> bool:
        if project_id in self._projects:
            del self._projects[project_id]
            path = self._dir / f"{project_id}.json"
            if path.exists():
                path.unlink()
            return True
        return False

    # ── Actions ──────────────────────────────────────────────────────────────

    def add_decision(self, project_id: str, decision: str, reason: str = ""):
        project = self._projects.get(project_id)
        if project is None:
            return
        project.decisions.append({
            "decision": decision,
            "reason": reason,
            "date": datetime.now(timezone.utc).isoformat(),
        })
        project.updated_at = datetime.now(timezone.utc)
        self._save(project)

    def add_next_action(self, project_id: str, action: str):
        project = self._projects.get(project_id)
        if project is None:
            return
        project.next_actions.append(action)
        project.updated_at = datetime.now(timezone.utc)
        self._save(project)

    def complete_action(self, project_id: str, action: str):
        project = self._projects.get(project_id)
        if project is None:
            return
        if action in project.next_actions:
            project.next_actions.remove(action)
            project.history.append({
                "event": "action_completed",
                "action": action,
                "date": datetime.now(timezone.utc).isoformat(),
            })
            project.updated_at = datetime.now(timezone.utc)
            self._save(project)

    def add_blocker(self, project_id: str, blocker: str):
        project = self._projects.get(project_id)
        if project is None:
            return
        project.blockers.append(blocker)
        project.updated_at = datetime.now(timezone.utc)
        self._save(project)

    def resolve_blocker(self, project_id: str, blocker: str):
        project = self._projects.get(project_id)
        if project is None:
            return
        if blocker in project.blockers:
            project.blockers.remove(blocker)
            project.history.append({
                "event": "blocker_resolved",
                "blocker": blocker,
                "date": datetime.now(timezone.utc).isoformat(),
            })
            project.updated_at = datetime.now(timezone.utc)
            self._save(project)

    def add_file(self, project_id: str, filepath: str):
        project = self._projects.get(project_id)
        if project and filepath not in project.files:
            project.files.append(filepath)
            project.updated_at = datetime.now(timezone.utc)
            self._save(project)

    def log_event(self, project_id: str, event: str, details: Optional[Dict] = None):
        project = self._projects.get(project_id)
        if project is None:
            return
        project.history.append({
            "event": event,
            "details": details or {},
            "date": datetime.now(timezone.utc).isoformat(),
        })
        # Garder l'historique gérable
        if len(project.history) > 100:
            project.history = project.history[-80:]
        project.updated_at = datetime.now(timezone.utc)
        self._save(project)

    # ── Requêtes ─────────────────────────────────────────────────────────────

    def list_all(self) -> List[ProjectState]:
        return sorted(self._projects.values(),
                      key=lambda p: p.updated_at, reverse=True)

    def list_active(self) -> List[ProjectState]:
        return [p for p in self._projects.values() if p.status == "active"]

    def get_context_block(self) -> str:
        """Bloc de contexte pour injection dans les prompts."""
        active = self.list_active()
        if not active:
            return ""
        lines = ["## Projets Actifs"]
        for p in active[:5]:
            lines.append(f"### {p.name}")
            if p.objective:
                lines.append(f"  Objectif: {p.objective}")
            if p.next_actions:
                lines.append(f"  Actions: {', '.join(p.next_actions[:3])}")
            if p.blockers:
                lines.append(f"  Blocages: {', '.join(p.blockers[:3])}")
        return "\n".join(lines)

    def get_project_summary(self, project_id: str) -> Optional[Dict[str, Any]]:
        project = self._projects.get(project_id)
        if project is None:
            return None
        return {
            "id": project.id,
            "name": project.name,
            "objective": project.objective,
            "status": project.status,
            "files_count": len(project.files),
            "decisions_count": len(project.decisions),
            "next_actions": project.next_actions,
            "blockers": project.blockers,
            "recent_history": project.history[-5:],
            "updated_at": project.updated_at.isoformat(),
        }

    # ── Persistance ──────────────────────────────────────────────────────────

    def _save(self, project: ProjectState):
        try:
            path = self._dir / f"{project.id}.json"
            tmp = path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(project.model_dump(mode="json"), ensure_ascii=False, indent=2),
                encoding="utf-8"
            )
            tmp.replace(path)
        except Exception as e:
            _log.error("save project %s failed: %s", project.id, e)

    def _load_all(self) -> Dict[str, ProjectState]:
        projects = {}
        for p in self._dir.glob("*.json"):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                proj = ProjectState.model_validate(data)
                projects[proj.id] = proj
            except Exception as e:
                _log.warning("load project %s failed: %s", p.name, e)
        if projects:
            _log.info("Chargé %d projets", len(projects))
        return projects
