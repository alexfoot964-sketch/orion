"""Model Scout — découverte de nouveaux modèles compatibles."""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

from .model_registry import ModelRegistry, ModelSpec

_log = logging.getLogger("orion.model_scout")

_DISCOVERED_PATH = Path(__file__).resolve().parent.parent / "data" / "models" / "discovered.jsonl"
_OLLAMA_LIBRARY_URL = "http://127.0.0.1:11434/api/tags"


class DiscoveredModel:
    """Modèle découvert, pas encore validé."""

    def __init__(self, data: Dict[str, Any]):
        self.name: str = data.get("name", "")
        self.provider: str = data.get("provider", "ollama")
        self.size_gb: float = data.get("size_gb", 0)
        self.type: str = data.get("type", "general")
        self.quantization: str = data.get("quantization", "")
        self.context_tokens: int = data.get("context_tokens", 4096)
        self.license: str = data.get("license", "")
        self.usage: str = data.get("usage", "")
        self.ram_required_gb: float = data.get("ram_required_gb", 0)
        self.vram_required_gb: float = data.get("vram_required_gb", 0)
        self.source: str = data.get("source", "")
        self.discovered_at: str = data.get("discovered_at", datetime.now(timezone.utc).isoformat())
        self.approved: bool = data.get("approved", False)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name, "provider": self.provider,
            "size_gb": self.size_gb, "type": self.type,
            "quantization": self.quantization,
            "context_tokens": self.context_tokens,
            "license": self.license, "usage": self.usage,
            "ram_required_gb": self.ram_required_gb,
            "vram_required_gb": self.vram_required_gb,
            "source": self.source, "discovered_at": self.discovered_at,
            "approved": self.approved,
        }


# Inférence type depuis le nom
_TYPE_PATTERNS = [
    (r"code|coder|starcoder|deepseek-coder|codellama", "code"),
    (r"vision|llava|moondream|bakllava", "vision"),
    (r"embed|nomic|bge|mxbai", "embedding"),
    (r"math|wizard-math", "math"),
    (r"uncensor", "uncensored"),
]


def _infer_type(name: str) -> str:
    low = name.lower()
    for pattern, typ in _TYPE_PATTERNS:
        if re.search(pattern, low):
            return typ
    return "general"


def _estimate_ram(size_gb: float) -> float:
    return round(size_gb * 1.2 + 1.0, 1)


class ModelScout:
    """Découvre des modèles sur Ollama (et plus tard HuggingFace)."""

    def __init__(self, registry: ModelRegistry, ollama_base: str = "http://127.0.0.1:11434"):
        self._registry = registry
        self._ollama_base = ollama_base
        _DISCOVERED_PATH.parent.mkdir(parents=True, exist_ok=True)

    async def discover_ollama_installed(self) -> List[DiscoveredModel]:
        """Liste les modèles Ollama installés localement."""
        discovered = []
        try:
            async with httpx.AsyncClient(timeout=10) as http:
                r = await http.get(f"{self._ollama_base}/api/tags")
                r.raise_for_status()
                data = r.json()
                for m in data.get("models", []):
                    name = m.get("name", "")
                    size_bytes = m.get("size", 0)
                    size_gb = round(size_bytes / (1024 ** 3), 2)
                    dm = DiscoveredModel({
                        "name": name.split(":")[0],
                        "provider": "ollama",
                        "size_gb": size_gb,
                        "type": _infer_type(name),
                        "quantization": self._extract_quant(m),
                        "ram_required_gb": _estimate_ram(size_gb),
                        "vram_required_gb": round(size_gb * 0.9, 1),
                        "source": "ollama_local",
                    })
                    discovered.append(dm)
        except Exception as e:
            _log.warning("discover_ollama error: %s", e)
        return discovered

    async def discover_ollama_library(self, query: str = "", limit: int = 20) -> List[DiscoveredModel]:
        """Cherche dans la bibliothèque Ollama en ligne."""
        discovered = []
        try:
            async with httpx.AsyncClient(timeout=15) as http:
                url = "https://ollama.com/api/models"
                params = {"limit": limit}
                if query:
                    params["q"] = query
                r = await http.get(url, params=params)
                if r.status_code == 200:
                    data = r.json()
                    for m in (data if isinstance(data, list) else data.get("models", [])):
                        name = m.get("name", "") if isinstance(m, dict) else str(m)
                        dm = DiscoveredModel({
                            "name": name,
                            "provider": "ollama",
                            "type": _infer_type(name),
                            "source": "ollama_library",
                        })
                        discovered.append(dm)
        except Exception as e:
            _log.debug("discover_ollama_library: %s", e)
        return discovered

    def _extract_quant(self, model_info: Dict) -> str:
        details = model_info.get("details", {})
        quant = details.get("quantization_level", "")
        return quant

    def save_discovered(self, models: List[DiscoveredModel]):
        """Sauvegarde les modèles découverts."""
        try:
            with open(_DISCOVERED_PATH, "a", encoding="utf-8") as f:
                for m in models:
                    f.write(json.dumps(m.to_dict(), ensure_ascii=False) + "\n")
        except Exception as e:
            _log.error("save_discovered error: %s", e)

    def get_discovered(self, limit: int = 100) -> List[Dict]:
        """Lit les modèles découverts."""
        if not _DISCOVERED_PATH.exists():
            return []
        results = []
        try:
            for line in _DISCOVERED_PATH.read_text(encoding="utf-8").strip().splitlines():
                results.append(json.loads(line))
        except Exception:
            pass
        return results[-limit:]

    async def auto_discover_and_register(self) -> int:
        """Découvre les modèles Ollama installés et les ajoute au registry."""
        models = await self.discover_ollama_installed()
        added = 0
        for dm in models:
            if not self._registry.get(dm.name):
                spec = ModelSpec({
                    "id": dm.name, "provider": dm.provider,
                    "type": dm.type, "installed": True, "enabled": True,
                    "local": True, "ram_required_gb": dm.ram_required_gb,
                    "vram_required_gb": dm.vram_required_gb,
                    "context_tokens": dm.context_tokens,
                    "strengths": [dm.type] if dm.type != "general" else ["chat", "general"],
                })
                self._registry.add(spec)
                added += 1
        if models:
            self.save_discovered(models)
        return added
