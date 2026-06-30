"""
agent/project.py — Projets hardware persistants pour Orion.

Chaque HardwareProject regroupe des AgentTask, une BOM, et des artefacts
(fichiers STEP/STL/PNG). Suit le même pattern de persistance que GoalStore.

Fichier : ROOT/data/projects/projects.json
"""
from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

HOME_DIR = Path.home().resolve()
ROOT_DIR = HOME_DIR / "Orion"
PROJECTS_FILE = ROOT_DIR / "data" / "projects" / "projects.json"

_BOM_FIELDS = frozenset({
    "ref", "name", "quantity", "unit_price", "currency",
    "supplier", "url", "status", "notes", "mpn", "updated_at",
})
_PROJECT_FIELDS = frozenset({
    "id", "name", "description", "status", "goal_ids", "task_ids",
    "artifacts", "working_dir", "spec_doc", "phase", "notes",
    "created_at", "updated_at",
})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class BOMEntry:
    """Composant dans la Bill of Materials d'un projet hardware."""
    ref:        str            # Référence interne (ex: "R1", "U2", "VCM1")
    name:       str            # Nom commercial (ex: "ATmega328P-AU")
    quantity:   int   = 1
    unit_price: float = 0.0
    currency:   str   = "EUR"
    supplier:   str   = ""     # "LCSC" | "Mouser" | "DigiKey" | ...
    url:        str   = ""
    status:     str   = "needed"  # needed | ordered | received | installed
    notes:      str   = ""
    mpn:        str   = ""     # Manufacturer Part Number
    updated_at: str   = field(default_factory=_now)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ref":        self.ref,
            "name":       self.name,
            "quantity":   self.quantity,
            "unit_price": self.unit_price,
            "currency":   self.currency,
            "supplier":   self.supplier,
            "url":        self.url,
            "status":     self.status,
            "notes":      self.notes,
            "mpn":        self.mpn,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "BOMEntry":
        return cls(**{k: v for k, v in d.items() if k in _BOM_FIELDS})


@dataclass
class HardwareProject:
    """Projet hardware avec BOM, tâches agent, et artefacts 3D."""
    id:          str
    name:        str
    description: str
    status:      str  = "planning"    # planning | active | blocked | done | archived
    goal_ids:    List[str] = field(default_factory=list)   # liens GoalStore
    task_ids:    List[str] = field(default_factory=list)   # liens TaskStore
    bom:         List[BOMEntry] = field(default_factory=list)
    artifacts:   List[str] = field(default_factory=list)   # chemins relatifs ROOT_DIR
    working_dir: str  = ""
    spec_doc:    str  = ""            # chemin vers le doc de spec (PDF/MD)
    phase:       str  = "conception"  # conception | prototypage | test | production
    notes:       List[str] = field(default_factory=list)
    created_at:  str  = field(default_factory=_now)
    updated_at:  str  = field(default_factory=_now)

    def touch(self) -> None:
        self.updated_at = _now()

    @property
    def artifacts_dir(self) -> Path:
        return ROOT_DIR / "data" / "projects" / self.id / "artifacts"

    def bom_total(self) -> float:
        return sum(e.unit_price * e.quantity for e in self.bom)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id":          self.id,
            "name":        self.name,
            "description": self.description,
            "status":      self.status,
            "goal_ids":    self.goal_ids,
            "task_ids":    self.task_ids,
            "bom":         [e.to_dict() for e in self.bom],
            "artifacts":   self.artifacts,
            "working_dir": self.working_dir,
            "spec_doc":    self.spec_doc,
            "phase":       self.phase,
            "notes":       self.notes,
            "created_at":  self.created_at,
            "updated_at":  self.updated_at,
            "bom_total":   self.bom_total(),
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "HardwareProject":
        bom_raw = d.get("bom", [])
        p = cls(**{k: v for k, v in d.items() if k in _PROJECT_FIELDS})
        p.bom = [BOMEntry.from_dict(b) for b in bom_raw]
        return p


class ProjectStore:
    """
    Persistance JSON atomique pour les projets hardware.
    Pattern identique à GoalStore : écriture via .tmp → replace().
    """

    def __init__(self, path: Path = PROJECTS_FILE):
        self._path = path
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()
        self._projects: Dict[str, HardwareProject] = {}
        self._load()

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            for d in data.get("projects", []):
                p = HardwareProject.from_dict(d)
                self._projects[p.id] = p
        except Exception:
            pass

    def _save(self) -> None:
        tmp = self._path.with_suffix(".tmp")
        try:
            tmp.write_text(
                json.dumps(
                    {"projects": [p.to_dict() for p in self._projects.values()]},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            tmp.replace(self._path)
        except Exception:
            pass

    # ── API publique ──────────────────────────────────────────────────────────

    async def add(
        self,
        name: str,
        description: str,
        phase: str = "conception",
    ) -> HardwareProject:
        pid = str(uuid.uuid4())[:12]
        p = HardwareProject(
            id=pid,
            name=name,
            description=description,
            phase=phase,
            working_dir=f"data/projects/{pid}",
        )
        p.artifacts_dir.mkdir(parents=True, exist_ok=True)
        async with self._lock:
            self._projects[p.id] = p
            self._save()
        return p

    def get(self, project_id: str) -> Optional[HardwareProject]:
        return self._projects.get(project_id)

    async def update(
        self,
        project_id: str,
        *,
        name:        Optional[str] = None,
        description: Optional[str] = None,
        status:      Optional[str] = None,
        phase:       Optional[str] = None,
        spec_doc:    Optional[str] = None,
    ) -> Optional[HardwareProject]:
        p = self._projects.get(project_id)
        if p is None:
            return None
        async with self._lock:
            if name        is not None: p.name        = name
            if description is not None: p.description = description
            if status      is not None: p.status      = status
            if phase       is not None: p.phase       = phase
            if spec_doc    is not None: p.spec_doc    = spec_doc
            p.touch()
            self._save()
        return p

    def list_all(self, status_filter: Optional[str] = None) -> List[Dict[str, Any]]:
        projects = sorted(
            self._projects.values(),
            key=lambda x: x.updated_at,
            reverse=True,
        )
        if status_filter:
            projects = [p for p in projects if p.status == status_filter]
        return [p.to_dict() for p in projects]

    async def add_task(self, project_id: str, task_id: str) -> Optional[HardwareProject]:
        p = self._projects.get(project_id)
        if p is None:
            return None
        async with self._lock:
            if task_id not in p.task_ids:
                p.task_ids.append(task_id)
            p.touch()
            self._save()
        return p

    async def add_bom_entry(
        self, project_id: str, entry: BOMEntry
    ) -> Optional[HardwareProject]:
        p = self._projects.get(project_id)
        if p is None:
            return None
        async with self._lock:
            refs = {e.ref: i for i, e in enumerate(p.bom)}
            if entry.ref in refs:
                p.bom[refs[entry.ref]] = entry
            else:
                p.bom.append(entry)
            p.touch()
            self._save()
        return p

    async def update_bom_entry(
        self, project_id: str, ref: str, **kwargs: Any
    ) -> Optional[HardwareProject]:
        p = self._projects.get(project_id)
        if p is None:
            return None
        async with self._lock:
            for entry in p.bom:
                if entry.ref == ref:
                    for k, v in kwargs.items():
                        if hasattr(entry, k):
                            setattr(entry, k, v)
                    entry.updated_at = _now()
                    break
            p.touch()
            self._save()
        return p

    async def add_artifact(
        self, project_id: str, artifact_path: str
    ) -> Optional[HardwareProject]:
        p = self._projects.get(project_id)
        if p is None:
            return None
        async with self._lock:
            rel = artifact_path
            try:
                rel = str(Path(artifact_path).relative_to(ROOT_DIR))
            except ValueError:
                pass
            if rel not in p.artifacts:
                p.artifacts.append(rel)
            p.touch()
            self._save()
        return p

    async def add_note(self, project_id: str, note: str) -> Optional[HardwareProject]:
        p = self._projects.get(project_id)
        if p is None:
            return None
        async with self._lock:
            p.notes.append(f"[{_now()[:10]}] {note[:500]}")
            p.notes = p.notes[-100:]
            p.touch()
            self._save()
        return p
