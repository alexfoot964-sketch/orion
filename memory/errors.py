"""
memory/errors.py — Mémoire des erreurs: problèmes déjà vus et solutions.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

_log = logging.getLogger("orion.memory.errors")


class ErrorMemory:
    """Stocke les erreurs vues et leurs solutions connues."""

    def __init__(self, data_file: Path):
        self._path = data_file
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._entries: List[Dict[str, Any]] = self._load()

    def record(self, error_type: str, message: str, solution: str = "",
               source: str = "", context: str = "") -> Dict:
        """Enregistre une erreur et sa solution éventuelle."""
        entry = {
            "error_type": error_type,
            "message": message[:500],
            "solution": solution,
            "source": source,
            "context": context[:200],
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        self._entries.append(entry)
        # Limiter à 500 entrées
        if len(self._entries) > 500:
            self._entries = self._entries[-400:]
        self._save()
        return entry

    def find_similar(self, error_type: str, message: str, limit: int = 3) -> List[Dict]:
        """Cherche des erreurs similaires déjà vues."""
        msg_lower = message.lower()
        type_lower = error_type.lower()
        scored = []
        for entry in self._entries:
            score = 0
            if entry["error_type"].lower() == type_lower:
                score += 2
            if any(w in entry["message"].lower() for w in msg_lower.split()[:5]):
                score += 1
            if entry.get("solution"):
                score += 1  # préférer celles avec solution
            if score > 0:
                scored.append((score, entry))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [e for _, e in scored[:limit]]

    def get_solutions(self, error_type: str) -> List[str]:
        """Retourne les solutions connues pour un type d'erreur."""
        return [
            e["solution"] for e in self._entries
            if e["error_type"] == error_type and e.get("solution")
        ]

    def get_context_block(self) -> str:
        """Bloc de contexte pour les prompts."""
        recent = [e for e in self._entries[-20:] if e.get("solution")]
        if not recent:
            return ""
        lines = ["## Erreurs et Solutions Connues"]
        for e in recent[-5:]:
            lines.append(f"- [{e['error_type']}] {e['message'][:60]} → {e['solution'][:80]}")
        return "\n".join(lines)

    def stats(self) -> Dict:
        types: Dict[str, int] = {}
        solved = 0
        for e in self._entries:
            types[e["error_type"]] = types.get(e["error_type"], 0) + 1
            if e.get("solution"):
                solved += 1
        return {"total": len(self._entries), "solved": solved, "by_type": types}

    def _load(self) -> List[Dict]:
        if not self._path.exists():
            return []
        try:
            return json.loads(self._path.read_text(encoding="utf-8"))
        except Exception:
            return []

    def _save(self):
        try:
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._entries, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self._path)
        except Exception as e:
            _log.error("save error memory failed: %s", e)
