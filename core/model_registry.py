"""Model Registry — catalogue de tous les modèles connus par Orion."""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

_log = logging.getLogger("orion.model_registry")

_DEFAULT_REGISTRY = Path(__file__).resolve().parent.parent / "data" / "models" / "registry.json"


class ModelSpec:
    """Spécification d'un modèle dans le registry."""

    __slots__ = (
        "id", "provider", "type", "installed", "enabled", "local",
        "ram_required_gb", "vram_required_gb", "context_tokens",
        "strengths", "score", "last_tested", "tags", "notes",
    )

    def __init__(self, data: Dict[str, Any]):
        self.id: str = data.get("id", "")
        self.provider: str = data.get("provider", "ollama")
        self.type: str = data.get("type", "general")
        self.installed: bool = data.get("installed", False)
        self.enabled: bool = data.get("enabled", True)
        self.local: bool = data.get("local", True)
        self.ram_required_gb: float = data.get("ram_required_gb", 0)
        self.vram_required_gb: float = data.get("vram_required_gb", 0)
        self.context_tokens: int = data.get("context_tokens", 4096)
        self.strengths: List[str] = data.get("strengths", [])
        self.score: float = data.get("score", 0.0)
        self.last_tested: Optional[str] = data.get("last_tested")
        self.tags: List[str] = data.get("tags", [])
        self.notes: str = data.get("notes", "")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id, "provider": self.provider, "type": self.type,
            "installed": self.installed, "enabled": self.enabled,
            "local": self.local, "ram_required_gb": self.ram_required_gb,
            "vram_required_gb": self.vram_required_gb,
            "context_tokens": self.context_tokens,
            "strengths": self.strengths, "score": self.score,
            "last_tested": self.last_tested, "tags": self.tags,
            "notes": self.notes,
        }

    def matches_task(self, task_type: str) -> bool:
        return task_type in self.strengths or task_type == self.type


class ModelRegistry:
    """Registre persistant de tous les modèles."""

    def __init__(self, path: Optional[Path] = None):
        self._path = path or _DEFAULT_REGISTRY
        self._models: Dict[str, ModelSpec] = {}
        self._load()

    def _load(self):
        if self._path.exists():
            try:
                data = json.loads(self._path.read_text(encoding="utf-8"))
                for entry in data.get("models", []):
                    spec = ModelSpec(entry)
                    if spec.id:
                        self._models[spec.id] = spec
                _log.info("model_registry: %d modèles chargés", len(self._models))
            except Exception as e:
                _log.error("model_registry load error: %s", e)

    def _save(self):
        self._path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "version": "1.0",
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "models": [m.to_dict() for m in self._models.values()],
        }
        self._path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

    def all(self) -> List[ModelSpec]:
        return list(self._models.values())

    def get(self, model_id: str) -> Optional[ModelSpec]:
        return self._models.get(model_id)

    def enabled(self) -> List[ModelSpec]:
        return [m for m in self._models.values() if m.enabled and m.installed]

    def by_provider(self, provider: str) -> List[ModelSpec]:
        return [m for m in self._models.values() if m.provider == provider]

    def by_type(self, task_type: str) -> List[ModelSpec]:
        return [m for m in self._models.values() if m.matches_task(task_type) and m.enabled and m.installed]

    def by_strength(self, strength: str) -> List[ModelSpec]:
        return [m for m in self._models.values() if strength in m.strengths and m.enabled and m.installed]

    def add(self, spec: ModelSpec) -> bool:
        if not spec.id:
            return False
        self._models[spec.id] = spec
        self._save()
        return True

    def update(self, model_id: str, updates: Dict[str, Any]) -> bool:
        spec = self._models.get(model_id)
        if not spec:
            return False
        for k, v in updates.items():
            if hasattr(spec, k):
                setattr(spec, k, v)
        self._save()
        return True

    def remove(self, model_id: str) -> bool:
        if model_id in self._models:
            del self._models[model_id]
            self._save()
            return True
        return False

    def set_score(self, model_id: str, score: float):
        spec = self._models.get(model_id)
        if spec:
            spec.score = round(score, 4)
            spec.last_tested = datetime.now(timezone.utc).isoformat()
            self._save()

    def set_installed(self, model_id: str, installed: bool):
        spec = self._models.get(model_id)
        if spec:
            spec.installed = installed
            self._save()

    async def sync_ollama(self, ollama_adapter) -> int:
        """Synchronise le registry avec les modèles Ollama installés."""
        try:
            installed = await ollama_adapter.list_models()
        except Exception as e:
            _log.warning("sync_ollama failed: %s", e)
            return 0
        installed_set = {m.split(":")[0] for m in installed}
        added = 0
        for name in installed:
            mid = name.split(":")[0]
            if mid not in self._models:
                spec = ModelSpec({
                    "id": mid, "provider": "ollama", "type": "general",
                    "installed": True, "enabled": True, "local": True,
                    "strengths": [], "score": 0.0,
                })
                self._models[mid] = spec
                added += 1
            else:
                self._models[mid].installed = True
        for mid, spec in self._models.items():
            if spec.provider == "ollama" and mid not in installed_set:
                spec.installed = False
        if added > 0:
            self._save()
            _log.info("sync_ollama: %d nouveaux modèles ajoutés", added)
        return added

    def stats(self) -> Dict[str, Any]:
        total = len(self._models)
        installed = sum(1 for m in self._models.values() if m.installed)
        enabled = sum(1 for m in self._models.values() if m.enabled and m.installed)
        by_provider = {}
        for m in self._models.values():
            by_provider[m.provider] = by_provider.get(m.provider, 0) + 1
        return {
            "total": total, "installed": installed, "enabled": enabled,
            "by_provider": by_provider,
        }
