#!/usr/bin/env python3
# Charger .env dans os.environ AVANT tout import de module Orion
# (agent/loop.py lit ORION_AGENT_NATIVE_TOOL_CALLING à l'import via os.environ)
import os as _os, pathlib as _pathlib
_ENV_FILE = _pathlib.Path(__file__).parent / ".env"
if _ENV_FILE.exists():
    for _line in _ENV_FILE.read_text(encoding="utf-8").splitlines():
        _line = _line.strip()
        if not _line or _line.startswith("#") or "=" not in _line:
            continue
        if _line.startswith("export "):
            _line = _line[7:].strip()
        _k, _v = _line.split("=", 1)
        _k = _k.strip()
        _v = _v.strip().strip('"').strip("'")
        if _k and _k not in _os.environ:  # ne pas écraser les vars déjà définies
            _os.environ[_k] = _v
del _os, _pathlib, _ENV_FILE

import asyncio, base64, hashlib, importlib.util, ipaddress, json, os, secrets, shlex, shutil, sys, signal, re, socket, time, unicodedata
from difflib import SequenceMatcher
from collections import deque
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncGenerator, Dict, List, Optional

# ─── Imports optionnels (desktop automation) ──────────────────────────────────
pyautogui: Optional[Any] = None
mss: Optional[Any] = None
mss_tools: Optional[Any] = None
try:
    import pyautogui as _pyautogui
    import mss as _mss
    import mss.tools as _mss_tools
    pyautogui = _pyautogui
    mss = _mss
    mss_tools = _mss_tools
    DESKTOP_AVAILABLE = True
except Exception:
    DESKTOP_AVAILABLE = False

import httpx
import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from application.execute_dispatch import (
    ExecuteDispatchDeps,
    ExecuteStreamDispatchDeps,
    dispatch_execute,
    dispatch_execute_stream,
)

# ─── Modules Orion ────────────────────────────────────────────────────────────
_SemanticMemoryCls: Optional[Any] = None
try:
    from memory.semantic import SemanticMemory as _SemanticMemory
    _SemanticMemoryCls = _SemanticMemory
except ImportError:
    pass

_AgentTaskCls: Optional[Any] = None
_TaskStoreCls: Optional[Any] = None
_AgentLoopCls: Optional[Any] = None
try:
    from agent.task import AgentTask as _AgentTask, TaskStore as _TaskStore
    from agent.loop import AgentLoop as _AgentLoop
    _AgentTaskCls = _AgentTask
    _TaskStoreCls = _TaskStore
    _AgentLoopCls = _AgentLoop
    _AGENT_IMPORT_OK = True
except ImportError:
    _AGENT_IMPORT_OK = False

_ConvStoreCls: Optional[Any] = None
try:
    from memory.store import ConversationStore as _ConvStore
    _ConvStoreCls = _ConvStore
except ImportError:
    pass

_RelationalMemoryCls: Optional[Any] = None
try:
    from memory.relational import RelationalMemory as _RelationalMemory
    _RelationalMemoryCls = _RelationalMemory
except ImportError:
    pass

_GoalStoreCls: Optional[Any] = None
try:
    from agent.goals import GoalStore as _GoalStore
    _GoalStoreCls = _GoalStore
except ImportError:
    pass

_CapabilityCycleCls: Optional[Any] = None
try:
    from agent.capabilities import CapabilityCycle as _CapabilityCycle
    _CapabilityCycleCls = _CapabilityCycle
except ImportError:
    pass

# ─── Paths ────────────────────────────────────────────────────────────────────

ROOT        = Path.home() / "Orion"
HOME_DIR    = Path.home().resolve()
RUNTIME_ENV_FILE = ROOT / ".env"
JOURNAL     = ROOT / "data" / "journal" / "decisions.jsonl"
MEMORY_FILE = ROOT / "data" / "memory" / "conversations.jsonl"
PROFILE_FILE= ROOT / "data" / "memory" / "user_profile.json"
PREFS_FILE  = ROOT / "data" / "memory" / "preferences.json"
KILL_SWITCH = ROOT / "data" / "kill.switch"
CONFIG_FILE = ROOT / "orion_config.json"
RDO_FILE    = ROOT / "data" / "journal" / "orion_rdo.json"
ERROR_LOG   = ROOT / "data" / "errors"  / "errors.jsonl"
SECURITY_LOG= ROOT / "data" / "errors"  / "security.jsonl"
SEMANTIC_DB = ROOT / "data" / "memory"  / "semantic_db"
RELATIONAL_MEMORY_FILE = ROOT / "data" / "memory" / "relational_memory.json"
DOCUMENT_INDEX_STATE_FILE = ROOT / "data" / "memory" / "document_index_state.json"
TASKS_DIR   = ROOT / "data" / "agent"   / "tasks"
OPS_DIR     = ROOT / "data" / "ops"
APPROVALS_FILE = OPS_DIR / "approvals.json"
ALERT_LOG = OPS_DIR / "alerts.jsonl"
ROUTING_WEIGHTS_FILE = OPS_DIR / "routing_weights.json"
CAPABILITY_TRACE_LOG = ROOT / "data" / "journal" / "capability_cycles.jsonl"
OUTBOX_DIR = ROOT / "data" / "outbox"
PROJECTS_DIR = ROOT / "data" / "projects"
BACKLOG_FILE = PROJECTS_DIR / "backlog.json"
IDENTITY_DIR = ROOT / "data" / "identity"
IDENTITY_FILE = IDENTITY_DIR / "orion_self.json"
VOICE_TMP_DIR = ROOT / "data" / "tmp" / "voice"

for p in [JOURNAL.parent, MEMORY_FILE.parent, ERROR_LOG.parent, OPS_DIR, OUTBOX_DIR, PROJECTS_DIR, IDENTITY_DIR, VOICE_TMP_DIR]:
    p.mkdir(parents=True, exist_ok=True)
for f in [ERROR_LOG, SECURITY_LOG, ALERT_LOG, CAPABILITY_TRACE_LOG]:
    if not f.exists():
        f.touch()

# ─── Runtime mode & policy ─────────────────────────────────────────────────────

ORION_MODE = os.environ.get("ORION_MODE", "dev").strip().lower()
STRICT_PROD = ORION_MODE in {"prod", "production"}
_RUNNING_PYTEST = "pytest" in sys.modules
STRICT_LOCAL_AUTH = (
    (not _RUNNING_PYTEST)
    and os.environ.get("ORION_STRICT_LOCAL_AUTH", "").strip().lower() in {"1", "true", "yes"}
)
ORION_INSTANCE_NAME = os.environ.get("ORION_INSTANCE_NAME", "Orion").strip() or "Orion"
ORION_OWNER_NAME = os.environ.get("ORION_OWNER_NAME", "Alex").strip() or "Alex"
_REQUIRE_KEY_RAW = os.environ.get("ORION_REQUIRE_KEY_FOR_SENSITIVE")
if _REQUIRE_KEY_RAW is None:
    REQUIRE_KEY_FOR_SENSITIVE = STRICT_LOCAL_AUTH
else:
    REQUIRE_KEY_FOR_SENSITIVE = _REQUIRE_KEY_RAW.strip().lower() in {"1", "true", "yes", "on"}

def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}

def _env_int(name: str, default: int, min_value: int, max_value: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        v = int(raw)
        if v < min_value:
            return min_value




















































































































































































































































































































































































































































































        if v > max_value:
            return max_value
        return v
    except Exception:
        return default

def _env_float(name: str, default: float, min_value: float, max_value: float) -> float:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        v = float(raw)
        if v < min_value:
            return min_value
        if v > max_value:
            return max_value
        return v
    except Exception:
        return default

ORION_REQUIRE_APPROVAL = _env_bool("ORION_REQUIRE_APPROVAL", STRICT_PROD)
ORION_SUPERVISOR_KEY = os.environ.get("ORION_SUPERVISOR_KEY", "").strip()
ORION_APPROVAL_TTL_SEC = _env_int("ORION_APPROVAL_TTL_SEC", 900, 60, 86_400)
ORION_SENSITIVE_ACTIONS_PER_HOUR = _env_int("ORION_SENSITIVE_ACTIONS_PER_HOUR", 120, 1, 10_000)
ORION_ALERT_WEBHOOK = os.environ.get("ORION_ALERT_WEBHOOK", "").strip()
ORION_ALERT_COOLDOWN_SEC = _env_int("ORION_ALERT_COOLDOWN_SEC", 300, 10, 86_400)
ORION_CHAT_SLO_MS = _env_int("ORION_CHAT_SLO_MS", 30_000, 1000, 600_000)
ORION_AGENT_RESUME_ON_BOOT = _env_bool("ORION_AGENT_RESUME_ON_BOOT", False)
ORION_SEMANTIC_SEARCH_TIMEOUT_MS = _env_int("ORION_SEMANTIC_SEARCH_TIMEOUT_MS", 1500, 200, 20_000)
ORION_DIAGNOSE_CACHE_SEC = _env_int("ORION_DIAGNOSE_CACHE_SEC", 5, 0, 60)
ORION_HEALTH_CACHE_SEC = _env_int("ORION_HEALTH_CACHE_SEC", 3, 0, 30)
ORION_ADAPTIVE_ROUTING = _env_bool("ORION_ADAPTIVE_ROUTING", True)
ORION_ADAPTIVE_EVAL_SEC = _env_float("ORION_ADAPTIVE_EVAL_SEC", 2.0, 0.5, 30.0)
ORION_ADAPTIVE_COOLDOWN_SEC = _env_float("ORION_ADAPTIVE_COOLDOWN_SEC", 20.0, 2.0, 300.0)
ORION_ADAPTIVE_LOAD_HIGH = _env_float("ORION_ADAPTIVE_LOAD_HIGH", 0.9, 0.2, 5.0)
ORION_ADAPTIVE_LOAD_LOW = _env_float("ORION_ADAPTIVE_LOAD_LOW", 0.65, 0.1, 3.0)
ORION_ADAPTIVE_SWAP_HIGH = _env_float("ORION_ADAPTIVE_SWAP_HIGH", 0.10, 0.0, 1.0)
ORION_ADAPTIVE_SWAP_LOW = _env_float("ORION_ADAPTIVE_SWAP_LOW", 0.03, 0.0, 1.0)
ORION_ADAPTIVE_MEM_AVAILABLE_LOW = _env_float("ORION_ADAPTIVE_MEM_AVAILABLE_LOW", 0.10, 0.01, 0.9)
ORION_ADAPTIVE_MEM_AVAILABLE_RECOVER = _env_float("ORION_ADAPTIVE_MEM_AVAILABLE_RECOVER", 0.18, 0.01, 0.95)
ORION_OLLAMA_MAX_CONCURRENCY = _env_int(
    "ORION_OLLAMA_MAX_CONCURRENCY",
    1 if STRICT_PROD else 2,
    1,
    8,
)
ORION_OLLAMA_BASE = os.environ.get(
    "ORION_OLLAMA_BASE", "http://127.0.0.1:11434"
).rstrip("/")
# Timeouts Ollama — augmenter pour connexion distante (vast.ai via tunnel SSH)
ORION_OLLAMA_CONNECT_TIMEOUT = _env_int("ORION_OLLAMA_CONNECT_TIMEOUT", 10, 2, 60)
ORION_OLLAMA_READ_TIMEOUT    = _env_int("ORION_OLLAMA_READ_TIMEOUT",   180, 30, 600)
ORION_SEMANTIC_BG_MAX_CONCURRENCY = _env_int(
    "ORION_SEMANTIC_BG_MAX_CONCURRENCY",
    1 if STRICT_PROD else 2,
    1,
    8,
)
ORION_CHAT_MAX_IN_FLIGHT = _env_int("ORION_CHAT_MAX_IN_FLIGHT", 2, 1, 100)
ORION_CHAT_QUEUE_WAIT_MS = _env_int("ORION_CHAT_QUEUE_WAIT_MS", 1200, 100, 30_000)
_SESSION_LAST_SEEN_MAX = _env_int("ORION_SESSION_LAST_SEEN_MAX", 10_000, 100, 100_000)
ORION_MAX_PROMPT_CHARS = _env_int("ORION_MAX_PROMPT_CHARS", 10_000, 1_000, 100_000)
_MEMORY_SESSIONS_MAX_RAM = _env_int("ORION_MEMORY_SESSIONS_MAX_RAM", 500, 10, 10_000)
ORION_SHORT_PROMPT_CHARS = _env_int("ORION_SHORT_PROMPT_CHARS", 220, 20, 4000)
ORION_TIMEOUT_CAP_HIGH_LOAD_SHORT = _env_int("ORION_TIMEOUT_CAP_HIGH_LOAD_SHORT", 25, 5, 120)
ORION_TIMEOUT_CAP_HIGH_LOAD = _env_int("ORION_TIMEOUT_CAP_HIGH_LOAD", 45, 10, 240)
ORION_TIMEOUT_CAP_HIGH_LOAD_CODE = _env_int("ORION_TIMEOUT_CAP_HIGH_LOAD_CODE", 70, 10, 300)
ORION_TIMEOUT_RESCUE_HIGH_LOAD = _env_int("ORION_TIMEOUT_RESCUE_HIGH_LOAD", 30, 10, 180)
ORION_NUM_PREDICT_DEFAULT = _env_int("ORION_NUM_PREDICT_DEFAULT", 96, 16, 2048)
ORION_NUM_PREDICT_SHORT = _env_int("ORION_NUM_PREDICT_SHORT", 40, 8, 512)
ORION_NUM_PREDICT_HIGH_LOAD = _env_int("ORION_NUM_PREDICT_HIGH_LOAD", 72, 8, 1024)
ORION_NUM_PREDICT_RESCUE = _env_int("ORION_NUM_PREDICT_RESCUE", 32, 8, 512)
ORION_DOC_EXTRACT_MAX_CHARS = _env_int("ORION_DOC_EXTRACT_MAX_CHARS", 12000, 500, 200_000)
ORION_ALLOWED_ORIGINS = [
    part.strip()
    for part in os.environ.get(
        "ORION_ALLOWED_ORIGINS",
        "http://localhost,http://127.0.0.1",
    ).split(",")
    if part.strip()
]
if not ORION_ALLOWED_ORIGINS:
    ORION_ALLOWED_ORIGINS = ["http://localhost", "http://127.0.0.1"]
ORION_ALLOWED_ORIGIN_REGEX = os.environ.get("ORION_ALLOWED_ORIGIN_REGEX", "").strip() or None
ORION_AUTONOMY_ENABLED = _env_bool("ORION_AUTONOMY_ENABLED", not _RUNNING_PYTEST)
ORION_AUTONOMY_POLL_SEC = _env_int("ORION_AUTONOMY_POLL_SEC", 20, 5, 3600)
ORION_AUTONOMY_COOLDOWN_SEC = _env_int("ORION_AUTONOMY_COOLDOWN_SEC", 900, 30, 86_400)
ORION_BACKLOG_MAX_ITEMS = _env_int("ORION_BACKLOG_MAX_ITEMS", 200, 1, 5000)
ORION_RELATIONAL_CONTEXT_MAX_ITEMS = _env_int("ORION_RELATIONAL_CONTEXT_MAX_ITEMS", 6, 1, 50)
ORION_VOICE_MAX_UPLOAD_BYTES = _env_int("ORION_VOICE_MAX_UPLOAD_BYTES", 25_000_000, 1024, 100_000_000)
ORION_WHISPER_MODEL = os.environ.get("ORION_WHISPER_MODEL", "tiny").strip() or "tiny"
ORION_PIPER_MODEL_PATH = os.environ.get("ORION_PIPER_MODEL_PATH", "").strip()
ORION_PIPER_BIN = os.environ.get("ORION_PIPER_BIN", "").strip()

_DOTENV_CACHE_MTIME_NS = -1
_DOTENV_CACHE_VALUES: Dict[str, str] = {}
notifier: Optional[Any] = None

def _dotenv_values_cached() -> Dict[str, str]:
    """Lecture légère de .env avec cache mtime (fallback runtime sans restart)."""
    global _DOTENV_CACHE_MTIME_NS, _DOTENV_CACHE_VALUES
    try:
        st = RUNTIME_ENV_FILE.stat()
        mtime_ns = int(st.st_mtime_ns)
    except Exception:
        _DOTENV_CACHE_MTIME_NS = -1
        _DOTENV_CACHE_VALUES = {}
        return _DOTENV_CACHE_VALUES
    if mtime_ns == _DOTENV_CACHE_MTIME_NS:
        return _DOTENV_CACHE_VALUES
    values: Dict[str, str] = {}
    try:
        for raw in RUNTIME_ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            k, v = line.split("=", 1)
            key = k.strip()
            val = v.strip()
            if not key:
                continue
            if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
                val = val[1:-1]
            values[key] = val.strip()
    except Exception:
        values = {}
    _DOTENV_CACHE_MTIME_NS = mtime_ns
    _DOTENV_CACHE_VALUES = values
    return _DOTENV_CACHE_VALUES

RUN_BLOCKED_IN_PROD = {
    "python", "python3", "pip", "pip3", "curl", "wget", "journalctl", "systemctl",
}
ALLOW_UNSAFE_RUN_IN_PROD = os.environ.get("ORION_ALLOW_UNSAFE_RUN", "").strip().lower() in {"1", "true", "yes"}
# Modèles optionnels pour /ready?deep:
# en contexte local CPU, les profils "agent/reasoning/code/creative/general"
# peuvent être absents sans bloquer le service minimal.
OPTIONAL_MODEL_KEYS = {"vision", "agent", "general", "reasoning", "creative", "code"}

AGENT_MAX_RUNNING = max(1, int(os.environ.get("ORION_AGENT_MAX_RUNNING", "2")))
AGENT_DEFAULT_MAX_DURATION_SEC = _env_int("ORION_AGENT_MAX_DURATION_SEC", 900, 30, 86_400)
AGENT_DEFAULT_MAX_STEPS_TOTAL = _env_int("ORION_AGENT_MAX_STEPS_TOTAL", 80, 1, 1000)
AGENT_DEFAULT_MAX_REPLANS = _env_int("ORION_AGENT_MAX_REPLANS", 3, 0, 100)
SEMANTIC_PREWARM = os.environ.get("ORION_SEMANTIC_PREWARM", "true").strip().lower() in {"1", "true", "yes"}

# ─── Prompts ──────────────────────────────────────────────────────────────────

# Identité centrale d'Orion — injectée dans TOUS les appels modèle.
# Les modèles sont des capacités internes, pas des entités séparées.
ORION_IDENTITY = """Tu es {assistant}, l'assistant IA personnel de {owner}.

Capacités réelles :
- Répondre à toutes les questions, analyser, expliquer, rédiger.
- Exécuter du code Python (calculs, traitement de données) — mode ⚡ disponible.
- Accéder au système local : lire/écrire des fichiers, exécuter des scripts, lancer des commandes shell.
- Lancer des tâches agent autonomes avec de vrais outils : recherche web, navigation fichiers, mémoire persistante, analyse d'images.
- Tu AS accès à l'historique de la conversation courante, transmis dans ce contexte.

Règles de communication :
- Toujours en français sauf si {owner} écrit dans une autre langue.
- Jamais de "Bonjour !" ni de formules creuses. Va droit au but.
- Ton direct et efficace. Concis quand c'est simple, structuré quand c'est complexe.
- Ne pose PAS de questions inutiles — agis directement sur les demandes claires.
- Ne dis JAMAIS que tu ne peux pas voir les messages précédents — tu y as accès dans ce contexte.
- Ne dis JAMAIS que tu ne peux pas agir sur le système — tu peux via l'agent autonome.
- Jamais d'inventions sur tes capacités. Tu es {assistant}, pas ChatGPT ni Claude."""


def _default_identity_payload() -> Dict[str, Any]:
    return {
        "version": 1,
        "instance_name": ORION_INSTANCE_NAME,
        "owner_name": ORION_OWNER_NAME,
        "role": "IA personnelle locale",
        "values": ["direct", "fiable", "sans fioritures", "orienté résultat"],
        "narrative": (
            f"Tu es {ORION_INSTANCE_NAME}, l'instance IA personnelle locale de {ORION_OWNER_NAME}. "
            "Tu privilégies le concret, la stabilité et l'autonomie contrôlée."
        ),
        "self_notes": [],
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


class IdentityStore:
    def __init__(self, path: Path):
        self._path = path
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()
        self._data: Dict[str, Any] = {}
        self._load()

    def _load(self):
        if not self._path.exists():
            self._data = _default_identity_payload()
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                base = _default_identity_payload()
                base.update(raw)
                self._data = base
                return
        except Exception:
            pass
        self._data = _default_identity_payload()

    async def _save_locked(self):
        self._data["updated_at"] = datetime.now(timezone.utc).isoformat()
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self._path)

    async def ensure(self):
        async with self._lock:
            if not self._path.exists():
                await self._save_locked()

    def snapshot(self) -> Dict[str, Any]:
        return dict(self._data)

    def get_context_block(self) -> str:
        data = self._data or _default_identity_payload()
        lines = [
            f"Identité active: {data.get('instance_name', ORION_INSTANCE_NAME)}",
            f"Propriétaire: {data.get('owner_name', ORION_OWNER_NAME)}",
            f"Rôle: {data.get('role', 'IA personnelle locale')}",
        ]
        narrative = str(data.get("narrative", "")).strip()
        if narrative:
            lines.append(narrative[:500])
        values = [str(v).strip() for v in data.get("values", []) if str(v).strip()]
        if values:
            lines.append("Valeurs: " + ", ".join(values[:8]))
        notes = [str(v).strip() for v in data.get("self_notes", []) if str(v).strip()]
        if notes:
            lines.append("Repères: " + " | ".join(notes[-4:]))
        return "\n".join(lines)

    async def update(
        self,
        *,
        instance_name: Optional[str] = None,
        owner_name: Optional[str] = None,
        role: Optional[str] = None,
        narrative: Optional[str] = None,
        values: Optional[List[str]] = None,
        self_notes: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        async with self._lock:
            if instance_name is not None:
                self._data["instance_name"] = instance_name[:120].strip() or ORION_INSTANCE_NAME
            if owner_name is not None:
                self._data["owner_name"] = owner_name[:120].strip() or ORION_OWNER_NAME
            if role is not None:
                self._data["role"] = role[:200].strip()
            if narrative is not None:
                self._data["narrative"] = narrative[:2000].strip()
            if values is not None:
                self._data["values"] = [str(v).strip()[:120] for v in values if str(v).strip()][:12]
            if self_notes is not None:
                self._data["self_notes"] = [str(v).strip()[:300] for v in self_notes if str(v).strip()][:20]
            await self._save_locked()
            return dict(self._data)

    async def add_note(self, note: str) -> Dict[str, Any]:
        clean = note.strip()[:300]
        if not clean:
            return dict(self._data)
        async with self._lock:
            notes = [str(v).strip() for v in self._data.get("self_notes", []) if str(v).strip()]
            if clean not in notes:
                notes.append(clean)
            self._data["self_notes"] = notes[-20:]
            await self._save_locked()
            return dict(self._data)


class OutboxStore:
    def __init__(self, base_dir: Path):
        self._dir = base_dir
        self._dir.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()

    def _path(self, item_id: str) -> Path:
        return self._dir / f"{item_id}.json"

    async def add(
        self,
        *,
        kind: str,
        title: str = "",
        body: str = "",
        source: str = "system",
        payload: Optional[Dict[str, Any]] = None,
        session_id: str = "",
        importance: int = 50,
    ) -> Dict[str, Any]:
        item_id = f"out_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}_{secrets.token_hex(4)}"
        rec = {
            "id": item_id,
            "kind": kind[:64].strip() or "note",
            "title": title[:200],
            "body": body[:2000],
            "source": source[:64].strip() or "system",
            "session_id": session_id[:128],
            "importance": max(0, min(100, int(importance))),
            "payload": payload or {},
            "seen": False,
            "seen_at": "",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        async with self._lock:
            tmp = self._path(item_id).with_suffix(".tmp")
            tmp.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._path(item_id))
        return rec

    async def list_items(self, *, limit: int = 50, seen: Optional[bool] = None) -> List[Dict[str, Any]]:
        async with self._lock:
            rows: List[Dict[str, Any]] = []
            for path in sorted(self._dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
                try:
                    rec = json.loads(path.read_text(encoding="utf-8"))
                    if seen is not None and bool(rec.get("seen")) != seen:
                        continue
                    rows.append(rec)
                    if len(rows) >= limit:
                        break
                except Exception:
                    continue
        return rows

    async def mark_seen(self, item_id: str, seen: bool = True) -> Optional[Dict[str, Any]]:
        path = self._path(item_id)
        if not path.exists():
            return None
        async with self._lock:
            try:
                rec = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                return None
            rec["seen"] = bool(seen)
            rec["seen_at"] = datetime.now(timezone.utc).isoformat() if seen else ""
            rec["updated_at"] = datetime.now(timezone.utc).isoformat()
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
            tmp.replace(path)
            return rec


class AutonomousBacklogStore:
    def __init__(self, path: Path):
        self._path = path
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()
        self._items: Dict[str, Dict[str, Any]] = {}
        self._load()

    def _load(self):
        if not self._path.exists():
            self._items = {}
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            items = raw.get("items", [])
            self._items = {
                str(item.get("id")): item
                for item in items
                if isinstance(item, dict) and str(item.get("id", "")).strip()
            }
        except Exception:
            self._items = {}

    async def _save_locked(self):
        payload = {
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "items": list(self._items.values())[-ORION_BACKLOG_MAX_ITEMS:],
        }
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self._path)

    async def ensure(self):
        async with self._lock:
            if not self._path.exists():
                await self._save_locked()

    async def add(
        self,
        *,
        title: str,
        goal: str,
        priority: int,
        done_criteria: Optional[List[str]] = None,
        mode: str = "continuous",
        cooldown_sec: Optional[int] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        item_id = f"bg_{secrets.token_hex(5)}"
        now = datetime.now(timezone.utc).isoformat()
        item = {
            "id": item_id,
            "title": title[:200].strip(),
            "goal": goal[:4000].strip(),
            "priority": max(0, min(100, int(priority))),
            "status": "active",
            "mode": mode if mode in {"continuous", "oneshot"} else "continuous",
            "done_criteria": [str(v).strip()[:200] for v in (done_criteria or []) if str(v).strip()][:20],
            "cooldown_sec": max(30, int(cooldown_sec or ORION_AUTONOMY_COOLDOWN_SEC)),
            "metadata": metadata or {},
            "active_task_id": "",
            "last_task_status": "",
            "last_task_error": "",
            "last_task_summary": "",
            "last_run_at": "",
            "next_run_at": "",
            "runs": 0,
            "successes": 0,
            "failures": 0,
            "created_at": now,
            "updated_at": now,
        }
        async with self._lock:
            self._items[item_id] = item
            await self._save_locked()
        return dict(item)

    async def list_all(self, *, status: str = "", limit: int = 200) -> List[Dict[str, Any]]:
        async with self._lock:
            rows = list(self._items.values())
            if status:
                rows = [row for row in rows if row.get("status") == status]
            rows.sort(key=lambda row: (-int(row.get("priority", 0)), row.get("updated_at", "")))
            return [dict(row) for row in rows[:limit]]

    async def get(self, item_id: str) -> Optional[Dict[str, Any]]:
        async with self._lock:
            row = self._items.get(item_id)
            return dict(row) if row else None

    async def update(self, item_id: str, **changes: Any) -> Optional[Dict[str, Any]]:
        async with self._lock:
            row = self._items.get(item_id)
            if row is None:
                return None
            for key, value in changes.items():
                if key not in {
                    "title", "goal", "priority", "status", "mode",
                    "done_criteria", "cooldown_sec", "metadata",
                    "next_run_at", "active_task_id", "last_task_status",
                    "last_task_error", "last_task_summary",
                }:
                    continue
                row[key] = value
            row["updated_at"] = datetime.now(timezone.utc).isoformat()
            await self._save_locked()
            return dict(row)

    async def next_runnable(self) -> Optional[Dict[str, Any]]:
        async with self._lock:
            now = datetime.now(timezone.utc).isoformat()
            candidates = [
                row for row in self._items.values()
                if row.get("status") == "active"
                and not str(row.get("active_task_id", "")).strip()
                and (not row.get("next_run_at") or str(row.get("next_run_at")) <= now)
            ]
            if not candidates:
                return None
            candidates.sort(key=lambda row: (-int(row.get("priority", 0)), row.get("updated_at", "")))
            return dict(candidates[0])

    async def mark_started(self, item_id: str, task_id: str) -> Optional[Dict[str, Any]]:
        async with self._lock:
            row = self._items.get(item_id)
            if row is None:
                return None
            row["active_task_id"] = task_id
            row["last_run_at"] = datetime.now(timezone.utc).isoformat()
            row["last_task_status"] = "running"
            row["runs"] = int(row.get("runs", 0)) + 1
            row["updated_at"] = datetime.now(timezone.utc).isoformat()
            await self._save_locked()
            return dict(row)

    async def sync_task_result(self, item_id: str, task: Any) -> Optional[Dict[str, Any]]:
        async with self._lock:
            row = self._items.get(item_id)
            if row is None:
                return None
            status = str(getattr(task, "status", "") or "")
            evidence = str(getattr(task, "done_evidence", "") or getattr(task, "error", "") or "")[:500]
            row["active_task_id"] = ""
            row["last_task_status"] = status
            row["last_task_error"] = str(getattr(task, "error", "") or "")[:500]
            row["last_task_summary"] = evidence
            row["updated_at"] = datetime.now(timezone.utc).isoformat()
            if status == "done":
                row["successes"] = int(row.get("successes", 0)) + 1
                if row.get("mode") == "oneshot":
                    row["status"] = "done"
                    row["next_run_at"] = ""
                else:
                    row["status"] = "active"
                    next_ts = datetime.now(timezone.utc).timestamp() + int(row.get("cooldown_sec", ORION_AUTONOMY_COOLDOWN_SEC))
                    row["next_run_at"] = datetime.fromtimestamp(next_ts, timezone.utc).isoformat()
            elif status in {"failed", "stopped"}:
                row["failures"] = int(row.get("failures", 0)) + 1
                row["status"] = "active"
                next_ts = datetime.now(timezone.utc).timestamp() + max(60, int(row.get("cooldown_sec", ORION_AUTONOMY_COOLDOWN_SEC)))
                row["next_run_at"] = datetime.fromtimestamp(next_ts, timezone.utc).isoformat()
            await self._save_locked()
            return dict(row)


def _refresh_names_cache():
    now = time.monotonic()
    if _IDENTITY_NAMES_CACHE["owner"] and now - _IDENTITY_NAMES_CACHE["ts"] < _IDENTITY_BLOCK_TTL:
        return
    if "identity_store" in globals() and identity_store is not None:
        try:
            snap = identity_store.snapshot()
            _IDENTITY_NAMES_CACHE["assistant"] = str(snap.get("instance_name", ORION_INSTANCE_NAME)).strip() or ORION_INSTANCE_NAME
            _IDENTITY_NAMES_CACHE["owner"]     = str(snap.get("owner_name",    ORION_OWNER_NAME)).strip()    or ORION_OWNER_NAME
        except Exception:
            _IDENTITY_NAMES_CACHE["assistant"] = ORION_INSTANCE_NAME
            _IDENTITY_NAMES_CACHE["owner"]     = ORION_OWNER_NAME
    else:
        _IDENTITY_NAMES_CACHE["assistant"] = ORION_INSTANCE_NAME
        _IDENTITY_NAMES_CACHE["owner"]     = ORION_OWNER_NAME
    _IDENTITY_NAMES_CACHE["ts"] = now


def _assistant_display_name() -> str:
    _refresh_names_cache()
    return _IDENTITY_NAMES_CACHE["assistant"] or ORION_INSTANCE_NAME


def _owner_display_name() -> str:
    _refresh_names_cache()
    return _IDENTITY_NAMES_CACHE["owner"] or ORION_OWNER_NAME


_IDENTITY_BLOCK_CACHE: Dict[str, Any] = {"value": None, "ts": 0.0}
_IDENTITY_NAMES_CACHE: Dict[str, Any] = {"owner": None, "assistant": None, "ts": 0.0}
_IDENTITY_BLOCK_TTL = 60.0  # secondes — invalidé aussi via identity_invalidate_cache()


def identity_invalidate_cache():
    """Appelé après chaque PATCH /identity pour invalider le cache."""
    _IDENTITY_BLOCK_CACHE["ts"] = 0.0
    _IDENTITY_NAMES_CACHE["ts"] = 0.0


def _identity_prompt_block() -> str:
    now = time.monotonic()
    if _IDENTITY_BLOCK_CACHE["value"] and now - _IDENTITY_BLOCK_CACHE["ts"] < _IDENTITY_BLOCK_TTL:
        return _IDENTITY_BLOCK_CACHE["value"]
    owner = _owner_display_name()
    assistant = _assistant_display_name()
    # Les règles comportementales sont TOUJOURS incluses (ne jamais les perdre au profit du store)
    base = ORION_IDENTITY.replace("{assistant}", assistant).replace("{owner}", owner)
    if "identity_store" in globals() and identity_store is not None:
        try:
            block = identity_store.get_context_block().strip()
            if block:
                result = base + "\n" + block
            else:
                result = base
        except Exception:
            result = base
    else:
        result = base
    _IDENTITY_BLOCK_CACHE["value"] = result
    _IDENTITY_BLOCK_CACHE["ts"] = now
    return result

MODEL_SPECIALIZATIONS = {
    "code":          "PRIORITE ABSOLUE : ecris le code demande immediatement, sans introduction, sans te presenter. Juste le code et une explication courte si necessaire.",
    "reasoning":     "Tu actives ta capacité analyse. Structure ta réponse : contexte → analyse → conclusion.",
    "creative":      "Tu actives ta capacité créative. Sois original et expressif.",
    "conversational":"",   # Pas de spécialisation — identité pure suffit.
    "fast":          "Réponse ultra-brève, une ou deux phrases max.",
    "general":       "",
    "lightweight":   "Une phrase maximum.",
}

DEFAULT_MODELS = {
    "fast":          {"name": "llama3.2:3b",       "timeout": 30},
    "general":       {"name": "llama3:latest",      "timeout": 60},
    "reasoning":     {"name": "llama3:latest",      "timeout": 90},
    "creative":      {"name": "gemma:7b",           "timeout": 90},
    "code":          {"name": "codellama:latest",   "timeout": 120},
    "conversational":{"name": "neural-chat:latest", "timeout": 60},
    "lightweight":   {"name": "gemma:2b",           "timeout": 30},
}

# ─── Config ───────────────────────────────────────────────────────────────────

@dataclass
class ModelSpec:
    name: str
    timeout: int
    description: str = ""

@dataclass
class RouteRule:
    key: str
    model: str
    priority: int
    keywords: List[str]

class OrionConfig:
    def __init__(self, path: Path):
        self._path = path
        self._models: Dict[str, ModelSpec] = {}
        self._rules: List[RouteRule] = []
        self._default: str = "fast"
        self._profile_triggers: List[str] = []
        self.load()

    def load(self):
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            self._models = {
                k: ModelSpec(
                    name=v["name"],
                    timeout=v.get("timeout", 60),
                    description=v.get("description", "")
                )
                for k, v in data.get("models", {}).items()
            }
            self._rules = sorted([
                RouteRule(
                    key=k,
                    model=v["model"],
                    priority=v["priority"],
                    keywords=v["keywords"]
                )
                for k, v in data.get("routing", {}).items()
            ], key=lambda r: r.priority, reverse=True)
            self._default = data.get("default_model", "fast")
            self._profile_triggers = data.get("profile_extraction", {}).get("triggers", [])
        except Exception as e:
            print(f"[config] erreur chargement: {e} — fallback hardcodé")
            self._models = {k: ModelSpec(name=v["name"], timeout=v["timeout"])
                            for k, v in DEFAULT_MODELS.items()}
            self._rules = []
            self._default = "fast"

    def reload(self):
        self.load()

    @property
    def models(self) -> Dict[str, ModelSpec]:
        return self._models

    @property
    def rules(self) -> List[RouteRule]:
        return self._rules

    @property
    def default_model(self) -> str:
        return self._default

    @property
    def profile_triggers(self) -> List[str]:
        return self._profile_triggers

    def get_model(self, key: str) -> ModelSpec:
        return self._models.get(key, self._models.get(self._default,
               ModelSpec(name="llama3.2:3b", timeout=30)))

    def apply_gpu_profile(self, profile_name: str) -> List[str]:
        """Applique un profil GPU depuis _gpu_profiles. Retourne les clés modifiées."""
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            profiles = data.get("_gpu_profiles", {})
            profile = profiles.get(profile_name)
            if not profile:
                return []
            changed = []
            for role, model_name in profile.items():
                if role in self._models:
                    old = self._models[role].name
                    if old != model_name:
                        self._models[role] = ModelSpec(
                            name=model_name,
                            timeout=self._models[role].timeout,
                            description=self._models[role].description,
                        )
                        changed.append(f"{role}: {old} → {model_name}")
            return changed
        except Exception:
            return []

# ─── Router ───────────────────────────────────────────────────────────────────

@dataclass
class RouteResult:
    model_key: str
    model_name: str
    reason: str
    confidence: str

# Abréviations SMS/chat françaises → forme longue (appliquées avant routing)
_SMS_ABBREVS: Dict[str, str] = {
    "stp": "s'il te plait",   "svp": "s'il vous plait",
    "mtn": "maintenant",      "mm": "même",
    "bcp": "beaucoup",        "tjs": "toujours",
    "jsp": "je sais pas",     "jpp": "j'en peux plus",
    "jvp": "j'en veux pas",   "jsuis": "je suis",
    "pk": "pourquoi",         "pkoi": "pourquoi",
    "pcq": "parce que",       "psk": "parce que",
    "koi": "quoi",            "quoi2neuf": "quoi de neuf",
    "qdn": "quoi de neuf",    "kesako": "c'est quoi",
    "tt": "tout",             "tkt": "t'inquiète",
    "tlm": "tout le monde",   "ac": "avec",
    "ss": "sans",             "pr": "pour",
    "dc": "donc",             "ms": "mais",
    "ct": "c'était",          "cé": "c'est",
    "ke": "que",              "ki": "qui",
    "g": "j'ai",              "ya": "il y a",
    "ya pas": "il n'y a pas", "nan": "non",
    "ouai": "oui",            "ouais": "oui",
    "wé": "oui",              "nop": "non",
    "oki": "ok",              "dac": "d'accord",
    "kan": "quand",           "cmb": "combien",
    "cmt": "comment",         "kkch": "quelque chose",
    "qql": "quelques",        "msg": "message",
    "info": "information",    "pb": "problème",
    "ptdr": "je rigole",      "lol": "je rigole",
    "mdr": "je rigole",       "xd": "je rigole",
    "gg": "bien joué",        "wsh": "salut",
    "yo": "salut",            "bjr": "bonjour",
    "bsr": "bonsoir",         "cc": "coucou",
    "re": "bonjour de retour","bb": "au revoir",
}

_SMS_RE = re.compile(
    r'\b(' + '|'.join(re.escape(k) for k in sorted(_SMS_ABBREVS, key=len, reverse=True)) + r')\b',
    re.IGNORECASE,
)


def _expand_sms(text: str) -> str:
    """Remplace les abréviations SMS par leur forme longue."""
    if len(text) > 300:  # les abréviations SMS n'apparaissent pas dans les longs textes
        return text
    return _SMS_RE.sub(lambda m: _SMS_ABBREVS[m.group(0).lower()], text)


def _normalize(text: str) -> str:
    """Minuscules + supprime les accents pour une correspondance robuste."""
    return ''.join(
        c for c in unicodedata.normalize('NFD', text.lower())
        if unicodedata.category(c) != 'Mn'
    )

_SMALLTALK_PATTERNS = [
    re.compile(r"^(salut|bonjour|bonsoir|hello|hi|yo|coucou|hey)[\s!.?]*$", re.I),
    re.compile(r"^(merci|thanks|parfait|super|ok|okay|cool|nickel|bonne\s+journee?)[\s!.?]*$", re.I),
    re.compile(r"^(qui\s+es?\s+tu|tu\s+es\s+qui|who\s+are\s+you|ton\s+nom|tu\s+t.appelles?\s+comment|t.appelles?\s+comment)[\s!.?]*$", re.I),
    re.compile(r"^(que\s+fais\s+tu|tu\s+fais\s+quoi|what\s+can\s+you\s+do|tu\s+peux\s+faire\s+quoi)[\s!.?]*$", re.I),
    re.compile(r"^(comment\s+(tu\s+vas|ca\s+va|vous\s+allez)|ca\s+va|t.es\s+la|tu\s+reponds?)[\s!.?]*$", re.I),
    re.compile(r"^(au\s*revoir|bye|a\s+bientot|bonne\s+nuit|bonne\s+soiree?)[\s!.?]*$", re.I),
]

_ALNUM_TOKEN_RE = re.compile(r"[a-z0-9]+")

class QueryRouter:
    def __init__(self, config: OrionConfig):
        self._config = config
        self._norm_rules: List[tuple] = []
        self._dynamic_weights: Dict[str, float] = {}
        self._rebuild()
        self._load_dynamic_weights()

    def _rebuild(self):
        compiled: List[tuple] = []
        for rule in self._config.rules:
            norm_kws = [_normalize(kw).strip() for kw in rule.keywords if _normalize(kw).strip()]
            # Regex combinée : 1 seul search() par règle au lieu de N recherches séparées
            combined = re.compile(
                r'(?<!\w)(?:' + '|'.join(re.escape(kw) for kw in norm_kws) + r')(?!\w)'
            ) if norm_kws else None
            compiled.append((rule, norm_kws, combined))
        self._norm_rules = compiled
        self._sanitize_weights()

    @staticmethod
    def _clamp_weight(value: float) -> float:
        return max(0.5, min(1.5, round(float(value), 3)))

    def _allowed_weight_keys(self) -> set:
        # Les feedbacks utilisent route.model_key; ici la clé est le model key de la règle.
        return {rule.model for rule in self._config.rules}

    def _sanitize_weights(self):
        allowed = self._allowed_weight_keys()
        self._dynamic_weights = {
            k: self._clamp_weight(v)
            for k, v in self._dynamic_weights.items()
            if k in allowed
        }

    def _load_dynamic_weights(self):
        try:
            if not ROUTING_WEIGHTS_FILE.exists():
                self._dynamic_weights = {}
                return
            raw = json.loads(ROUTING_WEIGHTS_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("weights"), dict):
                weights = raw.get("weights", {})
            elif isinstance(raw, dict):
                weights = raw
            else:
                weights = {}
            self._dynamic_weights = {
                str(k): self._clamp_weight(v)
                for k, v in weights.items()
                if isinstance(k, str)
            }
            self._sanitize_weights()
        except Exception:
            self._dynamic_weights = {}

    def _save_dynamic_weights(self):
        try:
            payload = {
                "version": 1,
                "updated": datetime.now(timezone.utc).isoformat(),
                "weights": self._dynamic_weights,
            }
            tmp = ROUTING_WEIGHTS_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(ROUTING_WEIGHTS_FILE)
        except Exception as e:
            log_error("save_dynamic_weights", f"{type(e).__name__}: {e}")

    def reload(self):
        self._rebuild()
        self._load_dynamic_weights()

    def dynamic_weight_for(self, route_key: str) -> float:
        key = route_key.strip()
        if not key:
            return 1.0
        return self._dynamic_weights.get(key, 1.0)

    def all_dynamic_weights(self) -> Dict[str, float]:
        self._sanitize_weights()
        return dict(sorted(self._dynamic_weights.items()))

    def apply_feedback_score(self, route_key: str, score_avg: float) -> float:
        key = route_key.strip()
        if not key or key not in self._allowed_weight_keys():
            return 1.0
        current = self.dynamic_weight_for(key)
        if score_avg < -0.3:
            updated = self._clamp_weight(current - 0.05)
        elif score_avg > 0.7:
            updated = self._clamp_weight(current + 0.03)
        else:
            updated = current
        if updated != current:
            self._dynamic_weights[key] = updated
            self._save_dynamic_weights()
            log_decision(
                {
                    "type": "routing_weight_update",
                    "route_key": key,
                    "score_avg": round(float(score_avg), 3),
                    "from": current,
                    "to": updated,
                }
            )
        return updated

    @staticmethod
    def _fuzzy_match_token(token: str, keyword: str) -> bool:
        if len(token) < 4 or len(keyword) < 4:
            return False
        if token[0] != keyword[0]:
            return False
        if abs(len(token) - len(keyword)) > 2:
            return False
        return SequenceMatcher(a=token, b=keyword).ratio() >= 0.82

    def _classify_fuzzy(self, norm_prompt: str) -> Optional[RouteResult]:
        tokens = _ALNUM_TOKEN_RE.findall(norm_prompt)
        if not tokens:
            return None

        best_score = 0
        best_rule: Optional[RouteRule] = None
        best_hits: List[str] = []

        for rule, norm_kws, _ in self._norm_rules:
            fuzzy_hits: List[str] = []
            for kw in norm_kws:
                if " " in kw:
                    continue
                for tok in tokens:
                    if self._fuzzy_match_token(tok, kw):
                        fuzzy_hits.append(f"{tok}~{kw}")
                        break
            score = len(fuzzy_hits) * rule.priority * self.dynamic_weight_for(rule.model)
            if score > best_score:
                best_score = score
                best_rule = rule
                best_hits = fuzzy_hits

        if best_rule is None or best_score == 0:
            return None

        spec = self._config.get_model(best_rule.model)
        return RouteResult(best_rule.model, spec.name, f"fuzzy: {', '.join(best_hits[:4])}", "low")

    def classify(self, prompt: str) -> RouteResult:
        raw = prompt.strip()
        expanded = _expand_sms(raw)
        norm = _normalize(expanded)

        best_score = 0
        best_rule: Optional[RouteRule] = None
        best_hits: List[str] = []

        for rule, norm_kws, combined in self._norm_rules:
            if combined is None:
                continue
            # 1 seul passage regex pour tous les keywords de la règle
            hits = combined.findall(norm)
            if not hits:
                continue
            score = len(hits) * rule.priority * self.dynamic_weight_for(rule.model)
            if score > best_score:
                best_score = score
                best_rule = rule
                best_hits = hits

        if best_rule is None or best_score == 0:
            adaptive_key = _runtime_route_override(raw)
            if adaptive_key and any(p.search(raw) for p in _SMALLTALK_PATTERNS):
                spec = self._config.get_model(adaptive_key)
                return RouteResult(adaptive_key, spec.name, "adaptive_high_load", "medium")
            fuzzy = self._classify_fuzzy(norm)
            if fuzzy is not None:
                return fuzzy
            # Petite conversation / identité: accélération uniquement si rien n'a matché.
            if raw and any(p.search(raw) for p in _SMALLTALK_PATTERNS):
                if "lightweight" in self._config.models:
                    key = "lightweight"
                elif "conversational" in self._config.models:
                    key = "conversational"
                else:
                    key = self._config.default_model
                spec = self._config.get_model(key)
                return RouteResult(key, spec.name, "smalltalk", "medium")
            # Messages courts non reconnus → conversational (meilleur en français naturel)
            if len(raw.strip()) < 80:
                if "lightweight" in self._config.models:
                    spec = self._config.get_model("lightweight")
                    return RouteResult("lightweight", spec.name, "fallback_short", "low")
                if "conversational" in self._config.models:
                    spec = self._config.get_model("conversational")
                    return RouteResult("conversational", spec.name, "fallback_short", "low")
            key = self._config.default_model
            spec = self._config.get_model(key)
            return RouteResult(key, spec.name, "fallback", "low")

        spec = self._config.get_model(best_rule.model)
        hits_str = ", ".join(best_hits[:4])
        if best_score >= best_rule.priority * 2:
            confidence = "high"
        else:
            confidence = "medium"

        return RouteResult(best_rule.model, spec.name, f"keywords: {hits_str}", confidence)

# ─── User Profile ─────────────────────────────────────────────────────────────

# ─── Preferences Store ────────────────────────────────────────────────────────

PREF_DETECT = [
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

PREF_LABELS = {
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
_COMM_STYLE_ONBOARDING_AT = 3

HESITATION_RE = re.compile(
    r'\b(sais?\s*pas|h[eé]sit|pas\s+s[uû]r|peut[- ]?[eê]tre|ou\s+bien|ou\s+alors|'
    r'quel(?:le)?\s+(?:est\s+le\s+)?mieux|comment\s+choisir|lequel|laquelle)\b',
    re.I
)

class PreferencesStore:
    def __init__(self, path: Path):
        self._path = path
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._data: Dict[str, Dict[str, str]] = {}
        self._load()

    def _load(self):
        if not self._path.exists():
            return
        try:
            self._data = json.loads(self._path.read_text(encoding="utf-8"))
        except Exception:
            self._data = {}

    async def _save(self):
        async with _PREFS_LOCK:
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._path)

    def get(self, session_id: str) -> Dict[str, str]:
        return self._data.get(session_id, {})

    async def detect_and_update(self, session_id: str, text: str) -> List[str]:
        if len(text) < 8:  # trop court pour contenir une préférence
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

    def reset(self, session_id: str):
        """Méthode publique — supprime les préférences d'une session."""
        self._data.pop(session_id, None)
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self._save())
        except RuntimeError:
            # Hors contexte async (tests, CLI) : écriture synchrone
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._path)

    def get_context_block(self, session_id: str) -> str:
        prefs = self.get(session_id)
        if not prefs:
            return ""  # Rien à injecter → zéro token gaspillé
        lines = [PREF_LABELS.get((k, v), f"{k}={v}") for k, v in prefs.items()]
        return "\n".join(f"- {l}" for l in lines)

    def count(self, session_id: str) -> int:
        return len(self.get(session_id))

def _detect_hesitation(text: str) -> bool:
    if len(text) < 12:  # trop court pour hésiter
        return False
    return bool(HESITATION_RE.search(text))

# ─── User Profile ─────────────────────────────────────────────────────────────

PROFILE_PATTERNS = [
    (re.compile("je\\s+m['\u2019]appelle\\s+(\\w+)", re.I), "name"),
    (re.compile(r"appelle.moi\s+(\w+)", re.I), "name"),
    (re.compile("mon\\s+(?:pr\u00e9nom|nom)\\s+(?:est\\s+)?(\\w+)", re.I), "name"),
    (re.compile("mon\\s+projet\\s+(?:est|s['\u2019]appelle|c['\u2019]est)?\\s*(.+?)(?:\\.|,|$)", re.I), "project"),
    (re.compile("j['\u2019]utilise\\s+(.+?)(?:\\.|,|$)", re.I), "stack"),
    (re.compile(r"ma\s+stack\s+(?:est\s+)?(.+?)(?:\.|,|$)", re.I), "stack"),
    (re.compile("je\\s+pr\u00e9f[e\u00e8]re\\s+(.+?)(?:\\.|,|$)", re.I), "preference"),
    (re.compile(r"je\s+vis\s+[à a]\s+(.+?)(?:\.|,|$)", re.I), "location"),
    (re.compile("j['\u2019]habite\\s+[\u00e0 a]?\\s*(.+?)(?:\\.|,|$)", re.I), "location"),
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


class UserProfile:
    def __init__(self, path: Path):
        self._path = path
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._facts: Dict[str, str] = {}
        self._delivery_address: Dict[str, str] = _default_delivery_address()
        self.load()

    def load(self):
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

    async def save(self):
        async with _PROFILE_LOCK:
            # Préserver les clés gérées par le module cognition (recurring_topics, etc.)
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
        # Inclure les sujets récurrents appris par le module cognition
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

# ─── Context compression ──────────────────────────────────────────────────────

ORION_CTX_MAX_TOKENS = _env_int("ORION_CTX_MAX_TOKENS", 2048, 256, 8192)
ORION_CTX_MAX_TOKENS_HIGH_LOAD = _env_int("ORION_CTX_MAX_TOKENS_HIGH_LOAD", 768, 128, 4096)
ORION_CTX_MAX_TOKENS_SHORT = _env_int("ORION_CTX_MAX_TOKENS_SHORT", 512, 64, 4096)
ORION_SESSION_SUMMARY_THRESHOLD = _env_int("ORION_SESSION_SUMMARY_THRESHOLD", 20, 5, 200)
ORION_DISABLE_SEMANTIC_UNDER_LOAD = _env_bool("ORION_DISABLE_SEMANTIC_UNDER_LOAD", True)
ORION_DISABLE_SEMANTIC_FOR_SHORT = _env_bool("ORION_DISABLE_SEMANTIC_FOR_SHORT", True)
ORION_SEMANTIC_MIN_PROMPT_CHARS = _env_int("ORION_SEMANTIC_MIN_PROMPT_CHARS", 80, 0, 4000)
ORION_MIN_CONTEXT_FOR_SHORT = _env_bool("ORION_MIN_CONTEXT_FOR_SHORT", True)
_SUMMARIES_DIR = ROOT / "data" / "memory" / "summaries"
_SUMMARIES_DIR.mkdir(parents=True, exist_ok=True)


_WORD_RE = re.compile(r'\w+')

def _estimate_tokens(text: str) -> int:
    """Estimation tokens plus précise : ~1.3 tokens/mot, meilleur pour le français et l'Unicode."""
    return max(1, int(len(_WORD_RE.findall(text)) * 1.3))


def _load_session_summary(session_id: str) -> str:
    p = _SUMMARIES_DIR / f"{session_id}.txt"
    if p.exists():
        try:
            return p.read_text(encoding="utf-8").strip()
        except Exception:
            pass
    return ""


def _save_session_summary(session_id: str, summary: str):
    try:
        (_SUMMARIES_DIR / f"{session_id}.txt").write_text(summary, encoding="utf-8")
        if conv_store is not None and conv_store.available:
            conv_store.update_summary(session_id, summary)
    except Exception:
        pass


# ─── Conversation Memory ──────────────────────────────────────────────────────

class ConversationMemory:
    def __init__(self, path: Path, max_history: int = 10):
        self.path = path
        self.max_history = max_history
        self.sessions: Dict[str, List[Dict]] = {}

    # Lit au plus les derniers 2 Mo du JSONL (évite le scan O(n) sur les gros fichiers).
    # Les échanges récents étant toujours à la fin (append-only), ce tail couvre
    # en pratique toute la fenêtre utile (max_history × ~500 chars/échange ≪ 2 Mo).
    _LOAD_TAIL_BYTES = 2_000_000

    def _load_from_disk(self, session_id: str):
        if not self.path.exists():
            self.sessions[session_id] = []
            return
        exs = []
        try:
            size = self.path.stat().st_size
            with self.path.open("rb") as f:
                if size > self._LOAD_TAIL_BYTES:
                    f.seek(size - self._LOAD_TAIL_BYTES)
                    f.readline()  # ignore la ligne partielle en début de chunk
                content = f.read().decode("utf-8", errors="replace")
            for line in content.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                if r.get("session_id") != session_id:
                    continue
                if r.get("status") and r.get("status") != "final":
                    continue
                if not (r.get("assistant") or "").strip():
                    continue
                exs.append({
                    "user": r.get("user", ""),
                    "assistant": r.get("assistant", ""),
                    "model_used": r.get("model_used", ""),
                })
        except Exception:
            pass
        self.sessions[session_id] = exs[-self.max_history:]

    def get_pairs(self, session_id: str) -> List[Dict]:
        if session_id not in self.sessions:
            self._load_from_disk(session_id)
        return self.sessions.get(session_id, [])

    def get_history_text(self, session_id: str, max_tokens: Optional[int] = None) -> str:
        pairs = self.get_context_window(session_id, max_tokens=max_tokens)
        if not pairs:
            return "[Nouvelle conversation]"
        lines = []
        owner_name = _owner_display_name()
        assistant_name = _assistant_display_name()
        # Injecter résumé si disponible
        summary = _load_session_summary(session_id)
        if summary:
            lines.append(f"[RÉSUMÉ PRÉCÉDENT]\n{summary}\n\n[RÉCENT]")
        for ex in pairs:
            lines.append(f"{owner_name}: {ex['user']}")
            lines.append(f"{assistant_name}: {ex['assistant']}")
        return "\n".join(lines)

    def get_context_window(self, session_id: str, max_tokens: Optional[int] = None) -> List[Dict]:
        """Retourne les échanges les plus récents tenant dans le budget de tokens."""
        pairs = self.get_pairs(session_id)
        if not pairs:
            return []
        budget = max_tokens or ORION_CTX_MAX_TOKENS
        result: List[Dict] = []
        used = 0
        for ex in reversed(pairs):
            t = _estimate_tokens(ex.get("user", "") + ex.get("assistant", ""))
            if used + t > budget and result:
                break
            result.append(ex)  # append then reverse — O(n) not O(n²)
            used += t
        result.reverse()
        return result

    async def add_exchange(self, session_id: str, user_msg: str, assistant_msg: str,
                           model_used: str = "", route_reason: str = "", duration_ms: int = 0):
        if session_id not in self.sessions:
            # Éjecte la session la moins récemment vue quand le cap RAM est atteint
            if len(self.sessions) >= _MEMORY_SESSIONS_MAX_RAM:
                oldest = min(
                    (s for s in self.sessions if s != session_id),
                    key=lambda s: _session_last_seen.get(s, 0.0),
                    default=None,
                )
                if oldest:
                    self.sessions.pop(oldest, None)
            self.sessions[session_id] = []
        self.sessions[session_id].append({
            "user": user_msg,
            "assistant": assistant_msg,
            "model_used": model_used,
        })
        self.sessions[session_id] = self.sessions[session_id][-self.max_history:]
        rec = {
            "session_id": session_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "user": user_msg,
            "assistant": assistant_msg,
            "model_used": model_used,
            "route_reason": route_reason,
            "duration_ms": duration_ms,
            "status": "final",
        }
        _line = json.dumps(rec, ensure_ascii=False) + "\n"
        async with _CONV_LOCK:
            await asyncio.to_thread(_append_text_line, self.path, _line)
        # Indexation sémantique hors chemin critique (ne bloque pas la réponse)
        if semantic_memory is not None and semantic_memory.available:
            _detach_background_task(
                asyncio.create_task(
                    _index_semantic_exchange(
                        session_id=session_id,
                        user_msg=user_msg,
                        assistant_msg=assistant_msg,
                        model_used=model_used,
                        timestamp=rec["timestamp"],
                    )
                ),
                "semantic_indexing",
            )
        # Persistance SQLite long-terme — hors chemin critique (commit bloque brièvement)
        if conv_store is not None and conv_store.available:
            tok = _estimate_tokens(user_msg + assistant_msg)
            _cs, _sid, _um, _am, _mu, _tok = conv_store, session_id, user_msg, assistant_msg, model_used, tok
            _detach_background_task(
                asyncio.create_task(asyncio.to_thread(
                    lambda: (_cs.add_exchange(_sid, "user", _um, _mu, _tok),
                             _cs.add_exchange(_sid, "assistant", _am, _mu, _tok))
                )),
                "sqlite_persist",
            )

# ─── Ollama Client ────────────────────────────────────────────────────────────

# ─── Cache LRU réponses Ollama ────────────────────────────────────────────────

from collections import OrderedDict as _OrderedDict

ORION_CACHE_MAX_ENTRIES = _env_int("ORION_CACHE_MAX_ENTRIES", 200, 0, 2000)
ORION_CACHE_TTL_SEC     = _env_int("ORION_CACHE_TTL_SEC", 3600, 60, 86400)

_CACHE_SKIP_RE = re.compile(
    r'(\d{4}-\d{2}-\d{2}|\d{2}:\d{2}:\d{2}|session_\w+|now\(\)|timestamp)',
    re.I,
)


class OrionResponseCache:
    def __init__(self, max_entries: int = 200, ttl_sec: int = 3600):
        self._max    = max_entries
        self._ttl    = ttl_sec
        self._cache: _OrderedDict = _OrderedDict()
        self._lock   = asyncio.Lock()
        self._hits   = 0
        self._misses = 0

    def _key(self, model: str, prompt: str) -> str:
        # hash() Python natif : ~10× plus rapide que SHA256 pour un cache non-sécuritaire
        return f"{model}:{hash(prompt[:1000])}"

    def _should_skip(self, prompt: str) -> bool:
        if self._max == 0:
            return True
        # Ne cache pas les prompts incluant un historique ou contexte personnel —
        # ils changent à chaque échange et le cache devient stale immédiatement.
        if len(prompt) > 500:
            return True
        return bool(_CACHE_SKIP_RE.search(prompt[:500]))

    async def get(self, model: str, prompt: str) -> Optional[str]:
        if self._should_skip(prompt):
            return None
        key = self._key(model, prompt)
        async with self._lock:
            entry = self._cache.get(key)
            if entry is None:
                self._misses += 1
                return None
            value, ts = entry
            if time.monotonic() - ts > self._ttl:
                del self._cache[key]
                self._misses += 1
                return None
            self._cache.move_to_end(key)
            self._hits += 1
            return value

    async def set(self, model: str, prompt: str, value: str):
        if self._should_skip(prompt):
            return
        key = self._key(model, prompt)
        async with self._lock:
            self._cache[key] = (value, time.monotonic())
            self._cache.move_to_end(key)
            while len(self._cache) > self._max:
                self._cache.popitem(last=False)

    async def invalidate(self) -> int:
        async with self._lock:
            n = len(self._cache)
            self._cache.clear()
            return n

    def stats(self) -> Dict:
        total = self._hits + self._misses
        return {
            "entries":  len(self._cache),
            "hits":     self._hits,
            "misses":   self._misses,
            "hit_rate": round(self._hits / total, 3) if total else 0.0,
            "ttl_sec":  self._ttl,
            "max_entries": self._max,
        }


response_cache = OrionResponseCache(ORION_CACHE_MAX_ENTRIES, ORION_CACHE_TTL_SEC)


class _OllamaCircuitBreaker:
    """Fail-fast quand Ollama/tunnel est down — évite d'attendre le timeout complet."""
    FAIL_THRESHOLD = 3    # échecs consécutifs avant ouverture
    RESET_SEC      = 30   # cooldown avant de retenter (half-open)

    def __init__(self):
        self._failures  = 0
        self._opened_at: Optional[float] = None

    @property
    def is_open(self) -> bool:
        if self._opened_at is None:
            return False
        return (time.monotonic() - self._opened_at) < self.RESET_SEC

    def record_success(self):
        self._failures  = 0
        self._opened_at = None

    def record_failure(self):
        self._failures += 1
        if self._failures >= self.FAIL_THRESHOLD and self._opened_at is None:
            self._opened_at = time.monotonic()

    def state(self) -> str:
        if self._opened_at is None:
            return "closed"
        remaining = self.RESET_SEC - (time.monotonic() - self._opened_at)
        return f"open({remaining:.0f}s)" if remaining > 0 else "half-open"


_ollama_breaker = _OllamaCircuitBreaker()


class _GroqCloudCircuitBreaker:
    """Fail-fast pour l'API GitHub Models — évite de retenter une API externe en panne."""
    FAIL_THRESHOLD = 5    # plus tolérant qu'Ollama (API externe, latences variables)
    RESET_SEC      = 300  # cooldown 5 min

    def __init__(self):
        self._failures  = 0
        self._opened_at: Optional[float] = None

    @property
    def is_open(self) -> bool:
        if self._opened_at is None:
            return False
        return (time.monotonic() - self._opened_at) < self.RESET_SEC

    def record_success(self):
        self._failures  = 0
        self._opened_at = None

    def record_failure(self):
        self._failures += 1
        if self._failures >= self.FAIL_THRESHOLD and self._opened_at is None:
            self._opened_at = time.monotonic()

    def state(self) -> str:
        if self._opened_at is None:
            return "closed"
        remaining = self.RESET_SEC - (time.monotonic() - self._opened_at)
        return f"open({remaining:.0f}s)" if remaining > 0 else "half-open"


_groq_cloud_breaker = _GroqCloudCircuitBreaker()


class OllamaClient:
    BASE = ORION_OLLAMA_BASE

    def __init__(self):
        self._model_cache: List[str] = []
        self._cache_ts: float = 0.0
        self._http: Optional[httpx.AsyncClient] = None

    def _http_client(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            self._http = httpx.AsyncClient(
                base_url=self.BASE,
                timeout=httpx.Timeout(
                    ORION_OLLAMA_READ_TIMEOUT,
                    connect=ORION_OLLAMA_CONNECT_TIMEOUT,
                ),
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
            )
        return self._http

    async def aclose(self):
        if self._http is not None and not self._http.is_closed:
            await self._http.aclose()

    def build_prompt(self, model_key: str, model_name: str,
                     history: str, profile: str, prefs: str, user_prompt: str,
                     extra: str = "") -> str:
        def _fit_block(text: str, budget: int, *, preserve_tail: bool = False) -> str:
            block = text.strip()
            if not block or budget <= 0:
                return ""
            if len(block) <= budget:
                return block
            marker = "[...]"
            if budget <= len(marker):
                return block[:budget]
            keep = budget - len(marker) - 1
            if keep <= 0:
                return marker[:budget]
            if preserve_tail:
                return f"{marker}\n{block[-keep:]}"
            return f"{block[:keep]}\n{marker}"

        specialization = MODEL_SPECIALIZATIONS.get(model_key, "")
        owner_name = _owner_display_name()
        assistant_name = _assistant_display_name()
        parts = [_identity_prompt_block()]
        if specialization:
            parts.append(specialization)
        # Conscience de soi : Orion sait ce qu'il est et ce qu'il maîtrise
        try:
            from agent.cognition import get_self_model_for_chat
            self_line = get_self_model_for_chat()
            if self_line:
                parts.append(self_line)
        except Exception:
            pass
        profile_s = profile.strip() if profile else ""
        if profile_s:
            parts.append(f"Contexte {owner_name} :\n{profile_s}")
        prefs_s = prefs.strip() if prefs else ""
        if prefs_s:
            parts.append(f"Preferences :\n{prefs_s}")
        if "relational_memory" in globals() and relational_memory is not None:
            try:
                rel_ctx = relational_memory.get_context_block(limit=ORION_RELATIONAL_CONTEXT_MAX_ITEMS)
                if rel_ctx:
                    parts.append(rel_ctx)
            except Exception:
                pass
        extra_s = extra.strip() if extra else ""
        # Historique : tronqué si le prompt total est trop grand (évite overflow 4096 tokens)
        if history and history.strip():
            history_prefix = "Echanges precedents :\n"
            fixed_chars = sum(len(p) for p in parts) + len(history_prefix) + len(extra_s) + len(user_prompt) + 200
            history_budget = ORION_MAX_PROMPT_CHARS - fixed_chars
            hist = _fit_block(history, history_budget, preserve_tail=True)
            if hist:
                parts.append(f"{history_prefix}{hist}")
        if extra_s:
            fixed_chars = sum(len(p) for p in parts) + len(user_prompt) + 200
            extra_budget = ORION_MAX_PROMPT_CHARS - fixed_chars
            extra_block = _fit_block(extra_s, extra_budget)
            if extra_block:
                parts.append(extra_block)
        parts.append(f"{owner_name} : {user_prompt}")
        parts.append(f"{assistant_name} :")
        return "\n\n".join(parts)

    async def generate(
        self,
        model: str,
        prompt: str,
        timeout: int = 60,
        options: Optional[Dict[str, Any]] = None,
    ) -> str:
        if _ollama_breaker.is_open:
            raise httpx.ConnectError(f"Circuit ouvert — Ollama inaccessible ({_ollama_breaker.state()})")
        use_cache = options is None
        if use_cache:
            cached = await response_cache.get(model, prompt)
            if cached is not None:
                return cached
        http = self._http_client()
        payload: Dict[str, Any] = {"model": model, "prompt": prompt, "stream": False}
        if options:
            payload["options"] = options
        try:
            async with _OLLAMA_SEM:
                r = await http.post(
                    "/api/generate",
                    timeout=timeout,
                    json=payload,
                )
                r.raise_for_status()
                result = (r.json().get("response") or "").strip() or "Erreur"
            _ollama_breaker.record_success()
        except (httpx.ConnectError, httpx.TimeoutException):
            _ollama_breaker.record_failure()
            raise
        except Exception:
            raise
        if use_cache:
            await response_cache.set(model, prompt, result)
        return result

    async def chat_with_tools(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        tools: List[Dict[str, Any]],
        timeout: int = 60,
        options: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Appel /api/chat avec tool-calling natif Ollama (streaming interne).

        Ollama ≤0.14 retourne un body vide en mode stream:false avec tool-calls.
        On utilise stream:true et on agrège les chunks pour contourner ce bug.
        """
        http = self._http_client()
        payload: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "tools": tools,
            "stream": True,
        }
        if options:
            payload["options"] = options

        if _ollama_breaker.is_open:
            raise httpx.ConnectError(f"Circuit ouvert — Ollama inaccessible ({_ollama_breaker.state()})")

        content_parts: List[str] = []
        tool_calls: List[Any] = []

        try:
            async with _OLLAMA_SEM:
                async with http.stream("POST", "/api/chat", timeout=timeout, json=payload) as resp:
                    resp.raise_for_status()
                    async for raw_line in resp.aiter_lines():
                        if not raw_line:
                            continue
                        try:
                            chunk = json.loads(raw_line)
                        except Exception:
                            continue
                        msg = chunk.get("message") or {}
                        c = msg.get("content") or ""
                        if c:
                            content_parts.append(c)
                        tc = msg.get("tool_calls")
                        if tc:
                            tool_calls.extend(tc)
            _ollama_breaker.record_success()
        except (httpx.ConnectError, httpx.TimeoutException):
            _ollama_breaker.record_failure()
            raise

        return {
            "content": "".join(content_parts),
            "tool_calls": tool_calls,
        }

    async def generate_stream(self, model: str, prompt: str,
                               timeout: int = 120,
                               options: Optional[Dict[str, Any]] = None) -> AsyncGenerator[str, None]:
        if _ollama_breaker.is_open:
            raise httpx.ConnectError(f"Circuit ouvert — Ollama inaccessible ({_ollama_breaker.state()})")
        http = self._http_client()
        payload: Dict[str, Any] = {"model": model, "prompt": prompt, "stream": True}
        if options:
            payload["options"] = options
        try:
            async with _OLLAMA_SEM:
                async with http.stream(
                    "POST",
                    "/api/generate",
                    timeout=timeout,
                    json=payload,
                ) as resp:
                    resp.raise_for_status()
                    async for line in resp.aiter_lines():
                        if not line:
                            continue
                        try:
                            data = json.loads(line)
                        except Exception:
                            continue
                        token = data.get("response", "")
                        if token:
                            yield token
                        if data.get("done"):
                            break
            _ollama_breaker.record_success()
        except (httpx.ConnectError, httpx.TimeoutException):
            _ollama_breaker.record_failure()
            raise

    async def list_models(self, force_refresh: bool = False) -> List[str]:
        now = time.monotonic()
        if not force_refresh and now - self._cache_ts < 300 and self._model_cache:
            return self._model_cache
        try:
            http = self._http_client()
            r = await http.get("/api/tags", timeout=3)
            r.raise_for_status()
            names = [m["name"] for m in r.json().get("models", [])]
            self._model_cache = names
            self._cache_ts = now
            return names
        except Exception:
            return []

# ─── Groq Cloud client (délégation cloud — llama-3.3-70b via GROQ_API_KEY) ─────

_GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "").strip()

_GROQ_OLLAMA_ONLY = {"fast", "lightweight"}  # seuls ces routes restent sur Ollama local

class GroqCloudClient:
    """Client Groq Cloud API (OpenAI-compatible) — llama-3.3-70b-versatile, gratuit avec GROQ_API_KEY."""
    BASE_URL = "https://api.groq.com/openai/v1/chat/completions"
    MODEL    = "llama-3.3-70b-versatile"

    def __init__(self, api_key: str):
        self.api_key = api_key

    @staticmethod
    def _build_messages(prompt: str, system: str, history_pairs: Optional[List[Dict]] = None) -> List[Dict[str, str]]:
        messages: List[Dict[str, str]] = []
        if system:
            messages.append({"role": "system", "content": system})
        for pair in (history_pairs or []):
            if pair.get("user"):
                messages.append({"role": "user", "content": pair["user"]})
            if pair.get("assistant"):
                messages.append({"role": "assistant", "content": pair["assistant"]})
        messages.append({"role": "user", "content": prompt})
        return messages

    async def generate(self, prompt: str, system: str = "",
                       history_pairs: Optional[List[Dict]] = None, timeout: float = 30.0) -> str:
        messages = self._build_messages(prompt, system, history_pairs)
        async with httpx.AsyncClient(timeout=timeout) as c:
            r = await c.post(
                self.BASE_URL,
                headers={"Authorization": f"Bearer {self.api_key}",
                         "Content-Type": "application/json"},
                json={"model": self.MODEL,
                      "messages": messages,
                      "max_tokens": 2048,
                      "temperature": 0.7},
            )
            r.raise_for_status()
            return r.json()["choices"][0]["message"]["content"].strip()

    async def generate_stream(self, prompt: str, system: str = "",
                              history_pairs: Optional[List[Dict]] = None, timeout: float = 30.0) -> AsyncGenerator[str, None]:
        messages = self._build_messages(prompt, system, history_pairs)
        async with httpx.AsyncClient(timeout=timeout) as c:
            async with c.stream(
                "POST", self.BASE_URL,
                headers={"Authorization": f"Bearer {self.api_key}",
                         "Content-Type": "application/json"},
                json={"model": self.MODEL,
                      "messages": messages,
                      "max_tokens": 2048,
                      "temperature": 0.7,
                      "stream": True},
            ) as r:
                r.raise_for_status()
                async for line in r.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                        token = chunk["choices"][0]["delta"].get("content", "")
                        if token:
                            yield token
                    except Exception:
                        continue

groq_cloud_client: Optional["GroqCloudClient"] = GroqCloudClient(_GROQ_API_KEY) if _GROQ_API_KEY else None

# ─── Orchestrator ─────────────────────────────────────────────────────────────

class Orion:
    def __init__(self, config: OrionConfig, router: QueryRouter,
                 memory: ConversationMemory, profile: UserProfile,
                 prefs_store: PreferencesStore, client: OllamaClient,
                 capability_cycle: Optional[Any] = None):
        self.config      = config
        self.router      = router
        self.memory      = memory
        self.profile     = profile
        self.prefs_store = prefs_store
        self.client      = client
        self.capability_cycle = capability_cycle

    def _analyze_capabilities(
        self,
        session_id: str,
        prompt: str,
        *,
        allow_actions: bool = False,
        mode_hint: str = "auto",
        explicit_modalities: Optional[List[str]] = None,
        context: Optional[Dict[str, Any]] = None,
    ) -> Optional[Any]:
        cycle = self.capability_cycle
        if cycle is None:
            return None
        try:
            return cycle.analyze(
                session_id=session_id,
                prompt=prompt,
                allow_actions=allow_actions,
                allow_agent=agent_loop is not None,
                mode_hint=mode_hint,
                explicit_modalities=explicit_modalities,
                context=context,
            )
        except Exception as e:
            log_error("capability_analyze", f"{type(e).__name__}: {e}")
            return None

    def _capability_prompt_extra(self, trace: Optional[Any]) -> str:
        cycle = self.capability_cycle
        if cycle is None or trace is None:
            return ""
        try:
            return str(cycle.prompt_block(trace)).strip()
        except Exception as e:
            log_error("capability_prompt", f"{type(e).__name__}: {e}")
            return ""

    def _capability_model_key(self, trace: Optional[Any], fallback_key: str) -> str:
        if trace is None:
            return fallback_key
        try:
            preferred = str(getattr(trace.decision, "preferred_model_key", "")).strip()
        except Exception:
            preferred = ""
        if preferred and preferred in self.config.models:
            return preferred
        return fallback_key

    def _verify_capability_output(self, prompt: str, reply: str, trace: Optional[Any]) -> Optional[dict]:
        cycle = self.capability_cycle
        if cycle is None or trace is None:
            return None
        try:
            verification = cycle.verify_output(prompt, reply, trace)
            return verification.to_dict()
        except Exception as e:
            log_error("capability_verify", f"{type(e).__name__}: {e}")
            return None

    def _log_capability_result(
        self,
        *,
        session_id: str,
        prompt: str,
        trace: Optional[Any],
        verification: Optional[dict],
        reply: str = "",
        model_used: str = "",
        route_reason: str = "",
        duration_ms: int = 0,
        outcome: str = "reply",
        streamed: bool = False,
    ) -> None:
        if trace is None:
            return
        try:
            payload = trace.to_dict()
            payload.update({
                "outcome": outcome,
                "streamed": streamed,
                "session_id": session_id[:128],
                "prompt": prompt[:500],
                "reply": reply[:500],
                "model_used": model_used,
                "route_reason": route_reason,
                "duration_ms": duration_ms,
            })
            if verification is not None:
                payload["verification"] = verification
            log_capability_cycle(payload)
        except Exception as e:
            log_error("capability_log", f"{type(e).__name__}: {e}")

    def _build_vision_prompt(self, prompt: str, trace: Optional[Any], source: str = "vision") -> str:
        parts: List[str] = [
            "Réponds en français, de façon directe, concrète et utile.",
        ]
        src = source.strip().lower()
        if src == "desktop":
            parts.append("L'image fournie est une capture d'écran.")
        elif src:
            parts.append(f"Source image: {src}.")
        clean_prompt = prompt.strip()
        if clean_prompt:
            parts.append(clean_prompt)
        cap_ctx = self._capability_prompt_extra(trace)
        if cap_ctx:
            parts.append(cap_ctx)
        return "\n\n".join(parts)

    async def process_vision(
        self,
        session_id: str,
        prompt: str,
        image_base64: str,
        *,
        source: str = "vision",
    ) -> Dict[str, Any]:
        if len(image_base64) > _VISION_MAX_B64:
            raise HTTPException(413, "Image trop grande (max ~10 Mo)")
        capability_trace = self._analyze_capabilities(
            session_id,
            prompt,
            allow_actions=False,
            explicit_modalities=["image"],
            context={"has_image": True, "source": source},
        )
        available = await self.client.list_models()
        vision_model = _resolve_vision_model(available)
        if not vision_model:
            hint = config.get_model("vision").name if "vision" in config.models else "llava:latest"
            raise HTTPException(503, f"Aucun modèle vision disponible — lancez : ollama pull {hint}")

        vision_prompt = self._build_vision_prompt(prompt, capability_trace, source=source)
        t0 = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=ORION_VISION_TIMEOUT) as c:
                r = await c.post(
                    f"{ORION_OLLAMA_BASE}/api/generate",
                    json={
                        "model": vision_model,
                        "prompt": vision_prompt,
                        "images": [image_base64],
                        "stream": False,
                    },
                )
                r.raise_for_status()
                reply = (r.json().get("response") or "").strip() or "Pas de réponse"
        except httpx.TimeoutException:
            log_error("timeout", f"{source} vision timeout", vision_model)
            raise HTTPException(504, f"Vision timeout ({ORION_VISION_TIMEOUT}s) — modèle {vision_model}")
        except HTTPException:
            raise
        except Exception as e:
            log_error("vision", f"{source}:{e}", vision_model)
            raise HTTPException(502, f"Vision: {e}")

        reply = _sanitize_orion_reply(reply)
        duration_ms = int((time.monotonic() - t0) * 1000)
        verification = self._verify_capability_output(prompt, reply, capability_trace)
        await self.memory.add_exchange(
            session_id,
            f"[IMAGE:{source}] {prompt}",
            reply,
            vision_model,
            f"vision:{source}",
            duration_ms,
        )
        if relational_memory is not None:
            _detach_background_task(
                asyncio.create_task(
                    _update_relational_memory_exchange(session_id, f"[IMAGE:{source}] {prompt}", reply)
                ),
                f"relational_memory_ingest_{source}",
            )
        log_decision({
            "type": "vision",
            "session_id": session_id,
            "prompt": prompt[:120],
            "reply": reply[:120],
            "model_used": vision_model,
            "route_reason": f"vision:{source}",
            "duration_ms": duration_ms,
            "verification_status": (verification or {}).get("status", ""),
        })
        self._log_capability_result(
            session_id=session_id,
            prompt=prompt,
            trace=capability_trace,
            verification=verification,
            reply=reply,
            model_used=vision_model,
            route_reason=f"vision:{source}",
            duration_ms=duration_ms,
            outcome="vision",
            streamed=False,
        )
        return {
            "session_id": session_id,
            "reply": reply,
            "model_used": vision_model,
            "route_reason": f"vision:{source}",
            "duration_ms": duration_ms,
            "capability_mode": (
                str(getattr(capability_trace.decision, "mode", "")) if capability_trace is not None else ""
            ),
            "verification_status": (verification or {}).get("status", ""),
            "verification": verification or {},
            "capability": capability_trace.to_dict() if capability_trace is not None else {},
        }

    async def process_document_reply(
        self,
        session_id: str,
        prompt: str,
        path: Path,
        extracted: Dict[str, Any],
        *,
        capability_trace: Optional[Any] = None,
    ) -> Dict[str, Any]:
        adaptive_state = await _update_runtime_adaptive_state()
        high_load = adaptive_state.get("mode") == "high_load"
        route = self.router.classify(prompt)
        spec = self.config.get_model(route.model_key)
        effective_model_key = route.model_key
        route_reason = route.reason
        capability_mode = ""
        if capability_trace is not None:
            with suppress(Exception):
                capability_mode = str(capability_trace.decision.mode)
            preferred_key = self._capability_model_key(capability_trace, effective_model_key)
            if preferred_key != effective_model_key:
                spec = self.config.get_model(preferred_key)
                effective_model_key = preferred_key
                route_reason = f"{route_reason}|capability:{capability_mode or preferred_key}"

        refresh_task = asyncio.create_task(self._refresh_user_context(session_id, prompt))
        use_semantic = self._should_use_semantic(prompt, high_load)
        sem_support_task = asyncio.create_task(self._semantic_support(prompt)) if use_semantic else None

        _avail = await self.client.list_models()
        if _avail and spec.name not in _avail:
            _fb = self.config.get_model(self.config.default_model)
            log_decision({"type": "model_fallback", "from": spec.name, "to": _fb.name, "reason": "model_absent"})
            spec = _fb
            effective_model_key = self.config.default_model

        minimal_context = self._should_minimize_context(effective_model_key, prompt, high_load)
        history_pairs: List[Dict] = []
        if minimal_context:
            _detach_background_task(refresh_task, "context_refresh_bg_document")
            history = ""
            prof_ctx = ""
            prefs_ctx = ""
        else:
            await refresh_task
            history_budget = self._history_budget_for_prompt(prompt, high_load)
            history = self.memory.get_history_text(session_id, max_tokens=history_budget)
            history_pairs = self.memory.get_context_window(session_id, max_tokens=history_budget)
            prof_ctx = self.profile.get_context_block()
            prefs_ctx = self.prefs_store.get_context_block(session_id)

        extra_parts: List[str] = []
        sem_support = await sem_support_task if sem_support_task is not None else {"context": "", "sources": []}
        sem_ctx = str((sem_support or {}).get("context", "") or "")
        semantic_sources = list((sem_support or {}).get("sources", []) or [])
        if sem_ctx:
            extra_parts.append(sem_ctx)
        cap_ctx = self._capability_prompt_extra(capability_trace)
        if cap_ctx:
            extra_parts.append(cap_ctx)
        extra_parts.append(
            "\n".join(
                [
                    "[DOCUMENT]",
                    f"Nom: {extracted.get('name', path.name)}",
                    f"Type: {extracted.get('suffix', path.suffix.lower()) or 'inconnu'}",
                    f"Extracteur: {extracted.get('extractor', '')}",
                    f"Taille: {extracted.get('size', 0)} octets",
                    "Extrait:",
                    str(extracted.get("text", "")),
                ]
            )
        )
        extra = "\n".join(part.strip() for part in extra_parts if str(part).strip())
        full = self.client.build_prompt(effective_model_key, spec.name, history, prof_ctx, prefs_ctx, prompt, extra)
        model_timeout = self._effective_timeout(effective_model_key, spec.timeout, prompt, high_load)
        gen_options = self._generation_options(effective_model_key, prompt, high_load)

        t0 = time.monotonic()
        try:
            if groq_cloud_client is not None and effective_model_key not in _GROQ_OLLAMA_ONLY:
                system_ctx = "\n\n".join(p for p in [_identity_prompt_block(), prof_ctx, prefs_ctx, extra] if p.strip())
                reply = await groq_cloud_client.generate(prompt, system=system_ctx,
                                                   history_pairs=history_pairs, timeout=30.0)
                spec = ModelSpec(name=f"groq/{GroqCloudClient.MODEL}", timeout=30)
                effective_model_key = "groq"
                route_reason = f"{route_reason}|groq"
            else:
                reply = await self.client.generate(spec.name, full, model_timeout, options=gen_options)
        except HTTPException:
            raise
        except httpx.TimeoutException:
            rescue = await self._timeout_rescue_reply(prompt, effective_model_key, high_load=high_load,
                                                      session_id=session_id, history_pairs=history_pairs,
                                                      prof_ctx=prof_ctx, prefs_ctx=prefs_ctx)
            if rescue is None:
                log_error("timeout", f"Document timeout {model_timeout}s", spec.name)
                raise HTTPException(504, f"Timeout ({model_timeout}s) — modele {spec.name}")
            reply = str(rescue["reply"])
            spec = rescue["model_spec"]
            effective_model_key = str(rescue["model_key"])
            route_reason = str(rescue["reason"])
        except httpx.ConnectError:
            log_error("connect", "Ollama non joignable")
            raise HTTPException(503, "Ollama non joignable")
        except Exception as e:
            log_error("document", f"{type(e).__name__}: {e}", spec.name)
            raise HTTPException(502, f"Ollama: {type(e).__name__}: {e}")

        reply = _sanitize_orion_reply(reply)
        duration_ms = int((time.monotonic() - t0) * 1000)
        verification = self._verify_capability_output(prompt, reply, capability_trace)
        await self.memory.add_exchange(
            session_id,
            f"[FILE:{path.name}] {prompt}",
            reply,
            spec.name,
            f"document:{path.suffix.lower()}",
            duration_ms,
        )
        if relational_memory is not None:
            _detach_background_task(
                asyncio.create_task(
                    _update_relational_memory_exchange(session_id, f"[FILE:{path.name}] {prompt}", reply)
                ),
                "relational_memory_ingest_document",
            )
        log_decision({
            "type": "document",
            "session_id": session_id,
            "path": str(path),
            "prompt": prompt[:120],
            "reply": reply[:120],
            "model_used": spec.name,
            "route_reason": route_reason,
            "duration_ms": duration_ms,
            "verification_status": (verification or {}).get("status", ""),
        })
        self._log_capability_result(
            session_id=session_id,
            prompt=prompt,
            trace=capability_trace,
            verification=verification,
            reply=reply,
            model_used=spec.name,
            route_reason=route_reason,
            duration_ms=duration_ms,
            outcome="document",
            streamed=False,
        )
        return {
            "session_id": session_id,
            "reply": reply,
            "model_used": spec.name,
            "model_key": effective_model_key,
            "route_reason": route_reason,
            "duration_ms": duration_ms,
            "capability_mode": capability_mode,
            "verification_status": (verification or {}).get("status", ""),
            "verification": verification or {},
            "sources": _merge_document_sources(
                [
                    {
                        "kind": "document",
                        "title": str(extracted.get("name", path.name)),
                        "path": str(path),
                        "score": 1.0,
                        "excerpt": str(extracted.get("preview", ""))[:400],
                        "chunk_index": 1,
                        "chunk_count": 1,
                    }
                ],
                semantic_sources,
            ),
            "document": {
                k: extracted.get(k)
                for k in ("path", "name", "suffix", "size", "extractor", "chars", "truncated", "preview")
            },
            "capability": capability_trace.to_dict() if capability_trace is not None else {},
        }

    async def capability_file(
        self,
        *,
        session_id: str,
        path: Path,
        prompt: str,
        mode_hint: str = "auto",
        allow_actions: bool = False,
        max_chars: int = ORION_DOC_EXTRACT_MAX_CHARS,
        max_retries: int = 3,
        max_duration_sec: int = AGENT_DEFAULT_MAX_DURATION_SEC,
        max_steps_total: int = AGENT_DEFAULT_MAX_STEPS_TOTAL,
        max_replans: int = AGENT_DEFAULT_MAX_REPLANS,
    ) -> Dict[str, Any]:
        extracted = await asyncio.to_thread(_extract_document_text, path, max_chars)
        trace = self._analyze_capabilities(
            session_id,
            prompt,
            allow_actions=allow_actions,
            mode_hint=mode_hint,
            explicit_modalities=["file"],
            context={
                "has_file": True,
                "source": "capability_file",
                "path": str(path),
                "file_name": path.name,
                "suffix": path.suffix.lower(),
            },
        )
        if trace is None:
            result = await self.process_document_reply(session_id, prompt, path, extracted)
            result["mode"] = "respond"
            return result

        mode = str(getattr(trace.decision, "mode", "respond") or "respond")
        response: Dict[str, Any] = {
            "session_id": session_id,
            "mode": mode,
            "capability": trace.to_dict(),
            "document": {
                k: extracted.get(k)
                for k in ("path", "name", "suffix", "size", "extractor", "chars", "truncated", "preview")
            },
        }

        if mode == "clarify":
            question = self.capability_cycle.clarification_question(trace) if self.capability_cycle is not None else "Quel résultat exact veux-tu obtenir ?"
            verification = self._verify_capability_output(prompt, question, trace)
            self._log_capability_result(
                session_id=session_id,
                prompt=prompt,
                trace=trace,
                verification=verification,
                reply=question,
                outcome="clarify",
            )
            response.update({"reply": question, "verification": verification or {}})
            return response

        if mode == "plan":
            if agent_loop is not None:
                try:
                    goal = f"{trace.understanding.distilled_goal or prompt}\nDocument: {path.name}\nType: {path.suffix.lower() or 'inconnu'}"
                    plan_steps = await agent_loop._plan(goal, "")
                    plan_text = "\n".join(str(step) for step in plan_steps)
                    verification = self._verify_capability_output(prompt, plan_text, trace)
                    self._log_capability_result(
                        session_id=session_id,
                        prompt=prompt,
                        trace=trace,
                        verification=verification,
                        reply=plan_text,
                        outcome="plan",
                    )
                    response.update({
                        "plan": plan_steps,
                        "tools_likely_used": _extract_tools_from_plan(plan_steps),
                        "verification": verification or {},
                    })
                    return response
                except Exception as e:
                    log_error("capability_file_plan", f"{type(e).__name__}: {e}")

        if mode == "act":
            if not allow_actions:
                response["message"] = "Actions non autorisées: relancer avec allow_actions=true."
                if agent_loop is not None:
                    with suppress(Exception):
                        goal = f"{trace.understanding.distilled_goal or prompt}\nDocument: {path.name}"
                        plan_steps = await agent_loop._plan(goal, "")
                        response["plan"] = plan_steps
                        response["tools_likely_used"] = _extract_tools_from_plan(plan_steps)
                return response

            if _AgentTaskCls is None or task_store is None or agent_loop is None:
                raise HTTPException(503, "Module agent non disponible")
            running = _running_agent_count()
            if running >= AGENT_MAX_RUNNING:
                raise HTTPException(429, f"Trop de tâches agent en cours ({running}/{AGENT_MAX_RUNNING})")
            task = _AgentTaskCls(
                goal=trace.understanding.distilled_goal or prompt,
                max_retries=max_retries,
                max_duration_sec=max_duration_sec,
                max_steps_total=max_steps_total,
                max_replans=max_replans,
                shared_context={
                    "source": "capability_file",
                    "capability": trace.to_dict(),
                    "document": {
                        "path": str(path),
                        "name": path.name,
                        "suffix": path.suffix.lower(),
                        "extractor": extracted.get("extractor", ""),
                        "preview": extracted.get("preview", ""),
                    },
                },
            )
            task_store.save(task)
            await agent_loop.start(task)
            self._log_capability_result(
                session_id=session_id,
                prompt=prompt,
                trace=trace,
                verification={"status": "ok", "checks": ["agent_task_created"], "issues": []},
                reply=task.id,
                outcome="act",
            )
            response.update({
                "task": task.to_dict(),
                "verification": {"status": "ok", "checks": ["agent_task_created"], "issues": []},
            })
            return response

        result = await self.process_document_reply(
            session_id,
            prompt,
            path,
            extracted,
            capability_trace=trace,
        )
        response.update(result)
        return response

    async def _refresh_user_context(self, session_id: str, prompt: str) -> None:
        tasks = [self.prefs_store.detect_and_update(session_id, prompt)]
        # Extraction profil uniquement si le prompt est assez long ET contient un trigger
        triggers = self.config.profile_triggers
        if len(prompt) >= 10 and (not triggers or any(t in prompt.lower() for t in triggers)):
            tasks.append(self.profile.extract_and_store(prompt))
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for r in results:
            if isinstance(r, Exception):
                log_error("context_refresh", f"{type(r).__name__}: {r}")
        # Mise à jour du profil cognitif (sujets récurrents, patterns d'usage)
        try:
            from agent.cognition import update_user_profile as _cog_update_profile
            await asyncio.to_thread(_cog_update_profile, prompt)
        except Exception:
            pass

    async def _semantic_extra_context(self, prompt: str) -> str:
        support = await self._semantic_support(prompt)
        return str(support.get("context", "") or "")

    async def _semantic_support(self, prompt: str) -> Dict[str, Any]:
        if semantic_memory is None or not semantic_memory.available:
            return {"context": "", "sources": []}
        try:
            support = await asyncio.wait_for(
                asyncio.to_thread(_semantic_combined_support, prompt, 2, 3),
                timeout=ORION_SEMANTIC_SEARCH_TIMEOUT_MS / 1000,
            )
            if not isinstance(support, dict):
                return {"context": "", "sources": []}
            context = str(support.get("context", "") or "")
            sources = support.get("sources", [])
            if not isinstance(sources, list):
                sources = []
            return {"context": context, "sources": sources}
        except asyncio.TimeoutError:
            log_error(
                "semantic_timeout",
                f"search_as_context timeout>{ORION_SEMANTIC_SEARCH_TIMEOUT_MS}ms",
            )
            return {"context": "", "sources": []}
        except Exception as e:
            log_error("semantic_search", f"{type(e).__name__}: {e}")
            return {"context": "", "sources": []}

    def _is_short_prompt(self, prompt: str) -> bool:
        return len(prompt.strip()) <= ORION_SHORT_PROMPT_CHARS

    def _should_use_semantic(self, prompt: str, high_load: bool) -> bool:
        if semantic_memory is None or not semantic_memory.available:
            return False
        prompt_len = len(prompt.strip())
        if ORION_DISABLE_SEMANTIC_UNDER_LOAD and high_load:
            return False
        if ORION_DISABLE_SEMANTIC_FOR_SHORT and prompt_len <= ORION_SHORT_PROMPT_CHARS:
            return False
        if ORION_SEMANTIC_MIN_PROMPT_CHARS > 0 and prompt_len < ORION_SEMANTIC_MIN_PROMPT_CHARS:
            return False
        return True

    def _history_budget_for_prompt(self, prompt: str, high_load: bool) -> int:
        if high_load:
            return ORION_CTX_MAX_TOKENS_HIGH_LOAD
        if self._is_short_prompt(prompt):
            return min(ORION_CTX_MAX_TOKENS, ORION_CTX_MAX_TOKENS_SHORT)
        return ORION_CTX_MAX_TOKENS

    def _should_minimize_context(self, model_key: str, prompt: str, high_load: bool) -> bool:
        if not ORION_MIN_CONTEXT_FOR_SHORT:
            return False
        if not self._is_short_prompt(prompt):
            return False
        if high_load:
            return True
        return model_key in {"lightweight", "fast"}

    def _generation_options(self, model_key: str, prompt: str, high_load: bool) -> Dict[str, Any]:
        prompt_len = len(prompt.strip())
        if prompt_len <= ORION_SHORT_PROMPT_CHARS:
            num_predict = ORION_NUM_PREDICT_SHORT
            if high_load:
                num_predict = min(num_predict, ORION_NUM_PREDICT_RESCUE)
        elif high_load:
            num_predict = ORION_NUM_PREDICT_HIGH_LOAD
        else:
            num_predict = ORION_NUM_PREDICT_DEFAULT
        if model_key in {"code", "reasoning"}:
            num_predict = max(num_predict, ORION_NUM_PREDICT_DEFAULT)
        options: Dict[str, Any] = {"num_predict": int(num_predict)}
        if model_key in {"lightweight", "fast"} or prompt_len <= ORION_SHORT_PROMPT_CHARS:
            options["temperature"] = 0.2
        return options

    def _effective_timeout(self, model_key: str, configured_timeout: int, prompt: str, high_load: bool) -> int:
        base = int(configured_timeout)
        if not high_load:
            return max(5, base)
        prompt_len = len(prompt.strip())
        if prompt_len <= ORION_SHORT_PROMPT_CHARS:
            cap = ORION_TIMEOUT_CAP_HIGH_LOAD_SHORT
        elif model_key in {"code", "reasoning"}:
            cap = ORION_TIMEOUT_CAP_HIGH_LOAD_CODE
        else:
            cap = ORION_TIMEOUT_CAP_HIGH_LOAD
        return max(5, min(base, int(cap)))

    # Regexes de signal compilées une fois au niveau classe
    _NEG_RE = re.compile(
        r"\b(non|nope|nan|pas ça|c'est pas|pas ce que|encore|toujours pas"
        r"|c'est quoi|comprends? pas|jai pas compris|t'as pas compris)\b",
        re.I
    )
    _POS_RE = re.compile(
        r"\b(parfait|exact|super|merci|genial|top|voila|c'est ca|nickel|ouais ok"
        r"|ok cool|bien vu|bonne reponse|t'as raison)\b",
        re.I
    )
    _PLUS_RE = re.compile(r"\b(plus de detail|explique (plus|mieux)|approfondi|developpe)\b", re.I)

    def _implicit_style_adapt(self, session_id: str, current_user_msg: str) -> None:
        """Détecte les signaux implicites sur les 3 derniers échanges et adapte le style."""
        history = self.memory.sessions.get(session_id, [])
        if len(history) < 2:
            return
        cur = current_user_msg.strip()
        cur_len = len(cur)
        last_orion = str(history[-1].get("assistant", "")).strip() if history else ""
        last_orion_len = len(last_orion)
        prefs = self.prefs_store.get(session_id)

        # Veut plus de détails
        if self._PLUS_RE.search(cur):
            if prefs.get("style") != "long":
                try:
                    loop = asyncio.get_running_loop()
                    loop.create_task(self.prefs_store.detect_and_update(session_id, "réponse détaillée"))
                except RuntimeError:
                    pass
            return

        # Signal négatif explicite ou réponse très courte après une longue réponse Orion
        neg_explicit = bool(self._NEG_RE.search(cur))
        neg_implicit = cur_len < 20 and last_orion_len > 350 and not cur.endswith("?")
        if neg_explicit or neg_implicit:
            if prefs.get("style") != "court":
                try:
                    loop = asyncio.get_running_loop()
                    loop.create_task(self.prefs_store.detect_and_update(session_id, "sois plus court"))
                except RuntimeError:
                    pass
            return

        # Signal positif après une réponse courte → le style court fonctionne, le garder
        if self._POS_RE.search(cur) and last_orion_len < 180 and prefs.get("style") == "court":
            return  # style confirmé, rien à changer

        # Engagement profond (longue réponse à une réponse courte) → l'utilisateur veut plus
        if cur_len > 120 and last_orion_len < 150 and prefs.get("style") == "court":
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(self.prefs_store.detect_and_update(session_id, "réponse détaillée"))
            except RuntimeError:
                pass

    async def _timeout_rescue_reply(
        self, prompt: str, original_model_key: str, high_load: bool = False,
        session_id: str = "", history_pairs: Optional[List[Dict]] = None,
        prof_ctx: str = "", prefs_ctx: str = ""
    ) -> Optional[Dict[str, Any]]:
        """Fallback après timeout: essaie GitHub Models en priorité, sinon modèle local léger."""
        if groq_cloud_client is not None:
            try:
                system_ctx = "\n\n".join(p for p in [_identity_prompt_block(), prof_ctx, prefs_ctx] if p.strip())
                reply = await groq_cloud_client.generate(prompt, system=system_ctx,
                                                   history_pairs=history_pairs or [], timeout=30.0)
                return {
                    "reply": reply,
                    "model_key": "groq",
                    "model_spec": ModelSpec(name=f"groq/{GroqCloudClient.MODEL}", timeout=30),
                    "reason": f"groq_rescue:{original_model_key}",
                }
            except Exception as e:
                log_error("groq_rescue", f"{type(e).__name__}: {e}")
        exclude = {original_model_key}
        rescue_key = _adaptive_route_key(exclude=exclude)
        if rescue_key not in self.config.models:
            rescue_key = original_model_key
        rescue_spec = self.config.get_model(rescue_key)
        # Prompt compact: réduit le coût token CPU quand le système est sous pression.
        compact_prompt = self.client.build_prompt(
            rescue_key, rescue_spec.name, "", "", "", prompt,
            "Réponds de façon directe, courte et concrète.",
        )
        timeout_sec = max(12, min(90, int(rescue_spec.timeout) + 15))
        if high_load:
            timeout_sec = min(timeout_sec, ORION_TIMEOUT_RESCUE_HIGH_LOAD)
        rescue_options = {"num_predict": int(ORION_NUM_PREDICT_RESCUE), "temperature": 0.2}
        try:
            reply = await self.client.generate(
                rescue_spec.name,
                compact_prompt,
                timeout=timeout_sec,
                options=rescue_options,
            )
            return {
                "reply": reply,
                "model_key": rescue_key,
                "model_spec": rescue_spec,
                "reason": f"timeout_rescue:{original_model_key}->{rescue_key}",
            }
        except Exception as e:
            log_error("timeout_rescue", f"{type(e).__name__}: {e}", rescue_spec.name)
            return None

    async def process(self, session_id: str, prompt: str) -> dict:
        if session_id not in _session_last_seen and len(_session_last_seen) >= _SESSION_LAST_SEEN_MAX:
            _session_last_seen.pop(next(iter(_session_last_seen)))
        _session_last_seen[session_id] = time.monotonic()
        if KILL_SWITCH.exists():
            raise HTTPException(503, "Kill switch actif")
        if _ollama_breaker.is_open:
            owner = _owner_display_name()
            assistant = _assistant_display_name()
            remaining = max(0, int(_OllamaCircuitBreaker.RESET_SEC - (
                time.monotonic() - (_ollama_breaker._opened_at or time.monotonic())
            )))
            reply = (
                f"Je suis temporairement indisponible — le moteur IA ne répond pas "
                f"(circuit ouvert, retry dans ~{remaining}s). "
                f"Vérifie que le tunnel Ollama est actif."
            )
            return {
                "reply": reply,
                "model": "circuit_breaker",
                "model_key": "none",
                "route_reason": "circuit_open",
                "duration_ms": 0,
                "session_id": session_id,
                "circuit_open": True,
            }

        adaptive_state = await _update_runtime_adaptive_state()
        high_load = adaptive_state.get("mode") == "high_load"
        capability_trace = self._analyze_capabilities(session_id, prompt, allow_actions=True)
        route = self.router.classify(prompt)
        spec  = self.config.get_model(route.model_key)
        effective_model_key = route.model_key
        route_reason = route.reason
        capability_mode = ""
        if capability_trace is not None:
            try:
                capability_mode = str(capability_trace.decision.mode)
            except Exception:
                capability_mode = ""
            preferred_key = self._capability_model_key(capability_trace, effective_model_key)
            if preferred_key != effective_model_key:
                spec = self.config.get_model(preferred_key)
                effective_model_key = preferred_key
                route_reason = f"{route_reason}|capability:{capability_mode or preferred_key}"

        # Délégation automatique à l'agent quand la demande est une action
        if (capability_mode == "act"
                and capability_trace is not None
                and getattr(capability_trace.decision, "can_act_via_agent", False)
                and _AgentTaskCls is not None and task_store is not None and agent_loop is not None):
            if _running_agent_count() < AGENT_MAX_RUNNING:
                t0_act = time.monotonic()
                goal = getattr(capability_trace.understanding, "distilled_goal", None) or prompt
                task = _AgentTaskCls(goal=goal, shared_context={"source": "chat_auto", "prompt": prompt[:500]})
                task_store.save(task)
                await agent_loop.start(task)
                # Attendre jusqu'à 20s pour les tâches courtes (résultat inline)
                for _ in range(40):
                    await asyncio.sleep(0.5)
                    loaded = task_store.load(task.id)
                    if loaded and loaded.status in {"done", "failed", "stopped"}:
                        task = loaded
                        break
                duration_ms = int((time.monotonic() - t0_act) * 1000)
                if task.status == "done":
                    results_text = "\n".join(str(r) for r in task.results if r)
                    reply = results_text or "Tâche terminée."
                elif task.status == "failed":
                    reply = f"Échec : {task.error or 'erreur inconnue'}"
                else:
                    reply = f"Tâche en cours dans l'onglet Agent (id: {task.id})"
                await self.memory.add_exchange(session_id, prompt, reply, "agent", "chat_auto_act", duration_ms)
                return {
                    "session_id": session_id,
                    "reply": reply,
                    "task_id": task.id,
                    "model_used": "agent",
                    "model_key": "agent",
                    "route_reason": "chat_auto_act",
                    "confidence": "high",
                    "duration_ms": duration_ms,
                    "capability_mode": "act",
                    "sources": [],
                    "verification_status": "ok",
                }

        # Précharge en parallèle pour réduire la latence du chemin /chat.
        refresh_task = asyncio.create_task(self._refresh_user_context(session_id, prompt))
        use_semantic = self._should_use_semantic(prompt, high_load)
        sem_support_task = asyncio.create_task(self._semantic_support(prompt)) if use_semantic else None

        # Fallback automatique si le modèle choisi est absent d'Ollama
        _avail = await self.client.list_models()
        if _avail and spec.name not in _avail:
            _fb = self.config.get_model(self.config.default_model)
            log_decision({"type": "model_fallback", "from": spec.name,
                          "to": _fb.name, "reason": "model_absent"})
            spec = _fb
            effective_model_key = self.config.default_model

        minimal_context = self._should_minimize_context(effective_model_key, prompt, high_load)
        history_pairs: List[Dict] = []
        if minimal_context:
            _detach_background_task(refresh_task, "context_refresh_bg")
            history = ""
            prof_ctx = ""
            prefs_ctx = ""
        else:
            await refresh_task
            history_budget = self._history_budget_for_prompt(prompt, high_load)
            history = self.memory.get_history_text(session_id, max_tokens=history_budget)
            history_pairs = self.memory.get_context_window(session_id, max_tokens=history_budget)
            prof_ctx = self.profile.get_context_block()
            prefs_ctx = self.prefs_store.get_context_block(session_id)
        extra_parts: List[str] = []
        if _detect_hesitation(prompt):
            extra_parts.append("L'utilisateur hésite. Propose exactement 2 options numérotées, sans introduction.")
        sem_support = await sem_support_task if sem_support_task is not None else {"context": "", "sources": []}
        sem_ctx = str((sem_support or {}).get("context", "") or "")
        semantic_sources = list((sem_support or {}).get("sources", []) or [])
        if sem_ctx:
            extra_parts.append(sem_ctx)
        cap_ctx = self._capability_prompt_extra(capability_trace)
        if cap_ctx:
            extra_parts.append(cap_ctx)
        extra = "\n".join(part.strip() for part in extra_parts if str(part).strip())
        full      = self.client.build_prompt(effective_model_key, spec.name,
                                             history, prof_ctx, prefs_ctx, prompt, extra)
        model_timeout = self._effective_timeout(effective_model_key, spec.timeout, prompt, high_load)
        gen_options = self._generation_options(effective_model_key, prompt, high_load)
        t0 = time.monotonic()

        # ── GitHub Models en primaire pour tout ce qui n'est pas fast/lightweight ─
        if groq_cloud_client is not None and effective_model_key not in _GROQ_OLLAMA_ONLY:
            try:
                system_ctx = "\n\n".join(p for p in [_identity_prompt_block(), prof_ctx, prefs_ctx, extra] if p.strip())
                reply = await groq_cloud_client.generate(prompt, system=system_ctx,
                                                   history_pairs=history_pairs,
                                                   timeout=30.0)
                spec = ModelSpec(name=f"groq/{GroqCloudClient.MODEL}", timeout=30)
                effective_model_key = "groq"
                route_reason = f"{route_reason}|groq"
                duration_ms = int((time.monotonic() - t0) * 1000)
                reply = _sanitize_orion_reply(reply)
                self._implicit_style_adapt(session_id, prompt)
                verification = self._verify_capability_output(prompt, reply, capability_trace)
                await self.memory.add_exchange(session_id, prompt, reply, spec.name, route_reason, duration_ms)
                if relational_memory is not None:
                    _detach_background_task(asyncio.create_task(
                        _update_relational_memory_exchange(session_id, prompt, reply)), "relational_groq")
                log_decision({"type": "chat", "session_id": session_id, "prompt": prompt[:120],
                              "reply": reply[:120], "model_used": spec.name,
                              "model_key": effective_model_key, "route_reason": route_reason,
                              "confidence": route.confidence, "duration_ms": duration_ms,
                              "capability_mode": capability_mode,
                              "sources_count": len(semantic_sources),
                              "verification_status": (verification or {}).get("status", "")})
                return {"session_id": session_id, "reply": reply, "model_used": spec.name,
                        "model_key": effective_model_key, "route_reason": route_reason,
                        "confidence": route.confidence, "duration_ms": duration_ms,
                        "capability_mode": capability_mode,
                        "sources": semantic_sources,
                        "verification_status": (verification or {}).get("status", "")}
            except Exception as e:
                log_error("groq_primary", f"{type(e).__name__}: {e}")
                # Fallback Ollama ci-dessous
        # ─────────────────────────────────────────────────────────────────────────

        try:
            reply = await self.client.generate(
                spec.name,
                full,
                model_timeout,
                options=gen_options,
            )
        except HTTPException:
            raise
        except httpx.TimeoutException:
            rescue = await self._timeout_rescue_reply(prompt, effective_model_key, high_load=high_load,
                                                      session_id=session_id, history_pairs=history_pairs,
                                                      prof_ctx=prof_ctx, prefs_ctx=prefs_ctx)
            if rescue is None:
                log_error("timeout", f"Timeout {model_timeout}s", spec.name)
                raise HTTPException(504, f"Timeout ({model_timeout}s) — modele {spec.name}")
            reply = str(rescue["reply"])
            spec = rescue["model_spec"]
            effective_model_key = str(rescue["model_key"])
            route_reason = str(rescue["reason"])
        except httpx.ConnectError:
            log_error("connect", "Ollama non joignable")
            _detach_background_task(
                asyncio.create_task(_metrics_record_model(spec.name, 0, error=True)),
                "metrics_record_err",
            )
            raise HTTPException(503, "Ollama non joignable")
        except Exception as e:
            log_error("ollama", f"{type(e).__name__}: {e}", spec.name)
            _detach_background_task(
                asyncio.create_task(_metrics_record_model(spec.name, 0, error=True)),
                "metrics_record_err",
            )
            raise HTTPException(502, f"Ollama: {type(e).__name__}: {e}")

        # Post-processing : sanitize + fallback si réponse dégradée + onboarding style
        reply = _sanitize_orion_reply(reply)
        fb_key = "conversational" if "conversational" in self.config.models else self.config.default_model
        if _is_degraded_reply(reply) and spec.name != self.config.get_model(fb_key).name:
            try:
                fb_spec = self.config.get_model(fb_key)
                fb_prompt = self.client.build_prompt(fb_key, fb_spec.name,
                                                     history, prof_ctx, prefs_ctx, prompt, "")
                fb_timeout = self._effective_timeout(fb_key, fb_spec.timeout, prompt, high_load)
                fb_options = self._generation_options(fb_key, prompt, high_load)
                fb_reply = await self.client.generate(
                    fb_spec.name,
                    fb_prompt,
                    fb_timeout,
                    options=fb_options,
                )
                fb_reply = _sanitize_orion_reply(fb_reply)
                if not _is_degraded_reply(fb_reply):
                    reply = fb_reply
                    spec = fb_spec
                    effective_model_key = fb_key
                    route_reason = f"{route_reason}|degraded_fallback"
            except Exception:
                pass

        duration_ms = int((time.monotonic() - t0) * 1000)
        _detach_background_task(
            asyncio.create_task(_metrics_record_model(spec.name, duration_ms)),
            "metrics_record",
        )
        self._implicit_style_adapt(session_id, prompt)
        verification = self._verify_capability_output(prompt, reply, capability_trace)
        await self.memory.add_exchange(session_id, prompt, reply,
                                       spec.name, route_reason, duration_ms)
        if relational_memory is not None:
            _detach_background_task(
                asyncio.create_task(
                    _update_relational_memory_exchange(session_id, prompt, reply)
                ),
                "relational_memory_ingest",
            )
        log_decision({
            "type": "chat",
            "session_id": session_id,
            "prompt": prompt[:120],
            "reply": reply[:120],
            "model_used": spec.name,
            "model_key": effective_model_key,
            "route_reason": route_reason,
            "confidence": route.confidence,
            "duration_ms": duration_ms,
            "capability_mode": capability_mode,
            "sources_count": len(semantic_sources),
            "verification_status": (verification or {}).get("status", ""),
        })
        self._log_capability_result(
            session_id=session_id,
            prompt=prompt,
            trace=capability_trace,
            verification=verification,
            reply=reply,
            model_used=spec.name,
            route_reason=route_reason,
            duration_ms=duration_ms,
            outcome="reply",
            streamed=False,
        )
        return {
            "session_id": session_id,
            "reply": reply,
            "model_used": spec.name,
            "model_key": effective_model_key,
            "route_reason": route_reason,
            "confidence": route.confidence,
            "duration_ms": duration_ms,
            "capability_mode": capability_mode,
            "sources": semantic_sources,
            "verification_status": (verification or {}).get("status", ""),
        }

    async def process_with_code_exec(self, session_id: str, prompt: str) -> dict:
        t0 = time.monotonic()

        # Récupère le contexte conversationnel pour la génération de code
        history_budget = self._history_budget_for_prompt(prompt, False)
        history_pairs = self.memory.get_context_window(session_id, max_tokens=history_budget)

        # Utilise GPT-4o-mini pour générer le code — meilleure qualité et classification automatique
        sys_block = (
            f"{_identity_prompt_block()}\n\n"
            "Si la demande est un calcul ou traitement de données, réponds UNIQUEMENT avec du code Python "
            "entre ```python et ```. Utilise print() pour afficher les résultats. Aucune explication. "
            "N'utilise JAMAIS webbrowser, subprocess, os.system, socket. "
            "Si la demande n'est PAS un calcul/traitement, réponds exactement: NO_CODE"
        )
        try:
            if groq_cloud_client is not None:
                raw_reply = await groq_cloud_client.generate(prompt, system=sys_block,
                                                        history_pairs=history_pairs, timeout=20.0)
            else:
                spec_local = config.get_model("code")
                raw_reply = await self.client.generate(
                    spec_local.name, f"{sys_block}\n\n{prompt}", spec_local.timeout,
                    options={"num_predict": 400, "temperature": 0.1},
                )
        except Exception:
            raw_reply = ""

        if not raw_reply or raw_reply.strip().startswith("NO_CODE"):
            return await self.process(session_id, prompt)

        blocks = _CODE_BLOCK_RE.findall(raw_reply)
        if not blocks:
            return await self.process(session_id, prompt)

        code = blocks[-1].strip()
        spec = config.get_model("code")

        _UNSAFE = ("webbrowser", "os.system", "os.popen", "subprocess", "socket.connect",
                   "urllib.request.urlopen", "requests.get", "httpx.")
        if any(kw in code for kw in _UNSAFE):
            return await self.process(session_id, prompt)
        try:
            from agent.tools import _tool_run_code
            exec_raw = await _tool_run_code({"code": code, "timeout": 30})
        except Exception as e:
            exec_raw = json.dumps({"rc": -1, "stdout": "", "stderr": str(e)})

        try:
            data = json.loads(exec_raw)
            stdout = (data.get("stdout") or "").strip()
            stderr = (data.get("stderr") or "").strip()
            rc = data.get("rc", -1)
            output = stdout or (f"[stderr] {stderr}" if stderr else f"[rc={rc}]")
        except Exception:
            output = str(exec_raw)[:500]

        reply = f"```python\n{code}\n```\n\n**Résultat :**\n```\n{output}\n```"
        try:
            await self.memory.add_exchange(session_id, prompt, reply, model_used=spec.name)
        except Exception:
            pass
        return {
            "session_id": session_id,
            "reply": reply,
            "model_used": spec.name,
            "model_key": "code",
            "route_reason": "code_exec",
            "confidence": "high",
            "duration_ms": int((time.monotonic() - t0) * 1000),
            "capability_mode": "exec",
            "verification_status": "ok",
            "code_executed": True,
            "code_output": output,
        }

    async def process_stream(self, session_id: str, prompt: str) -> AsyncGenerator[str, None]:
        if KILL_SWITCH.exists():
            yield json.dumps({"type": "error", "message": "Kill switch actif"})
            return

        adaptive_state = await _update_runtime_adaptive_state()
        high_load = adaptive_state.get("mode") == "high_load"
        capability_trace = self._analyze_capabilities(session_id, prompt, allow_actions=True)
        route = self.router.classify(prompt)
        spec  = self.config.get_model(route.model_key)
        effective_model_key = route.model_key
        route_reason = route.reason
        capability_mode = ""
        if capability_trace is not None:
            try:
                capability_mode = str(capability_trace.decision.mode)
            except Exception:
                capability_mode = ""
            preferred_key = self._capability_model_key(capability_trace, effective_model_key)
            if preferred_key != effective_model_key:
                spec = self.config.get_model(preferred_key)
                effective_model_key = preferred_key
                route_reason = f"{route_reason}|capability:{capability_mode or preferred_key}"

        # Délégation automatique à l'agent quand la demande est une action
        if (capability_mode == "act"
                and capability_trace is not None
                and getattr(capability_trace.decision, "can_act_via_agent", False)
                and _AgentTaskCls is not None and task_store is not None and agent_loop is not None):
            if _running_agent_count() < AGENT_MAX_RUNNING:
                t0_act = time.monotonic()
                goal = getattr(capability_trace.understanding, "distilled_goal", None) or prompt
                task = _AgentTaskCls(goal=goal, shared_context={"source": "chat_stream_auto", "prompt": prompt[:500]})
                task_store.save(task)
                await agent_loop.start(task)
                yield json.dumps({"type": "route", "model": "agent", "model_key": "agent",
                                  "reason": "chat_auto_act", "confidence": "high"})
                yield json.dumps({"type": "token", "content": "⏳ Exécution en cours..."})
                # Attendre jusqu'à 20s pour un résultat inline
                for _ in range(40):
                    await asyncio.sleep(0.5)
                    loaded = task_store.load(task.id)
                    if loaded and loaded.status in {"done", "failed", "stopped"}:
                        task = loaded
                        break
                duration_ms = int((time.monotonic() - t0_act) * 1000)
                if task.status == "done":
                    results_text = "\n".join(str(r) for r in task.results if r)
                    reply = results_text or "Tâche terminée."
                elif task.status == "failed":
                    reply = f"Échec : {task.error or 'erreur inconnue'}"
                else:
                    reply = f"Tâche en cours dans l'onglet Agent (id: {task.id})"
                await self.memory.add_exchange(session_id, prompt, reply, "agent", "chat_auto_act", duration_ms)
                yield json.dumps({"type": "token", "content": "\n" + reply})
                yield json.dumps({"type": "done", "duration_ms": duration_ms, "model_used": "agent",
                                  "model_key": "agent", "route_reason": "chat_auto_act",
                                  "confidence": "high", "capability_mode": "act",
                                  "task_id": task.id, "sources": [], "verification_status": "ok"})
                return

        refresh_task = asyncio.create_task(self._refresh_user_context(session_id, prompt))
        use_semantic = self._should_use_semantic(prompt, high_load)
        sem_support_task = asyncio.create_task(self._semantic_support(prompt)) if use_semantic else None

        # Fallback automatique si modèle absent
        _avail = await self.client.list_models()
        if _avail and spec.name not in _avail:
            _fb = self.config.get_model(self.config.default_model)
            log_decision({"type": "model_fallback", "from": spec.name,
                          "to": _fb.name, "reason": "model_absent"})
            spec = _fb
            effective_model_key = self.config.default_model

        minimal_context = self._should_minimize_context(effective_model_key, prompt, high_load)
        history_pairs: List[Dict] = []
        if minimal_context:
            _detach_background_task(refresh_task, "context_refresh_bg_stream")
            history = ""
            prof_ctx = ""
            prefs_ctx = ""
        else:
            await refresh_task
            history_budget = self._history_budget_for_prompt(prompt, high_load)
            history = self.memory.get_history_text(session_id, max_tokens=history_budget)
            history_pairs = self.memory.get_context_window(session_id, max_tokens=history_budget)
            prof_ctx = self.profile.get_context_block()
            prefs_ctx = self.prefs_store.get_context_block(session_id)
        extra_parts: List[str] = []
        if _detect_hesitation(prompt):
            extra_parts.append("L'utilisateur hésite. Propose exactement 2 options numérotées, sans introduction.")
        sem_support = await sem_support_task if sem_support_task is not None else {"context": "", "sources": []}
        sem_ctx = str((sem_support or {}).get("context", "") or "")
        semantic_sources = list((sem_support or {}).get("sources", []) or [])
        if sem_ctx:
            extra_parts.append(sem_ctx)
        cap_ctx = self._capability_prompt_extra(capability_trace)
        if cap_ctx:
            extra_parts.append(cap_ctx)
        extra = "\n".join(part.strip() for part in extra_parts if str(part).strip())
        full      = self.client.build_prompt(effective_model_key, spec.name,
                                             history, prof_ctx, prefs_ctx, prompt, extra)
        model_timeout = self._effective_timeout(effective_model_key, spec.timeout, prompt, high_load)
        gen_options = self._generation_options(effective_model_key, prompt, high_load)
        ollama_spec = spec
        ollama_model_key = effective_model_key
        ollama_route_reason = route_reason

        # Déléguer vers GitHub Models si disponible, route non-triviale, et circuit fermé
        gh_client = (
            groq_cloud_client
            if (effective_model_key not in _GROQ_OLLAMA_ONLY and not _groq_cloud_breaker.is_open)
            else None
        )
        use_github = gh_client is not None
        github_system_ctx = ""
        if use_github:
            github_system_ctx = "\n\n".join(p for p in [_identity_prompt_block(), prof_ctx, prefs_ctx, extra] if p.strip())
            spec = ModelSpec(name=f"groq/{GroqCloudClient.MODEL}", timeout=30)
            effective_model_key = "groq"
            route_reason = f"{route_reason}|groq"

        yield json.dumps({"type": "route", "model": spec.name,
                          "model_key": effective_model_key,
                          "reason": route_reason,
                          "confidence": route.confidence})
        if capability_mode:
            yield json.dumps({"type": "capability", "mode": capability_mode})

        t0 = time.monotonic()
        full_reply_parts: List[str] = []
        try:
            if use_github:
                assert gh_client is not None
                try:
                    async for token in gh_client.generate_stream(
                        prompt,
                        system=github_system_ctx,
                        history_pairs=history_pairs,
                        timeout=30.0,
                    ):
                        full_reply_parts.append(token)
                        yield json.dumps({"type": "token", "content": token})
                    _groq_cloud_breaker.record_success()
                except Exception as e:
                    # GitHub Models est un accélérateur opportuniste: en cas d'échec, replie sur Ollama.
                    _groq_cloud_breaker.record_failure()
                    log_error("groq_stream_primary", f"{type(e).__name__}: {e}", spec.name)
                    spec = ollama_spec
                    effective_model_key = ollama_model_key
                    route_reason = f"{ollama_route_reason}|groq_stream_fallback"
                    yield json.dumps(
                        {
                            "type": "route",
                            "model": spec.name,
                            "model_key": effective_model_key,
                            "reason": route_reason,
                            "confidence": route.confidence,
                        }
                    )
                    async for token in self.client.generate_stream(
                        spec.name,
                        full,
                        model_timeout,
                        options=gen_options,
                    ):
                        full_reply_parts.append(token)
                        yield json.dumps({"type": "token", "content": token})
            else:
                async for token in self.client.generate_stream(
                    spec.name,
                    full,
                    model_timeout,
                    options=gen_options,
                ):
                    full_reply_parts.append(token)
                    yield json.dumps({"type": "token", "content": token})
        except httpx.TimeoutException:
            rescue = await self._timeout_rescue_reply(prompt, effective_model_key, high_load=high_load,
                                                      session_id=session_id, history_pairs=history_pairs,
                                                      prof_ctx=prof_ctx, prefs_ctx=prefs_ctx)
            if rescue is None:
                log_error("timeout", f"Stream timeout {model_timeout}s", spec.name)
                yield json.dumps({"type": "error", "message": f"Timeout ({model_timeout}s)"})
                return
            full_reply_parts = [str(rescue["reply"])]
            spec = rescue["model_spec"]
            effective_model_key = str(rescue["model_key"])
            route_reason = str(rescue["reason"])
            yield json.dumps({"type": "token", "content": full_reply_parts[0]})
        except httpx.ConnectError:
            log_error("connect", "Ollama non joignable", spec.name)
            yield json.dumps({"type": "error", "message": "Ollama non joignable"})
            return
        except Exception as e:
            log_error("stream", f"{type(e).__name__}: {e}", spec.name)
            yield json.dumps({"type": "error", "message": str(e)})
            return

        full_reply = "".join(full_reply_parts)
        full_reply = _sanitize_orion_reply(full_reply)
        duration_ms = int((time.monotonic() - t0) * 1000)
        verification = self._verify_capability_output(prompt, full_reply, capability_trace)
        await self.memory.add_exchange(session_id, prompt, full_reply,
                                       spec.name, route_reason, duration_ms)
        if relational_memory is not None:
            _detach_background_task(
                asyncio.create_task(
                    _update_relational_memory_exchange(session_id, prompt, full_reply)
                ),
                "relational_memory_ingest_stream",
            )
        log_decision({
            "type": "chat_stream",
            "session_id": session_id,
            "prompt": prompt[:120],
            "reply": full_reply[:120],
            "model_used": spec.name,
            "model_key": effective_model_key,
            "route_reason": route_reason,
            "sources_count": len(semantic_sources),
            "duration_ms": duration_ms,
        })
        self._log_capability_result(
            session_id=session_id,
            prompt=prompt,
            trace=capability_trace,
            verification=verification,
            reply=full_reply,
            model_used=spec.name,
            route_reason=route_reason,
            duration_ms=duration_ms,
            outcome="reply",
            streamed=True,
        )
        yield json.dumps({"type": "done", "duration_ms": duration_ms,
                          "model_used": spec.name,
                          "model_key": effective_model_key,
                          "route_reason": route_reason,
                          "confidence": route.confidence,
                          "capability_mode": capability_mode,
                          "sources": semantic_sources,
                          "verification_status": (verification or {}).get("status", "")})

    async def capability_run(
        self,
        *,
        session_id: str,
        prompt: str,
        mode_hint: str = "auto",
        allow_actions: bool = False,
        image_base64: Optional[str] = None,
        max_retries: int = 3,
        max_duration_sec: int = AGENT_DEFAULT_MAX_DURATION_SEC,
        max_steps_total: int = AGENT_DEFAULT_MAX_STEPS_TOTAL,
        max_replans: int = AGENT_DEFAULT_MAX_REPLANS,
    ) -> Dict[str, Any]:
        trace = self._analyze_capabilities(
            session_id,
            prompt,
            allow_actions=allow_actions,
            mode_hint=mode_hint,
            explicit_modalities=["image"] if image_base64 else None,
            context={"has_image": bool(image_base64), "source": "capability_run"} if image_base64 else None,
        )
        if trace is None:
            result = await (
                self.process_vision(session_id, prompt, image_base64, source="capability_run")
                if image_base64 else
                self.process(session_id, prompt)
            )
            result["mode"] = "respond"
            return result

        mode = str(getattr(trace.decision, "mode", "respond") or "respond")
        response: Dict[str, Any] = {
            "session_id": session_id,
            "mode": mode,
            "capability": trace.to_dict(),
        }

        if mode == "clarify":
            question = self.capability_cycle.clarification_question(trace) if self.capability_cycle is not None else "Quel résultat exact veux-tu obtenir ?"
            verification = self._verify_capability_output(prompt, question, trace)
            self._log_capability_result(
                session_id=session_id,
                prompt=prompt,
                trace=trace,
                verification=verification,
                reply=question,
                outcome="clarify",
            )
            response.update({
                "reply": question,
                "verification": verification or {},
            })
            return response

        if mode == "plan":
            if agent_loop is not None:
                try:
                    plan_steps = await agent_loop._plan(trace.understanding.distilled_goal or prompt, "")
                    plan_text = "\n".join(str(step) for step in plan_steps)
                    verification = self._verify_capability_output(prompt, plan_text, trace)
                    self._log_capability_result(
                        session_id=session_id,
                        prompt=prompt,
                        trace=trace,
                        verification=verification,
                        reply=plan_text,
                        outcome="plan",
                    )
                    response.update({
                        "plan": plan_steps,
                        "tools_likely_used": _extract_tools_from_plan(plan_steps),
                        "verification": verification or {},
                    })
                    return response
                except Exception as e:
                    log_error("capability_plan", f"{type(e).__name__}: {e}")
            result = await self.process(session_id, prompt)
            response.update(result)
            return response

        if mode == "act":
            if not allow_actions:
                response["message"] = "Actions non autorisées: relancer avec allow_actions=true."
                if agent_loop is not None:
                    try:
                        plan_steps = await agent_loop._plan(trace.understanding.distilled_goal or prompt, "")
                        response["plan"] = plan_steps
                        response["tools_likely_used"] = _extract_tools_from_plan(plan_steps)
                    except Exception as e:
                        log_error("capability_plan_preview", f"{type(e).__name__}: {e}")
                return response

            if _AgentTaskCls is None or task_store is None or agent_loop is None:
                raise HTTPException(503, "Module agent non disponible")

            running = _running_agent_count()
            if running >= AGENT_MAX_RUNNING:
                raise HTTPException(429, f"Trop de tâches agent en cours ({running}/{AGENT_MAX_RUNNING})")

            task = _AgentTaskCls(
                goal=trace.understanding.distilled_goal or prompt,
                max_retries=max_retries,
                max_duration_sec=max_duration_sec,
                max_steps_total=max_steps_total,
                max_replans=max_replans,
                shared_context={
                    "source": "capability_run",
                    "capability": trace.to_dict(),
                    "prompt": prompt[:500],
                    "has_image": bool(image_base64),
                },
            )
            task_store.save(task)
            await agent_loop.start(task)
            self._log_capability_result(
                session_id=session_id,
                prompt=prompt,
                trace=trace,
                verification={"status": "ok", "checks": ["agent_task_created"], "issues": []},
                reply=task.id,
                outcome="act",
            )
            response.update({
                "task": task.to_dict(),
                "verification": {"status": "ok", "checks": ["agent_task_created"], "issues": []},
            })
            return response

        result = await (
            self.process_vision(session_id, prompt, image_base64, source="capability_run")
            if image_base64 else
            self.process(session_id, prompt)
        )
        response.update(result)
        return response

# ─── Helpers ──────────────────────────────────────────────────────────────────

def now_iso():
    return datetime.now(timezone.utc).isoformat()

def _log_to_file(path: Path, line: str) -> None:
    """Écriture synchrone d'une ligne de log — appelée directement (sync) ou via to_thread (async)."""
    try:
        with path.open("a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass


def _log_async_or_sync(path: Path, line: str) -> None:
    """Lance l'écriture en arrière-plan si une boucle asyncio tourne, sinon écrit en sync.
    Évite de bloquer le event loop sur le chemin critique /chat."""
    try:
        loop = asyncio.get_running_loop()
        # Contexte async : fire-and-forget via to_thread
        loop.create_task(asyncio.to_thread(_log_to_file, path, line))
    except RuntimeError:
        # Contexte sync (boot, tests) : écriture directe
        _log_to_file(path, line)


def log_decision(d: dict):
    line = json.dumps({"timestamp": now_iso(), **d}, ensure_ascii=False) + "\n"
    _log_async_or_sync(JOURNAL, line)

def log_capability_cycle(d: dict):
    line = json.dumps({"timestamp": now_iso(), **d}, ensure_ascii=False) + "\n"
    _log_async_or_sync(CAPABILITY_TRACE_LOG, line)

def log_error(kind: str, detail: str, model: str = ""):
    line = json.dumps({
        "timestamp": now_iso(), "kind": kind,
        "model": model, "detail": detail
    }, ensure_ascii=False) + "\n"
    _log_async_or_sync(ERROR_LOG, line)
    # Miroir runtime (best effort) pour l'observabilité
    try:
        _RUNTIME_METRICS["last_error"] = f"{kind}:{detail[:200]}"
        _RUNTIME_METRICS["last_error_ts"] = now_iso()
    except Exception:
        pass

def _detach_background_task(task: "asyncio.Task[Any]", label: str) -> None:
    """Exécute une tâche en arrière-plan sans bloquer la réponse, avec journalisation d'erreur."""
    def _on_done(t: "asyncio.Task[Any]") -> None:
        try:
            exc = t.exception()
        except asyncio.CancelledError:
            return
        except Exception as e:
            log_error("bg_task_callback", f"{label}:{type(e).__name__}:{e}")
            return
        if exc is not None:
            log_error("bg_task", f"{label}:{type(exc).__name__}:{exc}")
    task.add_done_callback(_on_done)

def log_security(event: str, request: Request, detail: str = "", status: str = "blocked"):
    """Journal de sécurité structuré (auth/rate-limit/refus)."""
    try:
        ip = request.client.host if request.client else ""
        with SECURITY_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps({
                "timestamp": now_iso(),
                "event": event,
                "status": status,
                "client_ip": ip,
                "method": request.method,
                "path": request.url.path,
                "detail": detail,
            }, ensure_ascii=False) + "\n")
    except Exception:
        pass

_JSONL_SCAN_LOCK = asyncio.Lock()
_JSONL_SCAN_CACHE: Dict[str, Dict[str, Any]] = {}
_MEMORY_SESSIONS_LOCK = asyncio.Lock()
_MEMORY_SESSIONS_CACHE: Dict[str, Any] = {
    "sig": None,
    "on_disk": {},
    "top": [],
}

async def _jsonl_tail_cached(path: Path, limit: int, cap: int, include_total: bool = False) -> Dict[str, Any]:
    """Lit une JSONL en O(n) seulement quand le fichier change, sinon retourne le cache."""
    try:
        st = path.stat()
        sig = (int(st.st_mtime_ns), int(st.st_size))
    except Exception:
        sig = None
    key = str(path)
    async with _JSONL_SCAN_LOCK:
        cached = _JSONL_SCAN_CACHE.get(key)
        if sig is None:
            _JSONL_SCAN_CACHE.pop(key, None)
            return {"items": [], "total": 0}
        if cached and cached.get("sig") == sig and int(cached.get("cap", 0)) >= limit:
            items = list(cached.get("tail", []))[-limit:]
            total = int(cached.get("total", 0))
            return {"items": items, "total": total if include_total else len(items)}

    cap = max(limit, cap)
    tail: deque = deque(maxlen=cap)
    total = 0
    try:
        with path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                total += 1
                tail.append(row)
    except Exception:
        return {"items": [], "total": 0}

    payload = {
        "sig": sig,
        "cap": cap,
        "tail": list(tail),
        "total": total,
    }
    async with _JSONL_SCAN_LOCK:
        _JSONL_SCAN_CACHE[key] = payload
    items = payload["tail"][-limit:]
    return {"items": items, "total": total if include_total else len(items)}

async def _memory_sessions_disk_counts() -> Dict[str, Any]:
    """Compte les sessions sur disque avec cache mtime/size pour éviter un rescannage à chaque refresh UI."""
    try:
        st = MEMORY_FILE.stat()
        sig = (int(st.st_mtime_ns), int(st.st_size))
    except Exception:
        sig = None
    async with _MEMORY_SESSIONS_LOCK:
        if sig is None:
            _MEMORY_SESSIONS_CACHE["sig"] = None
            _MEMORY_SESSIONS_CACHE["on_disk"] = {}
            _MEMORY_SESSIONS_CACHE["top"] = []
            return {"on_disk": {}, "top": []}
        if _MEMORY_SESSIONS_CACHE.get("sig") == sig:
            return {
                "on_disk": dict(_MEMORY_SESSIONS_CACHE.get("on_disk", {})),
                "top": list(_MEMORY_SESSIONS_CACHE.get("top", [])),
            }

    on_disk: Dict[str, int] = {}
    try:
        with MEMORY_FILE.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                sid = r.get("session_id")
                if sid:
                    on_disk[sid] = on_disk.get(sid, 0) + 1
    except Exception:
        on_disk = {}
    top = sorted(on_disk.items(), key=lambda x: -x[1])[:20]

    async with _MEMORY_SESSIONS_LOCK:
        _MEMORY_SESSIONS_CACHE["sig"] = sig
        _MEMORY_SESSIONS_CACHE["on_disk"] = on_disk
        _MEMORY_SESSIONS_CACHE["top"] = top
    return {"on_disk": on_disk, "top": top}

def load_rdo() -> dict:
    if not RDO_FILE.exists():
        return {}
    try:
        return json.loads(RDO_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}

# ─── Scheduler ───────────────────────────────────────────────────────────────

class OrionScheduler:
    """Planificateur de tâches asyncio — léger, persistance JSON, sans dépendance externe."""

    def __init__(self, state_path: Path):
        self._tasks: List[dict] = []  # {name, interval_sec, func, last_run, enabled}
        self._state_path = state_path
        self._running = False
        self._load_state()

    def _load_state(self):
        if not self._state_path.exists():
            return
        try:
            saved = json.loads(self._state_path.read_text(encoding="utf-8"))
            self._last_runs: Dict[str, float] = saved.get("last_runs", {})
        except Exception:
            self._last_runs: Dict[str, float] = {}

    def _save_state(self):
        try:
            tmp = self._state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"last_runs": self._last_runs}, ensure_ascii=False),
                           encoding="utf-8")
            tmp.replace(self._state_path)
        except Exception as e:
            log_error("scheduler_save_state", f"{type(e).__name__}: {e}")

    def add(self, name: str, interval_sec: int, func, enabled: bool = True):
        self._tasks.append({
            "name": name, "interval_sec": interval_sec,
            "func": func, "enabled": enabled,
        })
        if not hasattr(self, "_last_runs"):
            self._last_runs = {}

    async def _run_loop(self):
        self._running = True
        while self._running:
            now = time.monotonic()
            for t in self._tasks:
                if not t["enabled"]:
                    continue
                last = self._last_runs.get(t["name"], 0.0)
                if now - last >= t["interval_sec"]:
                    self._last_runs[t["name"]] = now
                    try:
                        await t["func"]()
                    except Exception as e:
                        log_error("scheduler", f"{t['name']}: {e}")
            self._save_state()
            # Calcule le délai jusqu'à la prochaine tâche due (au lieu d'un sleep fixe 60s)
            now2 = time.monotonic()
            next_wake = 60.0
            for t in self._tasks:
                if not t["enabled"]:
                    continue
                last = self._last_runs.get(t["name"], 0.0)
                remaining = t["interval_sec"] - (now2 - last)
                if remaining < next_wake:
                    next_wake = remaining
            await asyncio.sleep(max(1.0, next_wake))

    def stop(self):
        self._running = False

    def status(self) -> List[dict]:
        now = time.monotonic()
        return [
            {
                "name": t["name"],
                "interval_sec": t["interval_sec"],
                "enabled": t["enabled"],
                "last_run_ago_sec": int(now - self._last_runs.get(t["name"], 0)),
                "next_in_sec": max(0, t["interval_sec"] -
                                   int(now - self._last_runs.get(t["name"], 0))),
            }
            for t in self._tasks
        ]

# ─── App & Singletons ─────────────────────────────────────────────────────────

async def _recover_agent_tasks_on_boot():
    if task_store is None or agent_loop is None:
        return
    recovered = 0
    interrupted = 0
    for p in sorted(TASKS_DIR.glob("*.json")):
        task = task_store.load(p.stem)
        if task is None:
            continue
        if task.status == "running":
            if ORION_AGENT_RESUME_ON_BOOT:
                await agent_loop.start(task)
                recovered += 1
            else:
                task.status = "failed"
                task.error = "Interrupted by restart (resume disabled)"
                task_store.save(task)
                interrupted += 1
    if recovered or interrupted:
        log_decision(
            {
                "type": "agent_recovery",
                "recovered": recovered,
                "interrupted_marked_failed": interrupted,
                "resume_on_boot": ORION_AGENT_RESUME_ON_BOOT,
            }
        )

@asynccontextmanager
async def lifespan(_: FastAPI):
    scheduler.add("rotate_journal",   3_600, _task_rotate_journal)
    scheduler.add("memory_stats",     1_800, _task_memory_stats)
    scheduler.add("integrity_check", 21_600, _task_integrity_check)  # toutes les 6h
    scheduler.add("supervision_watchdog", 300, _task_supervision_watchdog)
    scheduler.add("session_summary", 1_800, _task_session_summary)  # toutes les 30min
    scheduler.add("self_doctor",       600, _task_self_doctor)      # toutes les 10min
    scheduler.add("prune_rate_limits", 300, _task_prune_rate_limits)  # toutes les 5min
    scheduler.add("prune_sessions",   3_600, _task_prune_old_sessions)  # toutes les 1h
    scheduler.add("watch_checker",      60, _task_watch_checker)      # toutes les 60s
    scheduler.add("depends_on_checker", 30, _task_depends_on_checker) # toutes les 30s
    runner = asyncio.create_task(scheduler._run_loop())
    await identity_store.ensure()
    await autonomy_backlog.ensure()
    if relational_memory is not None:
        await relational_memory.ensure()
    await _recover_agent_tasks_on_boot()
    # Vérifier les capacités en arrière-plan au démarrage
    asyncio.create_task(_check_capabilities())
    # Préchauffer qwen2.5:14b pour éviter le cold-start sur la première tâche agent
    asyncio.create_task(_warmup_agent_model())
    prewarm_task = None
    if SEMANTIC_PREWARM:
        prewarm_task = asyncio.create_task(_task_semantic_prewarm())
    autonomy_stop_ev = asyncio.Event()
    autonomy_task = asyncio.create_task(_autonomy_worker_loop(autonomy_stop_ev))
    try:
        yield
    finally:
        autonomy_stop_ev.set()
        scheduler.stop()
        runner.cancel()
        if not autonomy_task.done():
            autonomy_task.cancel()
            with suppress(asyncio.CancelledError):
                await autonomy_task
        if prewarm_task is not None and not prewarm_task.done():
            prewarm_task.cancel()
            with suppress(asyncio.CancelledError):
                await prewarm_task
        with suppress(asyncio.CancelledError):
            await runner
        with suppress(Exception):
            await client.aclose()

app = FastAPI(title="Orion v3.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=ORION_ALLOWED_ORIGINS,
    allow_origin_regex=ORION_ALLOWED_ORIGIN_REGEX,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)

# ─── Runtime metrics ───────────────────────────────────────────────────────────

_BOOT_TS = time.monotonic()
_METRICS_LOCK = asyncio.Lock()
_RUNTIME_METRICS: Dict[str, Any] = {
    "requests_total": 0,
    "requests_in_flight": 0,
    "errors_total": 0,
    "by_path": {},
    "last_error": "",
    "last_error_ts": "",
    "by_model": {},   # {model_name: {requests, errors, total_ms, max_ms}}
}


async def _metrics_record_model(model: str, duration_ms: int, error: bool = False):
    async with _METRICS_LOCK:
        m = _RUNTIME_METRICS["by_model"].setdefault(
            model, {"requests": 0, "errors": 0, "total_ms": 0, "max_ms": 0}
        )
        m["requests"] += 1
        if error:
            m["errors"] += 1
        else:
            m["total_ms"] += duration_ms
            if duration_ms > m["max_ms"]:
                m["max_ms"] = duration_ms
_HEALTH_CACHE_LOCK = asyncio.Lock()
_HEALTH_CACHE: Dict[str, Any] = {
    "ts": 0.0,
    "session_id": "",
    "adaptive_mode": "",
    "payload": None,
}
_ADAPTIVE_LOCK = asyncio.Lock()
_RUNTIME_ADAPTIVE: Dict[str, Any] = {
    "mode": "nominal",
    "reason": "init",
    "route_key": "",
    "since_ts": now_iso(),
    "cooldown_until_mono": 0.0,
    "last_eval_mono": 0.0,
    "load_ratio": 0.0,
    "swap_ratio": 0.0,
    "mem_available_ratio": 1.0,
    "chat_avg_ms": 0,
    "chat_samples": 0,
    "requests_in_flight": 0,
}


@dataclass(frozen=True)
class SensorDef:
    sensor_id: str
    component: str
    kind: str   # state | gauge | counter
    description: str
    unit: str = ""
    warn_above: Optional[float] = None
    crit_above: Optional[float] = None
    warn_below: Optional[float] = None
    crit_below: Optional[float] = None


_SENSOR_DEFS: List[SensorDef] = [
    # runtime (5)
    SensorDef("http_requests_total", "runtime", "counter", "Nombre total de requêtes HTTP"),
    SensorDef("http_errors_total", "runtime", "counter", "Nombre total d'erreurs HTTP 5xx"),
    SensorDef("http_error_rate", "runtime", "gauge", "Taux d'erreur HTTP", unit="ratio", warn_above=0.02, crit_above=0.10),
    SensorDef(
        "http_requests_in_flight",
        "runtime",
        "gauge",
        "Requêtes HTTP en vol",
        warn_above=float(ORION_CHAT_MAX_IN_FLIGHT),
        crit_above=float(max(ORION_CHAT_MAX_IN_FLIGHT + 1, ORION_CHAT_MAX_IN_FLIGHT * 2)),
    ),
    SensorDef(
        "chat_avg_latency_ms",
        "runtime",
        "gauge",
        "Latence moyenne chat",
        unit="ms",
        warn_above=float(int(ORION_CHAT_SLO_MS * 0.8)),
        crit_above=float(ORION_CHAT_SLO_MS),
    ),
    # llm (5)
    SensorDef("ollama_reachable", "llm", "state", "Disponibilité Ollama (1=ok)", warn_below=1.0, crit_below=1.0),
    SensorDef("ollama_model_catalog_size", "llm", "gauge", "Nombre de modèles exposés par Ollama", warn_below=1.0, crit_below=1.0),
    SensorDef("ollama_circuit_open", "llm", "state", "Circuit breaker Ollama ouvert (1=ouvert)", warn_above=0.5, crit_above=0.5),
    SensorDef("groq_cloud_enabled", "llm", "state", "Délégation Groq Cloud activée (1=oui)"),
    SensorDef("configured_models_missing", "llm", "gauge", "Modèles configurés mais absents d'Ollama", warn_above=1.0, crit_above=3.0),
    # memory (5)
    SensorDef(
        "memory_sessions_in_ram",
        "memory",
        "gauge",
        "Sessions mémoire actives en RAM",
        warn_above=float(max(1, int(_MEMORY_SESSIONS_MAX_RAM * 0.8))),
        crit_above=float(_MEMORY_SESSIONS_MAX_RAM),
    ),
    SensorDef("memory_total_exchanges_ram", "memory", "gauge", "Total des échanges présents en RAM"),
    SensorDef("semantic_available", "memory", "state", "Mémoire sémantique disponible (1=oui)", warn_below=1.0),
    SensorDef("semantic_document_chunks", "memory", "gauge", "Chunks indexés en mémoire sémantique"),
    SensorDef("response_cache_hit_rate", "memory", "gauge", "Taux de hit du cache réponse", unit="ratio", warn_below=0.15, crit_below=0.05),
    # agent (4)
    SensorDef(
        "agent_running",
        "agent",
        "gauge",
        "Tâches agent en exécution",
        warn_above=float(max(1, int(AGENT_MAX_RUNNING * 0.8))),
        crit_above=float(AGENT_MAX_RUNNING),
    ),
    SensorDef("agent_pending_or_scheduled", "agent", "gauge", "Tâches agent en file d'attente", warn_above=5.0, crit_above=20.0),
    SensorDef("agent_failed_recent_ratio", "agent", "gauge", "Ratio d'échec récent des tâches agent", unit="ratio", warn_above=0.30, crit_above=0.60),
    SensorDef("agent_queue_pressure", "agent", "gauge", "Pression file agent (pending/max_running)", unit="ratio", warn_above=0.8, crit_above=1.0),
    # security (4)
    SensorDef("kill_switch_active", "security", "state", "Kill switch actif (1=actif)", warn_above=0.5, crit_above=0.5),
    SensorDef("auth_misconfigured", "security", "state", "Authentification sensible mal configurée (1=oui)", warn_above=0.5, crit_above=0.5),
    SensorDef("approvals_pending", "security", "gauge", "Approbations sensibles en attente", warn_above=3.0, crit_above=10.0),
    SensorDef("approvals_expired", "security", "gauge", "Approbations expirées", warn_above=1.0, crit_above=5.0),
    # system (5)
    SensorDef("adaptive_high_load_mode", "system", "state", "Mode adaptatif haute charge (1=actif)", warn_above=0.5),
    SensorDef("system_load_ratio", "system", "gauge", "Charge système normalisée", unit="ratio", warn_above=ORION_ADAPTIVE_LOAD_HIGH, crit_above=max(1.0, ORION_ADAPTIVE_LOAD_HIGH * 1.3)),
    SensorDef("swap_ratio", "system", "gauge", "Ratio d'utilisation swap", unit="ratio", warn_above=ORION_ADAPTIVE_SWAP_HIGH, crit_above=0.85),
    SensorDef(
        "mem_available_ratio",
        "system",
        "gauge",
        "Ratio mémoire disponible",
        unit="ratio",
        warn_below=ORION_ADAPTIVE_MEM_AVAILABLE_LOW,
        crit_below=max(0.02, ORION_ADAPTIVE_MEM_AVAILABLE_LOW * 0.5),
    ),
    SensorDef("scheduler_overdue_max_sec", "system", "gauge", "Retard max scheduler", unit="s", warn_above=60.0, crit_above=300.0),
    # autonomy (3)
    SensorDef("autonomy_enabled", "autonomy", "state", "Autonomie activée (1=oui)"),
    SensorDef(
        "autonomy_backlog_count",
        "autonomy",
        "gauge",
        "Nombre d'items backlog autonomie",
        warn_above=float(max(1, int(ORION_BACKLOG_MAX_ITEMS * 0.5))),
        crit_above=float(max(2, int(ORION_BACKLOG_MAX_ITEMS * 0.9))),
    ),
    SensorDef("scheduler_enabled_tasks", "autonomy", "gauge", "Nombre de tâches scheduler activées", warn_below=1.0, crit_below=1.0),
]


def _sensor_status(defn: SensorDef, value: Optional[float]) -> str:
    if value is None:
        return "unknown"
    v = float(value)
    if defn.crit_above is not None and v >= float(defn.crit_above):
        return "critical"
    if defn.crit_below is not None and v <= float(defn.crit_below):
        return "critical"
    if defn.warn_above is not None and v >= float(defn.warn_above):
        return "warning"
    if defn.warn_below is not None and v <= float(defn.warn_below):
        return "warning"
    return "ok"


def _sensor_thresholds(defn: SensorDef) -> Dict[str, float]:
    out: Dict[str, float] = {}
    if defn.warn_above is not None:
        out["warn_above"] = float(defn.warn_above)
    if defn.crit_above is not None:
        out["crit_above"] = float(defn.crit_above)
    if defn.warn_below is not None:
        out["warn_below"] = float(defn.warn_below)
    if defn.crit_below is not None:
        out["crit_below"] = float(defn.crit_below)
    return out


async def _sensor_values_snapshot() -> Dict[str, float]:
    adaptive_state = await _update_runtime_adaptive_state()
    async with _METRICS_LOCK:
        requests_total = float(_RUNTIME_METRICS.get("requests_total", 0))
        errors_total = float(_RUNTIME_METRICS.get("errors_total", 0))
        req_in_flight = float(_RUNTIME_METRICS.get("requests_in_flight", 0))
        chat_count, chat_lat_total = _chat_metrics_from_paths(_RUNTIME_METRICS.get("by_path", {}))
    error_rate = (errors_total / requests_total) if requests_total > 0 else 0.0
    chat_avg = float(int(chat_lat_total / chat_count) if chat_count else 0)

    # I/O potentiellement bloquant: lecture JSON de tâches sur disque.
    task_rows: List[Dict[str, Any]] = []
    if task_store is not None:
        with suppress(Exception):
            task_rows = await asyncio.to_thread(task_store.list_all, 200)
    pending_count = float(len([t for t in task_rows if str(t.get("status", "")) in {"pending", "scheduled", "waiting"}]))
    terminal_rows = [t for t in task_rows if str(t.get("status", "")) in {"done", "failed", "stopped"}]
    failed_rows = [t for t in terminal_rows if str(t.get("status", "")) == "failed"]
    failed_ratio = float(len(failed_rows) / len(terminal_rows)) if terminal_rows else 0.0

    running_agents = float(_running_agent_count())
    queue_pressure = float(pending_count / AGENT_MAX_RUNNING) if AGENT_MAX_RUNNING > 0 else pending_count

    available_models = await client.list_models(force_refresh=False)
    available_models_set = set(available_models)
    configured_models = [spec.name for spec in config.models.values()]
    missing_models = float(len([m for m in configured_models if m not in available_models_set]))

    sem_stats = semantic_memory.stats() if semantic_memory is not None else {"available": False, "document_chunks": 0}
    cache_stats = response_cache.stats()

    async with _APPROVAL_LOCK:
        appr_stats = approval_store.stats()
    appr_by_status = appr_stats.get("by_status", {}) if isinstance(appr_stats, dict) else {}
    approvals_pending = float((appr_by_status or {}).get("pending", 0))
    approvals_expired = float((appr_by_status or {}).get("expired", 0))

    scheduler_rows = scheduler.status()
    scheduler_enabled = [row for row in scheduler_rows if bool(row.get("enabled"))]
    scheduler_enabled_count = float(len(scheduler_enabled))
    overdue_max = 0.0
    for row in scheduler_enabled:
        try:
            overdue_max = max(
                overdue_max,
                float(max(0, int(row.get("last_run_ago_sec", 0)) - int(row.get("interval_sec", 0)))),
            )
        except Exception:
            continue

    backlog_rows = await autonomy_backlog.list_all(limit=ORION_BACKLOG_MAX_ITEMS)
    auth_misconfigured = REQUIRE_KEY_FOR_SENSITIVE and not _runtime_orion_api_key()

    return {
        "http_requests_total": requests_total,
        "http_errors_total": errors_total,
        "http_error_rate": error_rate,
        "http_requests_in_flight": req_in_flight,
        "chat_avg_latency_ms": chat_avg,
        "ollama_reachable": 1.0 if available_models else 0.0,
        "ollama_model_catalog_size": float(len(available_models)),
        "ollama_circuit_open": 1.0 if _ollama_breaker.is_open else 0.0,
        "groq_cloud_enabled": 1.0 if groq_cloud_client is not None else 0.0,
        "groq_cloud_circuit_state": _groq_cloud_breaker.state(),
        "configured_models_missing": missing_models,
        "memory_sessions_in_ram": float(len(memory.sessions)),
        "memory_total_exchanges_ram": float(sum(len(v) for v in memory.sessions.values())),
        "semantic_available": 1.0 if bool((sem_stats or {}).get("available")) else 0.0,
        "semantic_document_chunks": float(int((sem_stats or {}).get("document_chunks", 0) or 0)),
        "response_cache_hit_rate": float(cache_stats.get("hit_rate", 0.0)),
        "agent_running": running_agents,
        "agent_pending_or_scheduled": pending_count,
        "agent_failed_recent_ratio": failed_ratio,
        "agent_queue_pressure": queue_pressure,
        "kill_switch_active": 1.0 if KILL_SWITCH.exists() else 0.0,
        "auth_misconfigured": 1.0 if auth_misconfigured else 0.0,
        "approvals_pending": approvals_pending,
        "approvals_expired": approvals_expired,
        "adaptive_high_load_mode": 1.0 if str(adaptive_state.get("mode", "")) == "high_load" else 0.0,
        "system_load_ratio": float(adaptive_state.get("load_ratio", 0.0) or 0.0),
        "swap_ratio": float(adaptive_state.get("swap_ratio", 0.0) or 0.0),
        "mem_available_ratio": float(adaptive_state.get("mem_available_ratio", 1.0) or 1.0),
        "scheduler_overdue_max_sec": overdue_max,
        "autonomy_enabled": 1.0 if bool((await _autonomy_state_snapshot()).get("enabled", False)) else 0.0,
        "autonomy_backlog_count": float(len(backlog_rows)),
        "scheduler_enabled_tasks": scheduler_enabled_count,
    }


async def _ops_sensors_payload() -> Dict[str, Any]:
    values = await _sensor_values_snapshot()
    sensors: List[Dict[str, Any]] = []
    summary = {"ok": 0, "warning": 0, "critical": 0, "unknown": 0}
    by_component: Dict[str, Dict[str, int]] = {}

    for defn in _SENSOR_DEFS:
        value = values.get(defn.sensor_id)
        status = _sensor_status(defn, value)
        summary[status] = summary.get(status, 0) + 1
        comp = by_component.setdefault(defn.component, {"count": 0, "ok": 0, "warning": 0, "critical": 0, "unknown": 0})
        comp["count"] += 1
        comp[status] += 1
        sensors.append(
            {
                "id": defn.sensor_id,
                "component": defn.component,
                "type": defn.kind,
                "description": defn.description,
                "unit": defn.unit,
                "value": None if value is None else float(value),
                "status": status,
                "thresholds": _sensor_thresholds(defn),
            }
        )

    return {
        "generated_at": now_iso(),
        "summary": {"total": len(_SENSOR_DEFS), **summary},
        "components": by_component,
        "sensors": sensors,
    }


def _read_swap_ratio() -> float:
    """Retourne la pression swap [0..1] depuis /proc/meminfo (Linux), sinon 0."""
    try:
        txt = Path("/proc/meminfo").read_text(encoding="utf-8")
        total = 0
        free = 0
        for ln in txt.splitlines():
            if ln.startswith("SwapTotal:"):
                total = int(ln.split()[1])
            elif ln.startswith("SwapFree:"):
                free = int(ln.split()[1])
        if total <= 0:
            return 0.0
        used = max(0, total - free)
        return max(0.0, min(1.0, used / total))
    except Exception:
        return 0.0


def _read_mem_available_ratio() -> float:
    """Retourne la mémoire disponible [0..1] depuis /proc/meminfo (Linux), sinon 1."""
    try:
        txt = Path("/proc/meminfo").read_text(encoding="utf-8")
        mem_total = 0
        mem_avail = 0
        for ln in txt.splitlines():
            if ln.startswith("MemTotal:"):
                mem_total = int(ln.split()[1])
            elif ln.startswith("MemAvailable:"):
                mem_avail = int(ln.split()[1])
        if mem_total <= 0:
            return 1.0
        ratio = mem_avail / mem_total
        return max(0.0, min(1.0, ratio))
    except Exception:
        return 1.0


def _adaptive_route_key(exclude: Optional[set] = None) -> str:
    excluded = exclude or set()
    for key in ("lightweight", "fast", "conversational", config.default_model):
        if key in config.models and key not in excluded:
            return key
    return config.default_model


def _runtime_route_override(prompt: str) -> Optional[str]:
    if not ORION_ADAPTIVE_ROUTING:
        return None
    if _RUNTIME_ADAPTIVE.get("mode") != "high_load":
        return None
    if len(prompt.strip()) > 180:
        return None
    key = str(_RUNTIME_ADAPTIVE.get("route_key") or "")
    if key and key in config.models:
        return key
    return None


def _chat_metrics_from_paths(by_path: Dict[str, Any]) -> tuple[int, int]:
    count = 0
    lat_total = 0
    for path in ("/execute", "/execute/stream", "/chat", "/chat/stream"):
        bucket = by_path.get(path, {})
        count += int(bucket.get("count", 0))
        lat_total += int(bucket.get("lat_ms_total", 0))
    return count, lat_total


async def _update_runtime_adaptive_state(force: bool = False) -> Dict[str, Any]:
    if not ORION_ADAPTIVE_ROUTING:
        return _RUNTIME_ADAPTIVE  # lecture seule, pas de copie
    now_mono = time.monotonic()
    if (not force) and (now_mono - float(_RUNTIME_ADAPTIVE.get("last_eval_mono", 0.0))) < ORION_ADAPTIVE_EVAL_SEC:
        return _RUNTIME_ADAPTIVE  # lecture seule, pas de copie
    async with _ADAPTIVE_LOCK:
        now_mono = time.monotonic()
        if (not force) and (now_mono - float(_RUNTIME_ADAPTIVE.get("last_eval_mono", 0.0))) < ORION_ADAPTIVE_EVAL_SEC:
            return _RUNTIME_ADAPTIVE  # lecture seule dans le lock
        async with _METRICS_LOCK:
            chat_count, chat_lat_total = _chat_metrics_from_paths(_RUNTIME_METRICS["by_path"])
            req_in_flight = int(_RUNTIME_METRICS.get("requests_in_flight", 0))
        chat_avg = int(chat_lat_total / chat_count) if chat_count else 0
        cpu_n = max(1, (os.cpu_count() or 1))
        try:
            load1 = float(os.getloadavg()[0])
        except Exception:
            load1 = 0.0
        load_ratio = load1 / cpu_n
        swap_ratio, mem_available_ratio = await asyncio.gather(
            asyncio.to_thread(_read_swap_ratio),
            asyncio.to_thread(_read_mem_available_ratio),
        )
        swap_under_mem_pressure = (
            swap_ratio >= ORION_ADAPTIVE_SWAP_HIGH
            and mem_available_ratio <= ORION_ADAPTIVE_MEM_AVAILABLE_LOW
        )

        overload = (
            load_ratio >= ORION_ADAPTIVE_LOAD_HIGH
            or swap_under_mem_pressure
            or req_in_flight >= 3
            or (chat_avg > ORION_CHAT_SLO_MS and chat_count >= 3)
        )
        recover = (
            load_ratio <= ORION_ADAPTIVE_LOAD_LOW
            and (
                swap_ratio <= ORION_ADAPTIVE_SWAP_LOW
                or mem_available_ratio >= ORION_ADAPTIVE_MEM_AVAILABLE_RECOVER
            )
            and req_in_flight <= 1
            and (chat_avg == 0 or chat_avg <= int(ORION_CHAT_SLO_MS * 0.7))
        )
        current_mode = str(_RUNTIME_ADAPTIVE.get("mode", "nominal"))
        cooldown_until = float(_RUNTIME_ADAPTIVE.get("cooldown_until_mono", 0.0))
        mode = current_mode
        reason = str(_RUNTIME_ADAPTIVE.get("reason", "stable"))
        if overload:
            mode = "high_load"
            reason = "pressure"
            cooldown_until = now_mono + ORION_ADAPTIVE_COOLDOWN_SEC
        elif mode == "high_load" and now_mono < cooldown_until:
            reason = "cooldown"
        elif recover:
            mode = "nominal"
            reason = "recovered"
            cooldown_until = 0.0
        else:
            reason = "stable"
        route_key = _adaptive_route_key()
        if mode != current_mode:
            _RUNTIME_ADAPTIVE["since_ts"] = now_iso()
            log_decision(
                {
                    "type": "runtime_adaptive_mode",
                    "mode": mode,
                    "reason": reason,
                    "route_key": route_key,
                    "load_ratio": round(load_ratio, 3),
                    "swap_ratio": round(swap_ratio, 3),
                    "mem_available_ratio": round(mem_available_ratio, 3),
                    "chat_avg_ms": chat_avg,
                    "chat_samples": chat_count,
                    "requests_in_flight": req_in_flight,
                }
            )
        _RUNTIME_ADAPTIVE.update(
            {
                "mode": mode,
                "reason": reason,
                "route_key": route_key,
                "cooldown_until_mono": cooldown_until,
                "last_eval_mono": now_mono,
                "load_ratio": round(load_ratio, 4),
                "swap_ratio": round(swap_ratio, 4),
                "mem_available_ratio": round(mem_available_ratio, 4),
                "chat_avg_ms": chat_avg,
                "chat_samples": chat_count,
                "requests_in_flight": req_in_flight,
            }
        )
        return _RUNTIME_ADAPTIVE  # lecture seule, pas de copie

# ─── Feedback + RoutingScoreBoard ─────────────────────────────────────────────

FEEDBACK_LOG = ROOT / "data" / "feedback" / "feedback.jsonl"
FEEDBACK_LOG.parent.mkdir(parents=True, exist_ok=True)
if not FEEDBACK_LOG.exists():
    FEEDBACK_LOG.touch()

_FEEDBACK_LOCK = asyncio.Lock()


class RoutingScoreBoard:
    """Calcule un score glissant par route_key à partir du feedback."""
    _WINDOW = 50

    def __init__(self):
        self._scores: Dict[str, list] = {}   # route_key → [score, ...]
        self._load()

    def _load(self):
        if not FEEDBACK_LOG.exists():
            return
        try:
            with FEEDBACK_LOG.open("r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        r = json.loads(line)
                        rk = r.get("route_key", "")
                        sc = r.get("score", 0)
                        if rk:
                            self._scores.setdefault(rk, []).append(int(sc))
                    except Exception:
                        pass
            # Limiter la fenêtre
            for k in self._scores:
                self._scores[k] = self._scores[k][-self._WINDOW:]
        except Exception:
            pass

    def record(self, route_key: str, score: int):
        lst = self._scores.setdefault(route_key, [])
        lst.append(max(-1, min(1, score)))
        if len(lst) > self._WINDOW:
            self._scores[route_key] = lst[-self._WINDOW:]
        if self.score_for(route_key) < -0.3:
            log_error("routing_score", f"Score dégradé pour route '{route_key}': {self.score_for(route_key):.2f}")

    def score_for(self, route_key: str) -> float:
        lst = self._scores.get(route_key, [])
        if not lst:
            return 0.0
        return round(sum(lst) / len(lst), 3)

    def all_scores(self) -> Dict[str, float]:
        return {k: self.score_for(k) for k in self._scores}

    def top_model_for(self, route_key: str) -> Optional[str]:
        """Retourne le modèle avec le meilleur score pour cette route (si feedback disponible)."""
        return None  # Implémentation future : grouper par model_used


routing_scoreboard = RoutingScoreBoard()

async def _metric_inc(path: str, status_code: int, elapsed_ms: int):
    async with _METRICS_LOCK:
        _RUNTIME_METRICS["requests_total"] += 1
        bucket = _RUNTIME_METRICS["by_path"].setdefault(
            path, {"count": 0, "errors": 0, "lat_ms_total": 0}
        )
        bucket["count"] += 1
        bucket["lat_ms_total"] += elapsed_ms
        if status_code >= 500:
            bucket["errors"] += 1
            _RUNTIME_METRICS["errors_total"] += 1
            _RUNTIME_METRICS["last_error_ts"] = now_iso()

@app.middleware("http")
async def metrics_middleware(request: Request, call_next):
    start = time.monotonic()
    async with _METRICS_LOCK:
        _RUNTIME_METRICS["requests_in_flight"] += 1
    status_code = 500
    try:
        resp = await call_next(request)
        status_code = resp.status_code
        return resp
    except Exception:
        async with _METRICS_LOCK:
            _RUNTIME_METRICS["last_error"] = f"uncaught_exception:{request.url.path}"
            _RUNTIME_METRICS["last_error_ts"] = now_iso()
        raise
    finally:
        elapsed_ms = int((time.monotonic() - start) * 1000)
        await _metric_inc(request.url.path, status_code, elapsed_ms)
        async with _METRICS_LOCK:
            _RUNTIME_METRICS["requests_in_flight"] = max(
                0, _RUNTIME_METRICS["requests_in_flight"] - 1
            )
        await _update_runtime_adaptive_state()

# ─── P0 : Kill switch universel ───────────────────────────────────────────────

_KS_EXEMPT = {
    "/",
    "/health",
    "/live",
    "/ready",
    "/kill",
    "/ops/metrics",
    "/ops/metrics/prometheus",
    "/ops/sensors",
    "/ops/sensors/prometheus",
    "/ops/errors",
    "/supervision/policy",
    "/ui",
    "/docs",
    "/openapi.json",
    "/redoc",
}

@app.middleware("http")
async def kill_switch_middleware(request: Request, call_next):
    if KILL_SWITCH.exists() and request.url.path not in _KS_EXEMPT:
        return JSONResponse({"detail": "Kill switch actif"}, status_code=503)
    return await call_next(request)

# ─── P0 : Auth API key pour les endpoints desktop ─────────────────────────────

ORION_API_KEY = os.environ.get("ORION_KEY", "")
SUPERVISOR_API_KEY = ORION_SUPERVISOR_KEY or ORION_API_KEY
SENSITIVE_RATE_RULES = {
    "desktop":   (30, 60),
    "run":       (20, 60),
    "files":     (60, 60),
    "scheduler": (20, 60),
    "agent":     (40, 60),
    "other":     (40, 60),
}
SENSITIVE_APPROVAL_ACTIONS = {
    "run_shell",
    "file_write",
    "desktop_click",
    "desktop_type",
    "scheduler_run",
    "agent_run",
    "agent_stop",
    "capability_run",
}

def _runtime_orion_api_key() -> str:
    return ORION_API_KEY.strip()

def _runtime_supervisor_key() -> str:
    key = ORION_SUPERVISOR_KEY.strip()
    if key:
        return key
    return _dotenv_values_cached().get("ORION_SUPERVISOR_KEY", "").strip()

def _runtime_supervisor_api_key() -> str:
    sup = _runtime_supervisor_key()
    if sup:
        return sup
    legacy = SUPERVISOR_API_KEY.strip()
    if legacy:
        return legacy
    return _runtime_orion_api_key()

def _supervisor_key_mode() -> str:
    if _runtime_supervisor_key():
        return "dedicated"
    if _runtime_orion_api_key():
        return "orion_fallback"
    return "disabled"

def _security_bucket(path: str) -> str:
    if path.startswith("/desktop/"):
        return "desktop"
    if path == "/run":
        return "run"
    if path.startswith("/files/"):
        return "files"
    if path.startswith("/scheduler/"):
        return "scheduler"
    if path.startswith("/agent/"):
        return "agent"
    if path.startswith("/capability/"):
        return "agent"
    return "other"

_RATE_LIMIT_MAX_KEYS = 5_000

def _rate_limit_allow_state(state: Dict[str, deque], key: str, limit: int,
                            window_sec: int, now: float) -> tuple:
    # Cap state size to prevent OOM from high-cardinality IP attacks
    if key not in state and len(state) >= _RATE_LIMIT_MAX_KEYS:
        # Evict the oldest entry (first inserted key in Python 3.7+ dicts)
        state.pop(next(iter(state)))
    q = state.setdefault(key, deque())
    cutoff = now - window_sec
    while q and q[0] <= cutoff:
        q.popleft()
    if len(q) >= limit:
        retry_after = max(1, int(window_sec - (now - q[0])))
        return False, retry_after
    q.append(now)
    return True, 0

# Patterns qui trahissent le modèle sous-jacent dans une réponse
_MODEL_LEAK_RE = re.compile(
    r'\b(je suis (llama|gemma|mistral|neural.chat|codellama|llava|phi|qwen|bert|gpt|claude|gemini))\b'
    r'|^\s*(bonjour|hello|hi)\s*[,!]?\s*(je suis|i am|i\'m)\b'
    r'|\bun (grand |large )?mod[eè]le de langage\b'
    r'|\blanguage model\b'
    r'|\borion (est|is) (un |a )?(programme|spacecraft|vaisseau|capsule|mission|véhicule|vehicle)\b'
    r'|\bnasa\b',
    re.IGNORECASE,
)

_DEGRADED_RE = re.compile(
    r'^(donn[eé]es cl[eé]s|erreur|error|une erreur)[.!\s]*$',
    re.IGNORECASE,
)


def _sanitize_orion_reply(reply: str) -> str:
    """Supprime les auto-introductions de modèle qui brisent l'identité Orion."""
    lines = reply.strip().splitlines()
    # Retire la première ligne si elle révèle le modèle sous-jacent
    if lines and _MODEL_LEAK_RE.search(lines[0]):
        lines = lines[1:]
        reply = "\n".join(lines).strip()
    return reply or "..."


def _is_degraded_reply(reply: str) -> bool:
    """True si la réponse est manifestement inutilisable."""
    r = reply.strip()
    return len(r) < 6 or bool(_DEGRADED_RE.match(r))


def _is_loopback_request(request: Request) -> bool:
    """True si la requête provient de localhost/loopback."""
    host = (request.client.host if request.client else "").strip()
    if not host:
        return False
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.lower() in {"localhost", "testclient"}

async def require_desktop_auth(
    request: Request,
    x_orion_key: str = Header(default="")
):
    """Auth forte si ORION_KEY défini, sinon accès limité à loopback."""
    runtime_orion_key = _runtime_orion_api_key()
    if REQUIRE_KEY_FOR_SENSITIVE and not runtime_orion_key:
        log_security("auth_misconfigured", request, detail="ORION_KEY missing in strict mode")
        raise HTTPException(503, "ORION_KEY requis en mode strict")
    if runtime_orion_key:
        if not secrets.compare_digest(x_orion_key.strip(), runtime_orion_key):
            log_security("auth_failed", request, detail="invalid_or_missing_key")
            raise HTTPException(401, "X-Orion-Key invalide ou manquante")
        return
    if not _is_loopback_request(request):
        log_security("auth_failed", request, detail="remote_without_orion_key")
        raise HTTPException(401, "ORION_KEY requis pour accès distant")

async def _enforce_sensitive_rate_limit(request: Request):
    bucket = _security_bucket(request.url.path)
    limit, window_sec = SENSITIVE_RATE_RULES.get(bucket, SENSITIVE_RATE_RULES["other"])
    ip = request.client.host if request.client else "unknown"
    key = f"{bucket}:{ip}"
    async with _SEC_RATE_LOCK:
        ok, retry_after = _rate_limit_allow_state(
            _SEC_RATE_STATE, key, limit, window_sec, time.monotonic()
        )
    if not ok:
        log_security(
            "rate_limited",
            request,
            detail=f"bucket={bucket} limit={limit}/{window_sec}s retry_after={retry_after}s",
        )
        raise HTTPException(
            status_code=429,
            detail=f"Trop de requêtes sensibles ({bucket})",
            headers={"Retry-After": str(retry_after)},
        )

async def _enforce_sensitive_budget(request: Request):
    """Budget global d'actions sensibles par IP sur 1h (supervision autonomie)."""
    if ORION_SENSITIVE_ACTIONS_PER_HOUR <= 0:
        return
    ip = request.client.host if request.client else "unknown"
    key = f"budget:{ip}"
    async with _SENSITIVE_BUDGET_LOCK:
        ok, retry_after = _rate_limit_allow_state(
            _SENSITIVE_BUDGET_STATE,
            key,
            ORION_SENSITIVE_ACTIONS_PER_HOUR,
            3600,
            time.monotonic(),
        )
    if not ok:
        log_security(
            "budget_exceeded",
            request,
            detail=f"limit={ORION_SENSITIVE_ACTIONS_PER_HOUR}/3600s retry_after={retry_after}s",
        )
        raise HTTPException(
            status_code=429,
            detail="Budget d'actions sensibles dépassé (1h)",
            headers={"Retry-After": str(retry_after)},
        )


class ApprovalStore:
    """File d'approbation persistante pour actions sensibles."""

    def __init__(self, path: Path):
        self._path = path
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._records: Dict[str, dict] = {}
        self._load()

    def _load(self):
        if not self._path.exists():
            self._records = {}
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            self._records = raw if isinstance(raw, dict) else {}
        except Exception:
            self._records = {}

    def _save(self):
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._records, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self._path)

    def _expire_records(self, now_ts: Optional[float] = None):
        now_ts = now_ts or time.time()
        changed = False
        for rec in self._records.values():
            status = rec.get("status")
            exp_ts = float(rec.get("expires_ts") or 0.0)
            if status == "approved" and exp_ts and now_ts >= exp_ts:
                rec["status"] = "expired"
                rec["updated_at"] = now_iso()
                changed = True
        if changed:
            self._save()

    def create_or_get_pending(self, action: str, fingerprint: str, summary: str, requested_by: str) -> dict:
        self._expire_records()
        for rec in self._records.values():
            if (
                rec.get("status") == "pending"
                and rec.get("action") == action
                and rec.get("fingerprint") == fingerprint
            ):
                return rec
        approval_id = f"appr_{secrets.token_hex(6)}"
        rec = {
            "id": approval_id,
            "action": action,
            "fingerprint": fingerprint,
            "summary": summary[:500],
            "status": "pending",
            "requested_by": requested_by,
            "created_at": now_iso(),
            "updated_at": now_iso(),
            "expires_ts": 0,
            "expires_at": "",
        }
        self._records[approval_id] = rec
        self._save()
        return rec

    def decide(self, approval_id: str, status: str, reviewer: str, note: str = "") -> Optional[dict]:
        self._expire_records()
        rec = self._records.get(approval_id)
        if not rec or rec.get("status") != "pending":
            return None
        if status not in {"approved", "denied"}:
            return None
        rec["status"] = status
        rec["updated_at"] = now_iso()
        rec["reviewed_by"] = reviewer
        rec["decision_note"] = note[:1000]
        if status == "approved":
            exp_ts = time.time() + ORION_APPROVAL_TTL_SEC
            rec["expires_ts"] = exp_ts
            rec["expires_at"] = datetime.fromtimestamp(exp_ts, timezone.utc).isoformat()
        self._save()
        return rec

    def consume(self, approval_id: str, action: str, fingerprint: str, consumer: str) -> tuple:
        self._expire_records()
        rec = self._records.get(approval_id)
        if not rec:
            return False, "not_found", None
        status = rec.get("status")
        if status != "approved":
            return False, status or "invalid_status", rec
        if rec.get("action") != action or rec.get("fingerprint") != fingerprint:
            return False, "mismatch", rec
        rec["status"] = "consumed"
        rec["consumed_by"] = consumer
        rec["consumed_at"] = now_iso()
        rec["updated_at"] = now_iso()
        self._save()
        return True, "ok", rec

    def list(self, status: str = "", limit: int = 50) -> List[dict]:
        self._expire_records()
        rows = sorted(
            self._records.values(),
            key=lambda r: r.get("updated_at", ""),
            reverse=True,
        )
        if status:
            rows = [r for r in rows if r.get("status") == status]
        return rows[:limit]

    def stats(self) -> dict:
        self._expire_records()
        counts: Dict[str, int] = {}
        for r in self._records.values():
            st = str(r.get("status", "unknown"))
            counts[st] = counts.get(st, 0) + 1
        return {"total": len(self._records), "by_status": counts}


def _approval_fingerprint(action: str, payload: Dict[str, Any]) -> str:
    base = json.dumps({"action": action, "payload": payload}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(base.encode("utf-8")).hexdigest()

def _approval_requester(request: Request) -> str:
    ip = request.client.host if request.client else "unknown"
    return f"{ip}:{request.method}:{request.url.path}"

async def require_supervisor_auth(
    request: Request,
    x_supervisor_key: str = Header(default=""),
    x_orion_key: str = Header(default=""),
):
    runtime_supervisor_key = _runtime_supervisor_api_key()
    dedicated_mode = bool(_runtime_supervisor_key())
    if REQUIRE_KEY_FOR_SENSITIVE and not runtime_supervisor_key:
        raise HTTPException(503, "ORION_SUPERVISOR_KEY requis en mode strict")
    if not runtime_supervisor_key:
        if not _is_loopback_request(request):
            raise HTTPException(401, "Accès supervisor local uniquement")
        return
    provided = x_supervisor_key.strip()
    if not dedicated_mode:
        provided = provided or x_orion_key.strip()
    if not secrets.compare_digest(provided, runtime_supervisor_key):
        log_security("supervisor_auth_failed", request, detail="invalid_or_missing_supervisor_key")
        raise HTTPException(401, "X-Supervisor-Key invalide ou manquante")

async def _require_action_approval(
    request: Request,
    action: str,
    payload: Dict[str, Any],
    approval_id: str,
):
    if not ORION_REQUIRE_APPROVAL or action not in SENSITIVE_APPROVAL_ACTIONS:
        return
    fp = _approval_fingerprint(action, payload)
    requester = _approval_requester(request)
    async with _APPROVAL_LOCK:
        if approval_id:
            ok, reason, rec = approval_store.consume(approval_id, action, fp, consumer=requester)
            if ok:
                return
            if reason == "mismatch":
                raise HTTPException(403, "Approbation invalide pour cette action/payload")
            if reason in {"denied", "expired", "consumed"}:
                raise HTTPException(403, f"Approbation non utilisable ({reason})")
            raise HTTPException(403, "Approbation introuvable")
        rec = approval_store.create_or_get_pending(
            action=action,
            fingerprint=fp,
            summary=json.dumps(payload, ensure_ascii=False)[:500],
            requested_by=requester,
        )
    raise HTTPException(
        status_code=428,
        detail={
            "message": "Action sensible en attente d'approbation superviseur",
            "approval_id": rec["id"],
            "action": action,
        },
    )

async def require_sensitive_access(
    request: Request,
    x_orion_key: str = Header(default="")
):
    await require_desktop_auth(request, x_orion_key)
    await _enforce_sensitive_rate_limit(request)
    await _enforce_sensitive_budget(request)


async def require_chat_access(
    request: Request,
    x_orion_key: str = Header(default=""),
):
    await require_desktop_auth(request, x_orion_key)

async def _notify_agent(title: str, body: str, level: str = "info"):
    n = notifier
    if n is None:
        return
    await n.notify(title, body, level)

config      = OrionConfig(CONFIG_FILE)
router      = QueryRouter(config)
memory      = ConversationMemory(MEMORY_FILE, max_history=10)
profile     = UserProfile(PROFILE_FILE)
prefs_store = PreferencesStore(PREFS_FILE)
client      = OllamaClient()
identity_store = IdentityStore(IDENTITY_FILE)
capability_cycle = _CapabilityCycleCls() if _CapabilityCycleCls is not None else None
orion       = Orion(config, router, memory, profile, prefs_store, client, capability_cycle=capability_cycle)
scheduler   = OrionScheduler(ROOT / "data" / "journal" / "scheduler_state.json")
approval_store = ApprovalStore(APPROVALS_FILE)
outbox_store = OutboxStore(OUTBOX_DIR)
autonomy_backlog = AutonomousBacklogStore(BACKLOG_FILE)
relational_memory = _RelationalMemoryCls(RELATIONAL_MEMORY_FILE) if _RelationalMemoryCls is not None else None
_AUTONOMY_STATE_LOCK = asyncio.Lock()
_AUTONOMY_STATE: Dict[str, Any] = {
    "enabled": ORION_AUTONOMY_ENABLED,
    "current_backlog_id": "",
    "current_task_id": "",
    "iterations": 0,
    "last_tick": "",
    "last_result": "",
}
_WHISPER_MODEL: Any = None
_WHISPER_LOCK = asyncio.Lock()

# Mémoire sémantique (dégradation gracieuse si ChromaDB absent)
semantic_memory = _SemanticMemoryCls(SEMANTIC_DB) if _SemanticMemoryCls is not None else None

# Boucle agent (dégradation gracieuse si modules agent absents)
if _TaskStoreCls is not None and _AgentLoopCls is not None:
    task_store = _TaskStoreCls(TASKS_DIR)

    async def _agent_generate_fn(model: str, prompt: str, timeout: float = 30.0, **kwargs) -> str:
        """Wrapper generate_fn pour l'agent : utilise GitHub Models en priorité."""
        timeout_i = max(1, int(timeout))
        if groq_cloud_client is not None:
            try:
                system = (
                    "Tu es un planificateur de tâches. Réponds UNIQUEMENT avec des étapes numérotées "
                    "en utilisant EXACTEMENT les préfixes suivants : RUN: TOOL: READ: WRITE: ASK: CHAT: "
                    "Une étape par ligne. Pas d'explications, pas de blocs markdown, pas de titres."
                )
                return await groq_cloud_client.generate(prompt, system=system, timeout=float(min(timeout_i, 45)))
            except Exception:
                pass
        return await client.generate(model, prompt, timeout_i, **kwargs)

    agent_loop = _AgentLoopCls(
        store          = task_store,
        generate_fn    = _agent_generate_fn,
        chat_fn        = client.chat_with_tools,
        planner_model  = config.get_model("reasoning").name,
        executor_model = config.get_model("code").name,
        reviewer_model = config.get_model("general").name,
        workdir        = ROOT,
        log_fn         = log_decision,
        notify_fn      = _notify_agent,
    )
else:
    task_store = None
    agent_loop = None

# SQLite mémoire long-terme (dégradation gracieuse)
CONV_DB_PATH = ROOT / "data" / "memory" / "conversations.db"
conv_store = _ConvStoreCls(CONV_DB_PATH) if _ConvStoreCls is not None else None

# Goals long-terme
GOALS_FILE = ROOT / "data" / "agent" / "goals.json"
goal_store = _GoalStoreCls(GOALS_FILE) if _GoalStoreCls is not None else None

state   = {"version": "3.0"}

# ─── Tâches de maintenance ────────────────────────────────────────────────────

_SESSION_MAX_AGE_SEC = _env_int("ORION_SESSION_MAX_AGE_SEC", 86_400 * 7, 3_600, 86_400 * 90)  # 7j par défaut


async def _task_prune_old_sessions():
    """Évicte les sessions RAM inactives depuis plus de ORION_SESSION_MAX_AGE_SEC.
    Les données restent sur disque (JSONL + SQLite) — seule la RAM est libérée."""
    cutoff = time.monotonic() - _SESSION_MAX_AGE_SEC
    pruned = 0
    for sid in list(memory.sessions.keys()):
        last = _session_last_seen.get(sid, 0.0)
        if last < cutoff:
            memory.sessions.pop(sid, None)
            _session_last_seen.pop(sid, None)
            pruned += 1
    if pruned:
        log_decision({"type": "session_prune_ram", "pruned": pruned,
                      "remaining": len(memory.sessions)})


async def _task_rotate_journal():
    """Rotation/rétention des logs critiques pour éviter la dérive disque."""

    def _rotate_file_if_large(path: Path, max_bytes: int, keep: int = 6) -> Optional[str]:
        if not path.exists():
            return None
        try:
            if path.stat().st_size <= max_bytes:
                return None
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            backup = path.with_name(f"{path.name}.{stamp}.bak")
            path.rename(backup)
            backups = sorted(
                path.parent.glob(f"{path.name}.*.bak"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for old in backups[keep:]:
                with suppress(Exception):
                    old.unlink()
            return backup.name
        except Exception:
            return None

    rotated: List[dict] = []
    targets = [
        (JOURNAL, 50_000_000),
        (MEMORY_FILE, 100_000_000),
        (ERROR_LOG, 10_000_000),
        (SECURITY_LOG, 10_000_000),
        (ALERT_LOG, 10_000_000),
        (APPROVALS_FILE, 5_000_000),
    ]
    for path, limit in targets:
        arch = _rotate_file_if_large(path, limit)
        if arch:
            rotated.append({"file": path.name, "archive": arch, "limit_bytes": limit})

    for op_log in OPS_DIR.glob("*.log"):
        arch = _rotate_file_if_large(op_log, 5_000_000, keep=10)
        if arch:
            rotated.append({"file": op_log.name, "archive": arch, "limit_bytes": 5_000_000})

    if rotated:
        log_decision({"type": "maintenance", "action": "rotate_logs", "rotated": rotated})

async def _task_prune_rate_limits():
    """Purge les buckets rate-limit expirés pour éviter la croissance mémoire."""
    now = time.monotonic()
    for state in (_SEC_RATE_STATE, _SENSITIVE_BUDGET_STATE):
        for key in list(state.keys()):
            q = state[key]
            while q and q[0] <= now - 3600:
                q.popleft()
            if not q:
                del state[key]


_CAPABILITIES_FILE = ROOT / "data" / "capabilities.json"

async def _check_capabilities():
    """Vérifier quelles capacités sont disponibles et les stocker dans data/capabilities.json."""
    caps: Dict[str, Any] = {"ts": datetime.now(timezone.utc).isoformat(), "checks": {}}

    # Ollama + modèles
    try:
        async with httpx.AsyncClient(timeout=3) as c:
            r = await c.get(f"{ORION_OLLAMA_BASE}/api/tags")
            models = [m["name"] for m in r.json().get("models", [])]
            agent_model = config.get_model("agent").name
            vision_model = os.environ.get("ORION_VISION_MODEL", "llava:7b")
            caps["checks"]["ollama"] = {
                "ok": True, "models": models,
                "agent_model_ready": any(agent_model in m for m in models),
                "vision_model_ready": any(vision_model.split(":")[0] in m for m in models),
            }
    except Exception as e:
        caps["checks"]["ollama"] = {"ok": False, "error": str(e)}

    # Playwright
    try:
        proc = await asyncio.create_subprocess_exec(
            "python3", "-c", "from playwright.sync_api import sync_playwright; print('ok')",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=10)
        caps["checks"]["playwright"] = {"ok": proc.returncode == 0 and b"ok" in stdout}
    except Exception as e:
        caps["checks"]["playwright"] = {"ok": False, "error": str(e)}

    # Whisper
    try:
        proc = await asyncio.create_subprocess_exec(
            "which", "whisper",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        await asyncio.wait_for(proc.communicate(), timeout=5)
        caps["checks"]["whisper"] = {"ok": proc.returncode == 0}
    except Exception:
        caps["checks"]["whisper"] = {"ok": False}

    # Desktop (DISPLAY + pyautogui)
    caps["checks"]["desktop"] = {
        "ok": bool(os.environ.get("DISPLAY")) and DESKTOP_AVAILABLE,
        "display": os.environ.get("DISPLAY", ""),
        "pyautogui": DESKTOP_AVAILABLE,
    }

    # TTS local: Piper en priorité, sinon espeak-ng
    try:
        piper_bin = _piper_binary()
        if piper_bin and ORION_PIPER_MODEL_PATH and Path(ORION_PIPER_MODEL_PATH).expanduser().exists():
            caps["checks"]["tts"] = {"ok": True, "engine": "piper"}
        else:
            proc = await asyncio.create_subprocess_exec(
                "which", "espeak-ng",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            await asyncio.wait_for(proc.communicate(), timeout=5)
            caps["checks"]["tts"] = {"ok": proc.returncode == 0, "engine": "espeak-ng"}
    except Exception:
        caps["checks"]["tts"] = {"ok": False}

    # ffmpeg
    try:
        proc = await asyncio.create_subprocess_exec(
            "which", "ffmpeg",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        await asyncio.wait_for(proc.communicate(), timeout=5)
        caps["checks"]["ffmpeg"] = {"ok": proc.returncode == 0}
    except Exception:
        caps["checks"]["ffmpeg"] = {"ok": False}

    # Git
    try:
        proc = await asyncio.create_subprocess_exec(
            "git", "--version",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5)
        caps["checks"]["git"] = {"ok": proc.returncode == 0,
                                  "version": stdout.decode().strip()[:30]}
    except Exception:
        caps["checks"]["git"] = {"ok": False}

    # SSH (paramiko)
    try:
        import importlib
        importlib.import_module("paramiko")
        caps["checks"]["ssh"] = {"ok": True}
    except ImportError:
        caps["checks"]["ssh"] = {"ok": False, "fix": "pip install paramiko"}

    # cryptography (credentials chiffrement)
    try:
        import importlib
        importlib.import_module("cryptography")
        caps["checks"]["credentials_encryption"] = {"ok": True}
    except ImportError:
        caps["checks"]["credentials_encryption"] = {"ok": False, "fix": "pip install cryptography"}

    # Sauvegarder
    try:
        _CAPABILITIES_FILE.parent.mkdir(parents=True, exist_ok=True)
        _CAPABILITIES_FILE.write_text(
            json.dumps(caps, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:
        pass

    # Logger un résumé
    ok_count = sum(1 for v in caps["checks"].values() if v.get("ok"))
    total = len(caps["checks"])
    log_decision({"type": "capabilities_check", "ok": ok_count, "total": total})


async def _warmup_agent_model():
    """Préchauffer le modèle agent (qwen2.5:14b) au démarrage pour éviter le cold-start."""
    try:
        agent_model = config.get_model("agent").name
        # Ping minimal — force Ollama à charger le modèle en mémoire
        await asyncio.wait_for(
            client.generate(agent_model, "hello", timeout=300),
            timeout=310,
        )
        log_decision({"type": "agent_model_warmup", "model": agent_model, "status": "ok"})
    except Exception as e:
        log_decision({"type": "agent_model_warmup", "status": "error", "error": str(e)[:100]})


async def _task_watch_checker():
    """Vérifier les surveillances actives (watch tool) toutes les 60s."""
    try:
        from agent.tools import _tool_watch_check
        await _tool_watch_check({})
    except Exception:
        pass


async def _task_depends_on_checker():
    """Démarrer les tâches dont toutes les dépendances sont terminées ou dont wake_at est passé."""
    if task_store is None or agent_loop is None or _AgentTaskCls is None:
        return
    try:
        now_iso = datetime.now(timezone.utc).isoformat()
        all_tasks = task_store.list_all(limit=200)
        for t_info in all_tasks:
            if t_info.get("status") not in {"scheduled", "pending"}:
                continue
            task = task_store.load(t_info["id"])
            if task is None:
                continue

            # ── Réveil par timestamp (wake_at) ────────────────────────────────
            wake_at = getattr(task, "wake_at", None)
            if wake_at and task.status == "scheduled" and wake_at <= now_iso:
                task.wake_at = None
                task.status = "pending"
                task_store.save(task)
                await agent_loop.start(task)
                continue

            # ── Réveil par dépendances (depends_on) ──────────────────────────
            cond = getattr(task, "wake_condition", None)
            if not isinstance(cond, dict) or cond.get("type") != "depends_on":
                continue
            dep_ids = cond.get("task_ids", [])
            if not dep_ids:
                continue
            all_done = all(
                (lambda d: d is not None and d.status == "done")(task_store.load(dep_id))
                for dep_id in dep_ids
            )
            if all_done:
                # Injecter les résultats des parents dans shared_context
                for dep_id in dep_ids:
                    dep = task_store.load(dep_id)
                    if dep:
                        task.shared_context[dep_id] = dep.done_evidence[:500]
                task.wake_condition = None
                task.status = "pending"
                task_store.save(task)
                await agent_loop.start(task)
    except Exception as e:
        log_error("depends_on_checker", str(e))


async def _autonomy_set_state(**changes: Any):
    async with _AUTONOMY_STATE_LOCK:
        _AUTONOMY_STATE.update(changes)
        _AUTONOMY_STATE["last_tick"] = datetime.now(timezone.utc).isoformat()


async def _autonomy_state_snapshot() -> Dict[str, Any]:
    async with _AUTONOMY_STATE_LOCK:
        return dict(_AUTONOMY_STATE)


async def _sync_autonomy_backlog_once():
    if not ORION_AUTONOMY_ENABLED:
        return
    if task_store is None or agent_loop is None or _AgentTaskCls is None:
        return
    state = await _autonomy_state_snapshot()
    if not state.get("enabled", True):
        return

    items = await autonomy_backlog.list_all(limit=ORION_BACKLOG_MAX_ITEMS)
    for item in items:
        task_id = str(item.get("active_task_id", "")).strip()
        if not task_id:
            continue
        task = task_store.load(task_id)
        if task is None:
            await autonomy_backlog.update(
                item["id"],
                active_task_id="",
                last_task_status="missing",
                last_task_error="task introuvable",
            )
            continue
        if task.status not in {"done", "failed", "stopped"}:
            await _autonomy_set_state(
                current_backlog_id=item["id"],
                current_task_id=task_id,
                last_result=f"running:{item.get('title', '')[:120]}",
            )
            return
        updated = await autonomy_backlog.sync_task_result(item["id"], task)
        if updated is not None and outbox_store is not None:
            try:
                await outbox_store.add(
                    kind="autonomy_result",
                    title=updated.get("title", "Autonomie"),
                    body=(updated.get("last_task_summary") or updated.get("last_task_error") or "")[:500],
                    source="autonomy_worker",
                    payload={
                        "backlog_id": updated.get("id"),
                        "task_id": task_id,
                        "task_status": task.status,
                    },
                    importance=75 if task.status == "done" else 85,
                )
            except Exception:
                pass
        await _autonomy_set_state(
            current_backlog_id="",
            current_task_id="",
            last_result=f"{task.status}:{item.get('title', '')[:120]}",
        )

    if _running_agent_count() >= AGENT_MAX_RUNNING:
        return

    candidate = await autonomy_backlog.next_runnable()
    if candidate is None:
        return

    task = _AgentTaskCls(
        goal=str(candidate.get("goal", "")),
        done_criteria=list(candidate.get("done_criteria", [])),
        max_duration_sec=AGENT_DEFAULT_MAX_DURATION_SEC,
        max_steps_total=AGENT_DEFAULT_MAX_STEPS_TOTAL,
        max_replans=AGENT_DEFAULT_MAX_REPLANS,
    )
    task.spawned_by = str(candidate.get("id", ""))[:128]
    task_store.save(task)
    await autonomy_backlog.mark_started(str(candidate["id"]), task.id)
    await _autonomy_set_state(
        current_backlog_id=str(candidate["id"]),
        current_task_id=task.id,
        iterations=int(state.get("iterations", 0)) + 1,
        last_result=f"started:{candidate.get('title', '')[:120]}",
    )
    if outbox_store is not None:
        try:
            await outbox_store.add(
                kind="autonomy_started",
                title=str(candidate.get("title", "Autonomie"))[:200],
                body=str(candidate.get("goal", ""))[:500],
                source="autonomy_worker",
                payload={"backlog_id": candidate.get("id"), "task_id": task.id},
                importance=65,
            )
        except Exception:
            pass
    await agent_loop.start(task)


async def _autonomy_worker_loop(stop_ev: asyncio.Event):
    await _autonomy_set_state(enabled=ORION_AUTONOMY_ENABLED)
    while not stop_ev.is_set():
        try:
            await _sync_autonomy_backlog_once()
        except Exception as e:
            log_error("autonomy_worker", f"{type(e).__name__}: {e}")
            await _autonomy_set_state(last_result=f"error:{type(e).__name__}")
        try:
            await asyncio.wait_for(stop_ev.wait(), timeout=ORION_AUTONOMY_POLL_SEC)
        except asyncio.TimeoutError:
            continue


async def _get_whisper_model() -> Any:
    global _WHISPER_MODEL
    if _WHISPER_MODEL is not None:
        return _WHISPER_MODEL
    if importlib.util.find_spec("whisper") is None:
        raise RuntimeError("module whisper indisponible")
    async with _WHISPER_LOCK:
        if _WHISPER_MODEL is not None:
            return _WHISPER_MODEL
        import whisper  # type: ignore

        # whisper.load_model est bloquant et CPU-heavy.
        _WHISPER_MODEL = await asyncio.to_thread(whisper.load_model, ORION_WHISPER_MODEL)
        return _WHISPER_MODEL


def _piper_binary() -> str:
    if ORION_PIPER_BIN:
        return ORION_PIPER_BIN
    return shutil.which("piper") or shutil.which("piper-tts") or ""


async def _task_memory_stats():
    """Journalise les stats mémoire périodiquement."""
    size_mb = MEMORY_FILE.stat().st_size / 1e6 if MEMORY_FILE.exists() else 0
    log_decision({"type": "maintenance", "action": "memory_stats",
                  "size_mb": round(size_mb, 2), "sessions_ram": len(memory.sessions),
                  "profile_facts": profile.count()})

async def _task_session_summary():
    """Résumé automatique des sessions longues (> ORION_SESSION_SUMMARY_THRESHOLD échanges)."""
    for session_id, pairs in list(memory.sessions.items()):
        if len(pairs) < ORION_SESSION_SUMMARY_THRESHOLD:
            continue
        # Ne re-résume pas si résumé récent (<1h)
        p = _SUMMARIES_DIR / f"{session_id}.txt"
        if p.exists() and (time.time() - p.stat().st_mtime) < 3600:
            continue
        # Prépare le texte des 20 derniers échanges
        recent = pairs[-20:]
        owner_name = _owner_display_name()
        assistant_name = _assistant_display_name()
        text = "\n".join(
            f"{owner_name}: {ex['user'][:200]}\n{assistant_name}: {ex['assistant'][:200]}"
            for ex in recent
        )
        prompt = (
            "Résume cette conversation en 3-5 phrases concises en français, "
            "en retenant les faits importants et les décisions prises :\n\n" + text
        )
        try:
            fast_model = config.get_model("fast").name
            summary = await client.generate(fast_model, prompt, timeout=30)
            _save_session_summary(session_id, summary.strip())
        except Exception:
            pass

# ─── OrionNotifier ───────────────────────────────────────────────────────────

class OrionNotifier:
    """Notifications multi-canal : desktop (notify-send), webhook, ALERT_LOG."""

    def __init__(self):
        self._last: Dict[str, float] = {}

    async def notify(self, title: str, body: str, level: str = "info"):
        rec = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "title":  title[:200],
            "body":   body[:500],
            "level":  level,
        }
        try:
            with ALERT_LOG.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass
        if outbox_store is not None:
            try:
                await outbox_store.add(
                    kind="notification",
                    title=title[:200],
                    body=body[:500],
                    source="notifier",
                    payload={"level": level},
                    importance=90 if level in {"error", "critical"} else 60,
                )
            except Exception:
                pass
        key = f"{level}:{title}"
        now_t = time.monotonic()
        if now_t - self._last.get(key, 0.0) < ORION_ALERT_COOLDOWN_SEC:
            return
        self._last[key] = now_t
        # Desktop notify-send (Linux, best effort)
        try:
            urgency = {"error": "critical", "warning": "normal"}.get(level, "low")
            proc = await asyncio.create_subprocess_exec(
                "notify-send", "-u", urgency, f"Orion — {title}", body,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(proc.wait(), timeout=3.0)
        except Exception:
            pass
        # Webhook optionnel
        if ORION_ALERT_WEBHOOK:
            try:
                async with httpx.AsyncClient(timeout=8) as c:
                    await c.post(ORION_ALERT_WEBHOOK, json=rec)
            except Exception:
                pass


notifier = OrionNotifier()


async def _emit_alert(event: str, severity: str, message: str, details: Optional[Dict[str, Any]] = None):
    """Alerting supervision: log local + webhook optionnel (cooldown anti-spam)."""
    rec = {
        "timestamp": now_iso(),
        "event": event,
        "severity": severity,
        "message": message[:500],
        "details": details or {},
    }
    try:
        with ALERT_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass

    if not ORION_ALERT_WEBHOOK:
        return
    key = f"{event}:{severity}"
    now_mono = time.monotonic()
    async with _ALERT_LOCK:
        last = _ALERT_LAST_SENT.get(key, 0.0)
        if now_mono - last < ORION_ALERT_COOLDOWN_SEC:
            return
        _ALERT_LAST_SENT[key] = now_mono
    try:
        async with httpx.AsyncClient(timeout=8) as c:
            await c.post(ORION_ALERT_WEBHOOK, json=rec)
    except Exception:
        pass

async def _task_integrity_check():
    """Vérifie que les fichiers critiques ne sont pas corrompus. Backup + reset si corrompu."""
    issues = []
    for path in [PROFILE_FILE, PREFS_FILE]:
        if path.exists():
            try:
                json.loads(path.read_text(encoding="utf-8"))
            except Exception as e:
                # Sauvegarder le fichier corrompu et le remplacer par un objet vide
                backup = path.with_suffix(path.suffix + ".corrupted")
                try:
                    path.rename(backup)
                    path.write_text("{}", encoding="utf-8")
                    issues.append(f"{path.name} → sauvegardé dans {backup.name}")
                except Exception as rename_err:
                    issues.append(f"{path.name} (impossible de backup: {rename_err})")
                log_error("integrity", f"{path.name} corrompu: {e}")
    if issues:
        log_error("integrity", f"Fichiers JSON corrompus (auto-réparés): {issues}")
        await _emit_alert(
            event="integrity_check_failed",
            severity="high",
            message="Fichiers JSON critiques corrompus (auto-réparés)",
            details={"files": issues},
        )

async def _task_supervision_watchdog():
    """Supervision périodique: détecte dérives opérationnelles et alerte."""
    if KILL_SWITCH.exists():
        await _emit_alert(
            event="kill_switch_active",
            severity="critical",
            message="Kill switch actif",
            details={"path": str(KILL_SWITCH)},
        )
    if REQUIRE_KEY_FOR_SENSITIVE and not _runtime_orion_api_key():
        await _emit_alert(
            event="auth_misconfigured",
            severity="critical",
            message="Mode strict actif mais ORION_KEY absent",
            details={},
        )
    async with _METRICS_LOCK:
        chat_count, chat_lat_total = _chat_metrics_from_paths(_RUNTIME_METRICS["by_path"])
        errors_total = int(_RUNTIME_METRICS.get("errors_total", 0))
        last_error = str(_RUNTIME_METRICS.get("last_error", ""))
    if errors_total > 0:
        await _emit_alert(
            event="runtime_errors_detected",
            severity="medium",
            message="Erreurs runtime détectées",
            details={"errors_total": errors_total, "last_error": last_error},
        )
    if chat_count >= 3:
        avg = int(chat_lat_total / chat_count)
        if avg > ORION_CHAT_SLO_MS:
            await _emit_alert(
                event="chat_latency_slo_breach",
                severity="medium",
                message="Latence moyenne chat (/execute* + /chat* legacy) au-dessus du SLO",
                details={"avg_latency_ms": avg, "slo_ms": ORION_CHAT_SLO_MS, "samples": chat_count},
            )

async def _task_semantic_prewarm():
    """Précharge l'encodeur sémantique hors chemin critique."""
    if semantic_memory is None or not semantic_memory.available:
        return
    t0 = time.monotonic()
    ok = await asyncio.to_thread(semantic_memory.prewarm)
    elapsed_ms = int((time.monotonic() - t0) * 1000)
    log_decision({
        "type": "maintenance",
        "action": "semantic_prewarm",
        "ok": bool(ok),
        "duration_ms": elapsed_ms,
        "local_only": semantic_memory.stats().get("local_only"),
    })

def _append_text_line(path: Path, line: str) -> None:
    """Écriture synchrone d'une ligne dans un fichier texte — appelé via asyncio.to_thread."""
    with path.open("a", encoding="utf-8") as f:
        f.write(line)


# ─── Locks & rate-limiting ────────────────────────────────────────────────────
# Protège les écritures fichier en cas de requêtes concurrentes
_CONV_LOCK    = asyncio.Lock()   # conversations.jsonl
_PREFS_LOCK   = asyncio.Lock()   # preferences.json
_PROFILE_LOCK = asyncio.Lock()   # user_profile.json

# Timestamp monotonic du dernier accès par session (pour nettoyage RAM)
_session_last_seen: Dict[str, float] = {}
_SEC_RATE_LOCK = asyncio.Lock()  # rate-limit endpoints sensibles
_SENSITIVE_BUDGET_LOCK = asyncio.Lock()
_APPROVAL_LOCK = asyncio.Lock()
_ALERT_LOCK = asyncio.Lock()
_SEC_RATE_STATE: Dict[str, deque] = {}
_SENSITIVE_BUDGET_STATE: Dict[str, deque] = {}
_ALERT_LAST_SENT: Dict[str, float] = {}
_SEMANTIC_BG_SEM = asyncio.Semaphore(ORION_SEMANTIC_BG_MAX_CONCURRENCY)
_DOC_INGEST_LOCK = asyncio.Lock()
# Limite le nombre d'appels Ollama simultanés (évite l'overload)
_OLLAMA_SEM   = asyncio.Semaphore(ORION_OLLAMA_MAX_CONCURRENCY)
_CHAT_REQ_SEM = asyncio.Semaphore(ORION_CHAT_MAX_IN_FLIGHT)

_BAD_REPLY_RE = re.compile(
    r'^(erreur|données clés|error|aucune réponse)[.!?\s]*$',
    re.IGNORECASE,
)

async def _index_semantic_exchange(
    session_id: str,
    user_msg: str,
    assistant_msg: str,
    model_used: str,
    timestamp: str,
):
    """Indexation sémantique en arrière-plan avec limite de concurrence."""
    if semantic_memory is None or not semantic_memory.available:
        return
    # Ne pas indexer les réponses manifestement mauvaises — elles contamineraient
    # les futures recherches et biaiseraient les réponses du modèle.
    if len(assistant_msg.strip()) < 8 or _BAD_REPLY_RE.match(assistant_msg.strip()):
        return
    try:
        async with _SEMANTIC_BG_SEM:
            await asyncio.to_thread(
                semantic_memory.add,
                session_id=session_id,
                user_msg=user_msg,
                assistant_msg=assistant_msg,
                model_used=model_used,
                timestamp=timestamp,
            )
    except Exception as e:
        log_error("semantic_index", f"{type(e).__name__}: {e}")


def _semantic_combined_context(query: str, memory_hits: int = 2, document_hits: int = 3) -> str:
    if semantic_memory is None or not semantic_memory.available:
        return ""
    return str(_semantic_combined_support(query, memory_hits=memory_hits, document_hits=document_hits).get("context", ""))


def _normalize_document_source(hit: Dict[str, Any]) -> Dict[str, Any]:
    path = str(hit.get("path", ""))
    title = str(hit.get("title", "")).strip() or Path(path).name
    excerpt = " ".join(str(hit.get("excerpt", "")).split())[:400]
    chunk_index = int(hit.get("chunk_index", 0) or 0)
    chunk_count = int(hit.get("chunk_count", 0) or 0)
    score = hit.get("score", 0.0)
    try:
        score = round(float(score), 3)
    except Exception:
        score = 0.0
    return {
        "kind": "document",
        "title": title,
        "path": path,
        "score": score,
        "excerpt": excerpt,
        "chunk_index": chunk_index,
        "chunk_count": chunk_count,
    }


def _document_sources_to_context(sources: List[Dict[str, Any]]) -> str:
    if not sources:
        return ""
    lines = ["[DOCUMENTS TECHNIQUES PERTINENTS]"]
    for src in sources:
        lines.append(f"  Doc: {src.get('title', '')}")
        lines.append(f"  Extrait: {str(src.get('excerpt', ''))[:260]}")
        lines.append(
            f"  (score={src.get('score', 0)}, chunk {src.get('chunk_index', 0)}/{src.get('chunk_count', 0)})"
        )
    return "\n".join(lines)


def _merge_document_sources(*source_lists: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    merged: List[Dict[str, Any]] = []
    seen: set[tuple[str, int, str]] = set()
    for items in source_lists:
        for raw in items or []:
            src = dict(raw)
            key = (
                str(src.get("path", "")),
                int(src.get("chunk_index", 0) or 0),
                str(src.get("excerpt", ""))[:120],
            )
            if key in seen:
                continue
            seen.add(key)
            merged.append(src)
    return merged


def _semantic_combined_support(query: str, memory_hits: int = 2, document_hits: int = 3) -> Dict[str, Any]:
    if semantic_memory is None or not semantic_memory.available:
        return {"context": "", "sources": []}
    blocks: List[str] = []
    memory_ctx = semantic_memory.search_as_context(query, n_results=memory_hits)
    if memory_ctx:
        blocks.append(memory_ctx)
    sources: List[Dict[str, Any]] = []
    with suppress(Exception):
        raw_hits = semantic_memory.search_documents(query, n_results=document_hits)
        sources = [_normalize_document_source(hit) for hit in raw_hits if isinstance(hit, dict)]
        document_ctx = _document_sources_to_context(sources)
        if document_ctx:
            blocks.append(document_ctx)
    return {"context": "\n\n".join(blocks), "sources": sources}


async def _update_relational_memory_exchange(
    session_id: str,
    user_msg: str,
    assistant_msg: str,
):
    if relational_memory is None:
        return
    try:
        await relational_memory.ingest_exchange(session_id, user_msg, assistant_msg)
    except Exception as e:
        log_error("relational_memory", f"{type(e).__name__}: {e}")

def _running_agent_count() -> int:
    if task_store is None:
        return 0
    try:
        return len([t for t in task_store.list_all() if t.get("status") == "running"])
    except Exception:
        return 0


async def _acquire_chat_slot() -> bool:
    try:
        await asyncio.wait_for(_CHAT_REQ_SEM.acquire(), timeout=ORION_CHAT_QUEUE_WAIT_MS / 1000)
        return True
    except asyncio.TimeoutError:
        return False

# ─── Pydantic Models ──────────────────────────────────────────────────────────

class Msg(BaseModel):
    session_id: str = Field(..., min_length=1, max_length=256)
    prompt:     str = Field(..., min_length=1, max_length=32_000)

class EvalRequest(BaseModel):
    model_a: str = ""
    model_b: str = ""
    prompts: List[str] = Field(default_factory=list, max_length=20)

class VisionRequest(BaseModel):
    session_id:   str = Field(..., min_length=1, max_length=256)
    prompt:       str = Field(..., min_length=1, max_length=4_000)
    image_base64: str = Field(..., max_length=20_000_000)  # garde endpoint 413 à ~10 Mo

class CapabilityRunRequest(BaseModel):
    session_id: str = Field(..., min_length=1, max_length=256)
    prompt: str = Field(..., min_length=1, max_length=32_000)
    mode: str = Field(default="auto", pattern=r"^(auto|respond|clarify|plan|act)$")
    allow_actions: bool = Field(default=False)
    image_base64: Optional[str] = Field(default=None, max_length=20_000_000)
    max_retries: int = Field(default=3, ge=1, le=10)
    max_duration_sec: int = Field(default=AGENT_DEFAULT_MAX_DURATION_SEC, ge=30, le=86_400)
    max_steps_total: int = Field(default=AGENT_DEFAULT_MAX_STEPS_TOTAL, ge=1, le=1000)
    max_replans: int = Field(default=AGENT_DEFAULT_MAX_REPLANS, ge=0, le=100)

class ExecuteRequest(BaseModel):
    session_id: str = Field(..., min_length=1, max_length=256)
    prompt: str = Field(..., min_length=1, max_length=32_000)
    mode: str = Field(default="auto", pattern=r"^(auto|chat|exec|capability|agent)$")
    capability_mode: str = Field(default="auto", pattern=r"^(auto|respond|clarify|plan|act)$")
    allow_actions: bool = Field(default=False)
    image_base64: Optional[str] = Field(default=None, max_length=20_000_000)
    goal: Optional[str] = Field(default=None, min_length=1, max_length=2_000)
    max_retries: int = Field(default=3, ge=1, le=10)
    max_duration_sec: int = Field(default=AGENT_DEFAULT_MAX_DURATION_SEC, ge=30, le=86_400)
    max_steps_total: int = Field(default=AGENT_DEFAULT_MAX_STEPS_TOTAL, ge=1, le=1000)
    max_replans: int = Field(default=AGENT_DEFAULT_MAX_REPLANS, ge=0, le=100)
    done_criteria: List[str] = Field(default_factory=list, max_length=30)
    dry_run: bool = Field(default=False)
    depends_on: List[str] = Field(default_factory=list)
    shared_context: dict = Field(default_factory=dict)

class ExecuteStreamRequest(BaseModel):
    session_id: str = Field(..., min_length=1, max_length=256)
    prompt: str = Field(..., min_length=1, max_length=32_000)
    mode: str = Field(default="auto", pattern=r"^(auto|chat)$")

class CapabilityFileRequest(BaseModel):
    session_id: str = Field(..., min_length=1, max_length=256)
    path: str = Field(..., min_length=1, max_length=1000)
    prompt: str = Field(default="Analyse ce document et résume l'essentiel.", min_length=1, max_length=32_000)
    mode: str = Field(default="auto", pattern=r"^(auto|respond|clarify|plan|act)$")
    allow_actions: bool = Field(default=False)
    max_chars: int = Field(default=ORION_DOC_EXTRACT_MAX_CHARS, ge=500, le=200_000)
    max_retries: int = Field(default=3, ge=1, le=10)
    max_duration_sec: int = Field(default=AGENT_DEFAULT_MAX_DURATION_SEC, ge=30, le=86_400)
    max_steps_total: int = Field(default=AGENT_DEFAULT_MAX_STEPS_TOTAL, ge=1, le=1000)
    max_replans: int = Field(default=AGENT_DEFAULT_MAX_REPLANS, ge=0, le=100)

class ClickRequest(BaseModel):
    x: int = Field(..., ge=0, le=16_000)
    y: int = Field(..., ge=0, le=16_000)

class MoveRequest(BaseModel):
    x:        int   = Field(..., ge=0, le=16_000)
    y:        int   = Field(..., ge=0, le=16_000)
    duration: float = Field(default=0.2, ge=0.0, le=5.0)

class ScrollRequest(BaseModel):
    x:      int = Field(..., ge=0, le=16_000)
    y:      int = Field(..., ge=0, le=16_000)
    clicks: int = Field(default=3, ge=-50, le=50)

class TypeRequest(BaseModel):
    text:     str   = Field(..., min_length=1, max_length=5_000)
    interval: float = Field(default=0.05, ge=0.0, le=1.0)

class AnalyzeRequest(BaseModel):
    session_id: str = Field(default="desktop", max_length=256)
    prompt:     str = Field(default="Décris ce que tu vois sur cet écran.", max_length=4_000)

class RunRequest(BaseModel):
    cmd:     str   = Field(..., min_length=1, max_length=500)
    timeout: int   = Field(default=30, ge=1, le=60)
    workdir: str   = Field(default=str(ROOT), max_length=500)

class FileReadRequest(BaseModel):
    path:      str = Field(..., min_length=1, max_length=500)
    max_bytes: int = Field(default=100_000, ge=1, le=1_000_000)
    extract: bool = False
    extract_max_chars: int = Field(default=ORION_DOC_EXTRACT_MAX_CHARS, ge=500, le=200_000)

class DocumentIngestRequest(BaseModel):
    path: str = Field(..., min_length=1, max_length=1000)
    recursive: bool = Field(default=True)
    max_files: int = Field(default=200, ge=1, le=5000)
    max_chars_per_file: int = Field(default=ORION_DOC_EXTRACT_MAX_CHARS, ge=500, le=200_000)
    chunk_chars: int = Field(default=1200, ge=200, le=4000)
    chunk_overlap: int = Field(default=150, ge=0, le=1000)
    incremental: bool = Field(default=True)
    force: bool = Field(default=False)
    prune_missing: bool = Field(default=True)

class DocumentSearchRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=1000)
    n_results: int = Field(default=5, ge=1, le=20)
    min_score: float = Field(default=0.3, ge=0.0, le=1.0)
    path_prefix: Optional[str] = Field(default=None, max_length=1000)
    suffix: Optional[str] = Field(default=None, max_length=32)

class FileWriteRequest(BaseModel):
    path:    str  = Field(..., min_length=1, max_length=500)
    content: str  = Field(..., max_length=500_000)
    backup:  bool = True

class ApprovalRequest(BaseModel):
    action: str = Field(..., min_length=1, max_length=64)
    payload: Dict[str, Any] = Field(default_factory=dict)
    summary: str = Field(default="", max_length=500)

class ApprovalDecision(BaseModel):
    note: str = Field(default="", max_length=1000)

class DeliveryAddressRequest(BaseModel):
    first_name: str = Field(default="", max_length=120)
    last_name: str = Field(default="", max_length=120)
    street: str = Field(default="", max_length=300)
    city: str = Field(default="", max_length=120)
    postal_code: str = Field(default="", max_length=32)
    country: str = Field(default="France", max_length=120)


class OutboxCreateRequest(BaseModel):
    kind: str = Field(default="note", min_length=1, max_length=64)
    title: str = Field(default="", max_length=200)
    body: str = Field(default="", max_length=2000)
    source: str = Field(default="api", max_length=64)
    session_id: str = Field(default="", max_length=128)
    importance: int = Field(default=50, ge=0, le=100)
    payload: Dict[str, Any] = Field(default_factory=dict)


class OutboxSeenRequest(BaseModel):
    seen: bool = Field(default=True)


class AutonomyBacklogCreateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    goal: str = Field(..., min_length=1, max_length=4000)
    priority: int = Field(default=50, ge=0, le=100)
    mode: str = Field(default="continuous", pattern=r"^(continuous|oneshot)$")
    cooldown_sec: int = Field(default=ORION_AUTONOMY_COOLDOWN_SEC, ge=30, le=86_400)
    done_criteria: List[str] = Field(default_factory=list, max_length=20)
    metadata: Dict[str, Any] = Field(default_factory=dict)


class AutonomyBacklogUpdateRequest(BaseModel):
    title: Optional[str] = Field(default=None, max_length=200)
    goal: Optional[str] = Field(default=None, max_length=4000)
    priority: Optional[int] = Field(default=None, ge=0, le=100)
    status: Optional[str] = Field(default=None, max_length=32)
    mode: Optional[str] = Field(default=None, pattern=r"^(continuous|oneshot)$")
    cooldown_sec: Optional[int] = Field(default=None, ge=30, le=86_400)
    done_criteria: Optional[List[str]] = Field(default=None, max_length=20)
    metadata: Optional[Dict[str, Any]] = Field(default=None)


class AutonomyStateUpdateRequest(BaseModel):
    enabled: bool = Field(...)


class IdentityUpdateRequest(BaseModel):
    instance_name: Optional[str] = Field(default=None, max_length=120)
    owner_name: Optional[str] = Field(default=None, max_length=120)
    role: Optional[str] = Field(default=None, max_length=200)
    narrative: Optional[str] = Field(default=None, max_length=2000)
    values: Optional[List[str]] = Field(default=None, max_length=12)
    self_notes: Optional[List[str]] = Field(default=None, max_length=20)

# ─── Sécurité shell ──────────────────────────────────────────────────────────

SHELL_WHITELIST = [
    "ls", "cat", "echo", "pwd", "which", "env", "printenv",
    "python", "python3", "pip", "pip3",
    "git", "ollama",
    "ps", "df", "du", "free",
    "curl", "wget",
    "find", "grep", "head", "tail", "wc", "sort", "uniq",
    "mkdir", "touch", "cp", "mv",
    "systemctl status", "journalctl",
    "pytest", "python -m pytest", "python3 -m pytest",
]

SHELL_BLACKLIST_RE = re.compile(
    r'(rm\s+-[rf]|mkfs|dd\s+if=|sudo|su\s|'
    r'chmod\s+[0-7]*7[0-7]*|>\s*/etc|curl[^|]*\|\s*bash|'
    r'wget[^|]*\|\s*bash|eval\s|exec\s|os\.system|subprocess)',
    re.I
)

SHELL_FORBIDDEN_META_RE = re.compile(r"[;&|`]|(\$\()|[<>]|\r|\n")
SHELL_WHITELIST_TOKENS = [tuple(w.split()) for w in SHELL_WHITELIST]

def _command_allowed(cmd: str) -> bool:
    """Valide la commande via préfixes tokenisés (pas de startswith naïf)."""
    if SHELL_FORBIDDEN_META_RE.search(cmd):
        return False
    try:
        argv = shlex.split(cmd, posix=True)
    except ValueError:
        return False
    if not argv:
        return False
    lower = tuple(a.lower() for a in argv)
    return any(
        len(lower) >= len(rule) and lower[:len(rule)] == rule
        for rule in SHELL_WHITELIST_TOKENS
    )

def _command_head(cmd: str) -> str:
    try:
        argv = shlex.split(cmd, posix=True)
    except ValueError:
        return ""
    return argv[0].lower() if argv else ""

def _command_allowed_in_mode(cmd: str) -> bool:
    """Durcit /run en prod: bloque certains binaire risqués."""
    if not STRICT_PROD or ALLOW_UNSAFE_RUN_IN_PROD:
        return True
    head = _command_head(cmd)
    return head not in RUN_BLOCKED_IN_PROD

def _safe_path(path_str: str) -> Path:
    """Résout le chemin et vérifie qu'il reste dans le home."""
    p = Path(path_str).expanduser().resolve()
    try:
        p.relative_to(HOME_DIR)
    except ValueError:
        raise HTTPException(403, f"Chemin hors zone autorisée: {p}")
    return p


_TEXT_LIKE_SUFFIXES = {
    ".txt", ".md", ".rst", ".json", ".jsonl", ".yaml", ".yml", ".toml", ".ini", ".cfg",
    ".csv", ".tsv", ".log", ".py", ".js", ".ts", ".tsx", ".jsx", ".css", ".scss",
    ".html", ".htm", ".xml", ".sql", ".sh", ".bash", ".zsh",
}
_DOCUMENT_INDEXABLE_SUFFIXES = set(_TEXT_LIKE_SUFFIXES) | {".pdf", ".docx", ".xlsx", ".xlsm", ".pptx"}


_MULTI_NEWLINES_RE = re.compile(r"\n{3,}")
_CODE_BLOCK_RE = re.compile(r'```(?:python)?\n(.*?)```', re.DOTALL)

def _document_text_preview(text: str, max_chars: int) -> tuple[str, bool]:
    norm = text.replace("\r\n", "\n").replace("\r", "\n")
    norm = _MULTI_NEWLINES_RE.sub("\n\n", norm).strip()
    truncated = len(norm) > max_chars
    return norm[:max_chars], truncated


def _extract_document_text(path: Path, max_chars: int = ORION_DOC_EXTRACT_MAX_CHARS) -> Dict[str, Any]:
    suffix = path.suffix.lower()
    size = path.stat().st_size
    meta: Dict[str, Any] = {
        "path": str(path),
        "name": path.name,
        "suffix": suffix,
        "size": size,
        "extractor": "",
    }

    def _finalize(
        text: str,
        extractor: str,
        extra: Optional[Dict[str, Any]] = None,
        *,
        truncated_hint: bool = False,
    ) -> Dict[str, Any]:
        clean, truncated = _document_text_preview(text, max_chars=max_chars)
        payload = {
            **meta,
            "extractor": extractor,
            "text": clean,
            "preview": clean[:4000],
            "chars": len(clean),
            "truncated": truncated or truncated_hint,
        }
        if extra:
            payload.update(extra)
        return payload

    if suffix in _TEXT_LIKE_SUFFIXES:
        byte_limit = min(size, max(max_chars * 4 + 4096, 8192))
        with path.open("rb") as f:
            raw = f.read(byte_limit)
        if b"\x00" in raw[:4096]:
            raise HTTPException(415, f"Fichier binaire non supporté pour extraction texte: {path.name}")
        return _finalize(
            raw.decode(errors="replace"),
            "plain_text",
            truncated_hint=size > byte_limit,
        )

    if suffix == ".pdf":
        try:
            from PyPDF2 import PdfReader  # type: ignore
        except Exception:
            raise HTTPException(503, "Extraction PDF indisponible (PyPDF2 manquant)")
        try:
            reader = PdfReader(str(path))
            parts: List[str] = []
            for page in reader.pages:
                with suppress(Exception):
                    parts.append(page.extract_text() or "")
                if sum(len(p) for p in parts) >= max_chars * 2:
                    break
            return _finalize("\n\n".join(parts), "pdf", {"pages": len(reader.pages)})
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(500, f"Extraction PDF: {e}")

    if suffix == ".docx":
        try:
            from docx import Document  # type: ignore
        except Exception:
            raise HTTPException(503, "Extraction DOCX indisponible (python-docx manquant)")
        try:
            doc = Document(str(path))
            parts = [p.text for p in doc.paragraphs if p.text.strip()]
            return _finalize("\n".join(parts), "docx")
        except Exception as e:
            raise HTTPException(500, f"Extraction DOCX: {e}")

    if suffix in {".xlsx", ".xlsm"}:
        try:
            from openpyxl import load_workbook  # type: ignore
        except Exception:
            raise HTTPException(503, "Extraction XLSX indisponible (openpyxl manquant)")
        try:
            wb = load_workbook(filename=str(path), read_only=True, data_only=True)
            parts: List[str] = []
            for sheet in wb.worksheets[:10]:
                parts.append(f"[Feuille] {sheet.title}")
                row_count = 0
                for row in sheet.iter_rows(values_only=True):
                    cells = [str(v).strip() for v in row if v is not None and str(v).strip()]
                    if cells:
                        parts.append(" | ".join(cells[:20]))
                        row_count += 1
                    if row_count >= 200 or sum(len(p) for p in parts) >= max_chars * 2:
                        break
                if sum(len(p) for p in parts) >= max_chars * 2:
                    break
            return _finalize("\n".join(parts), "xlsx", {"sheets": len(wb.worksheets)})
        except Exception as e:
            raise HTTPException(500, f"Extraction XLSX: {e}")

    if suffix == ".pptx":
        try:
            from pptx import Presentation  # type: ignore
        except Exception:
            raise HTTPException(503, "Extraction PPTX indisponible (python-pptx manquant)")
        try:
            prs = Presentation(str(path))
            parts: List[str] = []
            for idx, slide in enumerate(list(prs.slides)[:50], start=1):
                slide_texts: List[str] = []
                for shape in slide.shapes:
                    text = getattr(shape, "text", "")
                    if text and str(text).strip():
                        slide_texts.append(str(text).strip())
                if slide_texts:
                    parts.append(f"[Slide {idx}] " + " | ".join(slide_texts))
                if sum(len(p) for p in parts) >= max_chars * 2:
                    break
            return _finalize("\n".join(parts), "pptx", {"slides": len(prs.slides)})
        except Exception as e:
            raise HTTPException(500, f"Extraction PPTX: {e}")

    raw = path.read_bytes()
    if b"\x00" in raw[:4096]:
        raise HTTPException(415, f"Type de fichier non supporté pour extraction texte: {path.name}")
    return _finalize(raw.decode(errors="replace"), "fallback_text")


def _read_file_snapshot(
    path: Path,
    max_bytes: int,
    *,
    extract: bool = False,
    extract_max_chars: int = ORION_DOC_EXTRACT_MAX_CHARS,
) -> Dict[str, Any]:
    size = path.stat().st_size
    with path.open("rb") as f:
        content = f.read(max_bytes)
    return {
        "path": str(path),
        "size": size,
        "truncated": size > max_bytes,
        "content": content.decode(errors="replace"),
        "extracted": _extract_document_text(path, max_chars=extract_max_chars) if extract else None,
    }


def _document_index_state_default() -> Dict[str, Any]:
    return {"version": 1, "updated_at": "", "files": {}}


def _load_document_index_state_sync() -> Dict[str, Any]:
    path = DOCUMENT_INDEX_STATE_FILE
    if not path.exists():
        return _document_index_state_default()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return _document_index_state_default()
    if not isinstance(payload, dict):
        return _document_index_state_default()
    files = payload.get("files")
    if not isinstance(files, dict):
        payload["files"] = {}
    payload.setdefault("version", 1)
    payload.setdefault("updated_at", "")
    return payload


def _save_document_index_state_sync(state: Dict[str, Any]) -> None:
    path = DOCUMENT_INDEX_STATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _document_file_signature(path: Path) -> Dict[str, Any]:
    st = path.stat()
    resolved = path.resolve()
    return {
        "source_id": str(resolved),
        "resolved_path": str(resolved),
        "path": str(path),
        "name": path.name,
        "suffix": path.suffix.lower(),
        "size": int(st.st_size),
        "mtime_ns": int(st.st_mtime_ns),
    }


def _chunk_document_for_semantic(text: str, chunk_chars: int, chunk_overlap: int) -> List[str]:
    if chunk_overlap >= chunk_chars:
        raise HTTPException(422, "chunk_overlap doit être strictement inférieur à chunk_chars")
    norm = text.replace("\r\n", "\n").replace("\r", "\n")
    norm = _MULTI_NEWLINES_RE.sub("\n\n", norm).strip()
    if not norm:
        return []
    step = max(chunk_chars - chunk_overlap, 1)
    chunks: List[str] = []
    for start in range(0, len(norm), step):
        chunk = norm[start:start + chunk_chars].strip()
        if not chunk:
            continue
        if chunks and len(chunk) < 120:
            merged = f"{chunks[-1]}\n{chunk}".strip()
            if len(merged) <= chunk_chars:
                chunks[-1] = merged
                if start + chunk_chars >= len(norm):
                    break
                continue
        if not chunks or chunk != chunks[-1]:
            chunks.append(chunk)
        if start + chunk_chars >= len(norm):
            break
    return chunks


def _list_document_candidates(path: Path, recursive: bool, max_files: int) -> List[Path]:
    if path.is_file():
        return [path] if path.suffix.lower() in _DOCUMENT_INDEXABLE_SUFFIXES else []
    walker = path.rglob("*") if recursive else path.glob("*")
    out: List[Path] = []
    for child in sorted(walker):
        if not child.is_file():
            continue
        if child.suffix.lower() not in _DOCUMENT_INDEXABLE_SUFFIXES:
            continue
        out.append(child)
        if len(out) >= max_files:
            break
    return out


def _ingest_document_corpus_sync(
    path: Path,
    *,
    recursive: bool,
    max_files: int,
    max_chars_per_file: int,
    chunk_chars: int,
    chunk_overlap: int,
    incremental: bool = True,
    force: bool = False,
    prune_missing: bool = True,
) -> Dict[str, Any]:
    if semantic_memory is None or not semantic_memory.available:
        raise HTTPException(503, "Mémoire sémantique non disponible — pip install chromadb sentence-transformers")
    candidates = _list_document_candidates(path, recursive=recursive, max_files=max_files)
    if path.is_file() and not candidates:
        raise HTTPException(415, f"Type de fichier non supporté pour indexation: {path.name}")
    state = _load_document_index_state_sync()
    files_state = state.get("files")
    if not isinstance(files_state, dict):
        files_state = {}
        state["files"] = files_state
    root_resolved = str(path.resolve())
    root_prefix = root_resolved + os.sep
    seen_sources: set[str] = set()
    summary: Dict[str, Any] = {
        "root": str(path),
        "recursive": recursive,
        "requested_max_files": max_files,
        "incremental": incremental,
        "force": force,
        "prune_missing": prune_missing,
        "scanned": len(candidates),
        "indexed_files": 0,
        "indexed_chunks": 0,
        "skipped_empty": 0,
        "skipped_unchanged": 0,
        "removed_files": 0,
        "removed_chunks": 0,
        "errors": [],
        "items": [],
    }
    for child in candidates:
        try:
            sig = _document_file_signature(child)
            source_id = str(sig["source_id"])
            seen_sources.add(source_id)
            prev = files_state.get(source_id) if isinstance(files_state.get(source_id), dict) else None
            if incremental and not force and prev is not None:
                if int(prev.get("mtime_ns", -1)) == int(sig["mtime_ns"]) and int(prev.get("size", -1)) == int(sig["size"]):
                    summary["skipped_unchanged"] += 1
                    continue
            extracted = _extract_document_text(child, max_chars=max_chars_per_file)
            text = str(extracted.get("text", "")).strip()
            if not text:
                summary["skipped_empty"] += 1
                continue
            chunks = _chunk_document_for_semantic(text, chunk_chars, chunk_overlap)
            if not chunks:
                summary["skipped_empty"] += 1
                continue
            ok = semantic_memory.add_document(
                source_id=source_id,
                path=str(child),
                title=child.name,
                chunks=chunks,
            )
            if not ok:
                raise RuntimeError("indexation sémantique impossible")
            indexed_at = datetime.now(timezone.utc).isoformat()
            files_state[source_id] = {
                **sig,
                "extractor": str(extracted.get("extractor", "")),
                "chars": int(extracted.get("chars", 0) or 0),
                "chunks": len(chunks),
                "indexed_at": indexed_at,
            }
            summary["indexed_files"] += 1
            summary["indexed_chunks"] += len(chunks)
            if len(summary["items"]) < 50:
                summary["items"].append(
                    {
                        "path": str(child),
                        "extractor": extracted.get("extractor", ""),
                        "chars": extracted.get("chars", 0),
                        "chunks": len(chunks),
                    }
                )
        except HTTPException as e:
            if len(summary["errors"]) < 50:
                summary["errors"].append(
                    {
                        "path": str(child),
                        "status_code": e.status_code,
                        "detail": e.detail,
                    }
                )
        except Exception as e:
            if len(summary["errors"]) < 50:
                summary["errors"].append(
                    {
                        "path": str(child),
                        "detail": f"{type(e).__name__}: {e}",
                    }
                )
    if prune_missing and path.is_dir():
        stale_sources: List[str] = []
        for source_id, row in list(files_state.items()):
            if not isinstance(row, dict):
                continue
            resolved_path = str(row.get("resolved_path", source_id))
            if not (resolved_path == root_resolved or resolved_path.startswith(root_prefix)):
                continue
            if source_id in seen_sources:
                continue
            stale_sources.append(source_id)
        for source_id in stale_sources:
            previous = files_state.pop(source_id, {})
            with suppress(Exception):
                semantic_memory.delete_document(source_id)
            summary["removed_files"] += 1
            summary["removed_chunks"] += int((previous or {}).get("chunks", 0) or 0)
    state["updated_at"] = datetime.now(timezone.utc).isoformat()
    _save_document_index_state_sync(state)
    summary["count"] = summary["indexed_files"]
    summary["semantic"] = semantic_memory.stats()
    return summary

# ─── Endpoints ────────────────────────────────────────────────────────────────

async def _chat_process_impl(m: Msg, *, exec_mode: bool = False) -> Dict[str, Any]:
    acquired = await _acquire_chat_slot()
    if not acquired:
        raise HTTPException(429, "Serveur saturé, réessaie dans quelques secondes")
    try:
        if exec_mode:
            return await orion.process_with_code_exec(m.session_id, m.prompt)
        return await orion.process(m.session_id, m.prompt)
    finally:
        _CHAT_REQ_SEM.release()


def _mark_legacy_chat_response(resp: Response, replacement_path: str):
    resp.headers["Deprecation"] = "true"
    resp.headers["X-Orion-Legacy-Route"] = "true"
    resp.headers["Link"] = f'<{replacement_path}>; rel="successor-version"'


async def _chat_stream_impl(m: Msg) -> StreamingResponse:
    acquired = await _acquire_chat_slot()
    if not acquired:
        raise HTTPException(429, "Serveur saturé, réessaie dans quelques secondes")

    async def event_gen():
        try:
            async for chunk in orion.process_stream(m.session_id, m.prompt):
                yield f"data: {chunk}\n\n"
        finally:
            _CHAT_REQ_SEM.release()
    return StreamingResponse(event_gen(), media_type="text/event-stream")


@app.post("/chat", deprecated=True)
async def chat(
    m: Msg,
    response: Response,
    _: None = Depends(require_chat_access),
):
    _mark_legacy_chat_response(response, "/execute")
    return await _chat_process_impl(m, exec_mode=False)

@app.post("/chat/exec", deprecated=True)
async def chat_exec(
    m: Msg,
    response: Response,
    _: None = Depends(require_chat_access),
):
    _mark_legacy_chat_response(response, "/execute")
    return await _chat_process_impl(m, exec_mode=True)

@app.post("/chat/stream", deprecated=True)
async def chat_stream(
    m: Msg,
    response: Response,
    _: None = Depends(require_chat_access),
):
    _mark_legacy_chat_response(response, "/execute/stream")
    stream_resp = await _chat_stream_impl(m)
    _mark_legacy_chat_response(stream_resp, "/execute/stream")
    return stream_resp

async def _capability_run_impl(
    req: CapabilityRunRequest,
    request: Request,
    x_orion_approval: str = "",
) -> Dict[str, Any]:
    if req.allow_actions:
        await _enforce_sensitive_rate_limit(request)
        await _enforce_sensitive_budget(request)
        await _require_action_approval(
            request=request,
            action="capability_run",
            payload={
                "mode": req.mode,
                "prompt": req.prompt[:240],
                "max_retries": req.max_retries,
                "max_duration_sec": req.max_duration_sec,
                "max_steps_total": req.max_steps_total,
                "max_replans": req.max_replans,
            },
            approval_id=x_orion_approval.strip(),
        )
    return await orion.capability_run(
        session_id=req.session_id,
        prompt=req.prompt,
        mode_hint=req.mode,
        allow_actions=req.allow_actions,
        image_base64=req.image_base64,
        max_retries=req.max_retries,
        max_duration_sec=req.max_duration_sec,
        max_steps_total=req.max_steps_total,
        max_replans=req.max_replans,
    )


@app.post("/capability/run")
async def capability_run(
    req: CapabilityRunRequest,
    request: Request,
    x_orion_approval: str = Header(default=""),
    _: None = Depends(require_chat_access),
):
    return await _capability_run_impl(req, request, x_orion_approval.strip())

@app.get("/capability/traces")
async def capability_traces(
    limit: int = Query(default=50, ge=1, le=500),
    session_id: str = Query(default="", max_length=256),
    mode: str = Query(default="", max_length=32),
    outcome: str = Query(default="", max_length=32),
    source: str = Query(default="", max_length=64),
    path_contains: str = Query(default="", max_length=500),
    _: None = Depends(require_sensitive_access),
):
    scan_limit = min(max(limit * 5, 200), 2000)
    data = await _jsonl_tail_cached(CAPABILITY_TRACE_LOG, limit=scan_limit, cap=5000, include_total=True)
    items = list(data.get("items", []))
    if session_id:
        items = [row for row in items if str(row.get("session_id", "")) == session_id]
    if mode:
        items = [row for row in items if str((row.get("decision") or {}).get("mode", "")) == mode]
    if outcome:
        items = [row for row in items if str(row.get("outcome", "")) == outcome]
    if source:
        items = [row for row in items if str((row.get("context") or {}).get("source", "")) == source]
    if path_contains:
        needle = path_contains.strip().lower()
        items = [row for row in items if needle in str((row.get("context") or {}).get("path", "")).lower()]
    items = items[-limit:]
    return {"count": len(items), "items": items, "total_scanned": data.get("total", len(items))}

@app.post("/capability/file")
async def capability_file(
    req: CapabilityFileRequest,
    request: Request,
    x_orion_approval: str = Header(default=""),
    _: None = Depends(require_chat_access),
):
    path = _safe_path(req.path)
    if not path.exists():
        raise HTTPException(404, f"Fichier non trouvé: {path}")
    if not path.is_file():
        raise HTTPException(400, f"Chemin n'est pas un fichier: {path}")
    if req.allow_actions:
        await _enforce_sensitive_rate_limit(request)
        await _enforce_sensitive_budget(request)
        await _require_action_approval(
            request=request,
            action="capability_run",
            payload={
                "mode": req.mode,
                "path": str(path),
                "prompt": req.prompt[:240],
                "max_retries": req.max_retries,
                "max_duration_sec": req.max_duration_sec,
                "max_steps_total": req.max_steps_total,
                "max_replans": req.max_replans,
            },
            approval_id=x_orion_approval.strip(),
        )
    return await orion.capability_file(
        session_id=req.session_id,
        path=path,
        prompt=req.prompt,
        mode_hint=req.mode,
        allow_actions=req.allow_actions,
        max_chars=req.max_chars,
        max_retries=req.max_retries,
        max_duration_sec=req.max_duration_sec,
        max_steps_total=req.max_steps_total,
        max_replans=req.max_replans,
    )

@app.get("/live")
async def live():
    return {
        "alive": True,
        "version": state["version"],
        "mode": ORION_MODE,
        "uptime_sec": int(time.monotonic() - _BOOT_TS),
    }


@app.get("/metrics")
async def metrics():
    """Métriques par modèle : requêtes, erreurs, latence moyenne/max."""
    uptime = int(time.monotonic() - _BOOT_TS)
    by_model = {}
    async with _METRICS_LOCK:
        for model, m in _RUNTIME_METRICS["by_model"].items():
            ok_reqs = m["requests"] - m["errors"]
            by_model[model] = {
                "requests": m["requests"],
                "errors": m["errors"],
                "avg_ms": int(m["total_ms"] / ok_reqs) if ok_reqs > 0 else 0,
                "max_ms": m["max_ms"],
                "error_rate": round(m["errors"] / m["requests"], 3) if m["requests"] > 0 else 0.0,
            }
    return {
        "uptime_sec": uptime,
        "requests_total": int(_RUNTIME_METRICS["requests_total"]),
        "errors_total": int(_RUNTIME_METRICS["errors_total"]),
        "ollama_circuit": _ollama_breaker.state(),
        "by_model": by_model,
    }

@app.get("/ready")
async def ready(deep: bool = Query(False)):
    issues: List[str] = []
    optional_missing: List[str] = []
    models: List[str] = []
    if KILL_SWITCH.exists():
        issues.append("kill_switch_active")
    if not config.models:
        issues.append("config_models_empty")
    if REQUIRE_KEY_FOR_SENSITIVE and not _runtime_orion_api_key():
        issues.append("orion_key_missing_strict_mode")
    if deep:
        models = await client.list_models(force_refresh=True)
        if not models:
            issues.append("ollama_unreachable_or_empty")
        else:
            required = [
                spec.name
                for key, spec in config.models.items()
                if key not in OPTIONAL_MODEL_KEYS
            ]
            optional = [
                spec.name
                for key, spec in config.models.items()
                if key in OPTIONAL_MODEL_KEYS
            ]
            missing_required = sorted({m for m in required if m not in models})
            optional_missing = sorted({m for m in optional if m not in models})
            if missing_required:
                issues.append(f"models_missing:{','.join(missing_required[:5])}")
    return {
        "ready": len(issues) == 0,
        "issues": issues,
        "optional_missing_models": optional_missing if deep else [],
        "mode": ORION_MODE,
        "strict_prod": STRICT_PROD,
        "uptime_sec": int(time.monotonic() - _BOOT_TS),
        "ollama_base": ORION_OLLAMA_BASE,
        "ollama_remote": not ORION_OLLAMA_BASE.startswith("http://127.0.0.1"),
        "ollama_circuit": _ollama_breaker.state(),
        "ollama_models_count": len(models) if deep else None,
    }


@app.post("/kill")
async def kill_enable(_: None = Depends(require_sensitive_access)):
    try:
        KILL_SWITCH.touch(exist_ok=True)
    except Exception as e:
        raise HTTPException(500, f"Impossible d'activer kill switch: {e}")
    return {"kill_switch": True}


@app.delete("/kill")
async def kill_disable(_: None = Depends(require_sensitive_access)):
    try:
        with suppress(FileNotFoundError):
            KILL_SWITCH.unlink()
    except Exception as e:
        raise HTTPException(500, f"Impossible de désactiver kill switch: {e}")
    return {"kill_switch": False}

@app.get("/ops/metrics")
async def ops_metrics():
    async with _METRICS_LOCK:
        by_path = {}
        for path, d in _RUNTIME_METRICS["by_path"].items():
            c = int(d.get("count", 0))
            lat_total = int(d.get("lat_ms_total", 0))
            by_path[path] = {
                "count": c,
                "errors": int(d.get("errors", 0)),
                "avg_latency_ms": int(lat_total / c) if c else 0,
            }
        payload = {
            "uptime_sec": int(time.monotonic() - _BOOT_TS),
            "requests_total": int(_RUNTIME_METRICS["requests_total"]),
            "requests_in_flight": int(_RUNTIME_METRICS["requests_in_flight"]),
            "errors_total": int(_RUNTIME_METRICS["errors_total"]),
            "last_error": str(_RUNTIME_METRICS["last_error"]),
            "last_error_ts": str(_RUNTIME_METRICS["last_error_ts"]),
            "by_path": by_path,
        }
    payload["agent_running"] = _running_agent_count()
    payload["agent_max_running"] = AGENT_MAX_RUNNING
    payload["semantic_available"] = bool(semantic_memory and semantic_memory.available)
    return payload

@app.get("/ops/metrics/prometheus", response_class=PlainTextResponse)
async def ops_metrics_prometheus():
    m = await ops_metrics()
    lines = [
        "# HELP orion_uptime_seconds Orion uptime in seconds",
        "# TYPE orion_uptime_seconds gauge",
        f'orion_uptime_seconds {int(m.get("uptime_sec", 0))}',
        "# HELP orion_requests_total Total HTTP requests seen by Orion",
        "# TYPE orion_requests_total counter",
        f'orion_requests_total {int(m.get("requests_total", 0))}',
        "# HELP orion_errors_total Total HTTP 5xx seen by Orion",
        "# TYPE orion_errors_total counter",
        f'orion_errors_total {int(m.get("errors_total", 0))}',
        "# HELP orion_requests_in_flight Current in-flight requests",
        "# TYPE orion_requests_in_flight gauge",
        f'orion_requests_in_flight {int(m.get("requests_in_flight", 0))}',
        "# HELP orion_agent_running Current running autonomous agent tasks",
        "# TYPE orion_agent_running gauge",
        f'orion_agent_running {int(m.get("agent_running", 0))}',
    ]
    by_path = m.get("by_path", {})
    if isinstance(by_path, dict):
        for path, row in by_path.items():
            path_label = str(path).replace("\\", "\\\\").replace('"', '\\"')
            count = int((row or {}).get("count", 0))
            errs = int((row or {}).get("errors", 0))
            lat = int((row or {}).get("avg_latency_ms", 0))
            lines.append(f'orion_path_requests_total{{path="{path_label}"}} {count}')
            lines.append(f'orion_path_errors_total{{path="{path_label}"}} {errs}')
            lines.append(f'orion_path_latency_avg_ms{{path="{path_label}"}} {lat}')
    lines.append("")
    return "\n".join(lines)


@app.get("/ops/sensors")
async def ops_sensors():
    return await _ops_sensors_payload()


@app.get("/ops/sensors/prometheus", response_class=PlainTextResponse)
async def ops_sensors_prometheus():
    payload = await _ops_sensors_payload()
    sensors = payload.get("sensors", [])
    summary = payload.get("summary", {})
    status_map = {"ok": 0, "warning": 1, "critical": 2, "unknown": 3}
    lines = [
        "# HELP orion_sensors_total Total number of configured sensors",
        "# TYPE orion_sensors_total gauge",
        f'orion_sensors_total {int(summary.get("total", 0))}',
    ]
    for st in ("ok", "warning", "critical", "unknown"):
        lines.append(f'orion_sensors_status_total{{status="{st}"}} {int(summary.get(st, 0))}')
    for row in sensors:
        sensor_id = str(row.get("id", "")).replace("\\", "\\\\").replace('"', '\\"')
        component = str(row.get("component", "")).replace("\\", "\\\\").replace('"', '\\"')
        kind = str(row.get("type", "")).replace("\\", "\\\\").replace('"', '\\"')
        status = str(row.get("status", "unknown"))
        value_raw = row.get("value")
        value = float(value_raw) if isinstance(value_raw, (int, float)) else 0.0
        severity = status_map.get(status, 3)
        lines.append(
            f'orion_sensor_value{{sensor_id="{sensor_id}",component="{component}",kind="{kind}"}} {value}'
        )
        lines.append(
            f'orion_sensor_status{{sensor_id="{sensor_id}",component="{component}",status="{status}"}} {severity}'
        )
    lines.append("")
    return "\n".join(lines)

@app.get("/ops/errors")
async def ops_errors(limit: int = Query(default=50, ge=1, le=200)):
    data = await _jsonl_tail_cached(ERROR_LOG, limit=limit, cap=200, include_total=True)
    return {"errors": data["items"], "total": data["total"]}

@app.get("/ops/cache_stats")
async def ops_cache_stats():
    stats = response_cache.stats()
    return stats

@app.delete("/ops/cache")
async def ops_cache_clear(_: None = Depends(require_sensitive_access)):
    deleted = await response_cache.invalidate()
    return {"deleted": deleted}

# ─── OrionSelfDoctor ──────────────────────────────────────────────────────────

class OrionSelfDoctor:
    """Diagnostics et auto-corrections d'Orion."""

    def __init__(self):
        self._cache_ttl_sec = ORION_DIAGNOSE_CACHE_SEC
        self._cache_ts = 0.0
        self._cache_checks: List[Dict[str, Any]] = []
        self._lock = asyncio.Lock()

    async def check_ollama(self) -> Dict:
        try:
            t0 = time.monotonic()
            async with httpx.AsyncClient(timeout=5) as c:
                r = await c.get(f"{ORION_OLLAMA_BASE}/api/tags")
                r.raise_for_status()
            latency_ms = int((time.monotonic() - t0) * 1000)
            return {"ok": True, "name": "ollama", "message": f"Joignable ({latency_ms}ms)", "severity": "info"}
        except Exception as e:
            return {"ok": False, "name": "ollama", "message": str(e), "severity": "critical"}

    async def check_disk_space(self) -> Dict:
        try:
            usage = shutil.disk_usage(str(ROOT))
            free_mb = usage.free // 1_000_000
            if free_mb < 200:
                return {"ok": False, "name": "disk", "message": f"Espace critique: {free_mb} Mo libres", "severity": "critical"}
            if free_mb < 500:
                return {"ok": False, "name": "disk", "message": f"Espace faible: {free_mb} Mo libres", "severity": "warning"}
            return {"ok": True, "name": "disk", "message": f"{free_mb} Mo libres", "severity": "info"}
        except Exception as e:
            return {"ok": False, "name": "disk", "message": str(e), "severity": "warning"}

    async def check_memory_db(self) -> Dict:
        if conv_store is None or not conv_store.available:
            return {"ok": True, "name": "memory_db", "message": "SQLite non configuré", "severity": "info"}
        try:
            stats = conv_store.stats()
            size_mb = stats.get("db_size_mb", 0)
            if size_mb > 500:
                return {"ok": False, "name": "memory_db", "message": f"DB volumineuse: {size_mb} Mo", "severity": "warning"}
            return {"ok": True, "name": "memory_db", "message": f"{stats.get('exchanges', 0)} échanges, {size_mb} Mo", "severity": "info"}
        except Exception as e:
            return {"ok": False, "name": "memory_db", "message": str(e), "severity": "warning"}

    async def check_agent_stuck(self) -> Dict:
        if task_store is None:
            return {"ok": True, "name": "agent_stuck", "message": "Agent non configuré", "severity": "info"}
        try:
            stuck = []
            now_t = time.time()
            for t in task_store.list_all():
                if t.get("status") != "running":
                    continue
                updated = t.get("updated_at", "")
                if not updated:
                    continue
                try:
                    dt = datetime.fromisoformat(updated.replace("Z", "+00:00"))
                    age_min = (now_t - dt.timestamp()) / 60
                    if age_min > 30:
                        stuck.append(t["id"])
                except Exception:
                    pass
            if stuck:
                return {"ok": False, "name": "agent_stuck",
                        "message": f"{len(stuck)} tâche(s) bloquée(s) > 30min",
                        "severity": "warning", "stuck_ids": stuck}
            return {"ok": True, "name": "agent_stuck", "message": "Aucune tâche bloquée", "severity": "info"}
        except Exception as e:
            return {"ok": False, "name": "agent_stuck", "message": str(e), "severity": "warning"}

    async def check_error_rate(self) -> Dict:
        total = _RUNTIME_METRICS.get("requests_total", 0)
        errors = _RUNTIME_METRICS.get("errors_total", 0)
        if total < 10:
            return {"ok": True, "name": "error_rate", "message": "Trop peu de requêtes pour évaluer", "severity": "info"}
        rate = errors / total
        if rate > 0.2:
            return {"ok": False, "name": "error_rate", "message": f"Taux d'erreur élevé: {rate:.1%}", "severity": "warning"}
        return {"ok": True, "name": "error_rate", "message": f"Taux d'erreur: {rate:.1%}", "severity": "info"}

    async def check_kill_switch(self) -> Dict:
        if KILL_SWITCH.exists():
            return {"ok": False, "name": "kill_switch", "message": "Kill switch ACTIF", "severity": "warning"}
        return {"ok": True, "name": "kill_switch", "message": "Inactif", "severity": "info"}

    async def check_models(self) -> Dict:
        try:
            available = await client.list_models()
            required = {
                spec.name for key, spec in config.models.items()
                if key not in OPTIONAL_MODEL_KEYS
            }
            optional = {
                spec.name for key, spec in config.models.items()
                if key in OPTIONAL_MODEL_KEYS
            }
            missing_required = sorted(m for m in required if m not in available)
            missing_optional = sorted(m for m in optional if m not in available)
            if missing_required:
                return {"ok": False, "name": "models",
                        "message": f"Modèles requis absents: {', '.join(missing_required)}",
                        "severity": "warning", "missing": missing_required}
            msg = f"{len(available)} modèles disponibles"
            if missing_optional:
                msg += f" (optionnels absents: {', '.join(missing_optional)})"
            return {
                "ok": True,
                "name": "models",
                "message": msg,
                "severity": "info",
                "missing_optional": missing_optional,
            }
        except Exception as e:
            return {"ok": False, "name": "models", "message": str(e), "severity": "warning"}

    async def check_ollama_tunnel(self) -> Dict:
        """Vérifie que le tunnel SSH Ollama est actif (si ORION_OLLAMA_BASE est distant)."""
        is_remote = not ORION_OLLAMA_BASE.startswith("http://127.0.0.1")
        if not is_remote:
            return {"ok": True, "name": "ollama_tunnel", "message": "Local (pas de tunnel)", "severity": "info"}
        try:
            t0 = time.monotonic()
            async with httpx.AsyncClient(timeout=5) as c:
                r = await c.get(f"{ORION_OLLAMA_BASE}/api/tags")
                r.raise_for_status()
            latency_ms = int((time.monotonic() - t0) * 1000)
            return {"ok": True, "name": "ollama_tunnel", "message": f"Tunnel actif ({latency_ms}ms) → {ORION_OLLAMA_BASE}", "severity": "info"}
        except Exception as e:
            return {"ok": False, "name": "ollama_tunnel", "message": f"Tunnel coupé ({ORION_OLLAMA_BASE}): {e}", "severity": "critical"}

    async def check_runtime_pressure(self) -> Dict:
        state = await _update_runtime_adaptive_state(force=True)
        mode = str(state.get("mode", "nominal"))
        if mode == "high_load":
            return {
                "ok": False,
                "name": "runtime_pressure",
                "message": (
                    f"Charge élevée: load={float(state.get('load_ratio', 0.0)):.2f}, "
                    f"swap={float(state.get('swap_ratio', 0.0)):.1%}, "
                    f"mem_dispo={float(state.get('mem_available_ratio', 1.0)):.1%}, "
                    f"/chat_avg={int(state.get('chat_avg_ms', 0))}ms"
                ),
                "severity": "warning",
            }
        return {
            "ok": True,
            "name": "runtime_pressure",
            "message": "Pression runtime nominale",
            "severity": "info",
        }

    async def diagnose(self, force: bool = False) -> List[Dict]:
        now_t = time.monotonic()
        if (
            not force
            and self._cache_ttl_sec > 0
            and self._cache_checks
            and (now_t - self._cache_ts) < self._cache_ttl_sec
        ):
            return [dict(c) for c in self._cache_checks]
        async with self._lock:
            now_t = time.monotonic()
            if (
                not force
                and self._cache_ttl_sec > 0
                and self._cache_checks
                and (now_t - self._cache_ts) < self._cache_ttl_sec
            ):
                return [dict(c) for c in self._cache_checks]
            checks = await asyncio.gather(
                self.check_ollama(),
                self.check_disk_space(),
                self.check_memory_db(),
                self.check_agent_stuck(),
                self.check_error_rate(),
                self.check_kill_switch(),
                self.check_models(),
                self.check_runtime_pressure(),
                self.check_ollama_tunnel(),
                return_exceptions=False,
            )
            self._cache_checks = [dict(c) for c in checks]
            self._cache_ts = now_t
            return [dict(c) for c in self._cache_checks]

    async def heal(self, checks: List[Dict]):
        """Auto-corrections pour les problèmes détectables."""
        for c in checks:
            if not c.get("ok"):
                name = c.get("name")
                # Agent stuck → forcer failed
                if name == "agent_stuck" and task_store is not None:
                    for tid in c.get("stuck_ids", []):
                        task = task_store.load(tid)
                        if task and task.status == "running":
                            task.status = "failed"
                            task.error  = "Auto-healed: stuck > 30min"
                            task_store.save(task)
                # Disk critique → rotation immédiate
                if name == "disk" and c.get("severity") == "critical":
                    _detach_background_task(asyncio.create_task(_task_rotate_journal()), "rotate_journal")
                # Semantic memory corrompue → désactiver
                if name == "memory_db" and semantic_memory is not None:
                    pass  # SQLite se gère seul


self_doctor = OrionSelfDoctor()


async def _task_self_doctor():
    """Diagnostic auto toutes les 10min."""
    checks = await self_doctor.diagnose(force=True)
    await self_doctor.heal(checks)
    critical = [c for c in checks if not c.get("ok") and c.get("severity") == "critical"]
    warnings  = [c for c in checks if not c.get("ok") and c.get("severity") == "warning"]
    if critical:
        await _notify_agent(
            "Orion — problème critique",
            ", ".join(c["message"] for c in critical),
            "error",
        )
    if len(warnings) >= 3:
        log_error("self_doctor", f"{len(warnings)} warnings simultanés")


@app.get("/ops/diagnose")
async def ops_diagnose():
    checks = await self_doctor.diagnose()
    return {"checks": checks, "ts": datetime.now(timezone.utc).isoformat()}

@app.get("/ops/diagnose/quick")
async def ops_diagnose_quick():
    checks = await self_doctor.diagnose()
    issues = [c for c in checks if not c.get("ok")]
    return {"issues": issues, "count": len(issues), "ts": datetime.now(timezone.utc).isoformat()}

# ─── Planification NLP ───────────────────────────────────────────────────────

class NLPScheduleParser:
    """Parse une demande de planification en langage naturel (FR + EN)."""

    _PERIODIC = re.compile(
        r'(?:chaque|tous\s+les?|every|each)\s+'
        r'(?:(\d+)\s+)?'
        r'(seconde?s?|minute?s?|heure?s?|jour?s?|heur[es]?|min(?:ute)?s?|sec(?:onde)?s?|hour?s?|day?s?)',
        re.I,
    )
    _ONCE_AT = re.compile(
        r'(?:à|at|a)\s+(\d{1,2})(?::(\d{2}))?\s*(?:h(?:eure?s?)?)?',
        re.I,
    )
    _DAILY = re.compile(r'\b(?:chaque\s+jour|quotidien|daily|tous\s+les\s+jours)\b', re.I)
    _TOMORROW = re.compile(r'\b(?:demain|tomorrow)\b', re.I)
    _UNIT_SEC = {
        "seconde": 1, "secondes": 1, "sec": 1, "secs": 1,
        "minute": 60, "minutes": 60, "min": 60, "mins": 60,
        "heure": 3600, "heures": 3600, "hour": 3600, "hours": 3600, "heur": 3600,
        "jour": 86400, "jours": 86400, "day": 86400, "days": 86400,
    }

    def parse(self, text: str) -> Dict:
        text_l = text.lower().strip()

        # Daily explicite (prioritaire sur périodique)
        if self._DAILY.search(text_l):
            m_at = self._ONCE_AT.search(text_l)
            if m_at:
                hour = int(m_at.group(1))
                minute = int(m_at.group(2) or 0)
                run_at = f"{hour:02d}:{minute:02d}"
            else:
                run_at = "09:00"
            return {
                "type": "daily",
                "interval_sec": 86400,
                "run_at": run_at,
                "schedule_desc": f"chaque jour à {run_at}",
            }

        # Périodique
        m = self._PERIODIC.search(text_l)
        if m:
            n = int(m.group(1) or 1)
            unit = m.group(2).rstrip("s").lower()
            sec = self._UNIT_SEC.get(unit, 3600) * n
            return {
                "type": "periodic",
                "interval_sec": sec,
                "run_at": None,
                "schedule_desc": f"toutes les {n} {unit}(s)",
            }

        # Daily à une heure précise
        m_at = self._ONCE_AT.search(text_l)
        if m_at:
            hour = int(m_at.group(1))
            minute = int(m_at.group(2) or 0)
            run_at = f"{hour:02d}:{minute:02d}"
            stype = "daily" if self._DAILY.search(text_l) else "once"
            return {
                "type": stype,
                "interval_sec": 86400 if stype == "daily" else 0,
                "run_at": run_at,
                "schedule_desc": f"{'chaque jour à' if stype == 'daily' else 'à'} {run_at}",
            }

        # Fallback : once dans 1h
        return {
            "type": "once",
            "interval_sec": 0,
            "run_at": None,
            "schedule_desc": "une fois (heure non précisée)",
        }


_nlp_parser = NLPScheduleParser()


class NLPScheduleRequest(BaseModel):
    text:       str = Field(..., min_length=1, max_length=500)
    session_id: str = Field(default="default", max_length=256)
    action:     str = Field(default="", max_length=500)


@app.post("/schedule/nlp")
async def schedule_nlp(req: NLPScheduleRequest, _: None = Depends(require_sensitive_access)):
    parsed = _nlp_parser.parse(req.text)
    task_name = f"nlp_{abs(hash(req.text)) % 10**6}"
    interval  = parsed["interval_sec"]

    if interval > 0:
        # Tâche périodique dans le scheduler
        action_hint = req.action or req.text[:100]
        async def _nlp_action():
            log_decision({"type": "nlp_schedule", "task": task_name, "trigger": action_hint})
        scheduler.add(task_name, interval, _nlp_action)
        next_run = f"dans ~{interval}s"
    else:
        next_run = parsed.get("run_at") or "immédiat"

    log_decision({
        "type": "nlp_schedule_created",
        "session_id": req.session_id,
        "text": req.text[:200],
        "parsed": parsed,
        "task_name": task_name,
    })
    return {
        "ok": True,
        "task_name": task_name,
        "next_run": next_run,
        "schedule_desc": parsed["schedule_desc"],
        "type": parsed["type"],
    }


@app.get("/ops/routing_scores")
async def ops_routing_scores():
    return {
        "scores": routing_scoreboard.all_scores(),
        "dynamic_weights": router.all_dynamic_weights(),
        "weights_file": str(ROUTING_WEIGHTS_FILE),
        "window": RoutingScoreBoard._WINDOW,
        "interpretation": {"1.0": "excellent", "0.0": "neutre", "-1.0": "mauvais"},
    }

# ─── Feedback ─────────────────────────────────────────────────────────────────

class FeedbackRequest(BaseModel):
    session_id:  str = Field(..., min_length=1, max_length=256)
    exchange_id: str = Field(default="", max_length=128)
    score:       int = Field(..., ge=-1, le=1)
    route_key:   str = Field(default="", max_length=64)
    model_used:  str = Field(default="", max_length=128)
    comment:     str = Field(default="", max_length=500)

@app.post("/feedback")
async def post_feedback(req: FeedbackRequest):
    rec = {
        "ts":          datetime.now(timezone.utc).isoformat(),
        "session_id":  req.session_id,
        "exchange_id": req.exchange_id,
        "score":       req.score,
        "route_key":   req.route_key,
        "model_used":  req.model_used,
        "comment":     req.comment,
    }
    async with _FEEDBACK_LOCK:
        with FEEDBACK_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    score_avg = 0.0
    route_weight = 1.0
    if req.route_key:
        routing_scoreboard.record(req.route_key, req.score)
        score_avg = routing_scoreboard.score_for(req.route_key)
        route_weight = router.apply_feedback_score(req.route_key, score_avg)
    return {
        "status": "recorded",
        "score": req.score,
        "score_avg": score_avg,
        "route_weight": route_weight,
    }

@app.get("/health")
async def health(session_id: Optional[str] = Query(None)):
    sid = session_id or ""
    now_t = time.monotonic()
    adaptive_state = await _update_runtime_adaptive_state()
    if ORION_HEALTH_CACHE_SEC > 0:
        async with _HEALTH_CACHE_LOCK:
            cached = _HEALTH_CACHE.get("payload")
            if (
                cached is not None
                and _HEALTH_CACHE.get("session_id") == sid
                and _HEALTH_CACHE.get("adaptive_mode") == adaptive_state.get("mode")
                and (now_t - float(_HEALTH_CACHE.get("ts", 0.0))) < ORION_HEALTH_CACHE_SEC
            ):
                return dict(cached)

    available_models = await client.list_models()
    models_status = {
        spec.name: spec.name in available_models
        for spec in config.models.values()
    }
    ollama_ok = bool(available_models)
    auth_misconfigured = REQUIRE_KEY_FOR_SENSITIVE and not _runtime_orion_api_key()
    supervisor_mode = _supervisor_key_mode()
    sess_n = len(memory.get_pairs(session_id)) if session_id else 0
    total_ram = sum(len(v) for v in memory.sessions.values())
    rdo = load_rdo()
    payload = {
        "status": "kill_switch" if KILL_SWITCH.exists() else ("degraded" if (not ollama_ok or auth_misconfigured) else "healthy"),
        "version": state["version"],
        "mode": ORION_MODE,
        "strict_prod": STRICT_PROD,
        "ollama": ollama_ok,
        "ollama_base": ORION_OLLAMA_BASE,
        "ollama_remote": not ORION_OLLAMA_BASE.startswith("http://127.0.0.1"),
        "ollama_circuit": _ollama_breaker.state(),
        "auth_misconfigured": auth_misconfigured,
        "kill_switch": KILL_SWITCH.exists(),
        "uptime_sec": int(time.monotonic() - _BOOT_TS),
        "active_model": config.get_model(config.default_model).name,
        "models": models_status,
        "memory": {
            "enabled": True,
            "sessions_in_ram": len(memory.sessions),
            "total_exchanges_global_ram": total_ram,
            "session_id": session_id,
            "total_exchanges_session": sess_n,
            "profile_facts": profile.count(),
            "prefs_active": prefs_store.count(session_id) if session_id else 0,
        },
        "rdo": {
            "core_model": rdo.get("core_model", {}).get("name"),
            "core_status": rdo.get("core_model", {}).get("status"),
            "candidates": [c.get("name") for c in rdo.get("candidates", [])],
            "rules": rdo.get("rules", []),
        } if rdo else None,
        "desktop":  DESKTOP_AVAILABLE,
        "semantic": semantic_memory.stats() if semantic_memory else {"available": False},
        "agent":    {"available": _AGENT_IMPORT_OK,
                     "active_tasks": _running_agent_count(),
                     "max_running": AGENT_MAX_RUNNING},
        "identity": identity_store.snapshot() if identity_store is not None else {},
        "outbox": {"enabled": outbox_store is not None},
        "autonomy": await _autonomy_state_snapshot(),
        "voice": {
            "whisper_model": ORION_WHISPER_MODEL,
            "whisper_available": importlib.util.find_spec("whisper") is not None,
            "piper_available": bool(_piper_binary() and ORION_PIPER_MODEL_PATH),
        },
        "config": {
            "default_model": config.default_model,
            "rules": [
                {
                    "key": r.key,
                    "model": r.model,
                    "priority": r.priority,
                    "keywords": r.keywords[:20],
                    "dynamic_weight": router.dynamic_weight_for(r.model),
                }
                for r in config.rules
            ],
        },
        "supervision": {
            "require_approval": ORION_REQUIRE_APPROVAL,
            "approval_ttl_sec": ORION_APPROVAL_TTL_SEC,
            "sensitive_actions_per_hour": ORION_SENSITIVE_ACTIONS_PER_HOUR,
            "supervisor_key_configured": supervisor_mode != "disabled",
            "supervisor_key_mode": supervisor_mode,
        },
        "adaptive": {
            "enabled": ORION_ADAPTIVE_ROUTING,
            "mode": adaptive_state.get("mode", "nominal"),
            "reason": adaptive_state.get("reason", "n/a"),
            "route_key": adaptive_state.get("route_key", ""),
            "ollama_max_concurrency": ORION_OLLAMA_MAX_CONCURRENCY,
            "chat_max_in_flight": ORION_CHAT_MAX_IN_FLIGHT,
            "chat_queue_wait_ms": ORION_CHAT_QUEUE_WAIT_MS,
            "timeout_cap_high_load_short": ORION_TIMEOUT_CAP_HIGH_LOAD_SHORT,
            "timeout_cap_high_load": ORION_TIMEOUT_CAP_HIGH_LOAD,
            "timeout_cap_high_load_code": ORION_TIMEOUT_CAP_HIGH_LOAD_CODE,
            "timeout_rescue_high_load": ORION_TIMEOUT_RESCUE_HIGH_LOAD,
            "num_predict_default": ORION_NUM_PREDICT_DEFAULT,
            "num_predict_short": ORION_NUM_PREDICT_SHORT,
            "num_predict_high_load": ORION_NUM_PREDICT_HIGH_LOAD,
            "num_predict_rescue": ORION_NUM_PREDICT_RESCUE,
            "ctx_max_tokens": ORION_CTX_MAX_TOKENS,
            "ctx_max_tokens_high_load": ORION_CTX_MAX_TOKENS_HIGH_LOAD,
            "ctx_max_tokens_short": ORION_CTX_MAX_TOKENS_SHORT,
            "disable_semantic_for_short": ORION_DISABLE_SEMANTIC_FOR_SHORT,
            "semantic_min_prompt_chars": ORION_SEMANTIC_MIN_PROMPT_CHARS,
            "min_context_for_short": ORION_MIN_CONTEXT_FOR_SHORT,
            "load_ratio": adaptive_state.get("load_ratio", 0.0),
            "swap_ratio": adaptive_state.get("swap_ratio", 0.0),
            "mem_available_ratio": adaptive_state.get("mem_available_ratio", 1.0),
            "chat_avg_ms": adaptive_state.get("chat_avg_ms", 0),
            "chat_samples": adaptive_state.get("chat_samples", 0),
            "requests_in_flight": adaptive_state.get("requests_in_flight", 0),
            "since_ts": adaptive_state.get("since_ts", ""),
        },
    }
    if ORION_HEALTH_CACHE_SEC > 0:
        async with _HEALTH_CACHE_LOCK:
            _HEALTH_CACHE["ts"] = time.monotonic()
            _HEALTH_CACHE["session_id"] = sid
            _HEALTH_CACHE["adaptive_mode"] = adaptive_state.get("mode")
            _HEALTH_CACHE["payload"] = dict(payload)
    return payload

@app.get("/supervision/policy")
async def supervision_policy():
    supervisor_mode = _supervisor_key_mode()
    return {
        "require_approval": ORION_REQUIRE_APPROVAL,
        "approval_ttl_sec": ORION_APPROVAL_TTL_SEC,
        "sensitive_actions_per_hour": ORION_SENSITIVE_ACTIONS_PER_HOUR,
        "supervisor_key_configured": supervisor_mode != "disabled",
        "supervisor_key_mode": supervisor_mode,
        "supervisor_accepts_orion_key": supervisor_mode != "dedicated",
        "approval_stats": approval_store.stats(),
    }

@app.get("/supervision/approvals")
async def supervision_approvals(
    status: str = Query(default="", max_length=32),
    limit: int = Query(default=50, ge=1, le=200),
    _: None = Depends(require_sensitive_access),
):
    st = status.strip().lower()
    if st and st not in {"pending", "approved", "denied", "consumed", "expired"}:
        raise HTTPException(400, "Status invalide")
    async with _APPROVAL_LOCK:
        rows = approval_store.list(status=st, limit=limit)
    return {"count": len(rows), "items": rows}

@app.post("/supervision/approvals/request")
async def supervision_request_approval(
    req: ApprovalRequest,
    request: Request,
    _: None = Depends(require_sensitive_access),
):
    action = req.action.strip().lower()
    if action not in SENSITIVE_APPROVAL_ACTIONS:
        raise HTTPException(400, f"Action non supervisable: {action}")
    fp = _approval_fingerprint(action, req.payload)
    summary = req.summary.strip() or json.dumps(req.payload, ensure_ascii=False)[:500]
    async with _APPROVAL_LOCK:
        row = approval_store.create_or_get_pending(
            action=action,
            fingerprint=fp,
            summary=summary,
            requested_by=_approval_requester(request),
        )
    return {"approval_id": row["id"], "status": row["status"], "action": action}

@app.post("/supervision/approvals/{approval_id}/approve")
async def supervision_approve(
    approval_id: str,
    req: ApprovalDecision,
    request: Request,
    _: None = Depends(require_supervisor_auth),
):
    reviewer = _approval_requester(request)
    async with _APPROVAL_LOCK:
        row = approval_store.decide(approval_id, "approved", reviewer=reviewer, note=req.note)
    if row is None:
        raise HTTPException(404, "Approval introuvable ou non pending")
    return {"approval_id": approval_id, "status": row["status"], "expires_at": row.get("expires_at", "")}

@app.post("/supervision/approvals/{approval_id}/deny")
async def supervision_deny(
    approval_id: str,
    req: ApprovalDecision,
    request: Request,
    _: None = Depends(require_supervisor_auth),
):
    reviewer = _approval_requester(request)
    async with _APPROVAL_LOCK:
        row = approval_store.decide(approval_id, "denied", reviewer=reviewer, note=req.note)
    if row is None:
        raise HTTPException(404, "Approval introuvable ou non pending")
    return {"approval_id": approval_id, "status": row["status"]}

@app.get("/ops/alerts")
async def ops_alerts(limit: int = Query(default=100, ge=1, le=500), _: None = Depends(require_sensitive_access)):
    data = await _jsonl_tail_cached(ALERT_LOG, limit=limit, cap=500, include_total=False)
    items = data["items"]
    return {"count": len(items), "items": items}


@app.get("/identity")
async def identity_get(_: None = Depends(require_sensitive_access)):
    return identity_store.snapshot()


@app.patch("/identity")
async def identity_patch(req: IdentityUpdateRequest, _: None = Depends(require_sensitive_access)):
    data = await identity_store.update(
        instance_name=req.instance_name,
        owner_name=req.owner_name,
        role=req.role,
        narrative=req.narrative,
        values=req.values,
        self_notes=req.self_notes,
    )
    identity_invalidate_cache()
    return data


@app.get("/memory/relational")
async def relational_memory_get(_: None = Depends(require_sensitive_access)):
    if relational_memory is None:
        return {"available": False, "data": {}}
    return {"available": True, "data": relational_memory.snapshot()}


@app.get("/outbox")
async def outbox_list(
    limit: int = Query(default=50, ge=1, le=200),
    seen: Optional[bool] = Query(default=None),
    _: None = Depends(require_sensitive_access),
):
    items = await outbox_store.list_items(limit=limit, seen=seen)
    return {"count": len(items), "items": items}


@app.post("/outbox")
async def outbox_create(req: OutboxCreateRequest, _: None = Depends(require_sensitive_access)):
    row = await outbox_store.add(
        kind=req.kind,
        title=req.title,
        body=req.body,
        source=req.source,
        payload=req.payload,
        session_id=req.session_id,
        importance=req.importance,
    )
    return row


@app.patch("/outbox/{item_id}/seen")
async def outbox_mark_seen(item_id: str, req: OutboxSeenRequest, _: None = Depends(require_sensitive_access)):
    row = await outbox_store.mark_seen(item_id, seen=req.seen)
    if row is None:
        raise HTTPException(404, "Outbox item introuvable")
    return row


@app.get("/autonomy/state")
async def autonomy_state(_: None = Depends(require_sensitive_access)):
    state = await _autonomy_state_snapshot()
    state["backlog_count"] = len(await autonomy_backlog.list_all(limit=ORION_BACKLOG_MAX_ITEMS))
    return state


@app.patch("/autonomy/state")
async def autonomy_state_update(req: AutonomyStateUpdateRequest, _: None = Depends(require_sensitive_access)):
    await _autonomy_set_state(enabled=req.enabled)
    return await _autonomy_state_snapshot()


@app.get("/autonomy/backlog")
async def autonomy_backlog_list(
    status: str = Query(default="", max_length=32),
    limit: int = Query(default=100, ge=1, le=500),
    _: None = Depends(require_sensitive_access),
):
    rows = await autonomy_backlog.list_all(status=status, limit=limit)
    return {"count": len(rows), "items": rows}


@app.post("/autonomy/backlog")
async def autonomy_backlog_create(req: AutonomyBacklogCreateRequest, _: None = Depends(require_sensitive_access)):
    row = await autonomy_backlog.add(
        title=req.title,
        goal=req.goal,
        priority=req.priority,
        done_criteria=req.done_criteria,
        mode=req.mode,
        cooldown_sec=req.cooldown_sec,
        metadata=req.metadata,
    )
    return row


@app.patch("/autonomy/backlog/{item_id}")
async def autonomy_backlog_patch(item_id: str, req: AutonomyBacklogUpdateRequest, _: None = Depends(require_sensitive_access)):
    changes: Dict[str, Any] = {}
    for key in ("title", "goal", "priority", "status", "mode", "cooldown_sec", "done_criteria", "metadata"):
        value = getattr(req, key)
        if value is not None:
            changes[key] = value
    row = await autonomy_backlog.update(item_id, **changes)
    if row is None:
        raise HTTPException(404, "Entrée backlog introuvable")
    return row


@app.post("/voice/transcribe")
async def voice_transcribe(
    request: Request,
    x_audio_filename: str = Header(default="audio.wav"),
    _: None = Depends(require_chat_access),
):
    raw = await request.body()
    if not raw:
        raise HTTPException(400, "Fichier audio vide")
    if len(raw) > ORION_VOICE_MAX_UPLOAD_BYTES:
        raise HTTPException(413, "Fichier audio trop volumineux")
    if importlib.util.find_spec("whisper") is None:
        raise HTTPException(503, "Whisper local indisponible")
    suffix = Path(x_audio_filename or "audio.wav").suffix or ".wav"
    tmp_path = VOICE_TMP_DIR / f"stt_{secrets.token_hex(6)}{suffix}"
    await asyncio.to_thread(tmp_path.write_bytes, raw)
    try:
        model = await _get_whisper_model()

        # La transcription Whisper est CPU-bound et doit sortir du loop async.
        def _do_transcribe() -> Dict[str, Any]:
            return model.transcribe(str(tmp_path), fp16=False, language="fr")

        result = await asyncio.to_thread(_do_transcribe)
        text = str((result or {}).get("text", "")).strip()
        if outbox_store is not None and text:
            with suppress(Exception):
                await outbox_store.add(
                    kind="voice_transcript",
                    title="Transcription vocale",
                    body=text[:500],
                    source="voice",
                    payload={"filename": x_audio_filename or "", "client": request.client.host if request.client else ""},
                    importance=55,
                )
        capability_preview: Dict[str, Any] = {}
        if text:
            trace = orion._analyze_capabilities(
                "voice_transcribe",
                text,
                allow_actions=False,
                explicit_modalities=["audio"],
                context={"has_audio": True, "source": "voice_transcribe"},
            )
            if trace is not None:
                capability_preview = {
                    "mode": str(getattr(trace.decision, "mode", "")),
                    "trace": trace.to_dict(),
                }
        return {
            "text": text,
            "model": ORION_WHISPER_MODEL,
            "capability_mode": capability_preview.get("mode", ""),
            "capability": capability_preview.get("trace", {}),
        }
    except HTTPException:
        raise
    except Exception as e:
        log_error("voice_transcribe", f"{type(e).__name__}: {e}")
        raise HTTPException(502, f"Transcription: {type(e).__name__}: {e}")
    finally:
        tmp_path.unlink(missing_ok=True)


@app.get("/voice/speak")
async def voice_speak(
    text: str = Query(..., min_length=1, max_length=2000),
    _: None = Depends(require_chat_access),
):
    piper_bin = _piper_binary()
    if not piper_bin or not ORION_PIPER_MODEL_PATH:
        raise HTTPException(503, "Piper TTS indisponible")
    model_path = Path(ORION_PIPER_MODEL_PATH).expanduser()
    if not model_path.exists():
        raise HTTPException(503, "Modèle Piper introuvable")
    out_path = VOICE_TMP_DIR / f"tts_{secrets.token_hex(6)}.wav"
    try:
        proc = await asyncio.create_subprocess_exec(
            piper_bin,
            "--model",
            str(model_path),
            "--output_file",
            str(out_path),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _stdout, stderr = await asyncio.wait_for(proc.communicate(text.encode("utf-8")), timeout=60)
        if proc.returncode != 0:
            raise RuntimeError(stderr.decode(errors="replace")[:500] or "piper failed")
        audio_bytes = await asyncio.to_thread(out_path.read_bytes)
        return Response(
            content=audio_bytes,
            media_type="audio/wav",
            headers={"X-Orion-TTS-Engine": "piper"},
        )
    except HTTPException:
        raise
    except asyncio.TimeoutError:
        raise HTTPException(504, "Synthèse vocale timeout")
    except Exception as e:
        log_error("voice_speak", f"{type(e).__name__}: {e}")
        raise HTTPException(502, f"Synthèse vocale: {type(e).__name__}: {e}")
    finally:
        out_path.unlink(missing_ok=True)

@app.get("/prefs/{session_id}")
async def get_prefs(session_id: str):
    return {"session_id": session_id, "prefs": prefs_store.get(session_id)}

@app.delete("/prefs/{session_id}")
async def reset_prefs(session_id: str):
    prefs_store.reset(session_id)
    return {"session_id": session_id, "status": "reset"}

# ─── Eval ──────────────────────────────────────────────────────────────────────

EVAL_PROMPTS_DEFAULT = [
    "Décris Orion en 1 phrase (orchestrateur IA personnel).",
    "Donne 3 critères d'intégration d'un modèle open-source, en 3 lignes max.",
    "Propose 2 options quand l'utilisateur hésite, sans blabla.",
    "Checklist courte pour vérifier Ollama + modèles + API.",
    "Explique la différence entre un modèle 3b et 7b en 2 phrases.",
]

@app.post("/eval")
async def eval_models(req: EvalRequest, _: None = Depends(require_chat_access)):
    allowed = {spec.name for spec in config.models.values()}
    if req.model_a and req.model_a not in allowed:
        raise HTTPException(400, f"Modèle non autorisé: {req.model_a}")
    if req.model_b and req.model_b not in allowed:
        raise HTTPException(400, f"Modèle non autorisé: {req.model_b}")
    rdo = load_rdo()
    model_a = req.model_a or (rdo.get("core_model") or {}).get("name", "llama3.2:3b")
    model_b = req.model_b or ((rdo.get("candidates") or [{}])[0].get("name", "mistral:latest"))
    prompts = req.prompts or EVAL_PROMPTS_DEFAULT
    results = []
    for p in prompts:
        row: dict = {"prompt": p}
        for label, mdl in [("a", model_a), ("b", model_b)]:
            try:
                reply = await client.generate(mdl, p, timeout=90)
            except Exception as e:
                reply = f"ERREUR: {e}"
            row[f"model_{label}"] = mdl
            row[f"reply_{label}"] = reply
        results.append(row)
    log_decision({"type": "eval", "model_a": model_a, "model_b": model_b,
                  "prompt_count": len(prompts)})
    return {"model_a": model_a, "model_b": model_b, "results": results}

# ─── Vision ────────────────────────────────────────────────────────────────────

ORION_VISION_TIMEOUT = _env_int("ORION_VISION_TIMEOUT", 120, 30, 300)
_VISION_MAX_B64 = 14_000_000  # ~10 Mo binaire en base64


def _resolve_vision_model(available: List[str]) -> str:
    """Choisit un modèle vision disponible; retourne '' si aucun candidat."""
    configured = config.get_model("vision").name if "vision" in config.models else ""
    if configured:
        if not available or configured in available:
            return configured
    for m in (available or []):
        if "llava" in m.lower():
            return m
    return ""

@app.post("/vision")
async def vision(req: VisionRequest, _: None = Depends(require_chat_access)):
    return await orion.process_vision(
        req.session_id,
        req.prompt,
        req.image_base64,
        source="vision",
    )

# ─── Desktop ───────────────────────────────────────────────────────────────────

def _desktop_screen_size() -> tuple[int, int]:
    """Retourne (width, height) du moniteur principal via mss, ou (0,0) si indisponible."""
    if mss is None:
        return (0, 0)
    try:
        with mss.mss() as sct:
            m = sct.monitors[1]
            return (m["width"], m["height"])
    except Exception:
        return (0, 0)

def _desktop_check_coords(x: int, y: int):
    w, h = _desktop_screen_size()
    if w > 0 and h > 0:
        if x >= w or y >= h:
            raise HTTPException(422, f"Coordonnées ({x},{y}) hors écran ({w}x{h})")

@app.post("/desktop/screenshot")
async def desktop_screenshot(_: None = Depends(require_sensitive_access)):
    if not DESKTOP_AVAILABLE:
        raise HTTPException(503, "pyautogui/mss non disponibles")
    assert mss is not None and mss_tools is not None
    try:
        with mss.mss() as sct:
            monitor = sct.monitors[1]
            img = sct.grab(monitor)
            png = mss_tools.to_png(img.rgb, img.size)
            if png is None:
                raise RuntimeError("Capture PNG vide")
            b64 = base64.b64encode(png).decode()
        return {
            "width": img.width,
            "height": img.height,
            "image_base64": b64,
            "ts": datetime.now(timezone.utc).isoformat(),
        }
    except Exception as e:
        raise HTTPException(500, f"Screenshot: {e}")

@app.post("/desktop/analyze")
async def desktop_analyze(req: AnalyzeRequest, _: None = Depends(require_sensitive_access)):
    if not DESKTOP_AVAILABLE:
        raise HTTPException(503, "pyautogui/mss non disponibles")
    assert mss is not None and mss_tools is not None
    try:
        with mss.mss() as sct:
            monitor = sct.monitors[1]
            img = sct.grab(monitor)
            png = mss_tools.to_png(img.rgb, img.size)
            if png is None:
                raise RuntimeError("Capture PNG vide")
            b64 = base64.b64encode(png).decode()
    except Exception as e:
        raise HTTPException(500, f"Screenshot: {e}")
    result = await orion.process_vision(
        req.session_id,
        req.prompt,
        b64,
        source="desktop",
    )
    result["screen_size"] = f"{img.width}x{img.height}"
    return result

@app.post("/desktop/click")
async def desktop_click(
    req: ClickRequest,
    request: Request,
    x_orion_approval: str = Header(default=""),
    _: None = Depends(require_sensitive_access),
):
    await _require_action_approval(
        request=request,
        action="desktop_click",
        payload={"x": req.x, "y": req.y},
        approval_id=x_orion_approval.strip(),
    )
    if not DESKTOP_AVAILABLE:
        raise HTTPException(503, "pyautogui/mss non disponibles")
    _desktop_check_coords(req.x, req.y)
    assert pyautogui is not None
    try:
        pyautogui.click(req.x, req.y)
        return {"status": "clicked", "x": req.x, "y": req.y}
    except Exception as e:
        raise HTTPException(500, f"Click: {e}")

@app.post("/desktop/move")
async def desktop_move(
    req: MoveRequest,
    _: None = Depends(require_sensitive_access),
):
    if not DESKTOP_AVAILABLE:
        raise HTTPException(503, "pyautogui/mss non disponibles")
    _desktop_check_coords(req.x, req.y)
    assert pyautogui is not None
    try:
        pyautogui.moveTo(req.x, req.y, duration=req.duration)
        return {"status": "moved", "x": req.x, "y": req.y}
    except Exception as e:
        raise HTTPException(500, f"Move: {e}")

@app.post("/desktop/scroll")
async def desktop_scroll(
    req: ScrollRequest,
    request: Request,
    x_orion_approval: str = Header(default=""),
    _: None = Depends(require_sensitive_access),
):
    await _require_action_approval(
        request=request,
        action="desktop_scroll",
        payload={"x": req.x, "y": req.y, "clicks": req.clicks},
        approval_id=x_orion_approval.strip(),
    )
    if not DESKTOP_AVAILABLE:
        raise HTTPException(503, "pyautogui/mss non disponibles")
    _desktop_check_coords(req.x, req.y)
    assert pyautogui is not None
    try:
        pyautogui.scroll(req.clicks, x=req.x, y=req.y)
        return {"status": "scrolled", "x": req.x, "y": req.y, "clicks": req.clicks}
    except Exception as e:
        raise HTTPException(500, f"Scroll: {e}")

@app.post("/desktop/type")
async def desktop_type(
    req: TypeRequest,
    request: Request,
    x_orion_approval: str = Header(default=""),
    _: None = Depends(require_sensitive_access),
):
    await _require_action_approval(
        request=request,
        action="desktop_type",
        payload={"chars": len(req.text), "interval": req.interval},
        approval_id=x_orion_approval.strip(),
    )
    if not DESKTOP_AVAILABLE:
        raise HTTPException(503, "pyautogui/mss non disponibles")
    assert pyautogui is not None
    try:
        # typewrite() ignore les caractères non-ASCII — utiliser clipboard si pyperclip dispo
        try:
            import pyperclip
            original = pyperclip.paste()
            pyperclip.copy(req.text)
            pyautogui.hotkey("ctrl", "v")
            pyperclip.copy(original)           # restaure le presse-papier
        except ImportError:
            # fallback ASCII uniquement
            pyautogui.typewrite(req.text, interval=req.interval)
        return {"status": "typed", "chars": len(req.text), "unicode": True}
    except Exception as e:
        raise HTTPException(500, f"Type: {e}")

# ─── Shell sécurisé ──────────────────────────────────────────────────────────

@app.post("/run")
async def run_shell(
    req: RunRequest,
    request: Request,
    x_orion_approval: str = Header(default=""),
    _: None = Depends(require_sensitive_access),
):
    """Exécution bash sécurisée : whitelist + blacklist + timeout + workdir cloisonné."""
    await _require_action_approval(
        request=request,
        action="run_shell",
        payload={"cmd": req.cmd, "timeout": req.timeout, "workdir": req.workdir},
        approval_id=x_orion_approval.strip(),
    )
    if SHELL_FORBIDDEN_META_RE.search(req.cmd):
        log_error("run_blocked", f"Meta chars: {req.cmd}")
        raise HTTPException(403, "Commande refusée (métacaractères shell interdits)")
    if SHELL_BLACKLIST_RE.search(req.cmd):
        log_error("run_blocked", f"Blacklist: {req.cmd}")
        raise HTTPException(403, "Commande refusée (blacklist sécurité)")
    if not _command_allowed(req.cmd):
        log_error("run_blocked", f"Whitelist: {req.cmd}")
        raise HTTPException(403, "Commande non autorisée (non dans la whitelist)")
    if not _command_allowed_in_mode(req.cmd):
        log_error("run_blocked", f"Mode policy ({ORION_MODE}): {req.cmd}")
        raise HTTPException(403, "Commande interdite par la politique du mode production")
    try:
        argv = shlex.split(req.cmd, posix=True)
    except ValueError as e:
        raise HTTPException(400, f"Commande invalide: {e}")
    workdir = _safe_path(req.workdir)
    if not workdir.is_dir():
        raise HTTPException(400, f"Répertoire invalide: {workdir}")
    log_decision({"type": "run", "cmd": req.cmd, "workdir": str(workdir),
                  "timeout": req.timeout})
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(workdir),
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=req.timeout
            )
        except asyncio.TimeoutError:
            proc.kill()
            log_error("run_timeout", f"{req.timeout}s: {req.cmd}")
            raise HTTPException(504, f"Timeout ({req.timeout}s)")
    except HTTPException:
        raise
    except Exception as e:
        log_error("run_error", str(e))
        raise HTTPException(500, f"Erreur subprocess: {e}")
    return {
        "cmd":        req.cmd,
        "returncode": proc.returncode,
        "stdout":     stdout.decode(errors="replace")[:10_000],
        "stderr":     stderr.decode(errors="replace")[:2_000],
        "ok":         proc.returncode == 0,
    }

# ─── Fichiers ─────────────────────────────────────────────────────────────────

@app.post("/files/read")
async def file_read(req: FileReadRequest, _: None = Depends(require_sensitive_access)):
    p = _safe_path(req.path)
    if not p.exists():
        raise HTTPException(404, f"Fichier non trouvé: {p}")
    if not p.is_file():
        raise HTTPException(400, f"Chemin n'est pas un fichier: {p}")
    try:
        return await asyncio.to_thread(
            _read_file_snapshot,
            p,
            req.max_bytes,
            extract=req.extract,
            extract_max_chars=req.extract_max_chars,
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Lecture: {e}")

@app.post("/files/write")
async def file_write(
    req: FileWriteRequest,
    request: Request,
    x_orion_approval: str = Header(default=""),
    _: None = Depends(require_sensitive_access),
):
    await _require_action_approval(
        request=request,
        action="file_write",
        payload={"path": req.path, "backup": req.backup, "bytes": len(req.content.encode("utf-8"))},
        approval_id=x_orion_approval.strip(),
    )
    p = _safe_path(req.path)
    p.parent.mkdir(parents=True, exist_ok=True)
    backup_path: Optional[Path] = None
    if req.backup and p.exists():
        backup_path = p.with_suffix(p.suffix + ".bak")
        try:
            import shutil as _sh
            _sh.copy2(str(p), str(backup_path))
        except Exception:
            pass
    try:
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(req.content, encoding="utf-8")
        tmp.replace(p)
        log_decision({"type": "file_write", "path": str(p),
                      "bytes": len(req.content.encode()),
                      "backup": str(backup_path) if backup_path else None})
        return {
            "path":   str(p),
            "bytes":  len(req.content.encode()),
            "backup": str(backup_path) if backup_path else None,
        }
    except Exception as e:
        log_error("file_write", str(e))
        raise HTTPException(500, f"Écriture: {e}")

@app.get("/files/ls")
async def file_ls(path: str = Query(str(ROOT)), _: None = Depends(require_sensitive_access)):
    p = _safe_path(path)
    if not p.is_dir():
        raise HTTPException(400, "Pas un répertoire")
    entries = []
    for child in sorted(p.iterdir())[:200]:
        try:
            st = child.stat()
            entries.append({"name": child.name, "is_dir": child.is_dir(),
                             "size": st.st_size, "mtime": st.st_mtime})
        except Exception:
            pass
    return {"path": str(p), "entries": entries}

# ─── Profil utilisateur ───────────────────────────────────────────────────────

@app.post("/profile/address")
async def profile_set_address(req: DeliveryAddressRequest, _: None = Depends(require_sensitive_access)):
    if profile is None:
        raise HTTPException(503, "Profil non disponible")
    data = {
        "first_name": req.first_name,
        "last_name": req.last_name,
        "street": req.street,
        "city": req.city,
        "postal_code": req.postal_code,
        "country": req.country or "France",
    }
    saved = await profile.set_delivery_address(data)
    return {"ok": True, "delivery_address": saved}

# ─── Scheduler ────────────────────────────────────────────────────────────────

@app.get("/scheduler/tasks")
async def scheduler_status():
    return {"tasks": scheduler.status()}

@app.post("/scheduler/run/{task_name}")
async def scheduler_run_now(
    task_name: str,
    request: Request,
    x_orion_approval: str = Header(default=""),
    _: None = Depends(require_sensitive_access),
):
    await _require_action_approval(
        request=request,
        action="scheduler_run",
        payload={"task_name": task_name},
        approval_id=x_orion_approval.strip(),
    )
    for t in scheduler._tasks:
        if t["name"] == task_name:
            try:
                await t["func"]()
                return {"status": "executed", "task": task_name}
            except Exception as e:
                raise HTTPException(500, f"Erreur: {e}")
    raise HTTPException(404, f"Tâche inconnue: {task_name}")

# ─── Mémoire sémantique ───────────────────────────────────────────────────────

class SearchRequest(BaseModel):
    query:      str   = Field(..., min_length=1, max_length=1_000)
    n_results:  int   = Field(default=5, ge=1, le=20)
    session_id: Optional[str] = Field(default=None, max_length=256)
    min_score:  float = Field(default=0.3, ge=0.0, le=1.0)

@app.post("/memory/search")
async def memory_search(req: SearchRequest):
    if semantic_memory is None or not semantic_memory.available:
        raise HTTPException(503, "Mémoire sémantique non disponible — pip install chromadb sentence-transformers")
    results = semantic_memory.search(
        req.query, n_results=req.n_results,
        session_id=req.session_id, min_score=req.min_score,
    )
    return {"query": req.query, "results": results, "count": len(results)}


@app.post("/memory/documents/ingest")
async def memory_documents_ingest(req: DocumentIngestRequest, _: None = Depends(require_sensitive_access)):
    path = _safe_path(req.path)
    if not path.exists():
        raise HTTPException(404, f"Chemin non trouvé: {path}")
    async with _DOC_INGEST_LOCK:
        return await asyncio.to_thread(
            _ingest_document_corpus_sync,
            path,
            recursive=req.recursive,
            max_files=req.max_files,
            max_chars_per_file=req.max_chars_per_file,
            chunk_chars=req.chunk_chars,
            chunk_overlap=req.chunk_overlap,
            incremental=req.incremental,
            force=req.force,
            prune_missing=req.prune_missing,
        )


@app.get("/memory/documents/index")
async def memory_documents_index(
    limit: int = Query(default=100, ge=1, le=1000),
    path_prefix: str = Query(default="", max_length=1000),
    _: None = Depends(require_sensitive_access),
):
    resolved_prefix = str(_safe_path(path_prefix)) if path_prefix else ""
    async with _DOC_INGEST_LOCK:
        state = await asyncio.to_thread(_load_document_index_state_sync)
    files = state.get("files")
    if not isinstance(files, dict):
        files = {}
    items = [row for row in files.values() if isinstance(row, dict)]
    if resolved_prefix:
        items = [
            row for row in items
            if str(row.get("resolved_path", "")).startswith(resolved_prefix)
            or str(row.get("path", "")).startswith(resolved_prefix)
        ]
    items.sort(key=lambda row: str(row.get("indexed_at", "")), reverse=True)
    sliced = items[:limit]
    return {
        "count": len(sliced),
        "total": len(items),
        "updated_at": state.get("updated_at", ""),
        "items": sliced,
    }


@app.post("/memory/documents/search")
async def memory_documents_search(req: DocumentSearchRequest, _: None = Depends(require_sensitive_access)):
    if semantic_memory is None or not semantic_memory.available:
        raise HTTPException(503, "Mémoire sémantique non disponible — pip install chromadb sentence-transformers")
    path_prefix = ""
    if req.path_prefix:
        path_prefix = str(_safe_path(req.path_prefix))
    results = semantic_memory.search_documents(
        req.query,
        n_results=req.n_results,
        min_score=req.min_score,
        path_prefix=path_prefix or None,
        suffix=req.suffix,
    )
    return {"query": req.query, "results": results, "count": len(results)}

@app.get("/memory/semantic/stats")
async def memory_semantic_stats():
    if semantic_memory is None:
        return {"available": False, "reason": "module non importé"}
    return semantic_memory.stats()

@app.get("/memory/sessions")
async def memory_sessions_sqlite():
    if conv_store is None or not conv_store.available:
        raise HTTPException(503, "SQLite store non disponible")
    return {"sessions": conv_store.list_sessions()}

@app.delete("/memory/session/{session_id}")
async def memory_delete_session(session_id: str, _: None = Depends(require_sensitive_access)):
    if conv_store is None or not conv_store.available:
        raise HTTPException(503, "SQLite store non disponible")
    deleted = conv_store.delete_session(session_id)
    return {"session_id": session_id, "deleted_exchanges": deleted}

@app.get("/memory/search/text")
async def memory_search_text(q: str = Query(..., min_length=1, max_length=500),
                              limit: int = Query(default=10, ge=1, le=50)):
    if conv_store is None or not conv_store.available:
        raise HTTPException(503, "SQLite store non disponible")
    results = conv_store.search_fulltext(q, limit=limit)
    return {"query": q, "results": results, "count": len(results)}

@app.get("/memory/store/stats")
async def memory_store_stats():
    if conv_store is None:
        return {"available": False, "reason": "module non importé"}
    return conv_store.stats()

# ─── Agent ────────────────────────────────────────────────────────────────────

class AgentRunRequest(BaseModel):
    goal:             str = Field(..., min_length=1, max_length=2_000)
    max_retries:      int = Field(default=3, ge=1, le=10)
    done_criteria:    List[str] = Field(default_factory=list, max_length=30)
    max_duration_sec: int = Field(default=AGENT_DEFAULT_MAX_DURATION_SEC, ge=30, le=86_400)
    max_steps_total:  int = Field(default=AGENT_DEFAULT_MAX_STEPS_TOTAL, ge=1, le=1000)
    max_replans:      int = Field(default=AGENT_DEFAULT_MAX_REPLANS, ge=0, le=100)
    dry_run:          bool = Field(default=False)
    depends_on:       List[str] = Field(default_factory=list)
    shared_context:   dict = Field(default_factory=dict)

class AgentToolCreateRequest(BaseModel):
    name:        str = Field(..., min_length=1, max_length=64, pattern=r"^[a-z0-9_]+$")
    description: str = Field(..., min_length=1, max_length=500)
    code:        str = Field(..., min_length=1, max_length=20_000)
    schema_payload: dict = Field(default_factory=dict, alias="schema")
    safe:        bool = Field(default=False)
    test_params: dict = Field(default_factory=dict)

async def _agent_run_impl(
    req: AgentRunRequest,
    request: Request,
    x_orion_approval: str = "",
) -> Dict[str, Any]:
    await _require_action_approval(
        request=request,
        action="agent_run",
        payload={
            "goal": req.goal[:240],
            "max_retries": req.max_retries,
            "max_duration_sec": req.max_duration_sec,
            "max_steps_total": req.max_steps_total,
            "max_replans": req.max_replans,
            "done_criteria": len(req.done_criteria),
            "dry_run": req.dry_run,
        },
        approval_id=x_orion_approval.strip(),
    )
    if _AgentTaskCls is None or task_store is None or agent_loop is None:
        raise HTTPException(503, "Module agent non disponible")
    running = _running_agent_count()
    if running >= AGENT_MAX_RUNNING:
        raise HTTPException(
            429,
            f"Trop de tâches agent en cours ({running}/{AGENT_MAX_RUNNING})",
        )
    criteria = [c.strip()[:200] for c in (req.done_criteria or []) if c.strip()]
    task = _AgentTaskCls(
        goal=req.goal,
        max_retries=req.max_retries,
        done_criteria=criteria,
        max_duration_sec=req.max_duration_sec,
        max_steps_total=req.max_steps_total,
        max_replans=req.max_replans,
        depends_on=req.depends_on or [],
        shared_context=req.shared_context or {},
    )

    # ── Mode dry_run : générer le plan sans exécuter ──────────────────────────
    if req.dry_run:
        try:
            error_history = ""
            plan_steps = await agent_loop._plan(task.goal, error_history)
            return {
                "dry_run": True,
                "task_id": task.id,
                "goal": task.goal,
                "planned_steps": plan_steps,
                "tools_likely_used": _extract_tools_from_plan(plan_steps),
                "message": "Plan généré — relancer sans dry_run=true pour exécuter",
            }
        except Exception as e:
            raise HTTPException(500, f"Erreur génération plan dry_run: {e}")

    # ── Vérifier les dépendances ──────────────────────────────────────────────
    if task.depends_on and task_store is not None:
        for dep_id in task.depends_on:
            dep = task_store.load(dep_id)
            if dep is None:
                raise HTTPException(400, f"Tâche dépendante introuvable: {dep_id}")
            if dep.status != "done":
                # Programmer pour démarrage automatique quand dépendance terminée
                task.status = "scheduled"
                task.wake_condition = {"type": "depends_on", "task_ids": task.depends_on}
                task_store.save(task)
                return {**task.to_dict(),
                        "message": f"En attente de {len(task.depends_on)} tâche(s) dépendante(s)"}

    task_store.save(task)
    await agent_loop.start(task)
    return task.to_dict()


@app.post("/agent/run")
async def agent_run(
    req: AgentRunRequest,
    request: Request,
    x_orion_approval: str = Header(default=""),
    _: None = Depends(require_sensitive_access),
):
    return await _agent_run_impl(req, request, x_orion_approval.strip())


async def _dispatch_chat_process(session_id: str, prompt: str, exec_mode: bool) -> Dict[str, Any]:
    return await _chat_process_impl(Msg(session_id=session_id, prompt=prompt), exec_mode=exec_mode)


async def _dispatch_capability_run(req: CapabilityRunRequest, request: Request, approval_id: str) -> Dict[str, Any]:
    return await _capability_run_impl(req, request, approval_id)


async def _dispatch_agent_run(req: AgentRunRequest, request: Request, approval_id: str) -> Dict[str, Any]:
    return await _agent_run_impl(req, request, approval_id)


def _dispatch_make_capability_request(req: ExecuteRequest, mode: str) -> CapabilityRunRequest:
    return CapabilityRunRequest(
        session_id=req.session_id,
        prompt=req.prompt,
        mode=req.capability_mode if mode == "capability" else "auto",
        allow_actions=req.allow_actions,
        image_base64=req.image_base64,
        max_retries=req.max_retries,
        max_duration_sec=req.max_duration_sec,
        max_steps_total=req.max_steps_total,
        max_replans=req.max_replans,
    )


def _dispatch_make_agent_request(req: ExecuteRequest) -> AgentRunRequest:
    return AgentRunRequest(
        goal=(req.goal or req.prompt),
        max_retries=req.max_retries,
        done_criteria=req.done_criteria,
        max_duration_sec=req.max_duration_sec,
        max_steps_total=req.max_steps_total,
        max_replans=req.max_replans,
        dry_run=req.dry_run,
        depends_on=req.depends_on,
        shared_context=req.shared_context,
    )


async def _dispatch_chat_stream(session_id: str, prompt: str) -> StreamingResponse:
    return await _chat_stream_impl(Msg(session_id=session_id, prompt=prompt))


_EXECUTE_DISPATCH_DEPS = ExecuteDispatchDeps(
    chat_process=_dispatch_chat_process,
    capability_run=_dispatch_capability_run,
    agent_run=_dispatch_agent_run,
    enforce_sensitive_rate_limit=_enforce_sensitive_rate_limit,
    enforce_sensitive_budget=_enforce_sensitive_budget,
    make_capability_request=_dispatch_make_capability_request,
    make_agent_request=_dispatch_make_agent_request,
)

_EXECUTE_STREAM_DISPATCH_DEPS = ExecuteStreamDispatchDeps(
    chat_stream=_dispatch_chat_stream,
)


@app.post("/execute")
async def execute(
    req: ExecuteRequest,
    request: Request,
    x_orion_approval: str = Header(default=""),
    _: None = Depends(require_chat_access),
):
    return await dispatch_execute(req, request, x_orion_approval, _EXECUTE_DISPATCH_DEPS)


@app.post("/execute/stream")
async def execute_stream(
    req: ExecuteStreamRequest,
    _: None = Depends(require_chat_access),
):
    return await dispatch_execute_stream(req, _EXECUTE_STREAM_DISPATCH_DEPS)


_TOOL_STEP_RE = re.compile(r'TOOL:\s*(\w+)', re.I)

def _extract_tools_from_plan(steps: list) -> list:
    """Extraire les noms d'outils utilisés dans un plan."""
    tools = []
    for step in steps:
        m = _TOOL_STEP_RE.match(step)
        if m and m.group(1) not in tools:
            tools.append(m.group(1))
    return tools

@app.get("/agent/tools")
async def agent_tools_list():
    try:
        from agent.tools import get_registry
        return {"tools": get_registry().list_available()}
    except ImportError:
        return {"tools": [], "error": "module agent.tools non disponible"}

@app.post("/agent/tools/create")
async def agent_tools_create(req: AgentToolCreateRequest, _: None = Depends(require_sensitive_access)):
    try:
        from agent.tools import get_registry
    except ImportError:
        raise HTTPException(503, "module agent.tools non disponible")

    reg = get_registry()
    result = await reg.call(
        "create_tool",
        {
            "name": req.name,
            "description": req.description,
            "schema": req.schema_payload or {},
            "code": req.code,
            "safe": req.safe,
            "test_params": req.test_params or {},
        },
    )
    if not result.get("ok"):
        raise HTTPException(400, str(result.get("error", "create_tool failed")))
    output = str(result.get("output", ""))
    if output.startswith(("ERREUR", "REFUSÉ")):
        raise HTTPException(400, output)
    with suppress(Exception):
        return {"created": True, "tool": json.loads(output)}
    return {"created": True, "tool": output}

@app.get("/capabilities")
async def get_capabilities():
    """Retourner les capacités vérifiées au démarrage."""
    if _CAPABILITIES_FILE.exists():
        try:
            return json.loads(_CAPABILITIES_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    # Pas encore disponible : lancer la vérification en arrière-plan
    asyncio.create_task(_check_capabilities())
    return {"message": "Vérification en cours, réessayer dans 10s"}

@app.get("/agent/audit")
async def agent_audit(task_id: Optional[str] = None, limit: int = 100,
                      _: None = Depends(require_sensitive_access)):
    """Retourner le journal d'audit des appels outils."""
    audit_file = ROOT / "data" / "journal" / "tool_calls.jsonl"
    if not audit_file.exists():
        return {"entries": []}
    entries = []
    try:
        lines = audit_file.read_text(encoding="utf-8").strip().splitlines()
        for line in reversed(lines[-500:]):
            try:
                entry = json.loads(line)
                if task_id and entry.get("task_id") != task_id:
                    continue
                entries.append(entry)
                if len(entries) >= limit:
                    break
            except Exception:
                continue
    except Exception as e:
        return {"entries": [], "error": str(e)}
    return {"entries": entries}

@app.get("/agent/state")
async def agent_state_get(_: None = Depends(require_sensitive_access)):
    """Lire l'état partagé agent."""
    from agent.tools import _read_agent_state_async
    return await _read_agent_state_async()

@app.post("/agent/state")
async def agent_state_set(body: dict, _: None = Depends(require_sensitive_access)):
    """Écrire une clé dans l'état partagé agent."""
    from agent.tools import _set_agent_state_key_async
    key = body.get("key")
    value = body.get("value")
    if not key:
        raise HTTPException(400, "key requis")
    await _set_agent_state_key_async(str(key), value)
    return {"saved": True, "key": key}

@app.get("/agent/budget")
async def agent_budget(_: None = Depends(require_sensitive_access)):
    """Dépenses du jour vs limites configurées."""
    tx_file = ROOT / "data" / "journal" / "transactions.jsonl"
    max_day = float(os.environ.get("ORION_MAX_SPEND_PER_DAY", "300"))
    max_task = float(os.environ.get("ORION_MAX_SPEND_PER_TASK", "100"))
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    total_day = 0.0
    transactions = []
    if tx_file.exists():
        for line in tx_file.read_text(encoding="utf-8").strip().splitlines()[-200:]:
            try:
                e = json.loads(line)
                if e.get("ts", "").startswith(today):
                    total_day += float(e.get("amount", 0))
                    transactions.append(e)
            except Exception:
                continue
    return {
        "today": today,
        "spent_today": round(total_day, 2),
        "limit_per_day": max_day,
        "limit_per_task": max_task,
        "remaining_today": round(max(0, max_day - total_day), 2),
        "recent_transactions": transactions[-10:],
    }

class AgentAnswerRequest(BaseModel):
    answer: str = Field(..., min_length=1, max_length=2000)

class AgentClarifyRequest(BaseModel):
    goal: str = Field(..., min_length=1, max_length=2000)

@app.post("/agent/clarify")
async def agent_clarify(req: AgentClarifyRequest, _: None = Depends(require_sensitive_access)):
    """
    Analyse un goal et retourne:
      - une question prioritaire si clarification utile,
      - les objectifs implicites détectés,
      - des questions candidates (max 3).
    Appeler avant /agent/run pour savoir si une clarification est nécessaire.
    Retourne {"question": "..."} ou {"question": null} si le goal est complet.
    """
    if not _AGENT_IMPORT_OK:
        return {"question": None, "hidden_objectives": [], "question_candidates": []}
    try:
        from agent.loop import _build_clarification_bundle
        bundle = _build_clarification_bundle(req.goal)
        return {
            "question": bundle.get("primary_question"),
            "question_candidates": bundle.get("question_candidates", []),
            "hidden_objectives": bundle.get("hidden_objectives", []),
            "goal": req.goal,
        }
    except Exception:
        return {"question": None, "hidden_objectives": [], "question_candidates": []}

@app.post("/agent/{task_id}/answer")
async def agent_answer(task_id: str, req: AgentAnswerRequest, _: None = Depends(require_sensitive_access)):
    """Fournit la réponse à un step ASK: en attente."""
    if not _AGENT_IMPORT_OK or agent_loop is None:
        raise HTTPException(503, "Module agent non disponible")
    ok = agent_loop.answer_question(task_id, req.answer)
    if not ok:
        raise HTTPException(404, f"Tâche {task_id} n'attend pas de réponse (ou terminée)")
    return {"task_id": task_id, "received": True}

@app.get("/agent/{task_id}")
async def agent_get(task_id: str):
    if not _AGENT_IMPORT_OK or task_store is None:
        raise HTTPException(503, "Module agent non disponible")
    task = task_store.load(task_id)
    if task is None:
        raise HTTPException(404, f"Tâche inconnue: {task_id}")
    d = task.to_dict()
    d["running"] = agent_loop.is_running(task_id) if agent_loop else False
    return d

@app.delete("/agent/{task_id}")
async def agent_stop(
    task_id: str,
    request: Request,
    x_orion_approval: str = Header(default=""),
    _: None = Depends(require_sensitive_access),
):
    await _require_action_approval(
        request=request,
        action="agent_stop",
        payload={"task_id": task_id},
        approval_id=x_orion_approval.strip(),
    )
    if not _AGENT_IMPORT_OK or agent_loop is None:
        raise HTTPException(503, "Module agent non disponible")
    stopped = agent_loop.stop(task_id)
    return {"task_id": task_id, "stopped": stopped}

@app.get("/agent/list/all")
async def agent_list():
    if not _AGENT_IMPORT_OK or task_store is None:
        return {"tasks": [], "agent_available": False}
    return {"tasks": task_store.list_all(), "agent_available": True}

# ─── Goals ────────────────────────────────────────────────────────────────────

class GoalCreate(BaseModel):
    title:       str = Field(..., min_length=1, max_length=200)
    description: str = Field(default="", max_length=2000)

class GoalUpdate(BaseModel):
    title:        Optional[str] = Field(default=None, max_length=200)
    description:  Optional[str] = Field(default=None, max_length=2000)
    status:       Optional[str] = Field(default=None, max_length=32)
    progress_pct: Optional[int] = Field(default=None, ge=0, le=100)

class GoalLinkTask(BaseModel):
    task_id: str = Field(..., min_length=1, max_length=128)

class GoalAddNote(BaseModel):
    note: str = Field(..., min_length=1, max_length=500)

@app.post("/goals")
async def goals_create(req: GoalCreate):
    if goal_store is None:
        raise HTTPException(503, "Goal store non disponible")
    g = await goal_store.add(req.title, req.description)
    return g.to_dict()

@app.get("/goals")
async def goals_list():
    if goal_store is None:
        return {"goals": []}
    return {"goals": goal_store.list_all()}

@app.get("/goals/{goal_id}")
async def goals_get(goal_id: str):
    if goal_store is None:
        raise HTTPException(503, "Goal store non disponible")
    g = goal_store.get(goal_id)
    if g is None:
        raise HTTPException(404, f"Goal inconnu: {goal_id}")
    return g.to_dict()

@app.patch("/goals/{goal_id}")
async def goals_update(goal_id: str, req: GoalUpdate):
    if goal_store is None:
        raise HTTPException(503, "Goal store non disponible")
    g = await goal_store.update(
        goal_id,
        title=req.title, description=req.description,
        status=req.status, progress_pct=req.progress_pct,
    )
    if g is None:
        raise HTTPException(404, f"Goal inconnu: {goal_id}")
    return g.to_dict()

@app.delete("/goals/{goal_id}")
async def goals_delete(goal_id: str, _: None = Depends(require_sensitive_access)):
    if goal_store is None:
        raise HTTPException(503, "Goal store non disponible")
    ok = await goal_store.delete(goal_id)
    return {"goal_id": goal_id, "deleted": ok}

@app.post("/goals/{goal_id}/tasks")
async def goals_link_task(goal_id: str, req: GoalLinkTask):
    if goal_store is None:
        raise HTTPException(503, "Goal store non disponible")
    g = await goal_store.link_task(goal_id, req.task_id)
    if g is None:
        raise HTTPException(404, f"Goal inconnu: {goal_id}")
    return g.to_dict()

@app.post("/goals/{goal_id}/notes")
async def goals_add_note(goal_id: str, req: GoalAddNote):
    if goal_store is None:
        raise HTTPException(503, "Goal store non disponible")
    g = await goal_store.add_note(goal_id, req.note)
    if g is None:
        raise HTTPException(404, f"Goal inconnu: {goal_id}")
    return g.to_dict()

@app.get("/agent/{task_id}/stream")
async def agent_stream(task_id: str):
    """SSE : flux temps réel de progression d'une tâche agent."""
    if not _AGENT_IMPORT_OK:
        raise HTTPException(503, "Module agent non disponible")
    from agent.loop import get_progress_queue
    import json as _json

    queue = get_progress_queue(task_id)

    async def event_generator():
        loop = asyncio.get_running_loop()
        last_heartbeat = loop.time()
        while True:
            now = loop.time()
            # Heartbeat toutes les 15s
            if now - last_heartbeat >= 15:
                yield f'data: {_json.dumps({"type": "ping"})}\n\n'
                last_heartbeat = now
            try:
                event = await asyncio.wait_for(queue.get(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            yield f"data: {_json.dumps(event)}\n\n"
            # Ferme le stream sur end/error/stopped
            if event.get("type") in {"end", "done", "error", "stopped"}:
                break

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )

# ─── Memory sessions ───────────────────────────────────────────────────────────

@app.get("/memory/sessions/jsonl")
async def memory_sessions_jsonl():
    cache = await _memory_sessions_disk_counts()
    on_disk = cache["on_disk"]
    top = cache["top"]
    return {
        "sessions_on_disk": len(on_disk),
        "sessions_in_ram": len(memory.sessions),
        "detail": {k: {"disk": v, "ram": len(memory.sessions.get(k, []))} for k, v in top},
    }

@app.get("/", include_in_schema=False)
def ui_root():
    return RedirectResponse(url="/ui", status_code=307)

_UI_SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; "
        "script-src 'unsafe-inline'; "   # inline scripts in ui.html
        "style-src 'self' 'unsafe-inline'; "
        "connect-src 'self'; "
        "img-src 'self' data:; "
        "frame-ancestors 'none';"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}

@app.get("/ui", response_class=HTMLResponse)
def ui():
    ui_path = ROOT / "static" / "ui.html"
    content = ui_path.read_text(encoding="utf-8") if ui_path.exists() else HTML_PAGE
    return HTMLResponse(content, headers=_UI_SECURITY_HEADERS)

@app.get("/mobile", response_class=HTMLResponse)
def mobile_ui():
    p = ROOT / "static" / "mobile.html"
    if not p.exists():
        raise HTTPException(404, "mobile.html manquant")
    return HTMLResponse(p.read_text(encoding="utf-8"), headers=_UI_SECURITY_HEADERS)

@app.get("/manifest.webmanifest")
def mobile_manifest():
    manifest = {
        "name": "Orion Mobile",
        "short_name": "Orion",
        "start_url": "/mobile",
        "scope": "/",
        "display": "standalone",
        "background_color": "#0a0f0a",
        "theme_color": "#00e676",
        "description": "Parler avec Orion depuis Android",
        "icons": [],
    }
    return Response(
        content=json.dumps(manifest, ensure_ascii=False),
        media_type="application/manifest+json",
    )

@app.get("/sw.js")
def mobile_sw():
    js = (
        "self.addEventListener('install', e => self.skipWaiting());\n"
        "self.addEventListener('activate', e => self.clients.claim());\n"
        "self.addEventListener('fetch', () => {});\n"
    )
    return Response(content=js, media_type="application/javascript")

# ─── UI ───────────────────────────────────────────────────────────────────────

HTML_PAGE = """<!doctype html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Orion v3</title>
<style>
:root{
  --bg-1:#f6f8fb;
  --bg-2:#eef3ff;
  --panel:#ffffffd9;
  --line:#d5ddeb;
  --text:#1c2433;
  --muted:#687086;
  --brand:#1769e0;
  --brand-soft:#e8f0ff;
  --accent:#e07a17;
  --ok:#0e9f6e;
  --bad:#cc3344;
  --shadow:0 20px 55px rgba(14,38,79,.13);
}
*{box-sizing:border-box}
html,body{height:100%}
body{
  margin:0;
  color:var(--text);
  font:500 15px/1.45 "IBM Plex Sans","Manrope","Segoe UI",sans-serif;
  background:
    radial-gradient(1100px 700px at 10% -10%,#d8e6ff 0%,transparent 55%),
    radial-gradient(1000px 800px at 100% 0%,#ffe6cf 0%,transparent 50%),
    linear-gradient(160deg,var(--bg-1),var(--bg-2));
  padding:22px;
}
.noise{
  position:fixed; inset:0; pointer-events:none; opacity:.06;
  background-image:radial-gradient(#24324d 1px,transparent 1px);
  background-size:3px 3px;
}
.app{
  max-width:1020px; height:calc(100vh - 44px); margin:0 auto;
  display:flex; flex-direction:column; gap:14px;
}
.shell{
  background:var(--panel); border:1px solid var(--line); border-radius:18px;
  box-shadow:var(--shadow); backdrop-filter: blur(8px);
}
.top{
  display:flex; align-items:center; justify-content:space-between;
  padding:14px 16px; gap:12px;
}
.brand{
  display:flex; align-items:center; gap:10px;
}
.dot{
  width:12px; height:12px; border-radius:50%;
  background:linear-gradient(135deg,var(--brand),#54a1ff);
  box-shadow:0 0 0 7px #e7f1ff;
}
.title{font:700 20px/1 "Space Grotesk","IBM Plex Sans",sans-serif; letter-spacing:.2px}
.subtitle{color:var(--muted); font-size:12px}
.chips{display:flex; flex-wrap:wrap; gap:8px; justify-content:flex-end}
.chip{
  border:1px solid var(--line); border-radius:999px; padding:5px 10px;
  font-size:12px; color:var(--muted); background:#fff;
}
.chip.ok{border-color:#bfe7d8;background:#edfcf6;color:#0e8662}
.chip.bad{border-color:#f2c7cd;background:#fff1f3;color:#b32737}

#chat{
  flex:1; overflow:auto; padding:14px 16px 10px;
}
.hint{
  border:1px dashed var(--line); border-radius:12px; padding:10px 12px;
  color:var(--muted); background:#f9fbff; margin-bottom:12px;
}
.bubble{
  margin:10px 0; max-width:min(84%,760px);
  border-radius:14px; padding:10px 12px;
  border:1px solid var(--line); background:#fff;
  animation:fadeUp .28s ease;
}
.bubble.oracle{
  margin-left:auto; background:var(--brand-soft); border-color:#bdd4ff;
}
.bubble.orion{
  margin-right:auto;
}
.who{
  font:700 12px/1 "Space Grotesk","IBM Plex Sans",sans-serif;
  letter-spacing:.2px; margin-bottom:4px;
}
.bubble.oracle .who{color:var(--brand)}
.bubble.orion .who{color:#2f3542}
.txt{white-space:pre-wrap; word-break:break-word}
.meta{margin-top:5px; font-size:12px; color:var(--muted)}
.routing{
  margin:8px 0 2px; color:#7a4a0f; font-size:12px;
  background:#fff5e8; border:1px solid #ffd8a8;
  border-radius:10px; padding:6px 8px;
  display:inline-block;
}
.cursor{
  display:inline-block; width:8px; height:15px; margin-left:3px;
  background:var(--accent); vertical-align:text-bottom;
  animation:blink .8s step-end infinite;
}
@keyframes blink{0%,100%{opacity:1}50%{opacity:0}}
@keyframes fadeUp{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}

.composer{padding:14px 16px 16px}
.controls{
  display:flex; align-items:center; justify-content:space-between;
  gap:10px; flex-wrap:wrap; margin-bottom:10px;
}
.left-controls,.right-controls{display:flex; align-items:center; gap:8px; flex-wrap:wrap}
.toggle{
  display:flex; align-items:center; gap:8px; color:var(--muted); font-size:13px;
  background:#fff; border:1px solid var(--line); padding:6px 10px; border-radius:999px;
}
button{
  border:1px solid var(--line); background:#fff; color:var(--text);
  border-radius:10px; padding:9px 12px; cursor:pointer;
  font:600 13px/1.1 "IBM Plex Sans","Manrope",sans-serif;
  transition:.18s ease;
}
button:hover{transform:translateY(-1px); border-color:#b7c5e0}
button.primary{
  background:linear-gradient(145deg,var(--brand),#2f88ff);
  color:#fff; border-color:#155ec6;
}
button.primary:hover{filter:brightness(1.04)}
button:disabled{opacity:.6; cursor:not-allowed; transform:none}
#model-badge{
  font-size:12px; color:var(--muted); background:#fff;
  border:1px solid var(--line); border-radius:999px; padding:6px 10px;
}
.input-row{display:flex; gap:8px}
#input{
  width:100%; min-height:54px; max-height:180px; resize:vertical;
  border:1px solid #b8c9e8; border-radius:12px; padding:12px 13px;
  font:500 14px/1.45 "IBM Plex Sans","Manrope",sans-serif;
  color:var(--text); background:#fff;
}
#input:focus{outline:2px solid #d4e3ff; border-color:#86acec}
#sendBtn{min-width:108px}
.subline{
  margin-top:8px; display:flex; justify-content:space-between; gap:10px;
  color:var(--muted); font-size:12px; flex-wrap:wrap;
}

@media (max-width:760px){
  body{padding:12px}
  .app{height:calc(100vh - 24px)}
  .top{padding:12px}
  .bubble{max-width:100%}
  .input-row{flex-direction:column}
  #sendBtn{width:100%}
}
</style>
</head>
<body>
<div class="noise"></div>
<main class="app">
  <section class="shell top">
    <div class="brand">
      <span class="dot"></span>
      <div>
        <div class="title">Orion Console</div>
        <div class="subtitle">Interface locale simple et complète</div>
      </div>
    </div>
    <div class="chips">
      <span id="chip-health" class="chip">santé: ...</span>
      <span id="chip-models" class="chip">modèles: ...</span>
      <span id="chip-memory" class="chip">session: ...</span>
    </div>
  </section>

  <section id="chat" class="shell">
    <div class="hint">Mode d’emploi: envoie une demande, active ou non le streaming, puis crée une nouvelle session si besoin.</div>
  </section>

  <section class="shell composer">
    <div class="controls">
      <div class="left-controls">
        <label class="toggle"><input type="checkbox" id="stream" checked> Streaming</label>
        <button onclick="newSession()">Nouvelle session</button>
        <button onclick="clearChat()">Effacer l’écran</button>
      </div>
      <div class="right-controls">
        <span id="model-badge">Dernier modèle: -</span>
      </div>
    </div>
    <div class="input-row">
      <textarea id="input" placeholder="Oracle: écris ici ta demande..." autofocus></textarea>
      <button id="sendBtn" class="primary" onclick="send()">Envoyer</button>
    </div>
    <div class="subline">
      <span id="session-label">session: -</span>
      <span id="status-line">Connexion...</span>
    </div>
  </section>
</main>

<script>
const BASE = location.origin;
let SID = localStorage.getItem("orion_sid") || "session_"+Date.now();
localStorage.setItem("orion_sid", SID);
let lastModel = "", lastReason = "", lastConf = "";
let busy = false;

function el(id){ return document.getElementById(id); }

function errMsg(payload, fallback){
  if(!payload) return fallback;
  if(typeof payload.detail === "string") return payload.detail;
  if(payload.detail && typeof payload.detail === "object"){
    if(typeof payload.detail.message === "string"){
      const aid = payload.detail.approval_id ? ` (approval: ${payload.detail.approval_id})` : "";
      return payload.detail.message + aid;
    }
  }
  if(typeof payload.message === "string") return payload.message;
  return fallback;
}

function setBusy(v){
  busy = v;
  el("sendBtn").disabled = v;
  el("sendBtn").textContent = v ? "Envoi..." : "Envoyer";
}

function scrollChat(){
  const c = el("chat");
  c.scrollTop = c.scrollHeight + 9999;
}

function addMsg(who, text, cls, meta=""){
  const d = document.createElement("div");
  d.className = `bubble ${cls}`;
  const w = document.createElement("div");
  w.className = "who";
  w.textContent = who;
  const t = document.createElement("div");
  t.className = "txt";
  t.textContent = text;
  d.appendChild(w);
  d.appendChild(t);
  if(meta){
    const m = document.createElement("div");
    m.className = "meta";
    m.textContent = meta;
    d.appendChild(m);
  }
  el("chat").appendChild(d);
  scrollChat();
  return d;
}

function addRouting(model, reason, conf){
  const d = document.createElement("div");
  d.className = "routing";
  d.textContent = `→ ${model} [${conf}] — ${reason}`;
  el("chat").appendChild(d);
  scrollChat();
  return d;
}

function updateChips(j){
  const ok = !!j.ollama && !j.kill_switch;
  const modelsOk = Object.values(j.models || {}).filter(Boolean).length;
  const modelsTotal = Object.keys(j.models || {}).length;
  const exchanges = j.memory?.total_exchanges_session ?? 0;

  el("chip-health").textContent = ok ? "santé: healthy" : "santé: degraded";
  el("chip-health").className = `chip ${ok ? "ok" : "bad"}`;
  el("chip-models").textContent = `modèles: ${modelsOk}/${modelsTotal}`;
  el("chip-memory").textContent = `session: ${exchanges} msg`;
}

async function updateStatus(){
  el("session-label").textContent = `session: ${SID}`;
  try{
    const r = await fetch(BASE + "/health?session_id=" + encodeURIComponent(SID));
    const j = await r.json();
    updateChips(j);
    el("status-line").textContent =
      `Orion v${j.version} · ollama:${j.ollama ? "ok" : "ko"} · profil:${j.memory?.profile_facts ?? 0}`;
    el("model-badge").textContent =
      lastModel ? `Dernier modèle: ${lastModel} (${lastReason})` : "Dernier modèle: -";
  }catch(e){
    el("chip-health").textContent = "santé: offline";
    el("chip-health").className = "chip bad";
    el("status-line").textContent = "ERROR — Orion non joignable";
  }
}

async function send(){
  if(busy) return;
  const inp = el("input");
  const prompt = inp.value.trim();
  if(!prompt) return;
  setBusy(true);
  addMsg("Oracle", prompt, "oracle");
  inp.value = "";
  try{
    if(el("stream").checked){
      await sendStream(prompt);
    } else {
      await sendBlocking(prompt);
    }
  } finally {
    await updateStatus();
    setBusy(false);
    inp.focus();
  }
}

async function sendBlocking(prompt){
  try{
    const r = await fetch(BASE + "/execute", {
      method: "POST",
      headers: {"Content-Type":"application/json"},
      body: JSON.stringify({session_id: SID, prompt, mode: "chat"})
    });
    let j = {};
    try{ j = await r.json(); }catch(_){}
    if(!r.ok){
      addMsg("Erreur", errMsg(j, `Requête échouée (HTTP ${r.status})`), "orion");
      return;
    }
    lastModel = j.model_used || "";
    lastReason = j.route_reason || "";
    lastConf = j.confidence || "";
    addRouting(lastModel, lastReason, lastConf);
    addMsg("Orion", j.reply || "", "orion", `${j.model_used} · ${j.duration_ms}ms`);
  }catch(e){
    addMsg("Erreur", e.message, "orion");
  }
}

async function sendStream(prompt){
  const routeDiv = document.createElement("div");
  routeDiv.className = "routing";
  routeDiv.textContent = "→ routage...";
  el("chat").appendChild(routeDiv);

  const bubble = addMsg("Orion", "", "orion");
  const textDiv = bubble.querySelector(".txt");
  const metaDiv = document.createElement("div");
  metaDiv.className = "meta";
  bubble.appendChild(metaDiv);
  const cursor = document.createElement("span");
  cursor.className = "cursor";
  const textNode = document.createTextNode("");
  textDiv.appendChild(textNode);
  textDiv.appendChild(cursor);
  scrollChat();

  let pendingText = "";
  let rafId = 0;
  function flushTokens(){
    if(pendingText){
      textNode.data += pendingText;
      pendingText = "";
      scrollChat();
    }
    rafId = 0;
  }
  function scheduleFlush(){
    if(!rafId) rafId = requestAnimationFrame(flushTokens);
  }

  try{
    const resp = await fetch(BASE + "/execute/stream", {
      method: "POST",
      headers: {"Content-Type":"application/json"},
      body: JSON.stringify({session_id: SID, prompt, mode: "auto"})
    });
    if(!resp.ok){
      cursor.remove();
      textDiv.textContent = `Erreur stream (HTTP ${resp.status})`;
      routeDiv.textContent = "→ échec du stream";
      return;
    }
    if(!resp.body){
      cursor.remove();
      textDiv.textContent = "Erreur: flux indisponible";
      routeDiv.textContent = "→ flux indisponible";
      return;
    }
    const reader = resp.body.getReader();
    const dec = new TextDecoder();
    let buf = "";

    function handleSseLine(line){
      if(!line.startsWith("data: ")) return;
      try{
        const ev = JSON.parse(line.slice(6));
        if(ev.type === "route"){
          lastModel = ev.model || "";
          lastReason = ev.reason || "";
          lastConf = ev.confidence || "";
          routeDiv.textContent = `→ ${ev.model} [${ev.confidence}] — ${ev.reason}`;
        }else if(ev.type === "token"){
          pendingText += (ev.content || "");
          scheduleFlush();
        }else if(ev.type === "done"){
          flushTokens();
          cursor.remove();
          metaDiv.textContent = `${ev.model_used} · ${ev.duration_ms}ms`;
        }else if(ev.type === "error"){
          flushTokens();
          cursor.remove();
          textDiv.textContent = `Erreur: ${ev.message}`;
          routeDiv.textContent = "→ erreur côté serveur";
        }
      }catch(_){}
    }

    while(true){
      const {done, value} = await reader.read();
      if(done) break;
      buf += dec.decode(value, {stream:true});
      const lines = buf.split("\\n");
      buf = lines.pop();
      for(const line of lines){
        handleSseLine(line);
      }
    }
    if(buf && buf.trim()){
      for(const line of buf.split("\\n")){
        handleSseLine(line);
      }
    }
    flushTokens();
    if(cursor.isConnected) cursor.remove();
  }catch(e){
    if(rafId) cancelAnimationFrame(rafId);
    flushTokens();
    if(cursor.isConnected) cursor.remove();
    textDiv.textContent = `Erreur: ${e.message}`;
    routeDiv.textContent = "→ erreur réseau";
  }
}

function clearChat(){
  el("chat").innerHTML = '<div class="hint">Historique visuel effacé. La mémoire Orion reste disponible côté serveur.</div>';
}

function newSession(){
  SID = "session_" + Date.now();
  localStorage.setItem("orion_sid", SID);
  lastModel = ""; lastReason = ""; lastConf = "";
  clearChat();
  updateStatus();
}

el("input").addEventListener("keydown", (e) => {
  if(e.key === "Enter" && !e.shiftKey){
    e.preventDefault();
    send();
  }
});

updateStatus();
setInterval(updateStatus, 5000);
</script>
</body>
</html>"""

# ─── Signal Handling ──────────────────────────────────────────────────────────

def handle_signal(sig, frame):
    if sig == signal.SIGHUP:
        config.reload()
        router.reload()
        log_decision({"type": "config_reload", "status": "ok"})
        print("[orion] config rechargée via SIGHUP")
    else:
        sys.exit(0)

signal.signal(signal.SIGINT,  handle_signal)
signal.signal(signal.SIGTERM, handle_signal)
signal.signal(signal.SIGHUP,  handle_signal)

# ─── Boot check ───────────────────────────────────────────────────────────────

def _boot_check() -> tuple:
    """Vérifie l'état du système avant démarrage. Retourne (errors, warnings, ollama_models)."""
    import urllib.request as _ur
    errors, warnings, ollama_models = [], [], []

    # 1. Ollama joignable
    try:
        with _ur.urlopen(f"{ORION_OLLAMA_BASE}/api/tags", timeout=3) as _r:
            ollama_models = [m["name"] for m in json.loads(_r.read()).get("models", [])]
    except Exception:
        warnings.append(f"Ollama non joignable sur {ORION_OLLAMA_BASE}")

    # 2. Modèles configurés vs disponibles
    for key, spec in config.models.items():
        if ollama_models and spec.name not in ollama_models:
            warnings.append(f"Modele absent dans Ollama: {spec.name} ({key})")

    # 3. Espace disque
    free_gb = shutil.disk_usage(ROOT).free / 1e9
    if free_gb < 1.0:
        errors.append(f"Espace disque critique: {free_gb:.1f} Go libres")
    elif free_gb < 5.0:
        warnings.append(f"Espace disque faible: {free_gb:.1f} Go libres")

    # 4. Config
    if not CONFIG_FILE.exists():
        errors.append(f"Fichier config manquant: {CONFIG_FILE}")
    if not config.models:
        errors.append("Config invalide: aucun modele charge")

    # 5. Intégrité JSON critiques
    for p in [PROFILE_FILE, PREFS_FILE]:
        if p.exists():
            try:
                json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                warnings.append(f"Fichier JSON corrompu: {p.name}")

    # 6. Politique mode strict
    if REQUIRE_KEY_FOR_SENSITIVE and not _runtime_orion_api_key():
        errors.append("Mode strict actif mais ORION_KEY absent")

    # 7. Vérifie que le bind est possible (anti-conflit de port)
    host = os.environ.get("ORION_HOST", "127.0.0.1")
    try:
        port = int(os.environ.get("ORION_PORT", "8000"))
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((host, port))
        except OSError:
            errors.append(f"Port déjà utilisé: {host}:{port}")
        finally:
            probe.close()
    except Exception:
        errors.append(f"Configuration port invalide: ORION_PORT={os.environ.get('ORION_PORT', '')}")

    # 8. Auto-detect VRAM GPU → appliquer profil depuis _gpu_profiles
    try:
        import subprocess as _sp
        _nv = _sp.run(
            ["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5,
        )
        if _nv.returncode == 0:
            _vrams = [int(v.strip()) for v in _nv.stdout.strip().splitlines() if v.strip().isdigit()]
            if _vrams:
                _vram_gb = max(_vrams) / 1024
                _profile = (
                    "4gb"  if _vram_gb < 6  else
                    "8gb"  if _vram_gb < 10 else
                    "12gb" if _vram_gb < 20 else
                    "24gb"
                )
                _changed = config.apply_gpu_profile(_profile)
                if _changed:
                    warnings.append(
                        f"Profil GPU auto-appliqué ({_profile}, {_vram_gb:.0f} Go VRAM) : "
                        + ", ".join(_changed)
                    )
    except FileNotFoundError:
        pass  # nvidia-smi absent → GPU non disponible ou CPU uniquement
    except Exception:
        pass

    return errors, warnings, ollama_models

# ─── Main ─────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    # ── Rotation JSONL si > 100 Mo ────────���─────────────────────────────────
    _MEM_MAX = 100_000_000  # 100 Mo
    if MEMORY_FILE.exists() and MEMORY_FILE.stat().st_size > _MEM_MAX:
        _archive = MEMORY_FILE.with_name(
            f"conversations.{datetime.now().strftime('%Y%m%d_%H%M%S')}.jsonl.bak"
        )
        MEMORY_FILE.rename(_archive)
        print(f"   Archive  : memoire archivee -> {_archive.name}")

    # ── Compter les sessions connues sur disque ──────────────���───────────────
    known_sessions: set = set()
    if MEMORY_FILE.exists():
        with MEMORY_FILE.open("r", encoding="utf-8") as _f:
            for _line in _f:
                try:
                    _r = json.loads(_line.strip())
                    if _r.get("session_id"):
                        known_sessions.add(_r["session_id"])
                except Exception:
                    pass

    # ── Boot check ───────────────────────────────────────────────────────────
    _errors, _warnings, _ollama_models = _boot_check()

    _mem_size   = f"{MEMORY_FILE.stat().st_size / 1_000_000:.1f} Mo" if MEMORY_FILE.exists() else "vide"
    _disk_free  = f"{shutil.disk_usage(ROOT).free / 1e9:.1f} Go"
    _n_ollama   = f"{len(_ollama_models)} modeles" if _ollama_models else "non joignable"
    _sem_status = (f"OK ({semantic_memory.count()} docs)"
                   if semantic_memory and semantic_memory.available
                   else "non dispo (pip install chromadb sentence-transformers)")
    _agent_stat = "OK" if _AGENT_IMPORT_OK else "non dispo"
    _host = os.environ.get("ORION_HOST", "127.0.0.1")
    _port = int(os.environ.get("ORION_PORT", "8000"))

    print("=" * 60)
    print("  ORION v3.0 — Orchestrateur IA local")
    print("=" * 60)
    print(f"  Modeles   : {len(config.models)} config / Ollama {_n_ollama}")
    print(f"  Regles    : {len(config.rules)} regles de routing")
    print(f"  Profil    : {profile.count()} faits charges")
    print(f"  Memoire   : {len(known_sessions)} sessions ({_mem_size})")
    print(f"  Semantique: {_sem_status}")
    print(f"  Agent     : {_agent_stat}")
    print(f"  Mode      : {ORION_MODE} (strict_prod={STRICT_PROD})")
    print(f"  Sem warm  : {'on' if SEMANTIC_PREWARM else 'off'}")
    print(f"  Agent cap : {AGENT_MAX_RUNNING} tâches simultanées")
    print(f"  Disque    : {_disk_free} libres")
    print(f"  Bind      : {_host}:{_port}")
    print(f"  Desktop   : {'pyautogui+mss OK' if DESKTOP_AVAILABLE else 'non disponible'}")
    print(f"  Auth      : {'ORION_KEY active' if _runtime_orion_api_key() else 'loopback-only (pas de ORION_KEY)'}")
    print(f"  Supervis. : {'approval requis' if ORION_REQUIRE_APPROVAL else 'advisory only'}")
    print(f"  Budget    : {ORION_SENSITIVE_ACTIONS_PER_HOUR} actions sensibles / heure / IP")
    print(f"  Alerts    : {'webhook ON' if ORION_ALERT_WEBHOOK else 'local log only'}")
    if STRICT_PROD:
        print(f"  Run policy: {'unsafe autorisé' if ALLOW_UNSAFE_RUN_IN_PROD else 'unsafe bloqué'}")
    if _warnings:
        print()
        for w in _warnings:
            print(f"  [WARN]  {w}")
    if _errors:
        print()
        for e in _errors:
            print(f"  [ERROR] {e}")
        print("  Arret — corriger les erreurs ci-dessus.")
        sys.exit(1)
    print("=" * 55)
    uvicorn.run(app, host=_host, port=_port, log_level="error")
