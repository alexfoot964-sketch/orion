"""Source Monitor — surveillance continue des sources."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .source_checker import SourceChecker
from .source_registry import SourceRecord, SourceRegistry
from .source_scoring import SourceScoring

_log = logging.getLogger("orion.source_monitor")

_CHANGES_PATH = Path(__file__).resolve().parent.parent / "data" / "sources" / "source_changes.jsonl"

# Fréquences de vérification (secondes)
_FREQ = {
    "important": 6 * 3600,    # 6h
    "normal": 24 * 3600,      # 24h
    "weak": 7 * 24 * 3600,    # 7 jours
    "dead": 30 * 24 * 3600,   # 30 jours
}

# Limites du monitor
_MAX_PAGES_PER_RUN = 50
_MAX_TIMEOUT_SEC = 20
_MAX_MEMORY_MB = 200


class SourceMonitor:
    """Surveille les sources et détecte les changements."""

    def __init__(
        self, registry: SourceRegistry, checker: SourceChecker,
        scoring: SourceScoring,
    ):
        self._registry = registry
        self._checker = checker
        self._scoring = scoring
        self._running = False
        self._task: Optional[asyncio.Task] = None
        _CHANGES_PATH.parent.mkdir(parents=True, exist_ok=True)

    @property
    def running(self) -> bool:
        return self._running

    async def start(self, interval_sec: int = 3600):
        """Démarre la boucle de surveillance."""
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop(interval_sec))
        _log.info("source_monitor started (interval=%ds)", interval_sec)

    async def stop(self):
        """Arrête la surveillance."""
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        _log.info("source_monitor stopped")

    async def _loop(self, interval: int):
        while self._running:
            try:
                await self.run_check_cycle()
            except asyncio.CancelledError:
                break
            except Exception as e:
                _log.error("monitor cycle error: %s", e)
            await asyncio.sleep(interval)

    async def run_check_cycle(self) -> Dict[str, int]:
        """Exécute un cycle de vérification."""
        sources = self._registry.list_sources(limit=_MAX_PAGES_PER_RUN)
        checked = 0
        alive_count = 0
        dead_count = 0
        changed = 0

        now = datetime.now(timezone.utc)

        for src in sources:
            if not self._should_check(src, now):
                continue
            if checked >= _MAX_PAGES_PER_RUN:
                break

            result = await self._checker.check_http(src.url)
            checked += 1

            if result.alive:
                alive_count += 1
            else:
                dead_count += 1

            self._scoring.update_after_check(
                src.id, alive=result.alive, latency_ms=result.latency_ms,
            )

            if self._detect_change(src, result):
                changed += 1
                self._log_change(src, result)

        stats = {
            "checked": checked, "alive": alive_count,
            "dead": dead_count, "changed": changed,
        }
        _log.info("monitor cycle: %s", stats)
        return stats

    def _should_check(self, src: SourceRecord, now: datetime) -> bool:
        """Détermine si une source doit être vérifiée."""
        if not src.last_checked:
            return True
        try:
            last = datetime.fromisoformat(src.last_checked)
            elapsed = (now - last).total_seconds()
        except (ValueError, TypeError):
            return True

        if src.global_score >= 0.7:
            freq = _FREQ["important"]
        elif src.global_score >= 0.4:
            freq = _FREQ["normal"]
        elif src.active:
            freq = _FREQ["weak"]
        else:
            freq = _FREQ["dead"]

        return elapsed >= freq

    def _detect_change(self, src: SourceRecord, result) -> bool:
        """Détecte si une source a changé d'état."""
        was_alive = src.active
        is_alive = result.alive
        return was_alive != is_alive

    def _log_change(self, src: SourceRecord, result):
        entry = {
            "source_id": src.id,
            "url": src.url,
            "change": "died" if not result.alive else "revived",
            "previous_score": src.global_score,
            "latency_ms": result.latency_ms,
            "error": result.error,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        try:
            with open(_CHANGES_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception:
            pass

    async def detect_dead_sources(self) -> List[Dict[str, Any]]:
        """Détecte les sources mortes."""
        sources = self._registry.list_sources(active_only=True, limit=100)
        dead = []
        for src in sources:
            result = await self._checker.check_http(src.url)
            if not result.alive:
                dead.append({
                    "source_id": src.id, "url": src.url,
                    "error": result.error, "last_alive": src.last_seen_alive,
                })
                self._scoring.update_after_check(src.id, alive=False)
        return dead

    async def monitor_topic(self, topic: str) -> List[Dict[str, Any]]:
        """Surveille toutes les sources d'un topic."""
        sources = self._registry.by_topic(topic)
        results = []
        for src in sources[:20]:
            check = await self._checker.check_http(src.url)
            self._scoring.update_after_check(src.id, alive=check.alive,
                                              latency_ms=check.latency_ms)
            results.append({
                "source_id": src.id, "url": src.url,
                "alive": check.alive, "latency_ms": check.latency_ms,
            })
        return results

    def update_scores(self):
        """Recalcule tous les scores."""
        self._scoring.recalculate_all()

    def stats(self) -> Dict[str, Any]:
        changes_count = 0
        if _CHANGES_PATH.exists():
            try:
                changes_count = sum(1 for _ in open(_CHANGES_PATH, encoding="utf-8"))
            except Exception:
                pass
        return {
            "running": self._running,
            "changes_logged": changes_count,
            "registry": self._registry.stats(),
        }
