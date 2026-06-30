"""
agent/cognition.py — Couche cognitive d'Orion.

Trois composants qui fonctionnent ensemble pour que chaque interaction
améliore les suivantes :

  EpisodicMemory   — mémorise ce qui a marché, injecte des exemples concrets
  UserProfile      — apprend qui est l'utilisateur au fil des échanges
  ToolPerformance  — mesure les outils, oriente vers ceux qui marchent
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

_log = logging.getLogger("orion.cognition")

# ── Chemins ───────────────────────────────────────────────────────────────────

_ROOT         = Path.home() / "Orion"
_EPISODES_FILE = _ROOT / "data" / "memory" / "episodes.jsonl"
_PROFILE_FILE  = _ROOT / "data" / "memory" / "user_profile.json"
_TOOL_PERF_FILE= _ROOT / "data" / "ops"    / "tool_performance.json"

for _p in [_EPISODES_FILE.parent, _TOOL_PERF_FILE.parent]:
    _p.mkdir(parents=True, exist_ok=True)

# Défini ici pour être disponible dans toute la classe EpisodicMemory et les suivantes
_WORD_RE   = re.compile(r'\w+')
_WORDS5_RE = re.compile(r'\b([a-zA-ZÀ-ÖÙ-öù-ÿ]{5,})\b')


# ══════════════════════════════════════════════════════════════════════════════
# 1. MÉMOIRE ÉPISODIQUE
# Sauvegarde les tâches terminées (succès ET échecs) et retrouve les exemples
# similaires pour les injecter dans le prompt avant la prochaine tâche.
# ══════════════════════════════════════════════════════════════════════════════

class EpisodicMemory:
    MAX_EPISODES = 500  # gardés dans le fichier
    MAX_INJECT   = 3    # max exemples injectés dans le prompt

    def __init__(self):
        self._cache: Optional[List[Dict]] = None
        self._cache_mtime: float = 0.0

    def save_episode(self, task_id: str, goal: str, tools_used: List[str],
                     success: bool, duration_ms: int, summary: str = "") -> None:
        """Enregistre l'issue d'une tâche pour apprentissage futur."""
        episode = {
            "ts":       datetime.now(timezone.utc).isoformat(),
            "id":       task_id,
            "goal":     goal[:300],
            "tools":    tools_used[:20],
            "success":  success,
            "duration_ms": duration_ms,
            "summary":  summary[:400],
        }
        try:
            with _EPISODES_FILE.open("a", encoding="utf-8") as f:
                f.write(json.dumps(episode, ensure_ascii=False) + "\n")
            self._trim()
        except Exception as e:
            _log.warning("EpisodicMemory.save_episode failed: %s", e)

    def _trim(self):
        """Garde les N épisodes les plus récents (écriture atomique)."""
        try:
            lines = _EPISODES_FILE.read_text(encoding="utf-8").splitlines()
            if len(lines) > self.MAX_EPISODES:
                trimmed = "\n".join(lines[-self.MAX_EPISODES:]) + "\n"
                tmp = _EPISODES_FILE.with_suffix(".tmp")
                tmp.write_text(trimmed, encoding="utf-8")
                tmp.replace(_EPISODES_FILE)
        except Exception as e:
            _log.warning("EpisodicMemory._trim failed: %s", e)

    def _load(self) -> List[Dict]:
        try:
            mtime = _EPISODES_FILE.stat().st_mtime if _EPISODES_FILE.exists() else 0.0
            if self._cache is not None and mtime == self._cache_mtime:
                return self._cache
            episodes = [
                json.loads(l) for l in
                _EPISODES_FILE.read_text(encoding="utf-8").splitlines()
                if l.strip()
            ]
            self._cache = episodes
            self._cache_mtime = mtime
            return episodes
        except Exception:
            return []

    def find_similar(self, goal: str, n: int = 3, success_only: bool = False) -> List[Dict]:
        """Trouve les épisodes passés dont le goal ressemble au goal courant."""
        episodes = self._load()
        goal_words = set(_WORD_RE.findall(goal.lower()))
        scored = []
        for ep in reversed(episodes):  # plus récents en premier
            if success_only and not ep.get("success"):
                continue
            ep_words = set(_WORD_RE.findall(ep.get("goal", "").lower()))
            if not ep_words:
                continue
            overlap = len(goal_words & ep_words) / max(len(goal_words | ep_words), 1)
            if overlap > 0.2:  # au moins 20% de mots en commun
                scored.append((overlap, ep))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [ep for _, ep in scored[:n]]

    def format_examples_for_prompt(self, goal: str) -> str:
        """Retourne les exemples similaires formatés pour injection dans le system prompt."""
        similar = self.find_similar(goal, n=self.MAX_INJECT, success_only=True)
        if not similar:
            return ""
        lines = ["Exemples de tâches similaires réussies (reproduis la même séquence d'outils) :"]
        for ep in similar:
            tools = " → ".join(ep.get("tools", []))
            lines.append(f'  • "{ep["goal"][:80]}" → {tools}')
        return "\n".join(lines)

    def get_failing_patterns(self) -> str:
        """Retourne les patterns qui ont échoué pour les éviter."""
        episodes = self._load()
        failed = [ep for ep in episodes[-50:] if not ep.get("success")]
        if not failed:
            return ""
        tool_failures: Dict[str, int] = {}
        for ep in failed:
            for t in ep.get("tools", []):
                tool_failures[t] = tool_failures.get(t, 0) + 1
        if not tool_failures:
            return ""
        worst = sorted(tool_failures.items(), key=lambda x: x[1], reverse=True)[:3]
        return "Outils ayant souvent échoué récemment : " + ", ".join(f"{t}({n}x)" for t, n in worst)


# ══════════════════════════════════════════════════════════════════════════════
# 2. PROFIL UTILISATEUR
# Apprend qui est l'utilisateur à partir de ses messages et tâches.
# Injecte ce contexte dans les prompts pour des réponses personnalisées.
# ══════════════════════════════════════════════════════════════════════════════

_STOPWORDS = frozenset({
    "cette", "celui", "cela", "dans", "avec", "pour", "mais", "donc",
    "aussi", "comme", "fait", "faire", "avoir", "être", "quand", "comment",
})

_FACT_PATTERNS = [
    # (compiled_regex, clé, transformateur)
    (re.compile(r"(?:je m[''']appelle|appelle.moi|mon nom est)\s+([A-ZÀ-Ö][a-zà-ö]+(?:\s+[A-ZÀ-Öa-zà-ö]+)?)", re.I), "name", None),
    (re.compile(r"je (?:suis|travaille comme|suis)\s+(développeur|dev|ingénieur|designer|admin|étudiant|freelance|entrepreneur)[^.]*", re.I), "role", None),
    (re.compile(r"(?:mon projet|je travaille sur|je développe)\s+([^.,\n]{5,60})", re.I), "current_project", None),
    (re.compile(r"(?:j[''']utilise|ma stack|je code en|mon langage)\s+([^.,\n]{3,40})", re.I), "stack", None),
    (re.compile(r"(?:j[''']habite|je vis|je suis basé)\s+(?:à|a|en|au)?\s*([A-ZÀ-Öa-zà-ö][^.,\n]{2,30})", re.I), "location", None),
    (re.compile(r"(?:je préfère|j[''']aime|j[''']adore)\s+([^.,\n]{5,60})", re.I), "preference", None),
    (re.compile(r"(?:j[''']ai besoin|j[''']ai un problème avec|je bloque sur)\s+([^.,\n]{5,80})", re.I), "current_need", None),
    (re.compile(r"(?:mon budget|je peux dépenser|j[''']ai)\s+(\d+\s*€[^.]*)", re.I), "budget", None),
]

class UserProfile:
    def __init__(self):
        self._data: Optional[Dict] = None

    def _load(self) -> Dict:
        if self._data is not None:
            return self._data
        try:
            raw = json.loads(_PROFILE_FILE.read_text(encoding="utf-8"))
            self._data = raw if isinstance(raw, dict) else {}
        except Exception:
            self._data = {}
        return self._data

    def _save(self, data: Dict) -> None:
        self._data = data
        try:
            data["updated"] = datetime.now(timezone.utc).isoformat()
            _PROFILE_FILE.write_text(
                json.dumps(data, ensure_ascii=False), encoding="utf-8"
            )
        except Exception as e:
            _log.warning("UserProfile._save failed: %s", e)

    def update_from_message(self, message: str) -> None:
        """Extrait et persist des faits sur l'utilisateur depuis un message."""
        data = self._load()
        facts = data.setdefault("facts", {})
        history = data.setdefault("interaction_history", {})

        # Extraction de faits structurés
        for pattern, key, transform in _FACT_PATTERNS:
            m = pattern.search(message)
            if m:
                val = m.group(1).strip()
                if transform:
                    val = transform(val)
                if val and len(val) > 2:
                    facts[key] = val

        # Comptage des sujets abordés (pour détecter les intérêts récurrents)
        hour = datetime.now(timezone.utc).hour
        slot = "morning" if 6 <= hour < 12 else "afternoon" if 12 <= hour < 18 else "evening" if 18 <= hour < 23 else "night"
        history[slot] = history.get(slot, 0) + 1

        # Sujets récurrents : mots non-triviaux mentionnés souvent
        recurring = data.setdefault("recurring_topics", {})
        words = _WORDS5_RE.findall(message.lower())
        for w in words:
            if w not in _STOPWORDS:
                recurring[w] = recurring.get(w, 0) + 1

        # Élagage immédiat dès que trop grand, garde les 50 tops
        if len(recurring) > 100:
            top50 = sorted(recurring.items(), key=lambda x: x[1], reverse=True)[:50]
            data["recurring_topics"] = dict(top50)

        self._save(data)

    def update_from_task(self, goal: str, tools_used: List[str], success: bool) -> None:
        """Apprend des tâches exécutées : quels outils pour quels besoins."""
        data = self._load()
        tool_prefs = data.setdefault("effective_tools", {})
        for t in tools_used:
            entry = tool_prefs.setdefault(t, {"calls": 0, "successes": 0})
            entry["calls"] += 1
            if success:
                entry["successes"] += 1
        # Extraire les sujets du goal
        self.update_from_message(goal)
        self._save(data)

    def get_context(self) -> str:
        """Retourne un résumé du profil pour injection dans le system prompt."""
        data = self._load()
        facts = data.get("facts", {})
        if not facts and not data.get("recurring_topics"):
            return ""

        parts = []
        if facts.get("name"):
            parts.append(f"Prénom: {facts['name']}")
        if facts.get("role"):
            parts.append(f"Rôle: {facts['role']}")
        if facts.get("current_project"):
            parts.append(f"Projet en cours: {facts['current_project']}")
        if facts.get("stack"):
            parts.append(f"Stack: {facts['stack']}")
        if facts.get("location"):
            parts.append(f"Lieu: {facts['location']}")

        # Intérêts récurrents (top 5)
        recurring = data.get("recurring_topics", {})
        if recurring:
            top = sorted(recurring.items(), key=lambda x: x[1], reverse=True)[:5]
            topics = ", ".join(w for w, _ in top)
            parts.append(f"Sujets fréquents: {topics}")

        # Heure d'activité préférée
        history = data.get("interaction_history", {})
        if history:
            peak = max(history, key=lambda k: history[k])
            parts.append(f"Actif principalement: {peak}")

        return "Profil utilisateur:\n" + "\n".join(f"  {p}" for p in parts) if parts else ""

    def get_preferred_tools(self) -> List[str]:
        """Retourne les outils qui ont le meilleur taux de succès pour cet utilisateur."""
        data = self._load()
        tool_prefs = data.get("effective_tools", {})
        scored = []
        for tool, stats in tool_prefs.items():
            calls = stats.get("calls", 0)
            if calls >= 2:
                rate = stats.get("successes", 0) / calls
                scored.append((rate, calls, tool))
        scored.sort(reverse=True)
        return [t for _, _, t in scored[:6]]


# ══════════════════════════════════════════════════════════════════════════════
# 3. PERFORMANCE DES OUTILS
# Mesure chaque appel outil, calcule les taux de succès, oriente le routing.
# ══════════════════════════════════════════════════════════════════════════════

class ToolPerformance:
    _cache: Optional[Dict] = None
    _cache_mtime: float = 0

    def _load(self) -> Dict:
        try:
            mtime = _TOOL_PERF_FILE.stat().st_mtime
            if mtime == self._cache_mtime and self._cache is not None:
                return self._cache
            loaded = json.loads(_TOOL_PERF_FILE.read_text(encoding="utf-8"))
            self._cache = loaded if isinstance(loaded, dict) else {}
            self._cache_mtime = mtime
            return self._cache
        except Exception:
            self._cache = {}
            return self._cache

    def _save(self, data: Dict) -> None:
        self._cache = data
        try:
            _TOOL_PERF_FILE.write_text(
                json.dumps(data, ensure_ascii=False), encoding="utf-8"
            )
            self._cache_mtime = _TOOL_PERF_FILE.stat().st_mtime
        except Exception as e:
            _log.warning("ToolPerformance._save failed: %s", e)

    def record(self, tool_name: str, success: bool, duration_ms: int,
               error: str = "") -> None:
        """Enregistre le résultat d'un appel outil."""
        data = self._load()
        stats = data.setdefault(tool_name, {
            "calls": 0, "successes": 0, "failures": 0,
            "total_ms": 0, "last_error": "", "last_used": ""
        })
        stats["calls"]    += 1
        stats["total_ms"] += duration_ms
        stats["last_used"] = datetime.now(timezone.utc).isoformat()
        if success:
            stats["successes"] += 1
        else:
            stats["failures"]  += 1
            if error:
                stats["last_error"] = error[:200]
        self._save(data)

    def get_success_rate(self, tool_name: str) -> float:
        """Retourne le taux de succès [0.0, 1.0] d'un outil (1.0 si jamais utilisé)."""
        data = self._load()
        stats = data.get(tool_name, {})
        calls = stats.get("calls", 0)
        if calls == 0:
            return 1.0  # inconnu → optimiste
        return stats.get("successes", 0) / calls

    def get_avg_ms(self, tool_name: str) -> int:
        """Retourne la latence moyenne d'un outil (0 si jamais utilisé)."""
        data = self._load()
        stats = data.get(tool_name, {})
        calls = stats.get("calls", 0)
        if calls == 0:
            return 0
        return int(stats.get("total_ms", 0) / calls)

    def rank_tools(self, tool_names: List[str]) -> List[str]:
        """Trie les outils par taux de succès décroissant."""
        return sorted(tool_names, key=lambda t: -self.get_success_rate(t))

    def get_routing_hint(self, tools_in_scope: List[str]) -> str:
        """
        Retourne un hint pour le prompt : outils fiables vs outils à éviter.
        Seulement si on a assez de données (>= 5 appels).
        """
        data = self._load()
        reliable, broken = [], []
        for t in tools_in_scope:
            stats = data.get(t, {})
            calls = stats.get("calls", 0)
            if calls < 5:
                continue
            rate = stats.get("successes", 0) / calls
            avg_ms = int(stats.get("total_ms", 0) / calls) if calls else 0
            if rate >= 0.8:
                reliable.append(f"{t}({rate:.0%}, {avg_ms}ms)")
            elif rate < 0.4:
                broken.append(f"{t}({rate:.0%})")
        parts = []
        if reliable:
            parts.append("Outils fiables: " + ", ".join(reliable))
        if broken:
            parts.append("Outils instables (éviter si possible): " + ", ".join(broken))
        return "\n".join(parts)

    def disable_broken_tools(self, tool_names: List[str], min_calls: int = 10,
                              max_fail_rate: float = 0.9) -> List[str]:
        """Filtre les outils avec un taux d'échec > max_fail_rate."""
        return [
            t for t in tool_names
            if self.get_success_rate(t) > (1 - max_fail_rate)
            or self._load().get(t, {}).get("calls", 0) < min_calls
        ]


# ══════════════════════════════════════════════════════════════════════════════
# 4. EXTRACTEUR DE FAITS AUTOMATIQUE (pour le chat)
# Détecte en temps réel si l'utilisateur révèle quelque chose sur lui-même.
# ══════════════════════════════════════════════════════════════════════════════

_PROFILE_TRIGGERS = re.compile(
    r'\b(je suis|je m.appelle|appelle.moi|mon nom|je travaille|mon projet|'
    r'j.utilise|ma stack|je code|je vis|j.habite|je préfère|j.aime|'
    r'mon budget|j.ai besoin|je bloque|je dev|je build)\b',
    re.IGNORECASE,
)

def should_extract_profile(message: str) -> bool:
    """Vérifie rapidement si le message contient des infos sur l'utilisateur."""
    return bool(_PROFILE_TRIGGERS.search(message))


# ══════════════════════════════════════════════════════════════════════════════
# 5. CONTEXT BUILDER
# Assemble tous les contextes pour injection dans le system prompt.
# ══════════════════════════════════════════════════════════════════════════════

# Singletons
_episodic  = EpisodicMemory()
_profile   = UserProfile()
_tool_perf = ToolPerformance()


def build_agent_context(goal: str, tools_in_scope: List[str]) -> str:
    """
    Construit le contexte cognitif complet pour une tâche agent.
    Injecté dans le system prompt pour guider le modèle.
    """
    parts = []

    # Profil utilisateur
    profile_ctx = _profile.get_context()
    if profile_ctx:
        parts.append(profile_ctx)

    # Exemples de tâches similaires réussies
    examples = _episodic.format_examples_for_prompt(goal)
    if examples:
        parts.append(examples)

    # Hints de performance des outils
    routing_hint = _tool_perf.get_routing_hint(tools_in_scope)
    if routing_hint:
        parts.append(routing_hint)

    # Patterns d'échec à éviter
    fail_hint = _episodic.get_failing_patterns()
    if fail_hint:
        parts.append(fail_hint)

    return "\n\n".join(parts)


def record_task_outcome(task_id: str, goal: str, tools_used: List[str],
                        success: bool, duration_ms: int, summary: str = "") -> None:
    """Point d'entrée unique pour enregistrer la fin d'une tâche."""
    _episodic.save_episode(task_id, goal, tools_used, success, duration_ms, summary)
    _profile.update_from_task(goal, tools_used, success)


def record_tool_call(tool_name: str, success: bool, duration_ms: int,
                     error: str = "") -> None:
    """Point d'entrée unique pour enregistrer un appel outil."""
    _tool_perf.record(tool_name, success, duration_ms, error)


def update_user_profile(message: str) -> None:
    """Extrait les faits utilisateur d'un message de chat."""
    if should_extract_profile(message):
        _profile.update_from_message(message)


# ══════════════════════════════════════════════════════════════════════════════
# 6. MODÈLE DE SOI — ce qu'Orion sait de lui-même
# Construit dynamiquement à partir des vraies données : perf outils, épisodes,
# système. Injecté dans chaque prompt pour que le modèle agisse en connaissance
# de ses vraies capacités.
# ══════════════════════════════════════════════════════════════════════════════

def _get_system_snapshot() -> Dict[str, str]:
    """Lit CPU/RAM/modèle actif depuis le système."""
    snap: Dict[str, str] = {}
    try:
        import psutil
        vm = psutil.virtual_memory()
        snap["ram_used_pct"] = f"{vm.percent:.0f}%"
        snap["ram_available_gb"] = f"{vm.available / 1e9:.1f}GB"
        cpu = psutil.cpu_percent(interval=None)
        snap["cpu_pct"] = f"{cpu:.0f}%"
    except Exception:
        pass
    try:
        import httpx, asyncio
        # Lecture non-bloquante du modèle Ollama actif
        snap["ollama_model"] = os.environ.get("ORION_AGENT_MODEL", "llama3.2:3b")
    except Exception:
        snap["ollama_model"] = os.environ.get("ORION_AGENT_MODEL", "llama3.2:3b")
    return snap


def build_self_model() -> str:
    """
    Construit la description d'Orion par lui-même.
    Données réelles : perf outils, dernières tâches, profil utilisateur, système.
    Retourne un bloc court (< 400 chars) pour tenir dans 4096 tokens.
    """
    lines: List[str] = []

    # ── Identité de base ──────────────────────────────────────────────────────
    model = os.environ.get("ORION_AGENT_MODEL", "llama3.2:3b")
    sys_snap = _get_system_snapshot()
    ram = sys_snap.get("ram_available_gb", "?")
    cpu = sys_snap.get("cpu_pct", "?")
    lines.append(f"[MOI] Orion v4 · modèle={model} · RAM dispo={ram} · CPU={cpu}")

    # ── Ce que je sais faire (outils fiables) ────────────────────────────────
    perf_data = _tool_perf._load()
    reliable, struggling = [], []
    for tool, stats in perf_data.items():
        calls = stats.get("calls", 0)
        if calls < 3:
            continue
        rate = stats.get("successes", 0) / calls
        avg_ms = int(stats.get("total_ms", 0) / calls)
        if rate >= 0.75:
            reliable.append(f"{tool}({rate:.0%})")
        elif rate < 0.4:
            struggling.append(f"{tool}({rate:.0%})")

    if reliable:
        lines.append("Maîtrise: " + ", ".join(reliable[:6]))
    if struggling:
        lines.append("Instable: " + ", ".join(struggling[:4]) + " → éviter")

    # ── Ce que j'ai fait récemment ────────────────────────────────────────────
    episodes = _episodic._load()
    recent = episodes[-5:] if episodes else []
    if recent:
        ep_parts = []
        for ep in reversed(recent):
            icon = "✓" if ep.get("success") else "✗"
            tools = "→".join(ep.get("tools", [])[:3])
            ep_parts.append(f"{icon}{tools}")
        lines.append("Récent: " + " | ".join(ep_parts))

    # ── Qui est l'utilisateur ─────────────────────────────────────────────────
    try:
        prof_data = _profile._load()
        facts = prof_data.get("facts", {})
        user_parts = []
        if facts.get("name"):
            v = facts["name"]
            user_parts.append(v["value"] if isinstance(v, dict) else str(v))
        if facts.get("current_project"):
            v = facts["current_project"]
            user_parts.append("projet=" + (v["value"] if isinstance(v, dict) else str(v))[:30])
        topics = prof_data.get("recurring_topics", {})
        if topics:
            top3 = sorted(topics.items(), key=lambda x: x[1], reverse=True)[:3]
            user_parts.append("focus=" + ",".join(w for w, _ in top3))
        if user_parts:
            lines.append("Utilisateur: " + " · ".join(user_parts))
    except Exception:
        pass

    return "\n".join(lines)


def get_self_model_for_chat() -> str:
    """Version ultra-courte pour le chat (1 ligne, ~60 chars)."""
    try:
        model = os.environ.get("ORION_AGENT_MODEL", "llama3.2:3b")
        episodes = _episodic._load()
        total_tasks = len(episodes)
        successes = sum(1 for ep in episodes if ep.get("success"))
        rate = f"{successes/total_tasks:.0%}" if total_tasks else "?"
        return f"[Orion v4 · {model} · {total_tasks} tâches · {rate} succès]"
    except Exception:
        return "[Orion v4]"


def get_chat_context() -> str:
    """Contexte léger pour le chat quotidien (pas pour les tâches agent)."""
    return _profile.get_context()
