"""
store/backlog.py — Store des objectifs autonomes (AutonomousBacklogStore).

Stockage JSON, autonome : les constantes sont passées au constructeur.
"""
from __future__ import annotations

import asyncio
import json
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


class AutonomousBacklogStore:
    def __init__(
        self,
        path: Path,
        max_items: int = 200,
        default_cooldown_sec: int = 900,
    ):
        self._path = path
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()
        self._max_items = max_items
        self._default_cooldown_sec = default_cooldown_sec
        self._items: Dict[str, Dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not self._path.exists():
            self._items = {}
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            items = raw.get("items", [])
            self._items = {
                str(item.get("id")): item
                for item in items
                if isinstance(item, dict) and str(item.get("id", "")).strip()
            }
        except Exception:
            self._items = {}

    async def _save_locked(self) -> None:
        payload = {
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "items": list(self._items.values())[-self._max_items:],
        }
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self._path)

    async def ensure(self) -> None:
        async with self._lock:
            if not self._path.exists():
                await self._save_locked()

    async def add(
        self,
        *,
        title: str,
        goal: str,
        priority: int,
        done_criteria: Optional[List[str]] = None,
        mode: str = "continuous",
        cooldown_sec: Optional[int] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        item_id = f"bg_{secrets.token_hex(5)}"
        now = datetime.now(timezone.utc).isoformat()
        item = {
            "id": item_id,
            "title": title[:200].strip(),
            "goal": goal[:4000].strip(),
            "priority": max(0, min(100, int(priority))),
            "status": "active",
            "mode": mode if mode in {"continuous", "oneshot"} else "continuous",
            "done_criteria": [
                str(v).strip()[:200]
                for v in (done_criteria or [])
                if str(v).strip()
            ][:20],
            "cooldown_sec": max(30, int(cooldown_sec or self._default_cooldown_sec)),
            "metadata": metadata or {},
            "active_task_id": "",
            "last_task_status": "",
            "last_task_error": "",
            "last_task_summary": "",
            "last_run_at": "",
            "next_run_at": "",
            "runs": 0,
            "successes": 0,
            "failures": 0,
            "created_at": now,
            "updated_at": now,
        }
        async with self._lock:
            self._items[item_id] = item
            await self._save_locked()
        return dict(item)

    async def list_all(self, *, status: str = "", limit: int = 200) -> List[Dict[str, Any]]:
        async with self._lock:
            rows = list(self._items.values())
            if status:
                rows = [row for row in rows if row.get("status") == status]
            rows.sort(key=lambda row: (-int(row.get("priority", 0)), row.get("updated_at", "")))
            return [dict(row) for row in rows[:limit]]

    async def get(self, item_id: str) -> Optional[Dict[str, Any]]:
        async with self._lock:
            row = self._items.get(item_id)
            return dict(row) if row else None

    async def update(self, item_id: str, **changes: Any) -> Optional[Dict[str, Any]]:
        _allowed = {
            "title", "goal", "priority", "status", "mode",
            "done_criteria", "cooldown_sec", "metadata",
            "next_run_at", "active_task_id", "last_task_status",
            "last_task_error", "last_task_summary",
        }
        async with self._lock:
            row = self._items.get(item_id)
            if row is None:
                return None
            for key, value in changes.items():
                if key not in _allowed:
                    continue
                row[key] = value
            row["updated_at"] = datetime.now(timezone.utc).isoformat()
            await self._save_locked()
            return dict(row)

    async def next_runnable(self) -> Optional[Dict[str, Any]]:
        async with self._lock:
            now = datetime.now(timezone.utc).isoformat()
            candidates = [
                row for row in self._items.values()
                if row.get("status") == "active"
                and not str(row.get("active_task_id", "")).strip()
                and (not row.get("next_run_at") or str(row.get("next_run_at")) <= now)
            ]
            if not candidates:
                return None
            candidates.sort(
                key=lambda row: (-int(row.get("priority", 0)), row.get("updated_at", ""))
            )
            return dict(candidates[0])

    async def mark_started(self, item_id: str, task_id: str) -> Optional[Dict[str, Any]]:
        async with self._lock:
            row = self._items.get(item_id)
            if row is None:
                return None
            row["active_task_id"] = task_id
            row["last_run_at"] = datetime.now(timezone.utc).isoformat()
            row["last_task_status"] = "running"
            row["runs"] = int(row.get("runs", 0)) + 1
            row["updated_at"] = datetime.now(timezone.utc).isoformat()
            await self._save_locked()
            return dict(row)

    async def sync_task_result(self, item_id: str, task: Any) -> Optional[Dict[str, Any]]:
        async with self._lock:
            row = self._items.get(item_id)
            if row is None:
                return None
            status = str(getattr(task, "status", "") or "")
            evidence = str(
                getattr(task, "done_evidence", "")
                or getattr(task, "error", "")
                or ""
            )[:500]
            row["active_task_id"] = ""
            row["last_task_status"] = status
            row["last_task_error"] = str(getattr(task, "error", "") or "")[:500]
            row["last_task_summary"] = evidence
            row["updated_at"] = datetime.now(timezone.utc).isoformat()
            if status == "done":
                row["successes"] = int(row.get("successes", 0)) + 1
                if row.get("mode") == "oneshot":
                    row["status"] = "done"
                    row["next_run_at"] = ""
                else:
                    row["status"] = "active"
                    next_ts = (
                        datetime.now(timezone.utc).timestamp()
                        + int(row.get("cooldown_sec", self._default_cooldown_sec))
                    )
                    row["next_run_at"] = datetime.fromtimestamp(next_ts, timezone.utc).isoformat()
            elif status in {"failed", "stopped"}:
                row["failures"] = int(row.get("failures", 0)) + 1
                row["status"] = "active"
                next_ts = datetime.now(timezone.utc).timestamp() + max(
                    60, int(row.get("cooldown_sec", self._default_cooldown_sec))
                )
                row["next_run_at"] = datetime.fromtimestamp(next_ts, timezone.utc).isoformat()
            await self._save_locked()
            return dict(row)
