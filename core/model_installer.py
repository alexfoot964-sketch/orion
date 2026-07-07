"""Model Installer — installation/suppression de modèles Ollama."""
from __future__ import annotations

import json
import logging
from typing import Any, AsyncGenerator, Dict, List, Optional

import httpx

from .model_registry import ModelRegistry, ModelSpec
from .model_scout import ModelScout

_log = logging.getLogger("orion.model_installer")


class ModelInstaller:
    """Gère l'installation et la suppression de modèles Ollama."""

    def __init__(self, registry: ModelRegistry, ollama_base: str = "http://127.0.0.1:11434"):
        self._registry = registry
        self._ollama_base = ollama_base

    async def list_installed(self) -> List[str]:
        """Liste les modèles installés via Ollama API."""
        try:
            async with httpx.AsyncClient(timeout=10) as http:
                r = await http.get(f"{self._ollama_base}/api/tags")
                r.raise_for_status()
                return [m["name"] for m in r.json().get("models", [])]
        except Exception as e:
            _log.error("list_installed error: %s", e)
            return []

    async def install_model(self, model_id: str) -> Dict[str, Any]:
        """Installe un modèle via ollama pull."""
        _log.info("installing model: %s", model_id)
        try:
            async with httpx.AsyncClient(timeout=600) as http:
                r = await http.post(
                    f"{self._ollama_base}/api/pull",
                    json={"name": model_id, "stream": False},
                    timeout=600,
                )
                if r.status_code == 200:
                    self._registry.set_installed(model_id, True)
                    if not self._registry.get(model_id):
                        from .model_scout import _infer_type, _estimate_ram
                        spec = ModelSpec({
                            "id": model_id.split(":")[0],
                            "provider": "ollama",
                            "type": _infer_type(model_id),
                            "installed": True, "enabled": True, "local": True,
                            "strengths": [_infer_type(model_id)],
                        })
                        self._registry.add(spec)
                    return {"ok": True, "model": model_id, "status": "installed"}
                return {"ok": False, "model": model_id, "error": f"HTTP {r.status_code}"}
        except Exception as e:
            return {"ok": False, "model": model_id, "error": str(e)}

    async def install_stream(self, model_id: str) -> AsyncGenerator[Dict[str, Any], None]:
        """Installe un modèle avec streaming de progression."""
        _log.info("installing model (stream): %s", model_id)
        try:
            async with httpx.AsyncClient(timeout=600) as http:
                async with http.stream(
                    "POST", f"{self._ollama_base}/api/pull",
                    json={"name": model_id, "stream": True},
                    timeout=600,
                ) as r:
                    async for line in r.aiter_lines():
                        if line.strip():
                            try:
                                data = json.loads(line)
                                yield data
                            except json.JSONDecodeError:
                                pass
            self._registry.set_installed(model_id, True)
            yield {"status": "done", "model": model_id}
        except Exception as e:
            yield {"status": "error", "model": model_id, "error": str(e)}

    async def remove_model(self, model_id: str) -> Dict[str, Any]:
        """Supprime un modèle via ollama delete."""
        _log.info("removing model: %s", model_id)
        try:
            async with httpx.AsyncClient(timeout=30) as http:
                r = await http.delete(
                    f"{self._ollama_base}/api/delete",
                    json={"name": model_id},
                )
                if r.status_code == 200:
                    self._registry.set_installed(model_id.split(":")[0], False)
                    return {"ok": True, "model": model_id, "status": "removed"}
                return {"ok": False, "model": model_id, "error": f"HTTP {r.status_code}"}
        except Exception as e:
            return {"ok": False, "model": model_id, "error": str(e)}

    async def test_model(self, model_id: str) -> Dict[str, Any]:
        """Test rapide: le modèle répond-il ?"""
        try:
            async with httpx.AsyncClient(timeout=30) as http:
                r = await http.post(
                    f"{self._ollama_base}/api/generate",
                    json={"model": model_id, "prompt": "Say OK", "stream": False},
                    timeout=30,
                )
                if r.status_code == 200:
                    text = r.json().get("response", "")
                    return {"ok": bool(text), "model": model_id, "response_length": len(text)}
                return {"ok": False, "model": model_id, "error": f"HTTP {r.status_code}"}
        except Exception as e:
            return {"ok": False, "model": model_id, "error": str(e)}
