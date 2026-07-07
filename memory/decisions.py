"""
memory/decisions.py — Mémoire des décisions: choix importants et leur contexte.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

_log = logging.getLogger("orion.memory.decisions")


class DecisionMemory:
    """Stocke les décisions importantes et leur contexte."""

    def __init__(self, data_file: Path):
        self._path = data_file
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._entries: List[Dict[str, Any]] = self._load()

    def record(self, decision: str, reason: str, context: str = "",
               alternatives: str = "", outcome: str = "",
               project: str = "") -> Dict:
        """Enregistre une décision."""
        entry = {
            "decision": decision,
            "reason": reason,
            "context": context[:300],
            "alternatives": alternatives,
            "outcome": outcome,
            "project": project,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        self._entries.append(entry)
        if len(self._entries) > 300:
            self._entries = self._entries[-250:]
        self._save()
        return entry

    def find_related(self, topic: str, limit: int = 5) -> List[Dict]:
        """Cherche des décisions liées à un sujet."""
        topic_lower = topic.lower()
        words = set(topic_lower.split())
        scored = []
        for entry in self._entries:
            text = f"{entry['decision']} {entry['context']} {entry['project']}".lower()
            overlap = sum(1 for w in words if w in text and len(w) > 3)
            if overlap > 0:
                scored.append((overlap, entry))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [e for _, e in scored[:limit]]

    def for_project(self, project: str) -> List[Dict]:
        return [e for e in self._entries if e.get("project", "").lower() == project.lower()]

    def recent(self, limit: int = 10) -> List[Dict]:
        return self._entries[-limit:]

    def get_context_block(self, topic: str = "") -> str:
        if topic:
            related = self.find_related(topic, limit=3)
        else:
            related = self.recent(3)
        if not related:
            return ""
        lines = ["## Décisions Récentes"]
        for d in related:
            lines.append(f"- {d['decision'][:80]} (raison: {d['reason'][:60]})")
        return "\n".join(lines)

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
            _log.error("save decisions failed: %s", e)
