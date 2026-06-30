"""
memory/store.py — Persistance long-terme des conversations en SQLite.

Dégradation gracieuse : si SQLite échoue (rare), les méthodes retournent
des valeurs vides sans lever d'exception.
"""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional


class ConversationStore:
    """Stockage SQLite des échanges et sessions Orion."""

    def __init__(self, db_path: Path):
        self._db_path = db_path
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._available = False
        self._conn: Optional[sqlite3.Connection] = None
        self._init()

    def _init(self):
        try:
            self._conn = sqlite3.connect(
                str(self._db_path),
                check_same_thread=False,
                timeout=10,
            )
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA cache_size=-65536")
            self._conn.execute("PRAGMA temp_store=MEMORY")
            self._conn.execute("PRAGMA mmap_size=268435456")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._migrate()
            self._available = True
        except Exception:
            self._available = False

    def _migrate(self):
        if self._conn is None:
            raise RuntimeError("ConversationStore: connexion SQLite non initialisée")
        self._conn.executescript("""
            CREATE TABLE IF NOT EXISTS exchanges (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id  TEXT    NOT NULL,
                role        TEXT    NOT NULL CHECK(role IN ('user','assistant','system')),
                content     TEXT    NOT NULL,
                model_used  TEXT    DEFAULT '',
                ts          TEXT    NOT NULL,
                token_count INTEGER DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_exchanges_session ON exchanges(session_id);
            CREATE INDEX IF NOT EXISTS idx_exchanges_ts      ON exchanges(ts);

            CREATE TABLE IF NOT EXISTS sessions (
                session_id     TEXT PRIMARY KEY,
                created_at     TEXT NOT NULL,
                last_active    TEXT NOT NULL,
                message_count  INTEGER DEFAULT 0,
                summary        TEXT    DEFAULT ''
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS exchanges_fts
                USING fts5(content, session_id UNINDEXED, tokenize='unicode61');
        """)
        self._conn.commit()

    # ── Écriture ──────────────────────────────────────────────────────────────

    def add_exchange(
        self,
        session_id: str,
        role: str,
        content: str,
        model_used: str = "",
        token_count: int = 0,
    ) -> bool:
        if not self._available or self._conn is None:
            return False
        ts = datetime.now(timezone.utc).isoformat()
        try:
            with self._lock:
                self._conn.execute(
                    "INSERT INTO exchanges (session_id, role, content, model_used, ts, token_count) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (session_id, role, content, model_used, ts, token_count),
                )
                # Upsert session
                self._conn.execute("""
                    INSERT INTO sessions (session_id, created_at, last_active, message_count)
                    VALUES (?, ?, ?, 1)
                    ON CONFLICT(session_id) DO UPDATE SET
                        last_active   = excluded.last_active,
                        message_count = message_count + 1
                """, (session_id, ts, ts))
                # FTS
                self._conn.execute(
                    "INSERT INTO exchanges_fts (content, session_id) VALUES (?, ?)",
                    (content, session_id),
                )
                self._conn.commit()
            return True
        except Exception:
            return False

    def update_summary(self, session_id: str, summary: str) -> bool:
        if not self._available or self._conn is None:
            return False
        try:
            with self._lock:
                self._conn.execute(
                    "UPDATE sessions SET summary = ? WHERE session_id = ?",
                    (summary, session_id),
                )
                self._conn.commit()
            return True
        except Exception:
            return False

    # ── Lecture ───────────────────────────────────────────────────────────────

    def get_history(self, session_id: str, limit: int = 10) -> List[Dict]:
        if not self._available or self._conn is None:
            return []
        try:
            with self._lock:
                rows = self._conn.execute(
                    "SELECT role, content, model_used, ts, token_count "
                    "FROM exchanges WHERE session_id = ? ORDER BY id DESC LIMIT ?",
                    (session_id, limit),
                ).fetchall()
            return [dict(r) for r in reversed(rows)]
        except Exception:
            return []

    def list_sessions(self) -> List[Dict]:
        if not self._available or self._conn is None:
            return []
        try:
            with self._lock:
                rows = self._conn.execute(
                    "SELECT session_id, created_at, last_active, message_count, summary "
                    "FROM sessions ORDER BY last_active DESC"
                ).fetchall()
            return [dict(r) for r in rows]
        except Exception:
            return []

    def get_session(self, session_id: str) -> Optional[Dict]:
        if not self._available or self._conn is None:
            return None
        try:
            with self._lock:
                row = self._conn.execute(
                    "SELECT session_id, created_at, last_active, message_count, summary "
                    "FROM sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
            return dict(row) if row else None
        except Exception:
            return None

    def delete_session(self, session_id: str) -> int:
        if not self._available or self._conn is None:
            return 0
        try:
            with self._lock:
                cur = self._conn.execute(
                    "DELETE FROM exchanges WHERE session_id = ?", (session_id,)
                )
                deleted = cur.rowcount
                self._conn.execute(
                    "DELETE FROM sessions WHERE session_id = ?", (session_id,)
                )
                self._conn.commit()
            return deleted
        except Exception:
            return 0

    def search_fulltext(self, query: str, limit: int = 10) -> List[Dict]:
        if not self._available or self._conn is None:
            return []
        try:
            with self._lock:
                # FTS5 en priorité, LIKE en fallback
                try:
                    rows = self._conn.execute(
                        "SELECT e.session_id, e.role, e.content, e.ts, e.model_used "
                        "FROM exchanges e "
                        "JOIN exchanges_fts f ON f.rowid = e.id "
                        "WHERE exchanges_fts MATCH ? "
                        "ORDER BY e.id DESC LIMIT ?",
                        (query, limit),
                    ).fetchall()
                except sqlite3.OperationalError:
                    rows = self._conn.execute(
                        "SELECT session_id, role, content, ts, model_used "
                        "FROM exchanges WHERE content LIKE ? ORDER BY id DESC LIMIT ?",
                        (f"%{query}%", limit),
                    ).fetchall()
            return [dict(r) for r in rows]
        except Exception:
            return []

    def stats(self) -> Dict:
        if not self._available or self._conn is None:
            return {"available": False}
        try:
            with self._lock:
                row = self._conn.execute(
                    "SELECT (SELECT COUNT(*) FROM sessions), (SELECT COUNT(*) FROM exchanges)"
                ).fetchone()
            n_sessions, n_exchanges = row[0], row[1]
            size_mb = round(self._db_path.stat().st_size / 1_000_000, 2) if self._db_path.exists() else 0.0
            return {
                "available": True,
                "sessions":  n_sessions,
                "exchanges": n_exchanges,
                "db_size_mb": size_mb,
                "db_path":   str(self._db_path),
            }
        except Exception:
            return {"available": False}

    @property
    def available(self) -> bool:
        return self._available
