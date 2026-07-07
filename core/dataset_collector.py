"""Dataset Collector — collecte les données pour le futur modèle Orion."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

_log = logging.getLogger("orion.dataset_collector")

_DATASET_DIR = Path(__file__).resolve().parent.parent / "data" / "orion_dataset"

_FILES = {
    "chat": "chat.jsonl",
    "code": "code.jsonl",
    "mission": "mission.jsonl",
    "tool_use": "tool_use.jsonl",
    "model_routing": "model_routing.jsonl",
    "source_routing": "source_routing.jsonl",
    "corrections": "corrections.jsonl",
    "preferences": "preferences.jsonl",
}


class DatasetCollector:
    """Collecte sélective de données pour le dataset Orion."""

    def __init__(self, dataset_dir: Optional[Path] = None):
        self._dir = dataset_dir or _DATASET_DIR
        self._dir.mkdir(parents=True, exist_ok=True)

    def _append(self, category: str, entry: Dict[str, Any]):
        filename = _FILES.get(category)
        if not filename:
            return
        entry["collected_at"] = datetime.now(timezone.utc).isoformat()
        try:
            path = self._dir / filename
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception as e:
            _log.error("dataset append error (%s): %s", category, e)

    def log_chat(self, input_text: str, response: str, model: str,
                 validated: bool = True, context: str = ""):
        """Enregistre un échange chat validé."""
        if not validated or not input_text or not response:
            return
        self._append("chat", {
            "input": input_text, "response": response,
            "model": model, "context": context[:500],
            "validated": True,
        })

    def log_code(self, input_text: str, code: str, language: str,
                 model: str, validated: bool = True):
        """Enregistre une génération de code validée."""
        if not validated or not code:
            return
        self._append("code", {
            "input": input_text, "code": code,
            "language": language, "model": model,
            "validated": True,
        })

    def log_mission(self, mission_id: str, goal: str, result: str,
                    model: str, sources: List[str],
                    critic_decision: str = "ACCEPT",
                    validated: bool = True):
        """Enregistre une mission réussie."""
        if not validated or critic_decision != "ACCEPT":
            return
        self._append("mission", {
            "mission_id": mission_id, "input": goal,
            "result": result, "selected_model": model,
            "selected_sources": sources,
            "critic_decision": critic_decision,
            "validated": True,
        })

    def log_tool_use(self, tool_name: str, params: Dict,
                     result: str, model: str, success: bool):
        """Enregistre une utilisation d'outil réussie."""
        if not success:
            return
        self._append("tool_use", {
            "tool": tool_name, "params": params,
            "result": result[:500], "model": model,
            "success": True,
        })

    def log_model_routing(self, task_type: str, selected_model: str,
                          reason: str, latency_ms: int, success: bool):
        """Enregistre un choix de modèle."""
        self._append("model_routing", {
            "task_type": task_type, "selected_model": selected_model,
            "reason": reason, "latency_ms": latency_ms,
            "success": success,
        })

    def log_source_routing(self, topic: str, selected_sources: List[str],
                           useful_sources: List[str]):
        """Enregistre un choix de sources."""
        self._append("source_routing", {
            "topic": topic, "selected_sources": selected_sources,
            "useful_sources": useful_sources,
        })

    def log_correction(self, original: str, corrected: str,
                       model: str, reason: str = ""):
        """Enregistre une correction utilisateur."""
        self._append("corrections", {
            "original": original, "corrected": corrected,
            "model": model, "reason": reason,
        })

    def log_preference(self, context: str, choice_a: str, choice_b: str,
                       preferred: str, model: str):
        """Enregistre une préférence utilisateur."""
        self._append("preferences", {
            "context": context, "choice_a": choice_a,
            "choice_b": choice_b, "preferred": preferred,
            "model": model,
        })

    def stats(self) -> Dict[str, Any]:
        """Statistiques du dataset."""
        result = {"dir": str(self._dir)}
        for cat, filename in _FILES.items():
            path = self._dir / filename
            if path.exists():
                try:
                    lines = sum(1 for _ in open(path, encoding="utf-8"))
                    result[cat] = lines
                except Exception:
                    result[cat] = 0
            else:
                result[cat] = 0
        result["total"] = sum(v for k, v in result.items() if isinstance(v, int))
        return result
