"""
memory/profile.py — Profil utilisateur persistant (UserProfile).

Entièrement autonome : pas de dépendances sur orion.py.
"""
from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


# ── Patterns d'extraction ──────────────────────────────────────────────────────

PROFILE_PATTERNS = [
    (re.compile(r"je\s+m['\u2019]appelle\s+(\w+)", re.I), "name"),
    (re.compile(r"appelle.moi\s+(\w+)", re.I), "name"),
    (re.compile(r"mon\s+(?:pr\u00e9nom|nom)\s+(?:est\s+)?(\w+)", re.I), "name"),
    (re.compile(r"mon\s+projet\s+(?:est|s['\u2019]appelle|c['\u2019]est)?\s*(.+?)(?:\.|,|$)", re.I), "project"),
    (re.compile(r"j['\u2019]utilise\s+(.+?)(?:\.|,|$)", re.I), "stack"),
    (re.compile(r"ma\s+stack\s+(?:est\s+)?(.+?)(?:\.|,|$)", re.I), "stack"),
    (re.compile(r"je\s+pr\u00e9f[e\u00e8]re\s+(.+?)(?:\.|,|$)", re.I), "preference"),
    (re.compile(r"je\s+vis\s+[à a]\s+(.+?)(?:\.|,|$)", re.I), "location"),
    (re.compile(r"j['\u2019]habite\s+[\u00e0 a]?\s*(.+?)(?:\.|,|$)", re.I), "location"),
]


def _default_delivery_address() -> Dict[str, str]:
    return {
        "first_name": "",
        "last_name": "",
        "street": "",
        "city": "",
        "postal_code": "",
        "country": "France",
    }


def _sanitize_delivery_address(data: Optional[Dict[str, Any]]) -> Dict[str, str]:
    base = _default_delivery_address()
    if not isinstance(data, dict):
        return base
    for k in base.keys():
        v = data.get(k)
        if v is not None:
            base[k] = str(v).strip()
    if not base.get("country"):
        base["country"] = "France"
    return base


# ── UserProfile ────────────────────────────────────────────────────────────────

class UserProfile:
    def __init__(self, path: Path):
        self._path = path
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()
        self._facts: Dict[str, str] = {}
        self._delivery_address: Dict[str, str] = _default_delivery_address()
        self.load()

    def load(self) -> None:
        if not self._path.exists():
            self._facts = {}
            self._delivery_address = _default_delivery_address()
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            raw = data.get("facts", {})
            self._facts = {k: v["value"] if isinstance(v, dict) else v
                           for k, v in raw.items()}
            self._delivery_address = _sanitize_delivery_address(data.get("delivery_address"))
        except Exception:
            self._facts = {}
            self._delivery_address = _default_delivery_address()

    async def save(self) -> None:
        async with self._lock:
            existing: Dict = {}
            try:
                existing = json.loads(self._path.read_text(encoding="utf-8"))
            except Exception:
                pass
            existing.update({
                "version": "1",
                "updated": datetime.now(timezone.utc).isoformat(),
                "facts": {k: {"value": v} for k, v in self._facts.items()},
                "delivery_address": self._delivery_address,
            })
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self._path)

    def get_context_block(self) -> str:
        parts = []
        if self._facts:
            parts.append(", ".join(f"{k}={v}" for k, v in self._facts.items()))
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            topics = raw.get("recurring_topics", {})
            if topics:
                top5 = sorted(topics.items(), key=lambda x: x[1], reverse=True)[:5]
                parts.append("intérêts: " + ", ".join(w for w, _ in top5))
            peak = max(raw.get("interaction_history", {}).items(),
                       key=lambda x: x[1], default=(None, 0))[0]
            if peak:
                parts.append(f"actif: {peak}")
        except Exception:
            pass
        return ", ".join(parts) if parts else "[Aucun profil enregistré]"

    def count(self) -> int:
        return len(self._facts)

    def get_delivery_address(self) -> Dict[str, str]:
        return dict(self._delivery_address)

    async def set_delivery_address(self, data: Dict[str, Any]) -> Dict[str, str]:
        self._delivery_address = _sanitize_delivery_address(data)
        await self.save()
        return dict(self._delivery_address)

    async def extract_and_store(self, text: str) -> List[str]:
        updated = []
        for pattern, key in PROFILE_PATTERNS:
            m = pattern.search(text)
            if m:
                val = m.group(1).strip().rstrip(".,;")
                if val and len(val) <= 200 and self._facts.get(key) != val:
                    self._facts[key] = val
                    updated.append(key)
        if updated:
            await self.save()
        return updated
