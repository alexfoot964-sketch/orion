"""
store/outbox.py — File de notifications sortantes (outbox).

Stockage fichier par fichier dans un répertoire (un JSON par item).
Entièrement autonome : pas de dépendances sur orion.py.
"""
from __future__ import annotations

import asyncio
import json
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


class OutboxStore:
    def __init__(self, base_dir: Path):
        self._dir = base_dir
        self._dir.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()

    def _path(self, item_id: str) -> Path:
        return self._dir / f"{item_id}.json"

    async def add(
        self,
        *,
        kind: str,
        title: str = "",
        body: str = "",
        source: str = "system",
        payload: Optional[Dict[str, Any]] = None,
        session_id: str = "",
        importance: int = 50,
    ) -> Dict[str, Any]:
        item_id = (
            f"out_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}"
            f"_{secrets.token_hex(4)}"
        )
        rec = {
            "id": item_id,
            "kind": kind[:64].strip() or "note",
            "title": title[:200],
            "body": body[:2000],
            "source": source[:64].strip() or "system",
            "session_id": session_id[:128],
            "importance": max(0, min(100, int(importance))),
            "payload": payload or {},
            "seen": False,
            "seen_at": "",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        async with self._lock:
            tmp = self._path(item_id).with_suffix(".tmp")
            tmp.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._path(item_id))
        return rec

    async def list_items(
        self, *, limit: int = 50, seen: Optional[bool] = None
    ) -> List[Dict[str, Any]]:
        async with self._lock:
            rows: List[Dict[str, Any]] = []
            for path in sorted(
                self._dir.glob("*.json"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            ):
                try:
                    rec = json.loads(path.read_text(encoding="utf-8"))
                    if seen is not None and bool(rec.get("seen")) != seen:
                        continue
                    rows.append(rec)
                    if len(rows) >= limit:
                        break
                except Exception:
                    continue
        return rows

    async def mark_seen(self, item_id: str, seen: bool = True) -> Optional[Dict[str, Any]]:
        path = self._path(item_id)
        if not path.exists():
            return None
        async with self._lock:
            try:
                rec = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                return None
            rec["seen"] = bool(seen)
            rec["seen_at"] = datetime.now(timezone.utc).isoformat() if seen else ""
            rec["updated_at"] = datetime.now(timezone.utc).isoformat()
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
            tmp.replace(path)
            return rec
