"""Source Registry — catalogue SQLite des sources d'information."""
from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

_log = logging.getLogger("orion.source_registry")

_DEFAULT_DB = Path(__file__).resolve().parent.parent / "data" / "sources" / "source_registry.sqlite"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    network TEXT DEFAULT 'clearnet',
    category TEXT DEFAULT '',
    topic TEXT DEFAULT '',
    language TEXT DEFAULT 'fr',
    trust_score REAL DEFAULT 0.5,
    utility_score REAL DEFAULT 0.5,
    freshness_score REAL DEFAULT 0.5,
    availability_score REAL DEFAULT 0.5,
    risk_score REAL DEFAULT 0.5,
    noise_score REAL DEFAULT 0.5,
    global_score REAL DEFAULT 0.5,
    last_checked TEXT,
    last_seen_alive TEXT,
    active INTEGER DEFAULT 0,
    discovered_from TEXT DEFAULT '',
    notes TEXT DEFAULT '',
    created_at TEXT,
    updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_sources_topic ON sources(topic);
CREATE INDEX IF NOT EXISTS idx_sources_category ON sources(category);
CREATE INDEX IF NOT EXISTS idx_sources_global_score ON sources(global_score DESC);
CREATE INDEX IF NOT EXISTS idx_sources_active ON sources(active);
"""


class SourceRecord:
    """Enregistrement d'une source."""

    __slots__ = (
        "id", "url", "network", "category", "topic", "language",
        "trust_score", "utility_score", "freshness_score",
        "availability_score", "risk_score", "noise_score", "global_score",
        "last_checked", "last_seen_alive", "active",
        "discovered_from", "notes", "created_at", "updated_at",
    )

    def __init__(self, row: Optional[Dict] = None):
        d = row or {}
        self.id = d.get("id", "")
        self.url = d.get("url", "")
        self.network = d.get("network", "clearnet")
        self.category = d.get("category", "")
        self.topic = d.get("topic", "")
        self.language = d.get("language", "fr")
        self.trust_score = d.get("trust_score", 0.5)
        self.utility_score = d.get("utility_score", 0.5)
        self.freshness_score = d.get("freshness_score", 0.5)
        self.availability_score = d.get("availability_score", 0.5)
        self.risk_score = d.get("risk_score", 0.5)
        self.noise_score = d.get("noise_score", 0.5)
        self.global_score = d.get("global_score", 0.5)
        self.last_checked = d.get("last_checked")
        self.last_seen_alive = d.get("last_seen_alive")
        self.active = d.get("active", 0)
        self.discovered_from = d.get("discovered_from", "")
        self.notes = d.get("notes", "")
        self.created_at = d.get("created_at")
        self.updated_at = d.get("updated_at")

    def to_dict(self) -> Dict[str, Any]:
        return {s: getattr(self, s) for s in self.__slots__}


class SourceRegistry:
    """Registre SQLite des sources d'information."""

    def __init__(self, db_path: Optional[Path] = None):
        self._path = db_path or _DEFAULT_DB
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._conn: Optional[sqlite3.Connection] = None
        self._init_db()

    def _init_db(self):
        try:
            self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(_SCHEMA)
            self._conn.commit()
        except Exception as e:
            _log.error("source_registry init error: %s", e)
            self._conn = None

    @property
    def available(self) -> bool:
        return self._conn is not None

    def add_source(self, url: str, **kwargs) -> Optional[str]:
        if not self._conn:
            return None
        existing = self._conn.execute("SELECT id FROM sources WHERE url=?", (url,)).fetchone()
        if existing:
            return existing["id"]
        sid = f"src_{uuid.uuid4().hex[:12]}"
        now = datetime.now(timezone.utc).isoformat()
        network = "onion" if ".onion" in url else "clearnet"
        self._conn.execute(
            """INSERT INTO sources (id, url, network, category, topic, language,
               trust_score, utility_score, freshness_score, availability_score,
               risk_score, noise_score, global_score,
               discovered_from, notes, active, created_at, updated_at)
               VALUES (?,?,?,?,?,?, ?,?,?,?,?,?,?, ?,?,?,?,?)""",
            (sid, url, kwargs.get("network", network),
             kwargs.get("category", ""), kwargs.get("topic", ""),
             kwargs.get("language", "fr"),
             kwargs.get("trust_score", 0.5), kwargs.get("utility_score", 0.5),
             kwargs.get("freshness_score", 0.5), kwargs.get("availability_score", 0.5),
             kwargs.get("risk_score", 0.5), kwargs.get("noise_score", 0.5),
             kwargs.get("global_score", 0.5),
             kwargs.get("discovered_from", ""), kwargs.get("notes", ""),
             1, now, now),
        )
        self._conn.commit()
        return sid

    def get_source(self, source_id: str) -> Optional[SourceRecord]:
        if not self._conn:
            return None
        row = self._conn.execute("SELECT * FROM sources WHERE id=?", (source_id,)).fetchone()
        return SourceRecord(dict(row)) if row else None

    def list_sources(self, active_only: bool = False, limit: int = 100,
                     offset: int = 0) -> List[SourceRecord]:
        if not self._conn:
            return []
        q = "SELECT * FROM sources"
        params: list = []
        if active_only:
            q += " WHERE active=1"
        q += " ORDER BY global_score DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        rows = self._conn.execute(q, params).fetchall()
        return [SourceRecord(dict(r)) for r in rows]

    def search_sources(self, query: str = "", topic: str = "",
                       category: str = "", network: str = "",
                       limit: int = 50) -> List[SourceRecord]:
        if not self._conn:
            return []
        conditions = []
        params: list = []
        if query:
            conditions.append("(url LIKE ? OR notes LIKE ? OR topic LIKE ?)")
            params.extend([f"%{query}%"] * 3)
        if topic:
            conditions.append("topic LIKE ?")
            params.append(f"%{topic}%")
        if category:
            conditions.append("category=?")
            params.append(category)
        if network:
            conditions.append("network=?")
            params.append(network)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        q = f"SELECT * FROM sources{where} ORDER BY global_score DESC LIMIT ?"
        params.append(limit)
        rows = self._conn.execute(q, params).fetchall()
        return [SourceRecord(dict(r)) for r in rows]

    def update_source(self, source_id: str, **kwargs) -> bool:
        if not self._conn:
            return False
        allowed = {
            "url", "network", "category", "topic", "language",
            "trust_score", "utility_score", "freshness_score",
            "availability_score", "risk_score", "noise_score", "global_score",
            "last_checked", "last_seen_alive", "active", "notes",
        }
        updates = {k: v for k, v in kwargs.items() if k in allowed}
        if not updates:
            return False
        updates["updated_at"] = datetime.now(timezone.utc).isoformat()
        set_clause = ", ".join(f"{k}=?" for k in updates)
        values = list(updates.values()) + [source_id]
        self._conn.execute(f"UPDATE sources SET {set_clause} WHERE id=?", values)
        self._conn.commit()
        return True

    def delete_source(self, source_id: str) -> bool:
        if not self._conn:
            return False
        self._conn.execute("DELETE FROM sources WHERE id=?", (source_id,))
        self._conn.commit()
        return True

    def disable_source(self, source_id: str) -> bool:
        return self.update_source(source_id, active=0)

    def by_topic(self, topic: str, limit: int = 20) -> List[SourceRecord]:
        return self.search_sources(topic=topic, limit=limit)

    def stats(self) -> Dict[str, Any]:
        if not self._conn:
            return {"available": False}
        total = self._conn.execute("SELECT COUNT(*) as c FROM sources").fetchone()["c"]
        active = self._conn.execute("SELECT COUNT(*) as c FROM sources WHERE active=1").fetchone()["c"]
        by_network = {}
        for row in self._conn.execute("SELECT network, COUNT(*) as c FROM sources GROUP BY network"):
            by_network[row["network"]] = row["c"]
        by_category = {}
        for row in self._conn.execute("SELECT category, COUNT(*) as c FROM sources WHERE category!='' GROUP BY category"):
            by_category[row["category"]] = row["c"]
        avg_score = self._conn.execute("SELECT AVG(global_score) as avg FROM sources WHERE active=1").fetchone()["avg"]
        return {
            "available": True,
            "total": total, "active": active,
            "by_network": by_network, "by_category": by_category,
            "avg_global_score": round(avg_score or 0, 4),
            "db_path": str(self._path),
        }

    def import_seeds(self, seeds_path: Path) -> int:
        """Importe des sources depuis un fichier JSON de seeds."""
        if not seeds_path.exists():
            return 0
        try:
            data = json.loads(seeds_path.read_text(encoding="utf-8"))
            seeds = data if isinstance(data, list) else data.get("seeds", [])
            added = 0
            for s in seeds:
                sid = self.add_source(s["url"], **{k: v for k, v in s.items() if k != "url"})
                if sid:
                    added += 1
            return added
        except Exception as e:
            _log.error("import_seeds error: %s", e)
            return 0
