"""
memory/relational.py — Mémoire relationnelle lente et structurée.

Stockage JSON local, enrichi heuristiquement à partir des échanges.
Dégradation gracieuse: si le fichier est absent ou corrompu, on repart d'un
état vide sans faire échouer le runtime.
"""
from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List


_WS_RE = re.compile(r"\s+")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _norm(text: str) -> str:
    return _WS_RE.sub(" ", (text or "").strip().lower())


# Regexes pré-compilées (évite de les recompiler à chaque appel _extract_items)
_EXTRACT_PATTERNS = [
    # Préférences — formes naturelles
    ("preferences", re.compile(r"je\s+pr[ée]f[èe]re\s+(.+?)(?:[\.\,\;\n]|$)", re.I)),
    ("preferences", re.compile(r"j['']aime\s+(?:mieux|vraiment|bien)?\s+(.+?)(?:[\.\,\;\n]|$)", re.I)),
    ("preferences", re.compile(r"souviens.?toi\s+(?:que\s+)?(?:je\s+pr[ée]f[èe]re|j['']aime|je\s+veux)\s+(.+?)(?:[\.\,\;\n]|$)", re.I)),
    ("preferences", re.compile(r"note\s+(?:que\s+)?(?:je\s+pr[ée]f[èe]re|j['']aime)\s+(.+?)(?:[\.\,\;\n]|$)", re.I)),
    # Goals — formes naturelles
    ("goals",       re.compile(r"(?:mon\s+objectif|je\s+veux|j['']ai\s+besoin\s+de|je\s+dois|il\s+me\s+faut)\s+(.+?)(?:[\.\,\;\n]|$)", re.I)),
    ("goals",       re.compile(r"souviens.?toi\s+(?:que\s+)?(?:je\s+veux|mon\s+objectif|je\s+dois)\s+(.+?)(?:[\.\,\;\n]|$)", re.I)),
    ("goals",       re.compile(r"note\s+(?:que\s+)?(?:je\s+veux|mon\s+objectif)\s+(.+?)(?:[\.\,\;\n]|$)", re.I)),
    # Facts — formes naturelles
    ("facts",       re.compile(r"je\s+suis\s+(.+?)(?:[\.\,\;\n]|$)", re.I)),
    ("facts",       re.compile(r"j['']habite\s+(.+?)(?:[\.\,\;\n]|$)", re.I)),
    ("facts",       re.compile(r"mon\s+projet\s+(?:est|s['']appelle|c['']est|principal\s+est)?\s*(.+?)(?:[\.\,\;\n]|$)", re.I)),
    ("facts",       re.compile(r"je\s+travaille\s+(?:sur|avec|en)\s+(.+?)(?:[\.\,\;\n]|$)", re.I)),
    ("facts",       re.compile(r"j['']utilise\s+(.+?)(?:[\.\,\;\n]|$)", re.I)),
    ("facts",       re.compile(r"ma\s+stack\s+(?:est|c['']est)?\s*(.+?)(?:[\.\,\;\n]|$)", re.I)),
    ("facts",       re.compile(r"souviens.?toi\s+(?:que\s+)?(.+?)(?:[\.\,\;\n]|$)", re.I)),
    ("facts",       re.compile(r"note\s+(?:que\s+|comme\s+info\s+)?(.+?)(?:[\.\,\;\n]|$)", re.I)),
]
_PATTERN_CONCIS   = re.compile(r"sans blabla|direct|court|rapide|concis|pas de blabla", re.I)
_PATTERN_SECURITE = re.compile(r"s[ée]curit[ée]|sandbox|tests|isol[ée]", re.I)
_PATTERN_AUTONOME = re.compile(r"autonome|24/7|sans t[''']arreter|sans t[''']arr[êe]ter|full.?auto", re.I)


class RelationalMemory:
    def __init__(self, path: Path):
        self._path = path
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()
        self._data: Dict[str, Any] = {}
        self._ctx_cache: Dict[int, str] = {}
        self._semantic_cb: Any = None  # callback SemanticMemory.add (injecté depuis orion.py)
        self._load()

    def set_semantic_callback(self, cb: Any) -> None:
        """Injecte un callable(session_id, user_msg, assistant_msg, model, ts) pour cross-link."""
        self._semantic_cb = cb

    def _default(self) -> Dict[str, Any]:
        return {
            "version": 1,
            "updated_at": _now(),
            "preferences": [],
            "goals": [],
            "facts": [],
            "decision_patterns": [],
            "timeline": [],
        }

    def _load(self):
        if not self._path.exists():
            self._data = self._default()
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                base = self._default()
                base.update(raw)
                self._data = base
                return
        except Exception:
            pass
        self._data = self._default()

    async def _save_locked(self):
        self._data["updated_at"] = _now()
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self._path)

    async def ensure(self):
        async with self._lock:
            if not self._path.exists():
                await self._save_locked()

    def snapshot(self) -> Dict[str, Any]:
        return dict(self._data)

    def _push_unique(self, key: str, value: str, *, max_items: int, ts: str):
        clean = value.strip()[:300]
        if not clean:
            return
        bucket = [str(v).strip() for v in self._data.get(key, []) if str(v).strip()]
        seen = {_norm(v) for v in bucket}
        if _norm(clean) in seen:
            return
        bucket.append(clean)
        self._data[key] = bucket[-max_items:]
        timeline = list(self._data.get("timeline", []))
        timeline.append({"ts": ts, "type": key, "value": clean})
        self._data["timeline"] = timeline[-80:]

    def _extract_items(self, user_msg: str) -> Dict[str, List[str]]:
        text = (user_msg or "").strip()
        lowered = text.lower()
        found: Dict[str, List[str]] = {
            "preferences": [],
            "goals": [],
            "facts": [],
            "decision_patterns": [],
        }

        for bucket, pattern in _EXTRACT_PATTERNS:
            for match in pattern.finditer(text):
                value = match.group(1).strip(" .,;:")
                if value:
                    found[bucket].append(value[:300])

        if _PATTERN_CONCIS.search(lowered):
            found["decision_patterns"].append("préfère les réponses directes et concises")
        if _PATTERN_SECURITE.search(lowered):
            found["decision_patterns"].append("privilégie la sécurité, les tests et l’isolation")
        if _PATTERN_AUTONOME.search(lowered):
            found["goals"].append("souhaite une autonomie continue d’Orion")
        return found

    async def ingest_exchange(self, session_id: str, user_msg: str, assistant_msg: str = "") -> Dict[str, Any]:
        ts = _now()
        extracted = self._extract_items(user_msg)
        async with self._lock:
            for value in extracted["preferences"]:
                self._push_unique("preferences", value, max_items=24, ts=ts)
            for value in extracted["goals"]:
                self._push_unique("goals", value, max_items=24, ts=ts)
            for value in extracted["facts"]:
                self._push_unique("facts", value, max_items=24, ts=ts)
            for value in extracted["decision_patterns"]:
                self._push_unique("decision_patterns", value, max_items=16, ts=ts)
            if user_msg.strip():
                timeline = list(self._data.get("timeline", []))
                timeline.append({
                    "ts": ts,
                    "type": "exchange",
                    "session_id": session_id[:128],
                    "user": user_msg[:240],
                    "assistant": assistant_msg[:240],
                })
                self._data["timeline"] = timeline[-80:]
            await self._save_locked()
            self._invalidate_context_cache()
            data_snapshot = dict(self._data)
        # Cross-link : si de nouveaux items extraits → indexer dans SemanticMemory
        has_new = any(extracted[k] for k in ("preferences", "goals", "facts"))
        if has_new and self._semantic_cb is not None and user_msg.strip():
            try:
                await self._semantic_cb(session_id, user_msg, assistant_msg, "relational", ts)
            except Exception:
                pass
        return data_snapshot

    def _invalidate_context_cache(self):
        self._ctx_cache.clear()

    def get_context_block(self, limit: int = 6) -> str:
        cached = self._ctx_cache.get(limit)
        if cached is not None:
            return cached
        parts: List[str] = []
        prefs = [str(v).strip() for v in self._data.get("preferences", []) if str(v).strip()]
        goals = [str(v).strip() for v in self._data.get("goals", []) if str(v).strip()]
        facts = [str(v).strip() for v in self._data.get("facts", []) if str(v).strip()]
        patterns = [str(v).strip() for v in self._data.get("decision_patterns", []) if str(v).strip()]
        if prefs:
            parts.append("Préférences durables: " + " | ".join(prefs[-limit:]))
        if goals:
            parts.append("Objectifs long terme: " + " | ".join(goals[-limit:]))
        if facts:
            parts.append("Faits personnels stables: " + " | ".join(facts[-limit:]))
        if patterns:
            parts.append("Patterns de décision: " + " | ".join(patterns[-limit:]))
        result = "[MÉMOIRE RELATIONNELLE]\n" + "\n".join(parts) if parts else ""
        self._ctx_cache[limit] = result
        return result
