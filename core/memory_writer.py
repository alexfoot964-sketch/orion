"""
core/memory_writer.py — Stockage structuré de chaque échange Brain.

Écrit un enregistrement complet après chaque cycle:
- input, stratégie, modèle, sources, output, vérification, timestamp

Persiste en JSONL + injection optionnelle dans la mémoire sémantique.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

_log = logging.getLogger("orion.memory_writer")

_LOG_PATH = Path(__file__).resolve().parent.parent / "data" / "brain" / "exchanges.jsonl"


class MemoryWriter:
    """Écrit les échanges structurés du Brain."""

    def __init__(
        self,
        log_path: Optional[Path] = None,
        semantic_memory=None,  # memory.semantic.SemanticMemory (optionnel)
        max_file_mb: float = 50.0,
    ):
        self._log_path = log_path or _LOG_PATH
        self._log_path.parent.mkdir(parents=True, exist_ok=True)
        self._semantic = semantic_memory
        self._max_bytes = int(max_file_mb * 1024 * 1024)
        self._total_writes = 0

    def write(
        self,
        *,
        input_text: str,
        strategy: str,
        model: str,
        sources: List[str],
        output: str,
        verified: bool,
        confidence: float = 0.0,
        duration_ms: int = 0,
        intent_type: str = "",
        risk_level: int = 0,
        error: Optional[str] = None,
        session_id: str = "",
        extra: Optional[Dict[str, Any]] = None,
    ):
        """Écrit un échange complet."""
        record = {
            "input": input_text[:1000],
            "strategy": strategy,
            "model": model,
            "sources": sources,
            "output": output[:2000],
            "verified": verified,
            "confidence": round(confidence, 4),
            "duration_ms": duration_ms,
            "intent_type": intent_type,
            "risk_level": risk_level,
            "error": error,
            "session_id": session_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        if extra:
            record["extra"] = extra

        # Écrire en JSONL
        self._append(record)
        self._total_writes += 1

        # Injection mémoire sémantique si disponible et réussi
        if self._semantic and verified and not error:
            self._inject_semantic(input_text, output, strategy, model)

    def _append(self, record: Dict[str, Any]):
        """Append au fichier JSONL avec rotation si trop gros."""
        try:
            # Rotation
            if self._log_path.exists() and self._log_path.stat().st_size > self._max_bytes:
                rotated = self._log_path.with_suffix(".old.jsonl")
                if rotated.exists():
                    rotated.unlink()
                self._log_path.rename(rotated)

            with open(self._log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception as e:
            _log.warning("memory write failed: %s", e)

    def _inject_semantic(self, input_text: str, output: str,
                         strategy: str, model: str):
        """Injecte dans la mémoire sémantique ChromaDB."""
        try:
            text = f"Q: {input_text[:300]}\nA: {output[:500]}"
            metadata = {"strategy": strategy, "model": model, "source": "brain"}
            self._semantic.add(text, metadata=metadata)
        except Exception:
            pass

    # ── Lecture ──────────────────────────────────────────────────────────────

    def recent(self, limit: int = 20) -> List[Dict[str, Any]]:
        """Retourne les N derniers échanges."""
        if not self._log_path.exists():
            return []
        try:
            lines = self._log_path.read_text(encoding="utf-8").strip().splitlines()
            entries = []
            for line in lines[-limit:]:
                try:
                    entries.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
            return entries
        except Exception:
            return []

    def stats(self) -> Dict[str, Any]:
        total = 0
        size_kb = 0
        if self._log_path.exists():
            try:
                total = sum(1 for _ in open(self._log_path, encoding="utf-8"))
                size_kb = round(self._log_path.stat().st_size / 1024, 1)
            except Exception:
                pass
        return {
            "session_writes": self._total_writes,
            "total_entries": total,
            "file_size_kb": size_kb,
        }
