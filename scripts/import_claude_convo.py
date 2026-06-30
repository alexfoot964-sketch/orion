#!/usr/bin/env python3
"""
Importe une conversation Claude (JSONL) dans la base Orion (conversations.db).

Usage:
    python scripts/import_claude_convo.py <path/to/session.jsonl>
    python scripts/import_claude_convo.py  # utilise la dernière session Claude du projet courant

Les échanges sont stockés sous session_id "claude_<uuid>" pour les distinguer
des sessions Orion natives.
"""
from __future__ import annotations

import json
import sqlite3
import sys
import threading
from pathlib import Path
from typing import Optional


ORION_ROOT = Path(__file__).resolve().parent.parent
DB_PATH    = ORION_ROOT / "data" / "memory" / "conversations.db"
CLAUDE_PROJECTS_ROOT = Path.home() / ".claude" / "projects"


# ── Helpers ──────────────────────────────────────────────────────────────────

def find_latest_jsonl() -> Optional[Path]:
    """Trouve le JSONL de session Claude le plus récent dans tous les projets."""
    candidates = list(CLAUDE_PROJECTS_ROOT.rglob("*.jsonl"))
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_mtime)


def extract_messages(jsonl_path: Path) -> tuple[str, list[dict]]:
    """Retourne (session_id, [{"role","content","ts"}])."""
    session_id = jsonl_path.stem  # UUID du fichier
    messages: list[dict] = []

    for raw in jsonl_path.read_text(encoding="utf-8").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            record = json.loads(raw)
        except json.JSONDecodeError:
            continue

        rtype = record.get("type")
        if rtype not in ("user", "assistant"):
            continue

        msg = record.get("message", {})
        content = msg.get("content", "")

        # content peut être une liste de blocs {type, text} ou une string
        if isinstance(content, list):
            parts: list[str] = []
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    text = block.get("text", "").strip()
                    if text:
                        parts.append(text)
            content = "\n".join(parts)

        content = content.strip() if isinstance(content, str) else ""
        if not content:
            continue

        messages.append({
            "role":    rtype,           # "user" | "assistant"
            "content": content,
            "ts":      record.get("timestamp", ""),
        })

    return session_id, messages


# ── SQLite import ─────────────────────────────────────────────────────────────

def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript("""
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
    conn.commit()


def import_messages(session_id: str, messages: list[dict]) -> int:
    """Insère les messages dans Orion DB. Retourne le nombre inséré."""
    if not messages:
        return 0

    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    _ensure_schema(conn)

    orion_session_id = f"claude_{session_id}"

    # Vérifie si la session existe déjà → skip doublons
    existing = conn.execute(
        "SELECT message_count FROM sessions WHERE session_id = ?",
        (orion_session_id,)
    ).fetchone()
    if existing:
        print(f"Session {orion_session_id!r} déjà présente ({existing[0]} messages). Abandon.")
        conn.close()
        return 0

    created_at  = messages[0]["ts"] or messages[0].get("ts", "")
    last_active = messages[-1]["ts"] or messages[-1].get("ts", "")

    inserted = 0
    for m in messages:
        ts = m["ts"] or last_active
        conn.execute(
            "INSERT INTO exchanges (session_id, role, content, model_used, ts, token_count) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (orion_session_id, m["role"], m["content"], "claude-sonnet-4-6", ts, 0),
        )
        conn.execute(
            "INSERT INTO exchanges_fts (content, session_id) VALUES (?, ?)",
            (m["content"], orion_session_id),
        )
        inserted += 1

    conn.execute(
        "INSERT INTO sessions (session_id, created_at, last_active, message_count) VALUES (?, ?, ?, ?)",
        (orion_session_id, created_at, last_active, inserted),
    )
    conn.commit()
    conn.close()
    return inserted


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    if len(sys.argv) >= 2:
        jsonl_path = Path(sys.argv[1]).expanduser().resolve()
    else:
        jsonl_path = find_latest_jsonl()
        if not jsonl_path:
            print("Aucun fichier JSONL Claude trouvé.")
            sys.exit(1)

    if not jsonl_path.exists():
        print(f"Fichier introuvable : {jsonl_path}")
        sys.exit(1)

    print(f"Source  : {jsonl_path}")
    print(f"DB      : {DB_PATH}")

    session_id, messages = extract_messages(jsonl_path)
    print(f"Session : {session_id}  ({len(messages)} messages extraits)")

    n = import_messages(session_id, messages)
    if n:
        print(f"Importé : {n} échanges → session 'claude_{session_id}'")
    else:
        print("Rien importé.")


if __name__ == "__main__":
    main()
