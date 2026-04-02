#!/usr/bin/env python3
"""
scripts/migrate_jsonl_to_sqlite.py — Migre conversations.jsonl vers SQLite.

Usage : python scripts/migrate_jsonl_to_sqlite.py
        python scripts/migrate_jsonl_to_sqlite.py --dry-run
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path.home() / "Orion"
sys.path.insert(0, str(ROOT))

from memory.store import ConversationStore

JSONL = ROOT / "data" / "memory" / "conversations.jsonl"
DB    = ROOT / "data" / "memory" / "conversations.db"


def migrate(dry_run: bool = False):
    if not JSONL.exists():
        print(f"[migrate] Fichier source absent : {JSONL}")
        return

    store = ConversationStore(DB)
    if not store.available:
        print("[migrate] ERREUR : impossible d'initialiser SQLite")
        sys.exit(1)

    lines = JSONL.read_text(encoding="utf-8").splitlines()
    total = skipped = inserted = 0

    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        total += 1
        try:
            r = json.loads(raw)
        except Exception:
            skipped += 1
            continue

        session_id = r.get("session_id", "default")
        user       = r.get("user", "").strip()
        assistant  = r.get("assistant", "").strip()
        model      = r.get("model_used", "")
        ts         = r.get("timestamp", "")

        if not user and not assistant:
            skipped += 1
            continue

        if dry_run:
            inserted += 1
            continue

        # Idempotence : on insère toujours (SQLite auto-incrémente)
        # Pour éviter les doublons exacts, on pourrait vérifier par hash —
        # pour simplifier, on insère toutes les lignes non-vides.
        if user:
            store.add_exchange(session_id, "user", user, model)
        if assistant:
            store.add_exchange(session_id, "assistant", assistant, model)
        inserted += 1

    stats = store.stats()
    print(f"[migrate] {'DRY RUN — ' if dry_run else ''}Terminé")
    print(f"  Lignes JSONL  : {total}")
    print(f"  Ignorées      : {skipped}")
    print(f"  Échanges traités : {inserted}")
    if not dry_run:
        print(f"  DB sessions   : {stats.get('sessions', '?')}")
        print(f"  DB échanges   : {stats.get('exchanges', '?')}")
        print(f"  DB taille     : {stats.get('db_size_mb', '?')} Mo")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Migration JSONL → SQLite")
    parser.add_argument("--dry-run", action="store_true", help="Simule sans écrire")
    args = parser.parse_args()
    migrate(dry_run=args.dry_run)
