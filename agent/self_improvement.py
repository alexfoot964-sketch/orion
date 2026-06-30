"""
agent/self_improvement.py — Boucle fermée d'auto-analyse et d'amélioration.

Cycle :
  1. Analyser les épisodes récents (succès / échecs / patterns)
  2. Analyser les performances des outils
  3. Analyser les erreurs dans le journal de décisions
  4. Générer des objectifs concrets dans l'autonomy backlog
  5. Écrire des apprentissages dans identity_store (self_notes)

NeedDetector :
  Surveille les signaux en temps réel (corrections, erreurs, tool failures).
  Décide quand l'auto-amélioration est nécessaire sans schedule fixe.

Ne dépend d'aucun module externe non installé.
Toutes les opérations sont dans try/except.
"""
from __future__ import annotations

import json
import logging
import re
import time
from collections import Counter, defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_log = logging.getLogger("orion.self_improvement")

_ROOT = Path.home() / "Orion"
_EPISODES_FILE    = _ROOT / "data" / "memory" / "episodes.jsonl"
_TOOL_PERF_FILE   = _ROOT / "data" / "ops"    / "tool_performance.json"
_DECISIONS_FILE   = _ROOT / "data" / "journal" / "decisions.jsonl"
_SELF_FILE        = _ROOT / "data" / "identity" / "orion_self.json"
_SI_STATE_FILE    = _ROOT / "data" / "ops"    / "self_improvement_state.json"
_SUMMARIES_DIR    = _ROOT / "data" / "memory" / "summaries"
_CONV_DB_FILE     = _ROOT / "data" / "memory" / "conversations.db"

# ── Seuils ────────────────────────────────────────────────────────────────────

_MIN_EPISODES_FOR_ANALYSIS = 5     # épisodes minimum avant analyse
_FAILURE_RATE_THRESHOLD    = 0.30  # 30% → génère un objectif
_TOOL_FAILURE_THRESHOLD    = 0.20  # 20% → génère un objectif d'outil
_MAX_NOTES                 = 15    # nombre max de notes dans self_notes
_ANALYSIS_WINDOW           = 50    # derniers N épisodes à analyser
_DECISIONS_WINDOW          = 200   # dernières N lignes du journal


# ══════════════════════════════════════════════════════════════════════════════
# Lecture des sources de données
# ══════════════════════════════════════════════════════════════════════════════

def _read_recent_episodes(n: int = _ANALYSIS_WINDOW) -> List[Dict]:
    try:
        if not _EPISODES_FILE.exists():
            return []
        lines = _EPISODES_FILE.read_text(encoding="utf-8").splitlines()
        episodes = []
        for l in lines[-n:]:
            if l.strip():
                try:
                    episodes.append(json.loads(l))
                except Exception:
                    pass
        return episodes
    except Exception as e:
        _log.warning("_read_recent_episodes: %s", e)
        return []


def _read_tool_performance() -> Dict[str, Dict]:
    try:
        if not _TOOL_PERF_FILE.exists():
            return {}
        return json.loads(_TOOL_PERF_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _read_session_summaries(max_files: int = 20) -> List[str]:
    """Lit les résumés de sessions existants."""
    try:
        if not _SUMMARIES_DIR.exists():
            return []
        files = sorted(_SUMMARIES_DIR.glob("*.txt"), key=lambda f: f.stat().st_mtime, reverse=True)
        summaries = []
        for f in files[:max_files]:
            try:
                txt = f.read_text(encoding="utf-8").strip()
                if txt:
                    summaries.append(txt)
            except Exception:
                pass
        return summaries
    except Exception:
        return []


def _read_conv_topic_counts(limit: int = 500) -> Counter:
    """Extrait les topics fréquents des échanges SQLite récents."""
    counts: Counter = Counter()
    try:
        import sqlite3
        if not _CONV_DB_FILE.exists():
            return counts
        con = sqlite3.connect(str(_CONV_DB_FILE), timeout=5)
        cur = con.execute(
            "SELECT content FROM exchanges WHERE role='user' ORDER BY id DESC LIMIT ?",
            (limit,),
        )
        # Mots-clés simples à détecter dans les messages utilisateur
        _TOPICS = {
            "code": ["code", "python", "script", "bug", "erreur", "fonction", "module"],
            "web": ["web", "recherche", "google", "url", "site", "page"],
            "fichier": ["fichier", "dossier", "lire", "écrire", "créer", "supprimer"],
            "agent": ["agent", "tâche", "objectif", "autonome", "backlog"],
            "mémoire": ["mémoire", "souviens", "rappelle", "historique"],
            "configuration": ["config", "paramètre", "clé", "env", "variable"],
            "analyse": ["analyse", "résume", "explique", "comprends"],
        }
        for (content,) in cur.fetchall():
            low = content.lower()
            for topic, kws in _TOPICS.items():
                if any(kw in low for kw in kws):
                    counts[topic] += 1
        con.close()
    except Exception:
        pass
    return counts


def _read_recent_decisions(n: int = _DECISIONS_WINDOW) -> List[Dict]:
    try:
        if not _DECISIONS_FILE.exists():
            return []
        lines = _DECISIONS_FILE.read_text(encoding="utf-8").splitlines()
        decisions = []
        for l in lines[-n:]:
            if l.strip():
                try:
                    decisions.append(json.loads(l))
                except Exception:
                    pass
        return decisions
    except Exception:
        return []


def _read_self_notes() -> List[str]:
    try:
        if not _SELF_FILE.exists():
            return []
        data = json.loads(_SELF_FILE.read_text(encoding="utf-8"))
        return [str(v) for v in data.get("self_notes", []) if str(v).strip()]
    except Exception:
        return []


def _write_self_notes(notes: List[str]) -> bool:
    try:
        data: Dict[str, Any] = {}
        if _SELF_FILE.exists():
            data = json.loads(_SELF_FILE.read_text(encoding="utf-8"))
        data["self_notes"] = notes[-_MAX_NOTES:]
        tmp = _SELF_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(_SELF_FILE)
        return True
    except Exception as e:
        _log.warning("_write_self_notes: %s", e)
        return False


def _load_si_state() -> Dict:
    try:
        if _SI_STATE_FILE.exists():
            return json.loads(_SI_STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {"last_run_ts": 0.0, "objectives_created": 0, "notes_written": 0}


def _save_si_state(state: Dict) -> None:
    try:
        _SI_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _SI_STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(_SI_STATE_FILE)
    except Exception as e:
        _log.warning("_save_si_state: %s", e)


# ══════════════════════════════════════════════════════════════════════════════
# Analyse
# ══════════════════════════════════════════════════════════════════════════════

def _analyze_episodes(episodes: List[Dict]) -> Dict[str, Any]:
    """Retourne les statistiques clés des épisodes récents."""
    if not episodes:
        return {}
    total    = len(episodes)
    failures = [e for e in episodes if not e.get("success", True)]
    successes= [e for e in episodes if e.get("success", True)]
    failure_rate = len(failures) / total

    # Patterns d'échec : tools les plus impliqués dans les échecs
    failed_tools: Counter = Counter()
    for ep in failures:
        for t in ep.get("tools", []):
            failed_tools[t] += 1

    # Durée moyenne
    durations = [e.get("duration_ms", 0) for e in episodes if e.get("duration_ms", 0) > 0]
    avg_duration_ms = sum(durations) // len(durations) if durations else 0

    # Goals les plus fréquents dans les échecs
    failed_goals = [e.get("goal", "")[:80] for e in failures]

    return {
        "total": total,
        "failures": len(failures),
        "successes": len(successes),
        "failure_rate": round(failure_rate, 3),
        "failed_tools": dict(failed_tools.most_common(5)),
        "avg_duration_ms": avg_duration_ms,
        "sample_failed_goals": failed_goals[:3],
    }


def _analyze_tool_performance(perf: Dict[str, Dict]) -> List[Tuple[str, float, str]]:
    """Retourne la liste (tool_name, failure_rate, last_error) des outils en difficulté."""
    problems = []
    for tool, stats in perf.items():
        calls    = int(stats.get("calls", 0))
        failures = int(stats.get("failures", 0))
        if calls < 2:
            continue
        rate = failures / calls
        if rate >= _TOOL_FAILURE_THRESHOLD:
            last_err = str(stats.get("last_error", ""))[:200]
            problems.append((tool, round(rate, 3), last_err))
    problems.sort(key=lambda x: -x[1])
    return problems


def _analyze_decision_errors(decisions: List[Dict]) -> List[str]:
    """Extrait les types d'erreurs récurrentes dans le journal."""
    error_counts: Counter = Counter()
    for d in decisions:
        kind = d.get("type", "")
        if "error" in kind.lower() or d.get("severity") == "critical":
            error_counts[kind] += 1
    # Retourne les 5 plus fréquents
    return [f"{kind}×{count}" for kind, count in error_counts.most_common(5)]


# ══════════════════════════════════════════════════════════════════════════════
# Génération d'objectifs et de notes
# ══════════════════════════════════════════════════════════════════════════════

def _build_objectives(
    episode_stats: Dict,
    tool_problems: List[Tuple[str, float, str]],
    error_patterns: List[str],
) -> List[Dict[str, Any]]:
    """
    Génère une liste d'objectifs autonomes à injecter dans l'autonomy backlog.
    Chaque objectif a : title, goal, priority, mode.
    """
    objectives: List[Dict[str, Any]] = []

    # ── 1. Taux d'échec global élevé ────────────────────────────────────────
    rate = episode_stats.get("failure_rate", 0)
    if rate >= _FAILURE_RATE_THRESHOLD and episode_stats.get("total", 0) >= _MIN_EPISODES_FOR_ANALYSIS:
        pct = int(rate * 100)
        sample = "; ".join(episode_stats.get("sample_failed_goals", []))
        objectives.append({
            "title": f"Réduire le taux d'échec des tâches ({pct}%)",
            "goal": (
                f"Le taux d'échec actuel des tâches agent est de {pct}% sur les {episode_stats['total']} "
                f"derniers épisodes. Analyser les patterns d'échec, identifier les causes racines "
                f"et proposer des corrections concrètes.\n"
                f"Exemples de goals échoués : {sample or 'N/A'}\n"
                f"Actions : lire data/memory/episodes.jsonl, identifier les erreurs communes, "
                f"proposer des améliorations dans agent/loop.py ou agent/tools.py."
            ),
            "priority": 80,
            "mode": "oneshot",
        })

    # ── 2. Outils défaillants ────────────────────────────────────────────────
    for tool_name, fail_rate, last_err in tool_problems[:3]:
        pct = int(fail_rate * 100)
        objectives.append({
            "title": f"Réparer l'outil '{tool_name}' (échec {pct}%)",
            "goal": (
                f"L'outil '{tool_name}' a un taux d'échec de {pct}%. "
                f"Dernière erreur : {last_err or 'inconnue'}.\n"
                f"Actions : analyser les appels à cet outil dans data/ops/tool_performance.json, "
                f"corriger la signature ou la logique dans agent/tools.py, tester avec un appel manuel."
            ),
            "priority": 70,
            "mode": "oneshot",
        })

    # ── 3. Erreurs système récurrentes ──────────────────────────────────────
    if error_patterns:
        patterns_str = ", ".join(error_patterns[:4])
        objectives.append({
            "title": "Analyser les erreurs système récurrentes",
            "goal": (
                f"Le journal de décisions contient des erreurs répétées : {patterns_str}.\n"
                f"Actions : lire data/journal/decisions.jsonl, identifier les causes, "
                f"proposer des corrections dans le code ou la configuration."
            ),
            "priority": 60,
            "mode": "oneshot",
        })

    return objectives


def _build_self_notes(
    episode_stats: Dict,
    tool_problems: List[Tuple[str, float, str]],
    error_patterns: List[str],
    topic_counts: Optional[Counter] = None,
    summaries: Optional[List[str]] = None,
) -> List[str]:
    """Génère des notes d'apprentissage pour identity_store.self_notes."""
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    notes = []

    rate = episode_stats.get("failure_rate", 0)
    total = episode_stats.get("total", 0)
    if total >= _MIN_EPISODES_FOR_ANALYSIS:
        notes.append(
            f"[{ts}] Taux de succès sur {total} tâches : {int((1-rate)*100)}%. "
            + ("À améliorer." if rate >= _FAILURE_RATE_THRESHOLD else "Satisfaisant.")
        )

    if tool_problems:
        worst = tool_problems[0]
        notes.append(
            f"[{ts}] Outil le moins fiable : '{worst[0]}' ({int(worst[1]*100)}% d'échec). "
            f"Cause probable : {worst[2][:100] or 'inconnue'}."
        )

    avg_ms = episode_stats.get("avg_duration_ms", 0)
    if avg_ms > 0:
        notes.append(f"[{ts}] Durée moyenne des tâches : {avg_ms}ms.")

    if error_patterns:
        notes.append(f"[{ts}] Erreurs système récurrentes : {', '.join(error_patterns[:3])}.")

    # Patterns de conversation depuis la base SQLite
    if topic_counts and sum(topic_counts.values()) >= 10:
        top_topics = [t for t, _ in topic_counts.most_common(4)]
        notes.append(
            f"[{ts}] Sujets les plus demandés par Alex : {', '.join(top_topics)}."
        )

    # Extraction depuis les résumés de sessions
    if summaries:
        # Compter les mots-clés d'amélioration dans les résumés
        improvement_signals: Counter = Counter()
        for s in summaries[:10]:
            low = s.lower()
            for kw in ["erreur", "échec", "problème", "bug", "corrig", "améliore"]:
                if kw in low:
                    improvement_signals[kw] += 1
        if improvement_signals:
            top_issues = list(improvement_signals.keys())[:3]
            notes.append(
                f"[{ts}] Patterns dans les résumés de session : {', '.join(top_issues)} mentionnés fréquemment."
            )

    return notes


# ══════════════════════════════════════════════════════════════════════════════
# Point d'entrée principal
# ══════════════════════════════════════════════════════════════════════════════

class SelfImprovementLoop:
    """
    Boucle d'auto-analyse.
    run() est appelé périodiquement par le scheduler.
    """

    def __init__(
        self,
        autonomy_backlog: Any = None,   # AutonomousBacklogStore (injecté)
        identity_store:   Any = None,   # IdentityStore (injecté)
        min_interval_sec: int = 3600,   # Ne ré-analyse pas avant N secondes
    ):
        self._backlog   = autonomy_backlog
        self._identity  = identity_store
        self._min_interval = min_interval_sec

    async def run(self) -> Dict[str, Any]:
        """
        Analyse la situation courante et génère des objectifs + notes.
        Retourne un résumé de ce qui a été fait.
        """
        state = _load_si_state()
        now_ts = time.time()

        # Respecter l'intervalle minimum
        if now_ts - state.get("last_run_ts", 0) < self._min_interval:
            return {"skipped": True, "reason": "intervalle_minimum"}

        # ── Collecte ────────────────────────────────────────────────────────
        episodes  = _read_recent_episodes()
        tool_perf = _read_tool_performance()
        decisions = _read_recent_decisions()
        summaries = _read_session_summaries()
        topics    = _read_conv_topic_counts()

        # ── Analyse ─────────────────────────────────────────────────────────
        ep_stats       = _analyze_episodes(episodes)
        tool_problems  = _analyze_tool_performance(tool_perf)
        error_patterns = _analyze_decision_errors(decisions)

        # ── Génération ──────────────────────────────────────────────────────
        new_objectives = _build_objectives(ep_stats, tool_problems, error_patterns)
        new_notes      = _build_self_notes(
            ep_stats, tool_problems, error_patterns,
            topic_counts=topics,
            summaries=summaries,
        )

        objectives_created = 0
        notes_written      = 0

        # Injecter les objectifs dans le backlog
        if new_objectives and self._backlog is not None:
            existing = await self._backlog.list_all(status="active", limit=100)
            existing_titles = {item.get("title", "") for item in existing}
            for obj in new_objectives:
                if obj["title"] in existing_titles:
                    continue   # éviter les doublons
                try:
                    await self._backlog.add(
                        title=obj["title"],
                        goal=obj["goal"],
                        priority=obj["priority"],
                        mode=obj.get("mode", "oneshot"),
                        done_criteria=["tâche terminée avec succès"],
                        metadata={"source": "self_improvement", "ts": datetime.now(timezone.utc).isoformat()},
                    )
                    objectives_created += 1
                    _log.info("SelfImprovement: objectif créé → %s", obj["title"])
                except Exception as e:
                    _log.warning("SelfImprovement: impossible de créer objectif: %s", e)

        # Écrire les notes dans identity_store
        if new_notes:
            existing_notes = _read_self_notes()
            # Filtrer les notes déjà présentes (même thème, ignorer la date).
            # Extraire le contenu après le timestamp "[YYYY-MM-DD] " pour comparer.
            _date_re = re.compile(r"^\[\d{4}-\d{2}-\d{2}\]\s*")
            existing_themes = {_date_re.sub("", n)[:60] for n in existing_notes}
            fresh = [n for n in new_notes if _date_re.sub("", n)[:60] not in existing_themes]
            if fresh:
                # Remplacer les anciennes notes du même thème par les nouvelles
                new_themes = {_date_re.sub("", n)[:60] for n in fresh}
                kept = [n for n in existing_notes if _date_re.sub("", n)[:60] not in new_themes]
                merged = kept + fresh
                if _write_self_notes(merged):
                    notes_written = len(fresh)
                    # Synchroniser avec identity_store si disponible
                    if self._identity is not None:
                        try:
                            await self._identity.update(self_notes=merged[-_MAX_NOTES:])
                        except Exception:
                            pass

        # ── Persister l'état ────────────────────────────────────────────────
        state["last_run_ts"]         = now_ts
        state["objectives_created"]  = state.get("objectives_created", 0) + objectives_created
        state["notes_written"]       = state.get("notes_written", 0) + notes_written
        state["last_analysis"]       = {
            "episodes_analyzed": len(episodes),
            "failure_rate":      ep_stats.get("failure_rate", 0),
            "tool_problems":     len(tool_problems),
            "error_patterns":    len(error_patterns),
            "objectives_created": objectives_created,
            "notes_written":     notes_written,
            "ts":                datetime.now(timezone.utc).isoformat(),
        }
        _save_si_state(state)

        _log.info(
            "SelfImprovement: analyse terminée — %d objectifs créés, %d notes écrites",
            objectives_created, notes_written,
        )
        return state["last_analysis"]


# ══════════════════════════════════════════════════════════════════════════════
# NeedDetector — sait quand l'auto-amélioration est nécessaire
# ══════════════════════════════════════════════════════════════════════════════

# Patterns de correction verbale (FR + EN)
_CORRECTION_RE = re.compile(
    r"^(?:non|nope|no[,\s]|pas [çc]a|c(?:'|')est pas [çc]a|wrong|faux|"
    r"pas ce que je|tu as mal|t(?:'|')as mal|je voulais|je veux pas|"
    r"arr[eê]te|attends,?\s|mais non|c(?:'|')est pas|not (that|what)|"
    r"that(?:'|')s not|i (didn(?:'|')t|don(?:'|')t) want)",
    re.I,
)

_EVENT_THRESHOLDS: Dict[str, Dict] = {
    # type_event : {window_sec, count_trigger}
    "correction":    {"window": 1800, "count": 3},   # 3 corrections en 30 min
    "error":         {"window":  600, "count": 5},   # 5 erreurs en 10 min
    "tool_failure":  {"window":  600, "count": 3},   # 3 échecs outil en 10 min
    "routing_error": {"window":  900, "count": 2},   # 2 mauvais routages en 15 min
}

_COOLDOWN_SEC = 900  # 15 min entre deux déclenchements


class NeedDetector:
    """
    Surveille les signaux d'erreur/correction en temps réel.
    Appelle `needs_improvement()` après chaque signal.
    Thread-safe pour asyncio (pas de locks — deque est thread-safe pour append/popleft).
    """

    def __init__(self, cooldown_sec: int = _COOLDOWN_SEC):
        self._cooldown = cooldown_sec
        self._last_trigger_ts: float = 0.0
        self._last_trigger_reason: str = ""
        # Un deque par type d'événement, stocke les timestamps
        self._events: Dict[str, deque] = {k: deque() for k in _EVENT_THRESHOLDS}

    def signal(self, event_type: str, metadata: Optional[Dict] = None) -> bool:
        """
        Enregistre un signal. Retourne True si un besoin d'amélioration est détecté.
        event_type : "correction" | "error" | "tool_failure" | "routing_error"
        """
        if event_type not in self._events:
            return False
        now = time.monotonic()
        cfg = _EVENT_THRESHOLDS[event_type]
        window = cfg["window"]
        count  = cfg["count"]
        q = self._events[event_type]
        q.append(now)
        # Purger les événements hors fenêtre
        while q and now - q[0] > window:
            q.popleft()
        if len(q) >= count:
            return self._try_trigger(event_type, len(q), window)
        return False

    def signal_from_message(self, message: str) -> bool:
        """Analyse un message utilisateur pour détecter une correction verbale."""
        text = (message or "").strip()
        if _CORRECTION_RE.match(text):
            return self.signal("correction", {"text": text[:120]})
        return False

    def _try_trigger(self, reason_type: str, count: int, window: int) -> bool:
        now = time.monotonic()
        if now - self._last_trigger_ts < self._cooldown:
            return False  # cooldown actif
        self._last_trigger_ts = now
        self._last_trigger_reason = (
            f"{reason_type}×{count} en {window//60}min"
        )
        _log.info("NeedDetector: besoin détecté — %s", self._last_trigger_reason)
        # Vider la queue pour éviter re-trigger immédiat
        self._events[reason_type].clear()
        return True

    def last_trigger_reason(self) -> str:
        return self._last_trigger_reason

    def stats(self) -> Dict[str, Any]:
        now = time.monotonic()
        return {
            "last_trigger_ago_sec": round(now - self._last_trigger_ts) if self._last_trigger_ts else None,
            "last_trigger_reason": self._last_trigger_reason,
            "cooldown_remaining_sec": max(0, round(self._cooldown - (now - self._last_trigger_ts))),
            "pending_signals": {k: len(v) for k, v in self._events.items()},
        }


# ── Singleton léger (sans dépendances) utilisable à l'import ─────────────────
_loop_instance: Optional[SelfImprovementLoop] = None
_need_detector_instance: Optional[NeedDetector] = None


def get_need_detector() -> NeedDetector:
    global _need_detector_instance
    if _need_detector_instance is None:
        _need_detector_instance = NeedDetector()
    return _need_detector_instance


def get_self_improvement_loop(
    autonomy_backlog: Any = None,
    identity_store: Any = None,
) -> SelfImprovementLoop:
    global _loop_instance
    if _loop_instance is None:
        _loop_instance = SelfImprovementLoop(
            autonomy_backlog=autonomy_backlog,
            identity_store=identity_store,
        )
    elif autonomy_backlog is not None and _loop_instance._backlog is None:
        _loop_instance._backlog = autonomy_backlog
    elif identity_store is not None and _loop_instance._identity is None:
        _loop_instance._identity = identity_store
    return _loop_instance
