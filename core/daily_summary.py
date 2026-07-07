"""
core/daily_summary.py — Résumé quotidien automatique.

Chaque jour:
- ce qui a été fait
- ce qui a échoué
- ce qu'Orion a appris
- prochaine action proposée
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone, date
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .models import DailySummary

_log = logging.getLogger("orion.daily")


class DailySummaryEngine:
    """Génère et stocke les résumés quotidiens."""

    def __init__(self, data_dir: Path,
                 get_tasks_fn: Optional[Callable] = None,
                 get_errors_fn: Optional[Callable] = None,
                 get_capabilities_fn: Optional[Callable] = None,
                 llm_summarize_fn: Optional[Callable] = None):
        self._dir = data_dir
        self._dir.mkdir(parents=True, exist_ok=True)
        self._get_tasks = get_tasks_fn
        self._get_errors = get_errors_fn
        self._get_capabilities = get_capabilities_fn
        self._llm_summarize = llm_summarize_fn

    async def generate_today(self) -> DailySummary:
        """Génère le résumé du jour."""
        today = date.today().isoformat()
        summary = DailySummary(date=today)

        # Collecter les données
        if self._get_tasks:
            try:
                tasks = self._get_tasks()
                for t in tasks:
                    status = t.get("status", "")
                    if status == "done":
                        summary.tasks_completed += 1
                    elif status == "failed":
                        summary.tasks_failed += 1
            except Exception as e:
                _log.warning("get_tasks failed: %s", e)

        if self._get_errors:
            try:
                errors = self._get_errors()
                summary.errors_encountered = len(errors)
                summary.errors_auto_fixed = sum(
                    1 for e in errors if e.get("fix_succeeded")
                )
            except Exception as e:
                _log.warning("get_errors failed: %s", e)

        if self._get_capabilities:
            try:
                caps = self._get_capabilities()
                summary.capabilities_tested = caps
            except Exception as e:
                _log.warning("get_capabilities failed: %s", e)

        # Résumé LLM si disponible
        if self._llm_summarize:
            try:
                llm_result = await self._llm_summarize(summary.model_dump(mode="json"))
                if isinstance(llm_result, dict):
                    summary.lessons_learned = llm_result.get("lessons", [])
                    summary.next_actions = llm_result.get("next_actions", [])
            except Exception as e:
                _log.warning("llm_summarize failed: %s", e)

        self._save(summary)
        _log.info("Résumé quotidien: %d faits, %d échoués, %d erreurs",
                  summary.tasks_completed, summary.tasks_failed, summary.errors_encountered)
        return summary

    def get_today(self) -> Optional[DailySummary]:
        today = date.today().isoformat()
        return self._load(today)

    def get_recent(self, days: int = 7) -> List[DailySummary]:
        """Résumés des N derniers jours."""
        summaries = []
        for p in sorted(self._dir.glob("*.json"), reverse=True)[:days]:
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                summaries.append(DailySummary.model_validate(data))
            except Exception:
                continue
        return summaries

    def weekly_stats(self) -> Dict[str, Any]:
        """Statistiques de la semaine."""
        recent = self.get_recent(7)
        if not recent:
            return {"days": 0}
        return {
            "days": len(recent),
            "total_completed": sum(s.tasks_completed for s in recent),
            "total_failed": sum(s.tasks_failed for s in recent),
            "total_errors": sum(s.errors_encountered for s in recent),
            "total_auto_fixed": sum(s.errors_auto_fixed for s in recent),
            "total_manual": sum(s.manual_interventions for s in recent),
            "all_lessons": [l for s in recent for l in s.lessons_learned],
        }

    def get_context_block(self) -> str:
        """Bloc de contexte pour les prompts."""
        today = self.get_today()
        if not today:
            return ""
        lines = [
            "## Résumé Aujourd'hui",
            f"Tâches: {today.tasks_completed} ✓ / {today.tasks_failed} ✗",
            f"Erreurs: {today.errors_encountered} ({today.errors_auto_fixed} auto-corrigées)",
        ]
        if today.lessons_learned:
            lines.append(f"Leçons: {', '.join(today.lessons_learned[:3])}")
        if today.next_actions:
            lines.append(f"À faire: {', '.join(today.next_actions[:3])}")
        return "\n".join(lines)

    # ── Persistance ──────────────────────────────────────────────────────────

    def _save(self, summary: DailySummary):
        try:
            path = self._dir / f"{summary.date}.json"
            tmp = path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(summary.model_dump(mode="json"), ensure_ascii=False, indent=2),
                encoding="utf-8"
            )
            tmp.replace(path)
        except Exception as e:
            _log.error("save daily summary failed: %s", e)

    def _load(self, date_str: str) -> Optional[DailySummary]:
        path = self._dir / f"{date_str}.json"
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return DailySummary.model_validate(data)
        except Exception:
            return None
