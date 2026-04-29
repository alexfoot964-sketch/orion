"""
memory/preferences.py — Préférences de style par session (PreferencesStore).

Entièrement autonome : pas de dépendances sur orion.py.
"""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Dict, List, Tuple


# ── Patterns de détection ──────────────────────────────────────────────────────

PREF_DETECT: List[Tuple] = [
    (re.compile(r'\b(court|bref|concis|brièvement)\b', re.I),                          "style", "court"),
    (re.compile(r'\b(détaillé|complet|exhaustif|développe|approfondi|plus\s+long)\b', re.I), "style", "long"),
    (re.compile(r'(pas\s+poli|sans\s+politesse|sans\s+formule|sois\s+direct|direct)', re.I), "ton",   "direct"),
    (re.compile(r'\b(formel|soutenu|professionnel)\b', re.I),                           "ton",   "formel"),
    (re.compile(r'\b(chaleureux|sympa|amical|bienveillant|doux)\b', re.I),              "ton",   "chaleureux"),
    (re.compile(r'\b(d[eé]contract[eé]|casual|relax|cool)\b', re.I),                   "ton",   "decontracte"),
    (re.compile(r'\b(humour|blague|drôle|fun)\b', re.I),                               "ton",   "humour"),
    (re.compile(r'\b(emoji|émoticône)\b', re.I),                                        "style", "emoji"),
    (re.compile(r'(sans\s+emoji|pas\s+d.emoji)', re.I),                                "style", "noemoji"),
    (re.compile(r'\bréponds?\s+en\s+anglais\b', re.I),                                 "langue","en"),
    (re.compile(r'\bréponds?\s+en\s+fran[cç]ais\b', re.I),                            "langue","fr"),
]

PREF_RESET = re.compile(
    r'\b(normal|réinitialis|reset\s+prefs?|par\s+défaut|oublie\s+mes\s+pr[eé]f[eé]rences)\b', re.I
)

PREF_LABELS: Dict[Tuple[str, str], str] = {
    ("style", "court"):       "Réponses courtes (2-3 phrases max).",
    ("style", "long"):        "Réponses complètes et détaillées.",
    ("style", "emoji"):       "Utilise des emojis pour rendre les réponses vivantes.",
    ("style", "noemoji"):     "Pas d'emojis.",
    ("ton",   "direct"):      "Ton direct, sans politesse superflue.",
    ("ton",   "formel"):      "Ton formel et professionnel.",
    ("ton",   "chaleureux"):  "Ton chaleureux et bienveillant.",
    ("ton",   "decontracte"): "Ton décontracté et naturel.",
    ("ton",   "humour"):      "Humour bienvenu dans les réponses.",
    ("langue","en"):          "Réponds en anglais.",
    ("langue","fr"):          "Réponds en français.",
}

# Nombre d'échanges avant de proposer un réglage du style de communication
COMM_STYLE_ONBOARDING_AT = 3

HESITATION_RE = re.compile(
    r'\b(sais?\s*pas|h[eé]sit|pas\s+s[uû]r|peut[- ]?[eê]tre|ou\s+bien|ou\s+alors|'
    r'quel(?:le)?\s+(?:est\s+le\s+)?mieux|comment\s+choisir|lequel|laquelle)\b',
    re.I
)


def detect_hesitation(text: str) -> bool:
    if len(text) < 12:
        return False
    return bool(HESITATION_RE.search(text))


# ── PreferencesStore ───────────────────────────────────────────────────────────

class PreferencesStore:
    def __init__(self, path: Path):
        self._path = path
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()
        self._data: Dict[str, Dict[str, str]] = {}
        self._load()

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            self._data = json.loads(self._path.read_text(encoding="utf-8"))
        except Exception:
            self._data = {}

    async def _save(self) -> None:
        async with self._lock:
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._path)

    def get(self, session_id: str) -> Dict[str, str]:
        return self._data.get(session_id, {})

    async def detect_and_update(self, session_id: str, text: str) -> List[str]:
        if len(text) < 8:
            return []
        if PREF_RESET.search(text):
            if session_id in self._data:
                del self._data[session_id]
                await self._save()
            return ["reset"]
        updated = []
        for pattern, key, val in PREF_DETECT:
            if pattern.search(text):
                sess = self._data.setdefault(session_id, {})
                if sess.get(key) != val:
                    sess[key] = val
                    updated.append(key)
        if updated:
            await self._save()
        return updated

    def reset(self, session_id: str) -> None:
        """Supprime les préférences d'une session."""
        self._data.pop(session_id, None)
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self._save())
        except RuntimeError:
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._path)

    def get_context_block(self, session_id: str) -> str:
        prefs = self.get(session_id)
        if not prefs:
            return ""
        lines = [PREF_LABELS.get((k, v), f"{k}={v}") for k, v in prefs.items()]
        return "\n".join(f"- {l}" for l in lines)

    def count(self, session_id: str) -> int:
        return len(self.get(session_id))
