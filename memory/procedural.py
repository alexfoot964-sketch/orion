"""
memory/procedural.py — Mémoire procédurale.

Orion apprend des procédures:
"Quand Alex demande X, faire A → B → C, puis vérifier D."

Pas juste stocker des conversations — stocker COMMENT FAIRE les choses.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.models import Procedure

_log = logging.getLogger("orion.procedural")


class ProceduralMemory:
    """Mémoire procédurale — stocke et retrouve les procédures apprises."""

    def __init__(self, data_file: Path):
        self._path = data_file
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._procedures: Dict[str, Procedure] = self._load()

    # ── Ajout ────────────────────────────────────────────────────────────────

    def learn(self, trigger: str, steps: List[str],
              verification: str = "", source: str = "",
              tags: Optional[List[str]] = None) -> Procedure:
        """Apprend une nouvelle procédure."""
        proc = Procedure(
            trigger=trigger,
            steps=steps,
            verification=verification,
            source=source,
            tags=tags or [],
        )
        self._procedures[proc.id] = proc
        self._save()
        _log.info("Procédure apprise: %s → %d étapes", trigger[:50], len(steps))
        return proc

    def update_from_experience(self, proc_id: str, success: bool):
        """Met à jour les stats d'une procédure après utilisation."""
        proc = self._procedures.get(proc_id)
        if proc is None:
            return
        if success:
            proc.success_count += 1
        else:
            proc.fail_count += 1
        proc.last_used = datetime.now(timezone.utc)
        self._save()

    # ── Recherche ────────────────────────────────────────────────────────────

    def find_matching(self, prompt: str, limit: int = 3) -> List[Procedure]:
        """Trouve les procédures qui matchent un prompt."""
        prompt_lower = prompt.lower()
        scored = []
        for proc in self._procedures.values():
            score = self._match_score(prompt_lower, proc)
            if score > 0:
                scored.append((score, proc))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [proc for _, proc in scored[:limit]]

    def find_by_tag(self, tag: str) -> List[Procedure]:
        return [p for p in self._procedures.values() if tag in p.tags]

    def get(self, proc_id: str) -> Optional[Procedure]:
        return self._procedures.get(proc_id)

    def list_all(self) -> List[Procedure]:
        return sorted(self._procedures.values(),
                      key=lambda p: p.last_used or p.created_at, reverse=True)

    def most_reliable(self, limit: int = 10) -> List[Procedure]:
        """Retourne les procédures les plus fiables."""
        with_usage = [p for p in self._procedures.values()
                      if p.success_count + p.fail_count > 0]
        return sorted(with_usage, key=lambda p: p.reliability, reverse=True)[:limit]

    # ── Contexte pour prompts ────────────────────────────────────────────────

    def get_context_block(self, prompt: str) -> str:
        """Retourne les procédures pertinentes pour injection prompt."""
        matches = self.find_matching(prompt, limit=2)
        if not matches:
            return ""
        lines = ["## Procédures Connues"]
        for proc in matches:
            lines.append(f"- Quand: {proc.trigger}")
            for i, step in enumerate(proc.steps, 1):
                lines.append(f"  {i}. {step}")
            if proc.verification:
                lines.append(f"  Vérifier: {proc.verification}")
            lines.append(f"  Fiabilité: {proc.reliability:.0%} ({proc.success_count}✓/{proc.fail_count}✗)")
        return "\n".join(lines)

    # ── Suppression ──────────────────────────────────────────────────────────

    def remove(self, proc_id: str) -> bool:
        if proc_id in self._procedures:
            del self._procedures[proc_id]
            self._save()
            return True
        return False

    def remove_unreliable(self, min_attempts: int = 5, max_reliability: float = 0.3):
        """Supprime les procédures trop peu fiables."""
        to_remove = [
            pid for pid, p in self._procedures.items()
            if (p.success_count + p.fail_count) >= min_attempts
            and p.reliability < max_reliability
        ]
        for pid in to_remove:
            _log.info("Suppression procédure peu fiable: %s", self._procedures[pid].trigger[:50])
            del self._procedures[pid]
        if to_remove:
            self._save()
        return len(to_remove)

    # ── Stats ────────────────────────────────────────────────────────────────

    def stats(self) -> Dict[str, Any]:
        total = len(self._procedures)
        used = sum(1 for p in self._procedures.values()
                   if p.success_count + p.fail_count > 0)
        avg_rel = 0.0
        if used > 0:
            avg_rel = sum(p.reliability for p in self._procedures.values()
                          if p.success_count + p.fail_count > 0) / used
        return {
            "total": total,
            "used": used,
            "avg_reliability": round(avg_rel, 2),
            "by_tag": self._count_by_tag(),
        }

    # ── Interne ──────────────────────────────────────────────────────────────

    @staticmethod
    def _match_score(prompt_lower: str, proc: Procedure) -> float:
        """Score de correspondance trigger/prompt."""
        trigger_words = set(proc.trigger.lower().split())
        prompt_words = set(prompt_lower.split())
        if not trigger_words:
            return 0.0
        overlap = trigger_words & prompt_words
        base_score = len(overlap) / len(trigger_words)
        # Bonus pour tags matchés
        for tag in proc.tags:
            if tag.lower() in prompt_lower:
                base_score += 0.2
        # Bonus pour fiabilité
        base_score *= (0.5 + 0.5 * proc.reliability)
        return base_score

    def _count_by_tag(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for p in self._procedures.values():
            for tag in p.tags:
                counts[tag] = counts.get(tag, 0) + 1
        return counts

    def _load(self) -> Dict[str, Procedure]:
        if not self._path.exists():
            return {}
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            return {
                pid: Procedure.model_validate(p)
                for pid, p in data.items()
            }
        except Exception as e:
            _log.warning("load procedural memory failed: %s", e)
            return {}

    def _save(self):
        try:
            tmp = self._path.with_suffix(".tmp")
            data = {pid: p.model_dump(mode="json") for pid, p in self._procedures.items()}
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self._path)
        except Exception as e:
            _log.error("save procedural memory failed: %s", e)
