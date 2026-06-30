"""
agent/maintenance.py — Vérification et restauration automatique des capacités.

Checks effectués :
  - Groq API key (401 → alerte + objectif de résolution)
  - Packages Python manquants (Playwright, Whisper)
  - Modèles Ollama disponibles vs. requis
  - Circuit breaker Ollama (ouvert → objectif de diagnostic)
  - Espace disque critique

Toutes les opérations sont dans try/except.
Pas de dépendances externes non installées.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_log = logging.getLogger("orion.maintenance")

_ROOT           = Path.home() / "Orion"
_MAINT_STATE    = _ROOT / "data" / "ops" / "maintenance_state.json"
_ENV_FILE       = _ROOT / ".env"

# Modèles attendus dans Ollama (doit être disponible en local)
_REQUIRED_MODELS = ["qwen2.5:7b", "llama3.2:3b"]

# Packages Python qui ajoutent des capacités mais ne sont pas critiques
_OPTIONAL_PACKAGES = {
    "whisper": "openai-whisper",                        # transcription audio
    "playwright": "playwright",                          # browser automation
    "chromadb": "chromadb>=0.4.0",                      # mémoire sémantique
    "sentence_transformers": "sentence-transformers>=2.2.0",  # embeddings locaux
}

# Seuil d'espace disque critique (Go)
_DISK_WARN_GB  = 5.0
_DISK_CRIT_GB  = 2.0

# Intervalle minimum entre deux maintenance complètes (secondes)
_MIN_INTERVAL_SEC = 1800   # 30 minutes


# ══════════════════════════════════════════════════════════════════════════════
# État persistant
# ══════════════════════════════════════════════════════════════════════════════

def _load_state() -> Dict:
    try:
        if _MAINT_STATE.exists():
            return json.loads(_MAINT_STATE.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {"last_run_ts": 0.0, "known_issues": {}}


def _save_state(state: Dict) -> None:
    try:
        _MAINT_STATE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _MAINT_STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(_MAINT_STATE)
    except Exception as e:
        _log.warning("_save_state: %s", e)


# ══════════════════════════════════════════════════════════════════════════════
# Checks individuels
# ══════════════════════════════════════════════════════════════════════════════

async def check_groq_api_key() -> Dict[str, Any]:
    """Vérifie si la clé Groq est valide en lisant .env."""
    result = {"name": "groq_api_key", "ok": True, "message": ""}
    try:
        key = ""
        if _ENV_FILE.exists():
            for line in _ENV_FILE.read_text(encoding="utf-8").splitlines():
                if line.startswith("GROQ_API_KEY="):
                    key = line.split("=", 1)[1].strip().strip('"').strip("'")
                    break
        if not key:
            result["ok"] = False
            result["message"] = "GROQ_API_KEY absente dans .env — Groq désactivé"
        elif not key.startswith("gsk_"):
            result["ok"] = False
            result["message"] = (
                f"GROQ_API_KEY format invalide (commence par '{key[:6]}...', attendu 'gsk_') "
                f"— renouveler sur console.groq.com"
            )
        elif len(key) < 40:
            result["ok"] = False
            result["message"] = f"GROQ_API_KEY trop courte ({len(key)} chars) — invalide"
        else:
            result["message"] = f"GROQ_API_KEY présente et format valide ({len(key)} chars)"
    except Exception as e:
        result["ok"] = False
        result["message"] = f"Erreur lecture .env : {e}"
    return result


async def check_ollama_models() -> Dict[str, Any]:
    """Vérifie la disponibilité des modèles Ollama via CLI."""
    result = {"name": "ollama_models", "ok": True, "missing": [], "available": [], "message": ""}
    try:
        proc = await asyncio.create_subprocess_exec(
            "ollama", "list",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=10)
        output = stdout.decode(errors="replace")
        available = []
        for line in output.splitlines()[1:]:  # skip header
            if line.strip():
                name = line.split()[0].strip()
                if name:
                    available.append(name)
        result["available"] = available
        missing = [m for m in _REQUIRED_MODELS if not any(a.startswith(m.split(":")[0]) for a in available)]
        result["missing"] = missing
        if missing:
            result["ok"] = False
            result["message"] = f"Modèles manquants : {', '.join(missing)}"
        else:
            result["message"] = f"{len(available)} modèles disponibles"
    except asyncio.TimeoutError:
        result["ok"] = False
        result["message"] = "ollama list timeout (Ollama non répondant)"
    except FileNotFoundError:
        result["ok"] = False
        result["message"] = "commande 'ollama' introuvable dans PATH"
    except Exception as e:
        result["ok"] = False
        result["message"] = f"Erreur ollama list : {e}"
    return result


def check_optional_packages() -> List[Dict[str, Any]]:
    """Vérifie les packages Python optionnels (Whisper, Playwright)."""
    results = []
    for pkg_name, pip_name in _OPTIONAL_PACKAGES.items():
        spec = importlib.util.find_spec(pkg_name)
        results.append({
            "name": f"package_{pkg_name}",
            "ok": spec is not None,
            "package": pkg_name,
            "pip_name": pip_name,
            "message": (
                f"'{pkg_name}' installé" if spec else
                f"'{pkg_name}' manquant — installer avec: pip install {pip_name}"
            ),
        })
    return results


def check_disk_space() -> Dict[str, Any]:
    """Vérifie l'espace disque disponible."""
    result = {"name": "disk_space", "ok": True, "message": "", "free_gb": 0.0}
    try:
        usage = shutil.disk_usage(_ROOT)
        free_gb = usage.free / 1e9
        result["free_gb"] = round(free_gb, 2)
        if free_gb < _DISK_CRIT_GB:
            result["ok"] = False
            result["message"] = f"Espace disque critique : {free_gb:.1f} Go libres"
        elif free_gb < _DISK_WARN_GB:
            result["message"] = f"Espace disque faible : {free_gb:.1f} Go libres"
        else:
            result["message"] = f"Disque OK : {free_gb:.1f} Go libres"
    except Exception as e:
        result["message"] = f"Impossible de vérifier l'espace disque : {e}"
    return result


async def check_circuit_breaker(ollama_client: Any = None) -> Dict[str, Any]:
    """Vérifie l'état du circuit breaker Ollama."""
    result = {"name": "circuit_breaker", "ok": True, "state": "unknown", "message": ""}
    if ollama_client is None:
        result["message"] = "client non fourni"
        return result
    try:
        state = ollama_client.breaker_state()
        result["state"] = state
        if state == "open":
            result["ok"] = False
            result["message"] = "Circuit breaker OUVERT — Ollama considéré inaccessible"
        elif state == "half_open":
            result["message"] = "Circuit breaker en demi-ouverture (récupération)"
        else:
            result["message"] = f"Circuit breaker OK ({state})"
    except Exception as e:
        result["message"] = f"Erreur vérification breaker : {e}"
    return result


# ══════════════════════════════════════════════════════════════════════════════
# Génération d'objectifs de maintenance
# ══════════════════════════════════════════════════════════════════════════════

def _checks_to_objectives(checks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Convertit les checks en échec en objectifs autonomes."""
    objectives = []
    for c in checks:
        if c.get("ok", True):
            continue
        name    = c.get("name", "unknown")
        message = c.get("message", "")

        if name == "groq_api_key":
            objectives.append({
                "title": "Renouveler la clé API Groq (format invalide)",
                "goal": (
                    f"La clé API Groq est invalide : {message}.\n"
                    "La clé doit commencer par 'gsk_' et avoir 56+ caractères.\n"
                    "Actions :\n"
                    "1. Aller sur https://console.groq.com/keys\n"
                    "2. Créer une nouvelle clé API\n"
                    "3. Mettre à jour GROQ_API_KEY dans /home/alex/Orion/.env\n"
                    "4. Relancer le service Orion\n"
                    "5. Vérifier avec : curl -s http://127.0.0.1:8000/ops/self-improvement/run"
                ),
                "priority": 75,
                "mode": "oneshot",
            })

        elif name == "ollama_models":
            missing = c.get("missing", [])
            objectives.append({
                "title": f"Installer les modèles Ollama manquants : {', '.join(missing)}",
                "goal": (
                    f"Les modèles requis sont absents : {', '.join(missing)}.\n"
                    f"Actions : pour chaque modèle manquant, exécuter 'ollama pull <model>'. "
                    f"Vérifier la connexion réseau si le téléchargement échoue."
                ),
                "priority": 85,
                "mode": "oneshot",
            })

        elif name.startswith("package_"):
            pkg  = c.get("package", "")
            pip  = c.get("pip_name", pkg)
            objectives.append({
                "title": f"Installer le package '{pkg}'",
                "goal": (
                    f"Le package Python '{pkg}' est absent ({message}).\n"
                    f"Actions :\n"
                    f"1. Installer avec : RUN: /home/alex/Orion/.venv/bin/pip install {pip}\n"
                    f"2. Vérifier l'import : RUN: /home/alex/Orion/.venv/bin/python -c \"import {pkg}; print('OK')\"\n"
                    f"Note : utiliser TOUJOURS /home/alex/Orion/.venv/bin/pip (pas pip ni pip3)."
                ),
                "priority": 40,
                "mode": "oneshot",
            })

        elif name == "circuit_breaker":
            objectives.append({
                "title": "Diagnostiquer le circuit breaker Ollama ouvert",
                "goal": (
                    f"Le circuit breaker Ollama est ouvert ({message}). "
                    "Cela bloque toutes les requêtes locales. "
                    "Actions : vérifier que ollama serve est en cours, "
                    "tester 'curl http://127.0.0.1:11434/api/tags', "
                    "relancer le service si nécessaire."
                ),
                "priority": 90,
                "mode": "oneshot",
            })

        elif name == "disk_space":
            objectives.append({
                "title": "Libérer de l'espace disque (critique)",
                "goal": (
                    f"{message}.\n"
                    "Actions : identifier les gros fichiers dans ~/Orion/data/, "
                    "purger les logs anciens (data/journal/), "
                    "purger les sessions expirées, "
                    "compresser les fichiers JSONL volumineux."
                ),
                "priority": 95,
                "mode": "oneshot",
            })

    return objectives


# ══════════════════════════════════════════════════════════════════════════════
# Classe principale
# ══════════════════════════════════════════════════════════════════════════════

class MaintenanceChecker:
    """
    Effectue tous les checks de maintenance et génère des objectifs
    pour les problèmes détectés.
    """

    def __init__(
        self,
        autonomy_backlog: Any = None,
        ollama_client:   Any = None,
        min_interval_sec: int = _MIN_INTERVAL_SEC,
    ):
        self._backlog         = autonomy_backlog
        self._ollama_client   = ollama_client
        self._min_interval    = min_interval_sec

    async def run(self) -> Dict[str, Any]:
        """
        Exécute tous les checks, crée des objectifs pour les problèmes détectés.
        Retourne un résumé.
        """
        state = _load_state()
        now_ts = time.time()

        if now_ts - state.get("last_run_ts", 0) < self._min_interval:
            return {"skipped": True, "reason": "intervalle_minimum"}

        checks: List[Dict[str, Any]] = []

        # Checks async
        checks.append(await check_groq_api_key())
        checks.append(await check_ollama_models())
        checks.append(await check_circuit_breaker(self._ollama_client))

        # Checks sync
        checks.append(check_disk_space())
        checks += check_optional_packages()

        # Issues détectées
        issues = [c for c in checks if not c.get("ok", True)]

        # Générer des objectifs pour les issues nouvelles
        objectives = _checks_to_objectives(issues)
        objectives_created = 0

        if objectives and self._backlog is not None:
            existing = await self._backlog.list_all(status="active", limit=100)
            existing_titles = {item.get("title", "") for item in existing}
            for obj in objectives:
                if obj["title"] in existing_titles:
                    continue
                try:
                    await self._backlog.add(
                        title=obj["title"],
                        goal=obj["goal"],
                        priority=obj["priority"],
                        mode=obj.get("mode", "oneshot"),
                        done_criteria=["problème résolu et vérifié"],
                        metadata={
                            "source": "maintenance",
                            "ts": datetime.now(timezone.utc).isoformat(),
                        },
                    )
                    objectives_created += 1
                    _log.info("Maintenance: objectif créé → %s", obj["title"])
                except Exception as e:
                    _log.warning("Maintenance: impossible de créer objectif: %s", e)

        # Résumer les issues connues
        known_issues = {
            c["name"]: {
                "ok": c.get("ok", True),
                "message": c.get("message", ""),
                "ts": datetime.now(timezone.utc).isoformat(),
            }
            for c in checks
        }

        state["last_run_ts"]  = now_ts
        state["known_issues"] = known_issues
        _save_state(state)

        summary = {
            "checks_run": len(checks),
            "issues_found": len(issues),
            "objectives_created": objectives_created,
            "issues": [{"name": c["name"], "message": c.get("message", "")} for c in issues],
            "ts": datetime.now(timezone.utc).isoformat(),
        }

        _log.info(
            "Maintenance: %d checks, %d issues, %d objectifs créés",
            len(checks), len(issues), objectives_created,
        )
        return summary

    def get_known_issues(self) -> Dict[str, Any]:
        state = _load_state()
        return state.get("known_issues", {})


# ── Singleton ─────────────────────────────────────────────────────────────────
_checker_instance: Optional[MaintenanceChecker] = None


def get_maintenance_checker(
    autonomy_backlog: Any = None,
    ollama_client: Any = None,
) -> MaintenanceChecker:
    global _checker_instance
    if _checker_instance is None:
        _checker_instance = MaintenanceChecker(
            autonomy_backlog=autonomy_backlog,
            ollama_client=ollama_client,
        )
    else:
        if autonomy_backlog is not None and _checker_instance._backlog is None:
            _checker_instance._backlog = autonomy_backlog
        if ollama_client is not None and _checker_instance._ollama_client is None:
            _checker_instance._ollama_client = ollama_client
    return _checker_instance
