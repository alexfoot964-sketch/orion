"""
core/error_tracker.py — Détection d'erreurs répétées et auto-correction.

Si la même erreur revient 2-3 fois:
1. Orion la détecte
2. Crée une hypothèse
3. Propose ou applique un correctif
4. Vérifie que le problème disparaît
"""
from __future__ import annotations

import hashlib
import json
import logging
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .models import TrackedError, ErrorPattern

_log = logging.getLogger("orion.errors")


class ErrorTracker:
    """Traque les erreurs, détecte les patterns, propose des corrections."""

    def __init__(self, data_dir: Path, threshold: int = 3,
                 window_hours: int = 24,
                 on_pattern_detected: Optional[Callable] = None):
        self._dir = data_dir
        self._dir.mkdir(parents=True, exist_ok=True)
        self._errors_file = self._dir / "errors.jsonl"
        self._patterns_file = self._dir / "error_patterns.json"
        self._threshold = threshold
        self._window = timedelta(hours=window_hours)
        self._on_pattern = on_pattern_detected
        self._patterns: Dict[str, ErrorPattern] = self._load_patterns()
        self._recent: List[TrackedError] = []

    # ── Enregistrement ───────────────────────────────────────────────────────

    def record(self, error_type: str, message: str,
               source: str = "", context: str = "") -> Optional[ErrorPattern]:
        """Enregistre une erreur. Retourne un pattern si seuil atteint."""
        error = TrackedError(
            error_type=error_type,
            message=message,
            source=source,
            context=context,
        )
        self._recent.append(error)
        self._append_error(error)

        # Calculer la signature
        sig = self._signature(error_type, message)

        # Mettre à jour ou créer le pattern
        if sig in self._patterns:
            pattern = self._patterns[sig]
            pattern.occurrences += 1
            pattern.last_seen = datetime.now(timezone.utc)
        else:
            pattern = ErrorPattern(
                signature=sig,
                error_type=error_type,
                sample_message=message[:500],
            )
            pattern.occurrences = 1
            self._patterns[sig] = pattern

        self._save_patterns()

        # Seuil atteint?
        if pattern.occurrences >= self._threshold and not pattern.fix_attempted:
            _log.warning(
                "Pattern d'erreur détecté: %s x%d — %s",
                error_type, pattern.occurrences, message[:80]
            )
            if self._on_pattern:
                try:
                    self._on_pattern(pattern)
                except Exception as e:
                    _log.error("on_pattern callback failed: %s", e)
            return pattern

        return None

    # ── Hypothèses ───────────────────────────────────────────────────────────

    def set_hypothesis(self, signature: str, hypothesis: str):
        """Associe une hypothèse à un pattern d'erreur."""
        if signature in self._patterns:
            self._patterns[signature].hypothesis = hypothesis
            self._save_patterns()

    def mark_fix_attempted(self, signature: str, fix: str):
        """Marque qu'un correctif a été tenté."""
        if signature in self._patterns:
            p = self._patterns[signature]
            p.fix_attempted = True
            p.auto_fix = fix
            self._save_patterns()

    def mark_fix_result(self, signature: str, succeeded: bool):
        """Enregistre si le correctif a fonctionné."""
        if signature in self._patterns:
            self._patterns[signature].fix_succeeded = succeeded
            self._save_patterns()
            if succeeded:
                _log.info("Correctif réussi pour pattern %s", signature[:16])
            else:
                _log.warning("Correctif échoué pour pattern %s", signature[:16])

    # ── Requêtes ─────────────────────────────────────────────────────────────

    def get_active_patterns(self) -> List[ErrorPattern]:
        """Retourne les patterns non résolus."""
        cutoff = datetime.now(timezone.utc) - self._window
        return [
            p for p in self._patterns.values()
            if p.last_seen > cutoff and not p.fix_succeeded
        ]

    def get_recurring(self, min_count: int = 2) -> List[ErrorPattern]:
        """Retourne les erreurs qui reviennent."""
        return [
            p for p in self._patterns.values()
            if p.occurrences >= min_count
        ]

    def get_pattern(self, signature: str) -> Optional[ErrorPattern]:
        return self._patterns.get(signature)

    def recent_errors(self, limit: int = 20) -> List[TrackedError]:
        return self._recent[-limit:]

    def stats(self) -> Dict[str, Any]:
        total = sum(p.occurrences for p in self._patterns.values())
        fixed = sum(1 for p in self._patterns.values() if p.fix_succeeded)
        unfixed = sum(1 for p in self._patterns.values()
                      if p.occurrences >= self._threshold and not p.fix_succeeded)
        return {
            "total_errors": total,
            "unique_patterns": len(self._patterns),
            "auto_fixed": fixed,
            "unfixed_recurring": unfixed,
            "recent_count": len(self._recent),
        }

    def get_context_block(self) -> str:
        """Bloc de contexte pour injection dans les prompts — erreurs actives."""
        active = self.get_active_patterns()
        if not active:
            return ""
        lines = ["## Erreurs Récurrentes Actives"]
        for p in active[:5]:
            lines.append(f"- [{p.error_type}] x{p.occurrences}: {p.sample_message[:80]}")
            if p.hypothesis:
                lines.append(f"  Hypothèse: {p.hypothesis}")
            if p.auto_fix and not p.fix_succeeded:
                lines.append(f"  Fix tenté (échoué): {p.auto_fix}")
        return "\n".join(lines)

    # ── Nettoyage ────────────────────────────────────────────────────────────

    def cleanup(self, max_age_days: int = 30):
        """Supprime les patterns anciens et résolus."""
        cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)
        before = len(self._patterns)
        self._patterns = {
            sig: p for sig, p in self._patterns.items()
            if p.last_seen > cutoff or (not p.fix_succeeded and p.occurrences >= self._threshold)
        }
        removed = before - len(self._patterns)
        if removed > 0:
            _log.info("Nettoyé %d patterns d'erreurs anciens", removed)
            self._save_patterns()

    # ── Interne ──────────────────────────────────────────────────────────────

    @staticmethod
    def _signature(error_type: str, message: str) -> str:
        """Hash normalisé pour regrouper les erreurs similaires."""
        # Normaliser: retirer les IDs, timestamps, chemins spécifiques
        import re
        norm = re.sub(r'0x[0-9a-f]+', 'ADDR', message.lower())
        norm = re.sub(r'\b\d{4,}\b', 'NUM', norm)
        norm = re.sub(r'/[^\s]+', 'PATH', norm)
        norm = re.sub(r'\s+', ' ', norm).strip()
        raw = f"{error_type}:{norm}"
        return hashlib.sha256(raw.encode()).hexdigest()[:16]

    def _append_error(self, error: TrackedError):
        try:
            with open(self._errors_file, "a", encoding="utf-8") as f:
                f.write(json.dumps(error.model_dump(mode="json"), ensure_ascii=False) + "\n")
        except Exception as e:
            _log.error("append error failed: %s", e)

    def _load_patterns(self) -> Dict[str, ErrorPattern]:
        if not self._patterns_file.exists():
            return {}
        try:
            data = json.loads(self._patterns_file.read_text(encoding="utf-8"))
            return {
                sig: ErrorPattern.model_validate(p)
                for sig, p in data.items()
            }
        except Exception as e:
            _log.warning("load patterns failed: %s", e)
            return {}

    def _save_patterns(self):
        try:
            tmp = self._patterns_file.with_suffix(".tmp")
            data = {sig: p.model_dump(mode="json") for sig, p in self._patterns.items()}
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self._patterns_file)
        except Exception as e:
            _log.error("save patterns failed: %s", e)
