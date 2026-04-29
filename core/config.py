"""
core/config.py — Configuration des modèles et règles de routing.

Charge orion_config.json, expose OrionConfig avec:
    - models         : Dict[str, ModelSpec]
    - rules          : List[RouteRule]
    - default_model  : str
    - apply_gpu_profile(name) : auto-écrase les modèles si GPU détecté
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List


# Modèles par défaut si orion_config.json est absent ou invalide
DEFAULT_MODELS: Dict[str, Dict] = {
    "fast":          {"name": "llama3.2:3b",       "timeout": 30},
    "general":       {"name": "llama3:latest",      "timeout": 60},
    "reasoning":     {"name": "llama3:latest",      "timeout": 90},
    "creative":      {"name": "gemma:7b",           "timeout": 90},
    "code":          {"name": "codellama:latest",   "timeout": 120},
    "conversational":{"name": "neural-chat:latest", "timeout": 60},
    "lightweight":   {"name": "gemma:2b",           "timeout": 30},
}


@dataclass
class ModelSpec:
    name: str
    timeout: int
    description: str = ""


@dataclass
class RouteRule:
    key: str
    model: str
    priority: int
    keywords: List[str] = field(default_factory=list)


class OrionConfig:
    def __init__(self, path: Path):
        self._path = path
        self._models: Dict[str, ModelSpec] = {}
        self._rules: List[RouteRule] = []
        self._default: str = "fast"
        self._profile_triggers: List[str] = []
        self.load()

    def load(self) -> None:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            self._models = {
                k: ModelSpec(
                    name=v["name"],
                    timeout=v.get("timeout", 60),
                    description=v.get("description", ""),
                )
                for k, v in data.get("models", {}).items()
            }
            self._rules = sorted(
                [
                    RouteRule(
                        key=k,
                        model=v["model"],
                        priority=v["priority"],
                        keywords=v["keywords"],
                    )
                    for k, v in data.get("routing", {}).items()
                ],
                key=lambda r: r.priority,
                reverse=True,
            )
            self._default = data.get("default_model", "fast")
            self._profile_triggers = data.get("profile_extraction", {}).get("triggers", [])
        except Exception as e:
            print(f"[config] erreur chargement: {e} — fallback hardcodé")
            self._models = {
                k: ModelSpec(name=v["name"], timeout=v["timeout"])
                for k, v in DEFAULT_MODELS.items()
            }
            self._rules = []
            self._default = "fast"

    def reload(self) -> None:
        self.load()

    @property
    def models(self) -> Dict[str, ModelSpec]:
        return self._models

    @property
    def rules(self) -> List[RouteRule]:
        return self._rules

    @property
    def default_model(self) -> str:
        return self._default

    @property
    def profile_triggers(self) -> List[str]:
        return self._profile_triggers

    def get_model(self, key: str) -> ModelSpec:
        return self._models.get(
            key,
            self._models.get(
                self._default,
                ModelSpec(name="llama3.2:3b", timeout=30),
            ),
        )

    def apply_gpu_profile(self, profile_name: str) -> List[str]:
        """Applique un profil GPU depuis _gpu_profiles. Retourne les clés modifiées."""
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            profiles = data.get("_gpu_profiles", {})
            profile = profiles.get(profile_name)
            if not profile:
                return []
            changed = []
            for role, model_name in profile.items():
                if role in self._models:
                    old = self._models[role].name
                    if old != model_name:
                        self._models[role] = ModelSpec(
                            name=model_name,
                            timeout=self._models[role].timeout,
                            description=self._models[role].description,
                        )
                        changed.append(f"{role}: {old} → {model_name}")
            return changed
        except Exception:
            return []
