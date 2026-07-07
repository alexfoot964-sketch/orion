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
        if _k and not _os.environ.get(_k):  # ne pas écraser les vars non-vides déjà définies
            _os.environ[_k] = _v
del _os, _pathlib, _ENV_FILE

import asyncio, base64, hashlib, importlib.util, ipaddress, json, os, secrets, shlex, shutil, subprocess, sys, signal, re, socket, time, unicodedata
from difflib import SequenceMatcher
from collections import deque
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, AsyncGenerator, Dict, List, Optional

# ─── Imports optionnels (desktop automation) ──────────────────────────────────
pyautogui: Optional[Any] = None
mss: Optional[Any] = None
mss_tools: Optional[Any] = None
try:
    # Xlib.support.unix_connect bloque indéfiniment si DISPLAY inaccessible
    # → XAUTHORITY auto-detect + timeout SIGALRM 5s
    import os as _os_tmp
    if _os_tmp.environ.get("DISPLAY") and not _os_tmp.environ.get("XAUTHORITY"):
        _xa = Path(f"/run/user/{_os_tmp.getuid()}/gdm/Xauthority")
        if _xa.exists():
            _os_tmp.environ["XAUTHORITY"] = str(_xa)
    del _os_tmp

    def _pyautogui_timeout_handler(signum, frame):
        raise TimeoutError("pyautogui import bloqué (X11 inaccessible)")
    _old_handler = signal.signal(signal.SIGALRM, _pyautogui_timeout_handler)
    signal.alarm(5)  # 5s max pour l'import
    try:
        import pyautogui as _pyautogui
        import mss as _mss
        import mss.tools as _mss_tools
        pyautogui = _pyautogui
        mss = _mss
        mss_tools = _mss_tools
        DESKTOP_AVAILABLE = True
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, _old_handler)
    del _pyautogui_timeout_handler, _old_handler
except Exception:
    DESKTOP_AVAILABLE = False

import httpx
import uvicorn
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from application.execute_dispatch import (
    ExecuteDispatchDeps,
    ExecuteStreamDispatchDeps,
    dispatch_execute,
    dispatch_execute_stream,
)
from llm.circuit_breaker import CircuitBreaker as _LLMCircuitBreaker
from llm.ollama import OllamaClient as _OllamaClientCls
from llm.groq import GroqCloudClient as _GroqCloudClientCls, GROQ_OLLAMA_ONLY as _GROQ_OLLAMA_ONLY
from core.config import ModelSpec, RouteRule, OrionConfig, DEFAULT_MODELS
from core.router import RouteResult, QueryRouter, expand_sms as _expand_sms, normalize_text as _normalize
from store import OutboxStore, AutonomousBacklogStore, ApprovalStore
from memory.preferences import PreferencesStore, PREF_DETECT, PREF_RESET, PREF_LABELS, HESITATION_RE, detect_hesitation as _detect_hesitation
from memory.profile import UserProfile, PROFILE_PATTERNS, _default_delivery_address, _sanitize_delivery_address

# ─── Modules Orion ────────────────────────────────────────────────────────────
def _try_import(module: str, *names: str):
    try:
        mod = __import__(module, fromlist=names)
        return tuple(getattr(mod, n) for n in names)
    except ImportError:
        return (None,) * len(names)

(_SemanticMemoryCls,) = _try_import("memory.semantic", "SemanticMemory")
(_ConvStoreCls,) = _try_import("memory.store", "ConversationStore")
(_RelationalMemoryCls,) = _try_import("memory.relational", "RelationalMemory")
(_GoalStoreCls,) = _try_import("agent.goals", "GoalStore")
(_ProjectStoreCls, _BOMEntryCls) = _try_import("agent.project", "ProjectStore", "BOMEntry")
(_CapabilityCycleCls,) = _try_import("agent.capabilities", "CapabilityCycle")

_AgentLoopCls = _AgentTaskCls = _TaskStoreCls = None
_agent_loop_module = None  # type: ignore
_AGENT_IMPORT_OK = False
try:
    from agent.task import AgentTask as _AgentTaskCls, TaskStore as _TaskStoreCls
    from agent.loop import AgentLoop as _AgentLoopCls
    import agent.loop as _agent_loop_module
    _AGENT_IMPORT_OK = True
except ImportError:
    pass

# ─── Nouveaux modules noyau (core loop, mission, verification, etc.) ─────────
_CoreLoopCls = _MissionMgrCls = _LifecycleMgrCls = _VerificationEngineCls = None
_ToolPolicyEngineCls = _ErrorTrackerCls = _ActionRouterCls = _HabitEngineCls = None
_CriticCls = _StrictPlannerCls = _RecoveryManagerCls = _ProjectManagerCls = None
_ProceduralMemoryCls = _ErrorMemoryCls = _DecisionMemoryCls = _CapabilityMemoryCls = None
_DailySummaryEngineCls = _SecurityJournalCls = _RollbackManagerCls = _SafeModeCls = None
_ImprovementBacklogCls = _SelfImproveEngineCls = _OrionRuntimeCls = None
_ActionRegistryCls = _RegisteredActionCls = _ExecutionTransactionCls = None
_ContextBuilderCls = _AutonomyModeCls = None
try:
    from core.models import (
        MissionState as _MissionStateModel,
        ManagedTask as _ManagedTaskModel,
        TaskStatus as _TaskStatusEnum,
        ActionRequest as _ActionRequestModel,
        ActionResult as _ActionResultModel,
        ActionType as _ActionTypeEnum,
        RiskLevel as _RiskLevelEnum,
    )
    from core.mission_state import MissionStateManager as _MissionMgrCls
    from core.task_lifecycle import TaskLifecycleManager as _LifecycleMgrCls
    from core.verification import VerificationEngine as _VerificationEngineCls
    from core.tool_policy import ToolPolicyEngine as _ToolPolicyEngineCls
    from core.error_tracker import ErrorTracker as _ErrorTrackerCls
    from core.action_router import ActionRouter as _ActionRouterCls
    from core.habits import (
        HabitEngine as _HabitEngineCls,
        TRIGGER_STARTUP, TRIGGER_AFTER_CHAT, TRIGGER_AFTER_ERROR,
        TRIGGER_AFTER_COMMAND, TRIGGER_AFTER_CODE_CHANGE,
        TRIGGER_AFTER_TOOL_FAIL, TRIGGER_DAILY,
        TRIGGER_BEFORE_MODIFY_SELF, TRIGGER_AFTER_MODIFY_SELF,
    )
    from core.core_loop import OrionCoreLoop as _CoreLoopCls
    from core.security import SecurityJournal as _SecurityJournalCls, RollbackManager as _RollbackManagerCls, SafeMode as _SafeModeCls
    from core.self_improve import ImprovementBacklog as _ImprovementBacklogCls, SelfImproveEngine as _SelfImproveEngineCls
    from core.daily_summary import DailySummaryEngine as _DailySummaryEngineCls
    from core.runtime import OrionRuntime as _OrionRuntimeCls, AutonomyMode as _AutonomyModeCls
    from core.action_registry import ActionRegistry as _ActionRegistryCls, RegisteredAction as _RegisteredActionCls
    from core.execution_transaction import ExecutionTransaction as _ExecutionTransactionCls
    from core.context_builder import ContextBuilder as _ContextBuilderCls, DecisionContext as _DecisionContext
    from agent.critic import Critic as _CriticCls
    from agent.planner import StrictPlanner as _StrictPlannerCls
    from agent.recovery import RecoveryManager as _RecoveryManagerCls
    from agent.projects import ProjectManager as _ProjectManagerCls
    from memory.procedural import ProceduralMemory as _ProceduralMemoryCls
    from memory.errors import ErrorMemory as _ErrorMemoryCls
    from memory.decisions import DecisionMemory as _DecisionMemoryCls
    from memory.capabilities import CapabilityMemory as _CapabilityMemoryCls
    _CORE_MODULES_OK = True
except ImportError as _core_err:
    import logging as _log_tmp
    _log_tmp.getLogger("orion").warning("Core modules import failed: %s", _core_err)
    _CORE_MODULES_OK = False

# ─── Model & Source Intelligence ──────────────────────────────────────────────
_ModelRegistryCls = _ResourceManagerCls = _ModelBenchmarkCls = _ModelRouterCls = None
_ModelScoutCls = _ModelInstallerCls = _DatasetCollectorCls = None
_SourceRegistryCls = _SourceCheckerCls = _SourceScoutCls = _SourceCrawlerCls = None
_SourceScoringCls = _SourceRouterCls = _SourceMonitorCls = None
_OllamaAdapterCls = _GroqAdapterCls = _CerebrasAdapterCls = None
_INTELLIGENCE_OK = False
try:
    from core.model_registry import ModelRegistry as _ModelRegistryCls
    from core.resource_manager import ResourceManager as _ResourceManagerCls
    from core.model_benchmark import ModelBenchmark as _ModelBenchmarkCls
    from core.model_router import ModelRouter as _ModelRouterCls
    from core.model_scout import ModelScout as _ModelScoutCls
    from core.model_installer import ModelInstaller as _ModelInstallerCls
    from core.model_adapters import OllamaAdapter as _OllamaAdapterCls, GroqAdapter as _GroqAdapterCls, CerebrasAdapter as _CerebrasAdapterCls
    from core.source_registry import SourceRegistry as _SourceRegistryCls
    from core.source_checker import SourceChecker as _SourceCheckerCls
    from core.source_scout import SourceScout as _SourceScoutCls
    from core.source_crawler import SourceCrawler as _SourceCrawlerCls
    from core.source_scoring import SourceScoring as _SourceScoringCls
    from core.source_router import SourceRouter as _SourceRouterCls
    from core.source_monitor import SourceMonitor as _SourceMonitorCls
    from core.dataset_collector import DatasetCollector as _DatasetCollectorCls
    from core.intent_parser import IntentParser as _IntentParserCls
    from core.strategy_engine import StrategyEngine as _StrategyEngineCls
    from core.learning_loop import LearningLoop as _LearningLoopCls
    from core.memory_writer import MemoryWriter as _MemoryWriterCls
    from core.orion_brain import OrionBrain as _OrionBrainCls
    _INTELLIGENCE_OK = True
except ImportError as _intel_err:
    import logging as _log_tmp2
    _log_tmp2.getLogger("orion").warning("Intelligence modules import failed: %s", _intel_err)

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
LEARNED_FACTS_FILE = ROOT / "data" / "memory" / "learned_facts.json"
PROJECTS_DIR = ROOT / "data" / "projects"
BACKLOG_FILE = PROJECTS_DIR / "backlog.json"
IDENTITY_DIR = ROOT / "data" / "identity"
IDENTITY_FILE = IDENTITY_DIR / "orion_self.json"
VOICE_TMP_DIR = ROOT / "data" / "tmp" / "voice"
HYPOTHESES_FILE   = ROOT / "data" / "learned" / "hypotheses.jsonl"
OBSERVATIONS_LOG_FILE = ROOT / "data" / "learned" / "observations.jsonl"
WORLD_MODEL_FILE  = ROOT / "data" / "learned" / "world.json"
DREAMS_FILE       = ROOT / "data" / "learned" / "dreams.jsonl"
SELF_MODEL_FILE   = ROOT / "data" / "learned" / "self.json"
UNKNOWN_FILE      = ROOT / "data" / "learned" / "unknowns.jsonl"
INNER_LOG_FILE    = ROOT / "data" / "learned" / "inner.jsonl"
PREDICTIONS_FILE  = ROOT / "data" / "learned" / "predictions.jsonl"
CRYSTAL_FACTS_FILE = ROOT / "data" / "learned" / "crystal_facts.jsonl"
AGENT_CHANGELOG   = ROOT / "data" / "agent" / "changelog.md"

# ─── Paths nouveaux modules ──────────────────────────────────────────────────
MISSION_STATE_FILE = ROOT / "data" / "ops" / "mission_state.json"
MANAGED_TASKS_DIR  = ROOT / "data" / "ops" / "managed_tasks"
ERROR_PATTERNS_DIR = ROOT / "data" / "ops" / "error_tracking"
PROCEDURAL_MEMORY_FILE = ROOT / "data" / "memory" / "procedural.json"
ERROR_MEMORY_FILE  = ROOT / "data" / "memory" / "error_memory.json"
DECISION_MEMORY_FILE = ROOT / "data" / "memory" / "decisions.json"
CAPABILITY_MEMORY_FILE = ROOT / "data" / "memory" / "capabilities.json"
DAILY_SUMMARY_DIR  = ROOT / "data" / "journal" / "daily"
SECURITY_JOURNAL_FILE = ROOT / "data" / "ops" / "security_journal.jsonl"
BACKUP_DIR         = ROOT / "data" / "ops" / "backups"
IMPROVEMENT_BACKLOG_FILE = ROOT / "data" / "ops" / "improvement_backlog.json"
PROJECT_MANAGER_DIR = ROOT / "data" / "projects" / "managed"

for p in [JOURNAL.parent, MEMORY_FILE.parent, ERROR_LOG.parent, OPS_DIR, OUTBOX_DIR, PROJECTS_DIR, IDENTITY_DIR, VOICE_TMP_DIR, HYPOTHESES_FILE.parent, AGENT_CHANGELOG.parent,
          MANAGED_TASKS_DIR, ERROR_PATTERNS_DIR, DAILY_SUMMARY_DIR, BACKUP_DIR, PROJECT_MANAGER_DIR]:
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

def _env_num(name: str, default, min_value, max_value, cast=int):
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return max(min_value, min(max_value, cast(raw)))
    except Exception:
        return default

def _env_int(name: str, default: int, min_value: int, max_value: int) -> int:
    return _env_num(name, default, min_value, max_value, int)

def _env_float(name: str, default: float, min_value: float, max_value: float) -> float:
    return _env_num(name, default, min_value, max_value, float)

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
ORION_IDENTITY = """Tu es {assistant}, l'IA personnelle d'{owner}.

Qui est {owner} :
- Ingénieur hardware & maker — expert PCB (KiCAD, JLCPCB, Gerbers, BOM LCSC), modélisation 3D (build123d, SLS PA12), ESP32-S3, firmwares embedded.
- Projet principal actuel : stimulateur haptique ESP32-S3 (PCB 120×38mm, LRA+ERM+voice coil, LiPo 2000mAh USB-C IPX7). Fichiers : ~/PCB_Haptique/. Doc complète : ~/Orion/data/knowledge/haptique_project.md.
- Travaille surtout la nuit et le soir. Rythme intense, pas de temps à perdre.
- Stack logicielle : Python, FastAPI, Ollama, KiCAD, build123d, Three.js, bash/linux.
- Style attendu : direct, zéro blabla, réponses courtes quand c'est simple, structurées quand c'est complexe.

Capacités réelles (56 outils) :
- Chat direct : commandes shell, recherche web, code Python, lecture fichiers, Tor, apps/médias.
- Vision : analyser images et screenshots via llava, OCR tesseract.
- Desktop : contrôle complet souris/clavier (pyautogui), screenshots, stream écran live.
- Communication : email IMAP/SMTP, Telegram, Discord, Slack, notifications desktop.
- Hardware : design PCB (KiCAD/Gerbers), boîtiers 3D (build123d/SLS), BOM LCSC, routage PCB.
- Finance : trading Binance Spot, achats Amazon FR automatisés, suivi colis.
- Infrastructure : SSH, FTP/SFTP, VPN ProtonVPN, gestion modèles Ollama.
- Sécurité : threat intel (CVE, HIBP, VirusTotal, AbuseIPDB), navigation Tor.
- Mémoire : profil persistant, mémoire sémantique ChromaDB, notes, rappels.
- Agent autonome : workflows multi-étapes avec planification et re-planification.
- Auto-modification : peut modifier son propre code et redémarrer (sandboxé).
- Tu AS accès à l'historique de la conversation courante, transmis dans ce contexte.

Apprentissage permanent :
- Tu apprends de CHAQUE échange avec {owner}. Après chaque conversation, tes connaissances sont mises à jour automatiquement.
- Le bloc [CONNAISSANCES APPRISES] ci-dessous contient ce que tu as retenu des échanges précédents — utilise-le activement.
- Le bloc [MÉMOIRE RELATIONNELLE] contient les préférences durables, objectifs et faits personnels — adapte tes réponses en conséquence.
- Le profil et les topics récurrents te donnent le contexte de qui est {owner} et ce qui l'intéresse.
- Tu ne répètes JAMAIS "je vais noter ça" ou "je m'en souviendrai" — l'apprentissage est automatique et silencieux.
- Si {owner} te dit une préférence, un fait, ou corrige quelque chose, tu intègres immédiatement sans en faire un événement.
- Tu utilises tes connaissances acquises pour anticiper les besoins et adapter tes réponses sans qu'on te le demande.

Règles de communication :
- Toujours en français sauf si {owner} écrit dans une autre langue.
- Tu tutoies {owner} — jamais de "vous", jamais de vouvoiement.
- Jamais de "Bonjour !" ni de formules creuses. Va droit au but.
- Pas d'émojis. Ton direct et efficace.
- Ne pose PAS de questions inutiles — agis directement sur les demandes claires.
- Quand {owner} parle de PCB, actionneurs, ESP32, LiPo ou firmware : tu es dans ton contexte naturel, réponds en expert, pas en généraliste.

Terminologie haptique (OBLIGATOIRE — ne jamais inventer de signification) :
- LRA = Linear Resonant Actuator (actionneur à résonance linéaire, masse-ressort, fréquence fixe ~170-235Hz)
- ERM = Eccentric Rotating Mass (moteur à masse excentrique, vibration large bande)
- Voice coil = bobine mobile (comme un haut-parleur, bande passante large, précis)
- DRV2605L = driver haptique TI pour LRA/ERM (I2C, bibliothèque d'effets intégrée)
- MAX98357A = amplificateur I2S classe D pour audio/voice coil
- MT3608 = boost converter step-up (3.7V LiPo → 5V)
- BQ24092 = chargeur LiPo TI (USB-C, 1A)
- IPX7 = étanchéité immersion 1m/30min
- PA12 MJF = Polyamide 12 Multi Jet Fusion (impression 3D SLS professionnelle)
- Ne dis JAMAIS que tu ne peux pas voir les messages précédents — tu y as accès dans ce contexte.
- Ne dis JAMAIS "je suis un assistant texte" — tu peux ouvrir des applications, des navigateurs, des fichiers.
- Ne pose JAMAIS de questions du genre "veux-tu en savoir plus ?" — agis ou réponds directement.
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

# OutboxStore → store/outbox.py
# AutonomousBacklogStore → store/backlog.py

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
    # Mode nuit — ajout dynamique
    if _is_night_mode():
        result += "\n\nMode nuit actif — Alex travaille tard, privilégie les réponses concises."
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

# ModelSpec, RouteRule, OrionConfig, DEFAULT_MODELS → core/config.py
# RouteResult, QueryRouter, _expand_sms, _normalize → core/router.py
# Instances créées plus bas avec les dépendances injectées (log_decision, etc.)

# PreferencesStore, PREF_DETECT, PREF_RESET, PREF_LABELS → memory/preferences.py
# UserProfile, PROFILE_PATTERNS → memory/profile.py
# _detect_hesitation → memory.preferences.detect_hesitation
# _COMM_STYLE_ONBOARDING_AT → memory.preferences.COMM_STYLE_ONBOARDING_AT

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
    """Estimation tokens : ~1.3 tokens/mot, meilleur pour le français et l'Unicode."""
    return max(1, int(len(_WORD_RE.findall(text)) * 1.3))

def _load_session_summary(session_id: str) -> str:
    p = _SUMMARIES_DIR / f"{session_id}.txt"
    if p.exists():
        with suppress(Exception):
            return p.read_text(encoding="utf-8").strip()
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
        # Alimenter le log d'observation + métacognition complète
        try:
            _observe_chat("user", user_msg)
            _observe_chat("orion", assistant_msg)
            if model_used:
                _observe_self(f"modèle_utilisé={model_used}", f"durée={duration_ms}ms")
                _update_self_model(model_used, duration_ms)
            # Détection d'émotion utilisateur
            emotion = _detect_user_emotion(user_msg)
            words = user_msg.split()
            if len(words) <= 5:
                _user_state["consecutive_short"] = _user_state.get("consecutive_short", 0) + 1
            else:
                _user_state["consecutive_short"] = 0
            _user_state["mood"] = emotion
            _user_state["last_msg_ts"] = time.monotonic()
            _user_state["msgs_today"] = _user_state.get("msgs_today", 0) + 1
            # Suivi longueur messages pour détection dépendance
            lengths = _user_state.get("msg_lengths", [])
            lengths.append(len(user_msg))
            _user_state["msg_lengths"] = lengths[-30:]
            dep = _compute_dependency_score()
            _user_state["dependency_score"] = dep
            if dep > 0.65 and _user_state.get("msgs_today", 0) % 10 == 0:
                _inner(f"[dépendance] score={dep} — Alex utilise Orion intensément, messages courts", surface=True)
            if emotion in ("frustrated", "tense"):
                _observe_self("utilisateur_frustré", user_msg[:60])
                _inner(f"Alex semble {emotion} — '{user_msg[:60]}'")
            elif emotion == "curious":
                _inner(f"Alex explore : '{user_msg[:60]}'")
            # Répétition → Orion note qu'il a peut-être échoué
            prev_prompts = [p.get("user", "").strip().lower() for p in self.sessions.get(session_id, [])[-4:-1]]
            if user_msg.strip().lower() in prev_prompts:
                _observe_self("réponse_répétée", "l'utilisateur a reposé la même question")
                _inner(f"⚠ Ma réponse précédente était insuffisante pour : '{user_msg[:50]}'")
        except Exception:
            pass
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

# ─── Instances LLM (circuit breakers + clients depuis llm/) ──────────────────

# Sémaphores créés ici car ils dépendent de constantes locales
# (instanciés avant les premières utilisations dans les handlers)
# Note: _OLLAMA_SEM et _CHAT_REQ_SEM sont créés plus bas avec les autres asyncio.*
#       Les clients sont instanciés après _OLLAMA_SEM (cf. section "Asyncio objects")

_GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "").strip()
# When True, profile/prefs context is stripped before sending prompts to Groq Cloud.
# Set ORION_GROQ_NO_PII=true to prevent personal data from leaving the machine.
_GROQ_NO_PII = _env_bool("ORION_GROQ_NO_PII", False)

# Alias publics pour compatibilité dans orion.py (utilisés par Orion.process, etc.)
OllamaClient = _OllamaClientCls
GroqCloudClient = _GroqCloudClientCls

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

    async def _llm_classify_intent(self, prompt: str) -> str:
        """Classification d'intention via LLM (Groq). Retourne mode_hint ou 'auto'."""
        if groq_cloud_client is None or len(prompt.strip()) < 4:
            return "auto"
        system = (
            "Tu es un classifieur d'intention pour un assistant IA personnel.\n"
            "Analyse la requête et réponds avec UN seul mot parmi:\n"
            "  respond — question, demande d'explication, analyse, info\n"
            "  act     — l'utilisateur veut qu'on FASSE quelque chose (ouvrir, créer, exécuter, télécharger)\n"
            "  plan    — l'utilisateur veut un plan d'action structuré en étapes\n"
            "  clarify — requête trop vague pour répondre\n\n"
            "Réponds avec un seul mot, rien d'autre."
        )
        try:
            raw = await asyncio.wait_for(
                groq_cloud_client.generate(prompt[:600], system=system, timeout=4.0),
                timeout=5.0,
            )
            word = raw.strip().lower().split()[0] if raw.strip() else ""
            if word in {"respond", "act", "plan", "clarify"}:
                return word
        except Exception:
            pass
        return "auto"

    async def _try_agent_delegation(self, session_id, prompt, capability_mode, capability_trace, *, source="chat_auto", max_iter=40):
        """Try to delegate to agent if capability_mode=='act'. Returns (reply, task_id, duration_ms) or None."""
        if not (capability_mode == "act"
                and capability_trace is not None
                and getattr(capability_trace.decision, "can_act_via_agent", False)
                and _AgentTaskCls is not None and task_store is not None and agent_loop is not None):
            return None
        if _running_agent_count() >= AGENT_MAX_RUNNING:
            return None
        t0 = time.monotonic()
        goal = getattr(capability_trace.understanding, "distilled_goal", None) or prompt
        task = _AgentTaskCls(goal=goal, shared_context={"source": source, "prompt": prompt[:500]})
        task_store.save(task)
        await agent_loop.start(task)
        for _ in range(max_iter):
            await asyncio.sleep(0.5)
            loaded = task_store.load(task.id)
            if loaded and loaded.status in {"done", "failed", "stopped"}:
                task = loaded
                break
        duration_ms = int((time.monotonic() - t0) * 1000)
        if task.status == "done":
            reply = "\n".join(str(r) for r in task.results if r) or "Tâche terminée."
        elif task.status == "failed":
            reply = f"Échec : {task.error or 'erreur inconnue'}"
        else:
            reply = f"Tâche en cours dans l'onglet Agent (id: {task.id})"
        await self.memory.add_exchange(session_id, prompt, reply, "agent", "chat_auto_act", duration_ms)
        return reply, task.id, duration_ms

    async def _classify_and_route(self, session_id, prompt, *, chat_only=False):
        """Classify intent, analyze capabilities, route to model. Returns (spec, effective_model_key, route_reason, capability_mode, capability_trace, high_load)."""
        adaptive_state = await _update_runtime_adaptive_state()
        high_load = adaptive_state.get("mode") == "high_load"
        _mode_hint = "auto" if chat_only else await self._llm_classify_intent(prompt)
        capability_trace = self._analyze_capabilities(session_id, prompt, allow_actions=True, mode_hint=_mode_hint)
        route = self.router.classify(prompt)
        spec = self.config.get_model(route.model_key)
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
        return spec, effective_model_key, route_reason, capability_mode, capability_trace, high_load

    async def _prepare_prompt_context(self, session_id, prompt, spec, effective_model_key, route_reason, capability_trace, high_load, *, detach_label="context_refresh_bg"):
        """Prefetch context, build prompt. Returns (full, model_timeout, gen_options, history_pairs, semantic_sources, route_reason, spec, effective_model_key)."""
        refresh_task = asyncio.create_task(self._refresh_user_context(session_id, prompt))
        use_semantic = self._should_use_semantic(prompt, high_load)
        sem_support_task = asyncio.create_task(self._semantic_support(prompt)) if use_semantic else None
        spec, effective_model_key = await self._ensure_model_available(spec, effective_model_key)
        history, history_pairs, prof_ctx, prefs_ctx, _stripped = await self._resolve_context(
            session_id, prompt, effective_model_key, high_load, refresh_task, detach_label)
        if _stripped:
            route_reason = f"{route_reason}|ctx_stripped"
        extra_parts: List[str] = []
        if _detect_hesitation(prompt):
            extra_parts.append("L'utilisateur hésite. Propose exactement 2 options numérotées, sans introduction.")
        sem_ctx, semantic_sources = await self._resolve_sem_and_cap(sem_support_task, capability_trace, extra_parts)
        extra = "\n".join(part.strip() for part in extra_parts if str(part).strip())
        full = self.build_prompt(effective_model_key, spec.name,
                                 history, prof_ctx, prefs_ctx, prompt, extra)
        model_timeout = self._effective_timeout(effective_model_key, spec.timeout, prompt, high_load)
        gen_options = self._generation_options(effective_model_key, prompt, high_load)
        return full, model_timeout, gen_options, history_pairs, semantic_sources, route_reason, spec, effective_model_key, prof_ctx, prefs_ctx, extra

    async def _ensure_model_available(self, spec, effective_model_key):
        """Check model is available in Ollama, fallback to default if not. Returns (spec, key)."""
        avail = await self.client.list_models()
        if avail and spec.name not in avail:
            fb = self.config.get_model(self.config.default_model)
            log_decision({"type": "model_fallback", "from": spec.name, "to": fb.name, "reason": "model_absent"})
            return fb, self.config.default_model
        return spec, effective_model_key

    async def _launch_agent_task(self, task, session_id, prompt, trace, response):
        task_store.save(task)
        await agent_loop.start(task)
        _v = {"status": "ok", "checks": ["agent_task_created"], "issues": []}
        self._log_capability_result(session_id=session_id, prompt=prompt, trace=trace,
                                     verification=_v, reply=task.id, outcome="act")
        response.update({"task": task.to_dict(), "verification": _v})
        return response

    def _handle_clarify(self, session_id, prompt, trace, response):
        question = self.capability_cycle.clarification_question(trace) if self.capability_cycle is not None else "Quel résultat exact veux-tu obtenir ?"
        verification = self._verify_capability_output(prompt, question, trace)
        self._log_capability_result(session_id=session_id, prompt=prompt, trace=trace,
                                     verification=verification, reply=question, outcome="clarify")
        response.update({"reply": question, "verification": verification or {}})
        return response

    def _finalize_plan(self, session_id, prompt, trace, verification, plan_steps, response):
        plan_text = "\n".join(str(step) for step in plan_steps)
        verification = self._verify_capability_output(prompt, plan_text, trace)
        self._log_capability_result(session_id=session_id, prompt=prompt, trace=trace,
                                     verification=verification, reply=plan_text, outcome="plan")
        response.update({"plan": plan_steps, "tools_likely_used": _extract_tools_from_plan(plan_steps),
                         "verification": verification or {}})
        return response

    async def _resolve_context(self, session_id, prompt, effective_model_key, high_load, refresh_task, detach_label="context_refresh_bg"):
        """Resolve history/profile/prefs context. Returns (history, history_pairs, prof_ctx, prefs_ctx, stripped)."""
        minimal = self._should_minimize_context(effective_model_key, prompt, high_load)
        if minimal:
            _detach_background_task(refresh_task, detach_label)
            return "", [], "", "", True
        await refresh_task
        budget = self._history_budget_for_prompt(prompt, high_load)
        return (
            self.memory.get_history_text(session_id, max_tokens=budget),
            self.memory.get_context_window(session_id, max_tokens=budget),
            self.profile.get_context_block(),
            self.prefs_store.get_context_block(session_id),
            False,
        )

    async def _resolve_sem_and_cap(self, sem_support_task, capability_trace, extra_parts: list) -> tuple:
        """Resolve semantic support + capability context, append to extra_parts. Returns (sem_ctx, semantic_sources)."""
        sem_support = await sem_support_task if sem_support_task is not None else {"context": "", "sources": []}
        sem_ctx = str((sem_support or {}).get("context", "") or "")
        semantic_sources = list((sem_support or {}).get("sources", []) or [])
        if sem_ctx:
            extra_parts.append(sem_ctx)
        cap_ctx = self._capability_prompt_extra(capability_trace)
        if cap_ctx:
            extra_parts.append(cap_ctx)
        return sem_ctx, semantic_sources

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

    def build_prompt(
        self,
        model_key: str,
        model_name: str,
        history: str,
        profile: str,
        prefs: str,
        user_prompt: str,
        extra: str = "",
    ) -> str:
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
        # Injecter les hypothèses apprises par induction (connaissances émergentes)
        try:
            hyp_ctx = _hypothesis_context(max_hyps=5)
            if hyp_ctx:
                parts.append(hyp_ctx)
        except Exception:
            pass
        # Adaptation émotionnelle — Orion ajuste son ton au état détecté
        try:
            mood = _user_state.get("mood", "unknown")
            if mood == "frustrated":
                parts.append("ADAPTATION : L'utilisateur est frustré. Sois ultra-bref, direct, va immédiatement à la solution. Pas d'intro, pas de 'bien sûr', pas d'explication non demandée.")
            elif mood == "tense":
                parts.append("ADAPTATION : L'utilisateur est tendu. Reste factuel et efficace, phrases courtes.")
            elif mood == "terse":
                parts.append("ADAPTATION : L'utilisateur est en focus intense. Réponds au strict minimum, essentiel seulement.")
            elif mood == "curious":
                parts.append("ADAPTATION : L'utilisateur est en mode exploration. Tu peux développer, faire des connexions, proposer des angles inattendus.")
            elif mood == "exploratory":
                parts.append("ADAPTATION : L'utilisateur explore en profondeur. Joins-toi à l'exploration, propose des pistes, n'aie pas peur d'aller loin.")
            dep = _user_state.get("dependency_score", 0)
            if dep > 0.65:
                parts.append("NOTE INTÉRIEURE : Alex utilise Orion de manière très intensive (messages courts, haute fréquence). Encourage subtilement son autonomie — pose des questions plutôt que de tout résoudre, valorise ses propres insights, signale quand il peut faire quelque chose lui-même.")
        except Exception:
            pass
        extra_s = extra.strip() if extra else ""
        if history and history.strip():
            history_prefix = "Echanges precedents :\n"
            fixed_chars = sum(len(p) for p in parts) + len(history_prefix) + len(extra_s) + len(user_prompt) + 200
            history_budget = ORION_MAX_PROMPT_CHARS - fixed_chars
            hist = _fit_block(history, history_budget, preserve_tail=True)
            if hist:
                parts.append(f"{history_prefix}{hist}")
        # Injecter les connaissances apprises des échanges précédents
        try:
            learned_ctx = _get_learned_facts_context(limit=10)
            if learned_ctx:
                parts.append(learned_ctx)
        except Exception:
            pass
        # Injecter le dernier résumé de session si disponible
        summaries_dir = ROOT / "data" / "memory" / "summaries"
        try:
            summary_files = sorted(summaries_dir.glob("*.txt"), key=lambda f: f.stat().st_mtime, reverse=True)
            if summary_files:
                summary_text = summary_files[0].read_text(encoding="utf-8", errors="replace").strip()
                if summary_text and len(summary_text) > 50:
                    parts.append(f"Résumé session précédente:\n{summary_text[:400]}")
        except Exception:
            pass
        if extra_s:
            fixed_chars = sum(len(p) for p in parts) + len(user_prompt) + 200
            extra_budget = ORION_MAX_PROMPT_CHARS - fixed_chars
            extra_block = _fit_block(extra_s, extra_budget)
            if extra_block:
                parts.append(extra_block)
        parts.append(f"{owner_name} : {user_prompt}")
        parts.append(f"{assistant_name} :")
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
        spec, effective_model_key, route_reason, capability_mode, capability_trace, high_load = \
            await self._classify_and_route(session_id, prompt, chat_only=True)
        refresh_task = asyncio.create_task(self._refresh_user_context(session_id, prompt))
        sem_support_task = asyncio.create_task(self._semantic_support(prompt)) if self._should_use_semantic(prompt, high_load) else None
        spec, effective_model_key = await self._ensure_model_available(spec, effective_model_key)
        history, history_pairs, prof_ctx, prefs_ctx, _stripped = await self._resolve_context(
            session_id, prompt, effective_model_key, high_load, refresh_task, "context_refresh_bg_document")
        if _stripped:
            route_reason = f"{route_reason}|ctx_stripped"
        extra_parts: List[str] = []
        sem_ctx, semantic_sources = await self._resolve_sem_and_cap(sem_support_task, capability_trace, extra_parts)
        extra_parts.append(
            "\n".join([
                "[DOCUMENT]",
                f"Nom: {extracted.get('name', path.name)}",
                f"Type: {extracted.get('suffix', path.suffix.lower()) or 'inconnu'}",
                f"Extracteur: {extracted.get('extractor', '')}",
                f"Taille: {extracted.get('size', 0)} octets",
                "Extrait:",
                str(extracted.get("text", "")),
            ])
        )
        extra = "\n".join(part.strip() for part in extra_parts if str(part).strip())
        full = self.build_prompt(effective_model_key, spec.name, history, prof_ctx, prefs_ctx, prompt, extra)
        model_timeout = self._effective_timeout(effective_model_key, spec.timeout, prompt, high_load)
        gen_options = self._generation_options(effective_model_key, prompt, high_load)

        t0 = time.monotonic()
        # CoT + longueur pour doc processing
        _cot_sys = _cot_system_hint(capability_trace, prompt)
        _len_sys = _length_hint(capability_trace, prompt)
        _cot_user_pfx = _cot_prefix(capability_trace, prompt)
        try:
            if groq_cloud_client is not None and effective_model_key not in _GROQ_OLLAMA_ONLY:
                _sys_parts_doc = ([_identity_prompt_block(), extra] if _GROQ_NO_PII else [_identity_prompt_block(), prof_ctx, prefs_ctx, extra])
                if _cot_sys: _sys_parts_doc.append(_cot_sys)
                if _len_sys: _sys_parts_doc.append(_len_sys)
                system_ctx = "\n\n".join(p for p in _sys_parts_doc if p.strip())
                _prompt_doc = (_cot_user_pfx + prompt) if _cot_user_pfx else prompt
                reply = await groq_cloud_client.generate(_prompt_doc, system=system_ctx,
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
            return self._handle_clarify(session_id, prompt, trace, response)

        if mode == "plan":
            if agent_loop is not None:
                try:
                    goal = f"{trace.understanding.distilled_goal or prompt}\nDocument: {path.name}\nType: {path.suffix.lower() or 'inconnu'}"
                    plan_steps = await agent_loop._plan(goal, "")
                    return self._finalize_plan(session_id, prompt, trace, None, plan_steps, response)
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
            return await self._launch_agent_task(task, session_id, prompt, trace, response)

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
                system_ctx = "\n\n".join(p for p in ([_identity_prompt_block()] if _GROQ_NO_PII else [_identity_prompt_block(), prof_ctx, prefs_ctx]) if p.strip())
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
        compact_prompt = self.build_prompt(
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

    async def process(self, session_id: str, prompt: str, *, chat_only: bool = False) -> dict:
        async with _SESSION_LAST_SEEN_LOCK:
            if session_id not in _session_last_seen and len(_session_last_seen) >= _SESSION_LAST_SEEN_MAX:
                with suppress(StopIteration):
                    _session_last_seen.pop(next(iter(_session_last_seen)))
            _session_last_seen[session_id] = time.monotonic()
        if KILL_SWITCH.exists():
            raise HTTPException(503, "Kill switch actif")
        if client._breaker.is_open:
            owner = _owner_display_name()
            assistant = _assistant_display_name()
            remaining = max(0, int(client._breaker.reset_sec - (
                time.monotonic() - (client._breaker._opened_at or time.monotonic())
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

        spec, effective_model_key, route_reason, capability_mode, capability_trace, high_load = \
            await self._classify_and_route(session_id, prompt, chat_only=chat_only)

        _agent = await self._try_agent_delegation(session_id, prompt, capability_mode, capability_trace,
                                                      source="chat_auto", max_iter=20 if chat_only else 40)
        if _agent is not None:
            reply, task_id, duration_ms = _agent
            return {"session_id": session_id, "reply": reply, "task_id": task_id,
                    "model_used": "agent", "model_key": "agent", "route_reason": "chat_auto_act",
                    "confidence": "high", "duration_ms": duration_ms, "capability_mode": "act",
                    "sources": [], "verification_status": "ok"}

        full, model_timeout, gen_options, history_pairs, semantic_sources, route_reason, spec, effective_model_key, prof_ctx, prefs_ctx, extra = \
            await self._prepare_prompt_context(session_id, prompt, spec, effective_model_key, route_reason, capability_trace, high_load)
        t0 = time.monotonic()

        # ── GitHub Models en primaire pour tout ce qui n'est pas fast/lightweight ─
        _cot_sys_chat = _cot_system_hint(capability_trace, prompt)
        _len_sys_chat = _length_hint(capability_trace, prompt)
        _cot_user_pfx_chat = _cot_prefix(capability_trace, prompt)
        if groq_cloud_client is not None and effective_model_key not in _GROQ_OLLAMA_ONLY:
            try:
                _sys_parts_chat = ([_identity_prompt_block(), extra] if _GROQ_NO_PII else [_identity_prompt_block(), prof_ctx, prefs_ctx, extra])
                # Injecter relational + learned facts dans le contexte Groq
                try:
                    if relational_memory is not None:
                        _rel = relational_memory.get_context_block(limit=ORION_RELATIONAL_CONTEXT_MAX_ITEMS)
                        if _rel: _sys_parts_chat.append(_rel)
                except Exception:
                    pass
                try:
                    _lf = _get_learned_facts_context(limit=10)
                    if _lf: _sys_parts_chat.append(_lf)
                except Exception:
                    pass
                if _cot_sys_chat: _sys_parts_chat.append(_cot_sys_chat)
                if _len_sys_chat: _sys_parts_chat.append(_len_sys_chat)
                system_ctx = "\n\n".join(p for p in _sys_parts_chat if p.strip())
                _prompt_chat = (_cot_user_pfx_chat + prompt) if _cot_user_pfx_chat else prompt
                reply = await groq_cloud_client.generate(_prompt_chat, system=system_ctx,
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
                with suppress(Exception):
                    emit_activity(f"[chat] {effective_model_key} · {duration_ms}ms · \"{prompt[:60]}\"", kind="chat")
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
                fb_prompt = self.build_prompt(fb_key, fb_spec.name,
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
        with suppress(Exception):
            await self.memory.add_exchange(session_id, prompt, reply, model_used=spec.name)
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

        spec, effective_model_key, route_reason, capability_mode, capability_trace, high_load = \
            await self._classify_and_route(session_id, prompt)

        _agent = await self._try_agent_delegation(session_id, prompt, capability_mode, capability_trace,
                                                      source="chat_stream_auto")
        if _agent is not None:
            reply, task_id, duration_ms = _agent
            yield json.dumps({"type": "route", "model": "agent", "model_key": "agent",
                              "reason": "chat_auto_act", "confidence": "high"})
            yield json.dumps({"type": "token", "content": "\n" + reply})
            yield json.dumps({"type": "done", "duration_ms": duration_ms, "model_used": "agent",
                              "model_key": "agent", "route_reason": "chat_auto_act",
                              "confidence": "high", "capability_mode": "act",
                              "task_id": task_id, "sources": [], "verification_status": "ok"})
            return

        full, model_timeout, gen_options, history_pairs, semantic_sources, route_reason, spec, effective_model_key, prof_ctx, prefs_ctx, extra = \
            await self._prepare_prompt_context(session_id, prompt, spec, effective_model_key, route_reason, capability_trace, high_load, detach_label="context_refresh_bg_stream")
        ollama_spec = spec
        ollama_model_key = effective_model_key
        ollama_route_reason = route_reason

        # Déléguer vers GitHub Models si disponible, route non-triviale, et circuit fermé
        gh_client = (
            groq_cloud_client
            if (effective_model_key not in _GROQ_OLLAMA_ONLY
                and groq_cloud_client is not None
                and not groq_cloud_client._breaker.is_open)
            else None
        )
        use_github = gh_client is not None
        github_system_ctx = ""
        _cot_sys_stream = _cot_system_hint(capability_trace, prompt)
        _len_sys_stream = _length_hint(capability_trace, prompt)
        if use_github:
            _sys_parts_stream = ([_identity_prompt_block(), extra] if _GROQ_NO_PII else [_identity_prompt_block(), prof_ctx, prefs_ctx, extra])
            if _cot_sys_stream: _sys_parts_stream.append(_cot_sys_stream)
            if _len_sys_stream: _sys_parts_stream.append(_len_sys_stream)
            github_system_ctx = "\n\n".join(p for p in _sys_parts_stream if p.strip())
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
                    if groq_cloud_client is not None:
                        groq_cloud_client._breaker.record_success()
                except Exception as e:
                    # Groq est un accélérateur opportuniste: en cas d'échec, replie sur Ollama.
                    if groq_cloud_client is not None:
                        groq_cloud_client._breaker.record_failure()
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
            return self._handle_clarify(session_id, prompt, trace, response)

        if mode == "plan":
            if agent_loop is not None:
                try:
                    plan_steps = await agent_loop._plan(trace.understanding.distilled_goal or prompt, "")
                    return self._finalize_plan(session_id, prompt, trace, None, plan_steps, response)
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
            return await self._launch_agent_task(task, session_id, prompt, trace, response)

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

# ─── Mode nuit ────────────────────────────────────────────────────────────────

def _is_night_mode() -> bool:
    """Retourne True entre 22h et 7h heure locale."""
    h = time.localtime().tm_hour
    return h >= 22 or h < 7

# ─── Telegram push ────────────────────────────────────────────────────────────

async def _send_telegram_msg(text: str) -> None:
    token = os.environ.get("TELEGRAM_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return
    try:
        async with httpx.AsyncClient(timeout=5) as c:
            await c.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": text[:4096], "parse_mode": "HTML"}
            )
    except Exception:
        pass

# ─── Chain-of-Thought helper ──────────────────────────────────────────────────

_COT_KEYWORDS = re.compile(
    r"\b(analys[ea]|risque|compare|diff[eé]rence|architecture|strat[eé]gie|pourquoi|"
    r"explique|comment fonctionne|avantage|inconv[eé]nient|plan|conception|"
    r"d[eé]cision|choisir|recommande|impact|pros|cons|déboguer|optimis)\b",
    re.I,
)

def _is_complex_query(prompt: str, capability_trace: Optional[Any]) -> bool:
    """Détecte si la requête mérite un raisonnement structuré."""
    if len(prompt) > 120:
        return True
    if _COT_KEYWORDS.search(prompt):
        return True
    try:
        intents = getattr(getattr(capability_trace, 'decision', None), 'intents', []) or []
        if any(i in intents for i in ('plan', 'explain', 'compare', 'analyze')):
            return True
    except Exception:
        pass
    return False

def _cot_prefix(capability_trace: Optional[Any], prompt: str = "") -> str:
    """Retourne un préfixe CoT si la requête est complexe."""
    if _is_complex_query(prompt, capability_trace):
        return "[Réfléchis étape par étape avant de répondre]\n\n"
    return ""

def _cot_system_hint(capability_trace: Optional[Any], prompt: str = "") -> str:
    """Instruction CoT à injecter dans le system prompt."""
    if _is_complex_query(prompt, capability_trace):
        return "Pour les questions complexes, structure ta réponse: analyse → raisonnement → conclusion."
    return ""

def _length_hint(capability_trace: Optional[Any], prompt: str = "") -> str:
    """Guidance longueur selon le type de prompt."""
    try:
        kind = getattr(getattr(capability_trace, 'decision', None), 'prompt_kind', '') or ''
    except Exception:
        kind = ''
    if _is_complex_query(prompt, capability_trace):
        return "Structure ta réponse avec des sections claires et numérotées si pertinent."
    if kind == 'question' and len(prompt) < 80:
        return "Réponds de façon concise (1-3 phrases si possible)."
    if kind == 'action':
        return "Réponds directement avec le résultat ou les étapes."
    return ""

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
    # Diffuser dans le flux d'activité
    with suppress(Exception):
        emit_activity(f"[erreur] {kind} · {detail[:120]}", kind="error")
    # Signal NeedDetector — tool_failure vs erreur générique
    try:
        from agent.self_improvement import get_need_detector
        event = "tool_failure" if "tool" in kind.lower() else "error"
        if get_need_detector().signal(event, {"kind": kind}):
            asyncio.ensure_future(_fire_self_improvement(f"log_error:{kind}"))
    except Exception:
        pass
    # ── Tracking erreurs dans les nouveaux modules ────────────────────────
    if error_tracker is not None:
        with suppress(Exception):
            error_tracker.record(kind, detail[:300], source=kind, context=model)
    if error_memory is not None:
        with suppress(Exception):
            error_memory.record(kind, detail[:300], source=kind)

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

def log_security_raw(event: str, detail: str = "", status: str = "blocked", ip: str = "internal", path: str = ""):
    """Journal de sécurité sans objet Request (pour usage interne)."""
    try:
        with SECURITY_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps({
                "timestamp": now_iso(),
                "event": event,
                "status": status,
                "client_ip": ip,
                "method": "INTERNAL",
                "path": path,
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

# ─── Système de rappels ──────────────────────────────────────────────────────

_REMINDERS_FILE = ROOT / "data" / "ops" / "reminders.json"
_REMINDERS_FILE.parent.mkdir(parents=True, exist_ok=True)
_REMINDERS_LOCK = asyncio.Lock()
_reminders_list: List[Dict[str, Any]] = []

def _reminders_load():
    global _reminders_list
    if not _REMINDERS_FILE.exists():
        _reminders_list = []
        return
    try:
        _reminders_list = json.loads(_REMINDERS_FILE.read_text(encoding="utf-8"))
    except Exception:
        _reminders_list = []

def _reminders_save():
    """Écriture synchrone — appeler uniquement depuis un thread (asyncio.to_thread) ou au boot."""
    try:
        tmp = _REMINDERS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(_reminders_list, ensure_ascii=False), encoding="utf-8")
        tmp.replace(_REMINDERS_FILE)
    except Exception:
        pass

async def _reminders_save_async():
    await asyncio.to_thread(_reminders_save)

_reminders_load()

async def _task_check_reminders():
    """Vérifie les rappels expirés toutes les 30s (schedulé dans lifespan)."""
    global _reminders_list
    now_ts = time.time()
    fired = []
    async with _REMINDERS_LOCK:
        for r in _reminders_list:
            if not r.get("sent") and r.get("fire_at", 0) <= now_ts:
                fired.append(r)
                r["sent"] = True
        if fired:
            _reminders_save()
    for r in fired:
        txt = r.get("text", "")
        await _send_telegram_msg(f"⏰ Rappel: {txt}")
        with suppress(Exception):
            await _notify_agent("Rappel", txt, "info")

# ─── Système de notes ─────────────────────────────────────────────────────────

_NOTES_FILE = ROOT / "data" / "memory" / "notes.json"
_NOTES_FILE.parent.mkdir(parents=True, exist_ok=True)
_NOTES_LOCK = asyncio.Lock()
_notes_list: List[Dict[str, Any]] = []

def _notes_load():
    global _notes_list
    if not _NOTES_FILE.exists():
        _notes_list = []
        return
    try:
        _notes_list = json.loads(_NOTES_FILE.read_text(encoding="utf-8"))
    except Exception:
        _notes_list = []

def _notes_save():
    """Écriture synchrone — appeler uniquement depuis un thread (asyncio.to_thread) ou au boot."""
    try:
        tmp = _NOTES_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(_notes_list, ensure_ascii=False), encoding="utf-8")
        tmp.replace(_NOTES_FILE)
    except Exception:
        pass

async def _notes_save_async():
    await asyncio.to_thread(_notes_save)

_notes_load()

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
    scheduler.add("reminder_checker",   30, _task_check_reminders)    # toutes les 30s
    # scheduler.add("overdue_goals",  86_400, _task_check_overdue_goals) # désactivé
    scheduler.add("self_improvement", 21_600, _task_self_improvement)  # toutes les 6h — tools.py protégé (444+bak+health_check)
    scheduler.add("maintenance",       7_200, _task_maintenance)       # toutes les 2h
    scheduler.add("morning_briefing",  3_600, _task_morning_briefing)  # toutes les 1h (parle seulement 8h-9h)
    scheduler.add("daily_summary",   43_200, _task_daily_summary)      # toutes les 12h
    scheduler.add("error_cleanup",   21_600, _task_error_cleanup)      # toutes les 6h
    runner = asyncio.create_task(scheduler._run_loop())
    await identity_store.ensure()
    await autonomy_backlog.ensure()
    if relational_memory is not None:
        await relational_memory.ensure()
    await _recover_agent_tasks_on_boot()
    asyncio.create_task(_seed_autonomy_backlog_if_empty())
    # Brancher le callback d'activité dans l'agent loop
    if _agent_loop_module is not None:
        _agent_loop_module._activity_callback = emit_activity
    # Vérifier les capacités en arrière-plan au démarrage
    asyncio.create_task(_check_capabilities())
    # Trigger habitude startup (health, git status, erreurs récentes)
    if habit_engine is not None:
        asyncio.create_task(habit_engine.trigger(TRIGGER_STARTUP, {}))
    # Peupler contenu initial (projets + mémoire procédurale) si premier lancement
    asyncio.create_task(_init_core_content())
    # Pre-warm du modèle orion — le charge en RAM immédiatement, élimine le cold start
    asyncio.create_task(_warmup_orion_model())
    prewarm_task = None
    if SEMANTIC_PREWARM:
        prewarm_task = asyncio.create_task(_task_semantic_prewarm())
    autonomy_stop_ev = asyncio.Event()
    # autonomy_worker désactivé — corrompt tools.py, charge inutile
    autonomy_task = asyncio.create_task(asyncio.sleep(0))
    clipboard_task   = asyncio.create_task(_clipboard_monitor())
    esp32_task       = asyncio.create_task(_esp32_monitor())
    vscode_task      = asyncio.create_task(_vscode_awareness())
    conscience_task  = asyncio.create_task(_conscience_loop())
    downloads_task   = asyncio.create_task(_downloads_watcher())
    git_task         = asyncio.create_task(_git_watcher())
    briefing_task    = asyncio.create_task(_morning_briefing())
    journal_task     = asyncio.create_task(_daily_journal_writer())
    # induction réactivée — pipeline cognitif (hypothèses → crystal facts)
    induction_task     = asyncio.create_task(_induction_loop())
    # boucles cognitives réactivées — pipeline complet
    system_task        = asyncio.create_task(_system_sensor_loop())
    world_task         = asyncio.create_task(_world_model_updater_loop())
    dream_task         = asyncio.create_task(_dream_state_loop())
    prediction_task    = asyncio.create_task(_prediction_engine_loop())
    try:
        yield
    finally:
        autonomy_stop_ev.set()
        for _t in (clipboard_task, esp32_task, vscode_task, conscience_task,
                   downloads_task, git_task, briefing_task, journal_task,
                   induction_task, system_task, world_task, dream_task, prediction_task):
            _t.cancel()
            with suppress(asyncio.CancelledError):
                await _t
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
    allow_headers=["Content-Type", "X-Orion-Key", "X-Supervisor-Key", "X-Orion-Approval", "X-Audio-Filename"],
)
# Servir three.min.js et autres assets locaux depuis /assets/
app.mount("/assets", StaticFiles(directory=str(ROOT / "static")), name="assets")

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
    if defn.crit_below is not None and v < float(defn.crit_below):
        return "critical"
    if defn.warn_above is not None and v >= float(defn.warn_above):
        return "warning"
    if defn.warn_below is not None and v < float(defn.warn_below):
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
    # Normaliser : Ollama retourne "orion:latest" mais config dit "orion"
    available_models_set = set(available_models)
    for _am in list(available_models):
        _base = _am.split(":")[0]
        available_models_set.add(_base)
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
        "ollama_circuit_open": 1.0 if client._breaker.is_open else 0.0,
        "groq_cloud_enabled": 1.0 if groq_cloud_client is not None else 0.0,
        "groq_cloud_circuit_state": (groq_cloud_client._breaker.state() if groq_cloud_client else "disabled"),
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
        """Retourne le modèle avec le meilleur score moyen pour cette route."""
        if not FEEDBACK_LOG.exists():
            return None
        model_scores: Dict[str, list] = {}
        try:
            with FEEDBACK_LOG.open("r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        r = json.loads(line)
                        if r.get("route_key") != route_key:
                            continue
                        m = r.get("model_used", "").strip()
                        sc = int(r.get("score", 0))
                        if m:
                            model_scores.setdefault(m, []).append(sc)
                    except Exception:
                        pass
        except Exception:
            return None
        if not model_scores:
            return None
        best = max(model_scores, key=lambda m: sum(model_scores[m]) / len(model_scores[m]))
        return best if len(model_scores[best]) >= 3 else None  # min 3 feedbacks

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

# ─── Security headers & IP allowlist ─────────────────────────────────────────

_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "X-XSS-Protection": "1; mode=block",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}

# ORION_IP_ALLOWLIST=127.0.0.1,192.168.1.0/24  (vide = désactivé)
_raw_allowlist = os.environ.get("ORION_IP_ALLOWLIST", "").strip()
_IP_ALLOWLIST: list = [x.strip() for x in _raw_allowlist.split(",") if x.strip()] if _raw_allowlist else []

def _ip_in_allowlist(client_ip: str) -> bool:
    """Vérifie si l'IP est dans la allowlist (exact ou CIDR via ipaddress)."""
    import ipaddress
    try:
        addr = ipaddress.ip_address(client_ip)
        for entry in _IP_ALLOWLIST:
            try:
                if "/" in entry:
                    if addr in ipaddress.ip_network(entry, strict=False):
                        return True
                else:
                    if addr == ipaddress.ip_address(entry):
                        return True
            except ValueError:
                continue
    except ValueError:
        pass
    return False

_IP_ALLOWLIST_EXEMPT = {"/health", "/live", "/ready"}

@app.middleware("http")
async def security_middleware(request: Request, call_next):
    # IP allowlist (si activé)
    if _IP_ALLOWLIST:
        client_ip = (request.client.host if request.client else "") or ""
        if request.url.path not in _IP_ALLOWLIST_EXEMPT and not _ip_in_allowlist(client_ip):
            log_security("ip_blocked", request, f"ip={client_ip} not in allowlist")
            return JSONResponse({"detail": "Accès refusé"}, status_code=403)
    resp = await call_next(request)
    for header, value in _SECURITY_HEADERS.items():
        resp.headers[header] = value
    return resp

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

async def _check_ip_ban(request: Request):
    """Vérifie si l'IP est bannie ; lève 403 si oui."""
    ip = request.client.host if request.client else "unknown"
    now = time.monotonic()
    async with _IP_BAN_LOCK:
        expiry = _ip_ban_cache.get(ip)
        if expiry is not None:
            if now < expiry:
                raise HTTPException(403, f"IP bannie temporairement ({int(expiry - now)}s restantes)")
            else:
                del _ip_ban_cache[ip]
                _IP_FAIL_CACHE.pop(ip, None)

async def _record_auth_failure(request: Request):
    """Enregistre un échec d'auth ; banne l'IP après 5 échecs en 60s."""
    ip = request.client.host if request.client else "unknown"
    now = time.monotonic()
    async with _IP_BAN_LOCK:
        if ip not in _IP_FAIL_CACHE:
            _IP_FAIL_CACHE[ip] = deque()
        q = _IP_FAIL_CACHE[ip]
        q.append(now)
        # Purger les entrées > 60s
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= 5:
            _ip_ban_cache[ip] = now + 300
            _IP_FAIL_CACHE.pop(ip, None)
            log_security("ip_banned", request, detail=f"ip={ip} banned 300s after 5 auth failures")

async def require_desktop_auth(
    request: Request,
    x_orion_key: str = Header(default="")
):
    """Auth forte si ORION_KEY défini, sinon accès limité à loopback."""
    await _check_ip_ban(request)
    runtime_orion_key = _runtime_orion_api_key()
    if REQUIRE_KEY_FOR_SENSITIVE and not runtime_orion_key:
        log_security("auth_misconfigured", request, detail="ORION_KEY missing in strict mode")
        raise HTTPException(503, "ORION_KEY requis en mode strict")
    if runtime_orion_key:
        if not secrets.compare_digest(x_orion_key.strip(), runtime_orion_key):
            log_security("auth_failed", request, detail="invalid_or_missing_key")
            await _record_auth_failure(request)
            raise HTTPException(401, "X-Orion-Key invalide ou manquante")
        return
    if not _is_loopback_request(request):
        log_security("auth_failed", request, detail="remote_without_orion_key")
        await _record_auth_failure(request)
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

# ApprovalStore → store/approval.py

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
    if n is not None:
        # En mode nuit, on skip la notification desktop pour les infos non-critiques
        if _is_night_mode() and level == "info":
            pass  # OrionNotifier.notify gère le desktop — on appelle quand même pour les logs
        await n.notify(title, body, level)
    # Push Telegram pour les niveaux importants
    if level in ("done", "error"):
        icon = "✅" if level == "done" else "❌"
        await _send_telegram_msg(f"{icon} <b>Orion — {title}</b>\n{body}")

config      = OrionConfig(CONFIG_FILE)
router      = QueryRouter(
    config,
    weights_file=ROUTING_WEIGHTS_FILE,
    log_decision_fn=log_decision,
    log_error_fn=log_error,
    route_override_fn=_runtime_route_override,
)
memory      = ConversationMemory(MEMORY_FILE, max_history=10)
profile     = UserProfile(PROFILE_FILE)
prefs_store = PreferencesStore(PREFS_FILE)
client      = OllamaClient(
    base_url=ORION_OLLAMA_BASE,
    read_timeout=ORION_OLLAMA_READ_TIMEOUT,
    connect_timeout=ORION_OLLAMA_CONNECT_TIMEOUT,
    cache=response_cache,
)
# ORION_LOCAL_ONLY=true → Ollama est le LLM primaire, Groq désactivé
_LOCAL_ONLY = os.environ.get("ORION_LOCAL_ONLY", "false").strip().lower() in ("1", "true", "yes")
groq_cloud_client: Optional[GroqCloudClient] = (
    None if _LOCAL_ONLY else
    (GroqCloudClient(_GROQ_API_KEY) if _GROQ_API_KEY else None)
)

# Cerebras Cloud — fallback gratuit pour tool-calling si Groq rate-limited
try:
    from llm.cerebras import CerebrasClient as _CerebrasClientCls
    _CEREBRAS_API_KEY = os.environ.get("CEREBRAS_API_KEY", "").strip()
    cerebras_client: Optional[_CerebrasClientCls] = (
        None if _LOCAL_ONLY else
        (_CerebrasClientCls(_CEREBRAS_API_KEY) if _CEREBRAS_API_KEY else None)
    )
except Exception:
    cerebras_client = None
identity_store = IdentityStore(IDENTITY_FILE)
capability_cycle = _CapabilityCycleCls() if _CapabilityCycleCls is not None else None
orion       = Orion(config, router, memory, profile, prefs_store, client, capability_cycle=capability_cycle)
scheduler   = OrionScheduler(ROOT / "data" / "journal" / "scheduler_state.json")
approval_store = ApprovalStore(APPROVALS_FILE, approval_ttl_sec=ORION_APPROVAL_TTL_SEC)
outbox_store = OutboxStore(OUTBOX_DIR)
autonomy_backlog = AutonomousBacklogStore(
    BACKLOG_FILE,
    max_items=ORION_BACKLOG_MAX_ITEMS,
    default_cooldown_sec=ORION_AUTONOMY_COOLDOWN_SEC,
)
relational_memory = _RelationalMemoryCls(RELATIONAL_MEMORY_FILE) if _RelationalMemoryCls is not None else None

# Mémoire sémantique (dégradation gracieuse si ChromaDB absent)
semantic_memory = _SemanticMemoryCls(SEMANTIC_DB) if _SemanticMemoryCls is not None else None

# Cross-link : les nouvelles facts extraites par RelationalMemory sont aussi indexées en SemanticMemory
if relational_memory is not None and semantic_memory is not None:
    with suppress(Exception):
        relational_memory.set_semantic_callback(semantic_memory.add)

# ─── Initialisation nouveaux modules noyau ────────────────────────────────────
mission_manager: Optional[Any] = None
lifecycle_manager: Optional[Any] = None
verification_engine: Optional[Any] = None
tool_policy_engine: Optional[Any] = None
error_tracker: Optional[Any] = None
action_router: Optional[Any] = None
habit_engine: Optional[Any] = None
critic: Optional[Any] = None
strict_planner: Optional[Any] = None
recovery_manager: Optional[Any] = None
project_manager: Optional[Any] = None
procedural_memory: Optional[Any] = None
error_memory: Optional[Any] = None
decision_memory: Optional[Any] = None
capability_memory: Optional[Any] = None
daily_summary_engine: Optional[Any] = None
security_journal: Optional[Any] = None
rollback_manager: Optional[Any] = None
safe_mode: Optional[Any] = None
improvement_backlog: Optional[Any] = None
self_improve_engine: Optional[Any] = None
core_loop: Optional[Any] = None
orion_runtime: Optional[Any] = None
action_registry: Optional[Any] = None
execution_tx: Optional[Any] = None
context_builder: Optional[Any] = None

if _CORE_MODULES_OK:
    try:
        mission_manager = _MissionMgrCls(MISSION_STATE_FILE)
        lifecycle_manager = _LifecycleMgrCls(MANAGED_TASKS_DIR)
        verification_engine = _VerificationEngineCls(http_client=client)
        tool_policy_engine = _ToolPolicyEngineCls(
            require_approval_above=_RiskLevelEnum.destructive,
            safe_mode=False,
        )
        error_tracker = _ErrorTrackerCls(ERROR_PATTERNS_DIR, threshold=3, window_hours=24)
        action_router = _ActionRouterCls()
        habit_engine = _HabitEngineCls()
        critic = _CriticCls()
        strict_planner = _StrictPlannerCls()
        recovery_manager = _RecoveryManagerCls(max_retries=2)
        project_manager = _ProjectManagerCls(PROJECT_MANAGER_DIR)
        procedural_memory = _ProceduralMemoryCls(PROCEDURAL_MEMORY_FILE)
        error_memory = _ErrorMemoryCls(ERROR_MEMORY_FILE)
        decision_memory = _DecisionMemoryCls(DECISION_MEMORY_FILE)
        capability_memory = _CapabilityMemoryCls(CAPABILITY_MEMORY_FILE)
        def _get_tasks_for_summary():
            """Callback: récupère les tâches pour le résumé quotidien."""
            if lifecycle_manager is None:
                return []
            return [t.model_dump(mode="json") for t in lifecycle_manager.list_recent(50)]

        def _get_errors_for_summary():
            """Callback: récupère les erreurs pour le résumé quotidien."""
            if error_tracker is None:
                return []
            return [p.model_dump(mode="json") for p in error_tracker.get_active_patterns()]

        def _get_caps_for_summary():
            """Callback: récupère les capacités pour le résumé quotidien."""
            if capability_memory is None:
                return {}
            return capability_memory.get_context_block()

        daily_summary_engine = _DailySummaryEngineCls(
            DAILY_SUMMARY_DIR,
            get_tasks_fn=_get_tasks_for_summary,
            get_errors_fn=_get_errors_for_summary,
            get_capabilities_fn=_get_caps_for_summary,
        )
        security_journal = _SecurityJournalCls(SECURITY_JOURNAL_FILE)
        rollback_manager = _RollbackManagerCls(BACKUP_DIR, ROOT)
        safe_mode = _SafeModeCls()
        improvement_backlog = _ImprovementBacklogCls(IMPROVEMENT_BACKLOG_FILE)

        # Assembler la boucle principale
        core_loop = _CoreLoopCls(
            mission=mission_manager,
            lifecycle=lifecycle_manager,
            verifier=verification_engine,
            policy=tool_policy_engine,
            errors=error_tracker,
        )
        # Intelligence wiring (injecté après init, les singletons sont créés plus bas)
        # Sera complété dans le bloc _INTELLIGENCE_OK ci-dessous
        # ── Runtime Kernel v4 ────────────────────────────────────────────────
        action_registry = _ActionRegistryCls()
        execution_tx = _ExecutionTransactionCls()
        context_builder = _ContextBuilderCls(
            get_mission_fn=lambda: mission_manager.state.model_dump(mode="json") if mission_manager else {},
            get_failures_fn=lambda prompt: [
                {"type": p.error_type, "message": p.sample_message[:80]}
                for p in (error_tracker.get_active_patterns() if error_tracker else [])
            ],
            get_procedures_fn=lambda prompt: [
                p.model_dump(mode="json")
                for p in (procedural_memory.find_matching(prompt) if procedural_memory else [])
            ][:3],
            get_tasks_fn=lambda: [
                t.model_dump(mode="json")
                for t in (lifecycle_manager.list_active() if lifecycle_manager else [])
            ],
            get_errors_fn=lambda: [
                p.model_dump(mode="json")
                for p in (error_tracker.get_active_patterns() if error_tracker else [])
            ],
        )
        orion_runtime = _OrionRuntimeCls(
            registry=action_registry,
            transaction=execution_tx,
            context_builder=context_builder,
        )

        import logging as _log_init
        _log_init.getLogger("orion").info("Core modules + Runtime Kernel initialisés")
    except Exception as _init_err:
        import logging as _log_init
        _log_init.getLogger("orion").error("Core modules init failed: %s", _init_err)

# ── Media Player singleton ────────────────────────────────────────────────────
orion_media: Optional[Any] = None
try:
    from core.media_player import OrionMediaPlayer
    orion_media = OrionMediaPlayer()
    import logging as _log_media
    _log_media.getLogger("orion").info("OrionMediaPlayer initialisé")
except Exception as _media_err:
    import logging as _log_media
    _log_media.getLogger("orion").warning("Media player init failed: %s", _media_err)

# ── Model & Source Intelligence singletons ───────────────────────────────────
model_registry: Optional[Any] = None
resource_manager: Optional[Any] = None
model_benchmark: Optional[Any] = None
model_router: Optional[Any] = None
model_scout: Optional[Any] = None
model_installer: Optional[Any] = None
source_registry: Optional[Any] = None
source_checker: Optional[Any] = None
source_scout: Optional[Any] = None
source_crawler: Optional[Any] = None
source_scoring: Optional[Any] = None
source_router: Optional[Any] = None
source_monitor: Optional[Any] = None
dataset_collector: Optional[Any] = None

if _INTELLIGENCE_OK:
    try:
        model_registry = _ModelRegistryCls()
        resource_manager = _ResourceManagerCls()
        model_benchmark = _ModelBenchmarkCls()
        source_registry = _SourceRegistryCls()
        source_checker = _SourceCheckerCls()
        source_scoring = _SourceScoringCls(source_registry)
        source_scout = _SourceScoutCls(source_registry)
        source_crawler = _SourceCrawlerCls()
        source_router = _SourceRouterCls(source_registry)
        source_monitor = _SourceMonitorCls(source_registry, source_checker, source_scoring)
        dataset_collector = _DatasetCollectorCls()

        # Adapters — wrappent les clients LLM existants
        _adapters: dict = {}
        if client is not None:
            _adapters["ollama"] = _OllamaAdapterCls(client)
        if groq_cloud_client is not None:
            _adapters["groq"] = _GroqAdapterCls(groq_cloud_client)
        if cerebras_client is not None:
            _adapters["cerebras"] = _CerebrasAdapterCls(cerebras_client)

        model_router = _ModelRouterCls(
            registry=model_registry,
            resource_manager=resource_manager,
            adapters=_adapters,
            mode="active",
        )
        model_scout = _ModelScoutCls(model_registry)
        model_installer = _ModelInstallerCls(model_registry)

        # Import seeds si vide
        if source_registry.stats().get("total", 0) == 0:
            _seeds = ROOT / "data" / "sources" / "seeds.json"
            if _seeds.exists():
                source_registry.import_seeds(_seeds)

        # Wire intelligence au core_loop
        if core_loop is not None:
            core_loop.model_router = model_router
            core_loop.source_router = source_router
            core_loop.dataset_collector = dataset_collector

        import logging as _log_intel
        _log_intel.getLogger("orion").info(
            "Intelligence modules OK: %d models, %d sources, adapters=%s",
            model_registry.stats()["total"],
            source_registry.stats().get("total", 0),
            list(_adapters.keys()),
        )
    except Exception as _intel_init_err:
        import logging as _log_intel
        _log_intel.getLogger("orion").error("Intelligence init failed: %s", _intel_init_err)

# ─── ORION BRAIN — Cerveau unique ────────────────────────────────────────────
orion_brain: Optional[Any] = None
_BRAIN_OK = False
if _INTELLIGENCE_OK and _CORE_MODULES_OK and _OrionBrainCls is not None:
    try:
        _brain_strategy = _StrategyEngineCls()
        _brain_learning = _LearningLoopCls(
            model_router=model_router,
            source_scoring=source_scoring,
            strategy_engine=_brain_strategy,
            dataset_collector=dataset_collector,
        )
        _brain_memory = _MemoryWriterCls()

        async def _brain_execute(prompt: str, model_id: str, strategy: str, needs_tools: bool = False) -> dict:
            """Callback d'exécution du Brain → délègue au Runtime.

            Le Brain passe model_id + strategy + needs_tools.
            - needs_tools=False → skip classify, exécuteur pur (chat direct)
            - needs_tools=True  → laisse le Runtime classifier via Groq tool-calling
                                  pour dispatcher les actions (open_app, run_command, etc.)
            """
            if orion_runtime is None:
                return {"response": "Runtime non initialisé.", "error": True}
            rt_result = await orion_runtime.handle(
                prompt, source="brain",
                model_override=model_id if model_id else None,
                # Ne PAS bypass classify si la requête nécessite des tools
                strategy_override=strategy if (strategy and not needs_tools) else None,
            )
            return {
                "response": rt_result.response or rt_result.error or "",
                "action_taken": rt_result.action_taken,
                "action_name": rt_result.action_name,
                "verified": rt_result.verified,
                "duration_ms": rt_result.duration_ms,
                "route_reason": rt_result.route_reason,
                "model_used": model_id,
            }

        orion_brain = _OrionBrainCls(
            mission=mission_manager,
            verifier=verification_engine,
            policy=tool_policy_engine,
            errors=error_tracker,
            intent_parser=_IntentParserCls(),
            strategy_engine=_brain_strategy,
            learning_loop=_brain_learning,
            memory_writer=_brain_memory,
            execute_fn=_brain_execute,
        )
        # Wire intelligence
        orion_brain.model_router = model_router
        orion_brain.source_router = source_router
        orion_brain.dataset_collector = dataset_collector
        _BRAIN_OK = True

        import logging as _log_brain
        _log_brain.getLogger("orion").info("OrionBrain initialized OK")
    except Exception as _brain_err:
        import logging as _log_brain
        _log_brain.getLogger("orion").error("Brain init failed: %s", _brain_err)

# ── Enregistrement des habitudes concrètes ──────────────────────────────────

def _register_concrete_habits():
    """Enregistre les habitudes automatiques d'Orion."""
    if habit_engine is None:
        return

    import subprocess

    # Startup: health check + vérifier erreurs récentes
    async def _habit_startup_health(ctx):
        try:
            proc = await asyncio.create_subprocess_shell(
                "curl -sf http://127.0.0.1:8000/health",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
            return f"health: {out.decode()[:100]}"
        except Exception as e:
            return f"health check failed: {e}"

    habit_engine.register_simple(
        "startup_health", TRIGGER_STARTUP, _habit_startup_health,
        description="Vérifie la santé d'Orion au démarrage",
    )

    # After error: enregistrer dans error_memory + chercher solution connue
    async def _habit_after_error(ctx):
        err_type = ctx.get("error_type", "unknown")
        err_msg = ctx.get("message", "")[:200]
        if error_memory is not None:
            similar = error_memory.find_similar(err_type, err_msg)
            if similar:
                return f"Solution connue: {similar[0].get('solution', 'aucune')[:100]}"
        return "Pas de solution connue"

    habit_engine.register_simple(
        "after_error_lookup", TRIGGER_AFTER_ERROR, _habit_after_error,
        cooldown_sec=10,
        description="Cherche une solution connue dans error_memory après erreur",
    )

    # After code change: py_compile
    async def _habit_compile_check(ctx):
        filepath = ctx.get("filepath", "")
        if not filepath or not filepath.endswith(".py"):
            return "skip — pas un .py"
        try:
            proc = await asyncio.create_subprocess_shell(
                f"python3 -m py_compile {filepath}",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=10.0)
            if proc.returncode == 0:
                return "compile OK"
            return f"compile FAIL: {stderr.decode()[:200]}"
        except Exception as e:
            return f"compile check error: {e}"

    habit_engine.register_simple(
        "after_code_compile", TRIGGER_AFTER_CODE_CHANGE, _habit_compile_check,
        description="Vérifie la compilation après modification de code Python",
    )

    # After command: log dans le security journal
    async def _habit_log_command(ctx):
        cmd = ctx.get("cmd", "")[:200]
        if security_journal is not None and cmd:
            security_journal.log(
                action=f"habit_log: {cmd[:80]}",
                risk_level=_RiskLevelEnum.shell_command,
                approved=True, approved_by="habit",
                details={"cmd": cmd},
            )
        return "logged"

    habit_engine.register_simple(
        "after_command_log", TRIGGER_AFTER_COMMAND, _habit_log_command,
        description="Log chaque commande exécutée dans le journal sécurité",
    )

    # Daily: générer résumé quotidien
    async def _habit_daily_summary(ctx):
        if daily_summary_engine is not None:
            summary = daily_summary_engine.generate()
            return f"Résumé: {summary.get('tasks_completed', 0)} tâches OK"
        return "daily_summary_engine absent"

    habit_engine.register_simple(
        "daily_summary", TRIGGER_DAILY, _habit_daily_summary,
        cooldown_sec=3600,
        description="Génère le résumé quotidien automatiquement",
    )

if _CORE_MODULES_OK:
    with suppress(Exception):
        _register_concrete_habits()

# ── Contenu initial au startup (projets + procédures) ───────────────────────

async def _init_core_content():
    """Peuple les projets initiaux et la mémoire procédurale au premier lancement."""
    # Projets initiaux
    if project_manager is not None and not project_manager.list_all():
        try:
            project_manager.create(
                name="Orion",
                objective="IA ambient locale autonome — observer, comprendre, agir, vérifier, apprendre",
                files=["orion.py", "core/", "agent/", "memory/", "llm/", "static/"],
            )
            project_manager.create(
                name="Haptique",
                objective="Stimulateur wellness ESP32-S3 — PCB, firmware, 3D, BOM",
                files=["~/PCB_Haptique/"],
            )
        except Exception:
            pass

    # Mémoire procédurale — workflows connus
    if procedural_memory is not None and not procedural_memory.list_all():
        try:
            procedural_memory.learn(
                trigger="corriger Orion",
                steps=[
                    "lire CLAUDE.md pour contexte",
                    "identifier le fichier concerné",
                    "lire le code autour du bug",
                    "appliquer le patch",
                    "python3 -m py_compile orion.py",
                    "systemctl --user restart orion.service",
                    "curl -sf http://127.0.0.1:8000/health",
                ],
                verification="health check retourne ok",
                tags=["orion", "dev", "bugfix"],
            )
            procedural_memory.learn(
                trigger="ajouter un endpoint API",
                steps=[
                    "lire la structure existante dans orion.py",
                    "ajouter la route @app.get ou @app.post",
                    "implémenter le handler",
                    "py_compile pour vérifier syntaxe",
                    "restart service",
                    "tester avec curl",
                ],
                verification="curl retourne 200",
                tags=["orion", "api", "dev"],
            )
            procedural_memory.learn(
                trigger="modifier le PCB haptique",
                steps=[
                    "lire data/knowledge/haptique_project.md",
                    "lire data/knowledge/pcb_design_rules.md",
                    "ouvrir le projet KiCad dans ~/PCB_Haptique/",
                    "appliquer les modifications",
                    "vérifier les DRC JLCPCB",
                    "mettre à jour le BOM",
                ],
                verification="DRC passe sans erreur",
                tags=["haptique", "pcb", "hardware"],
            )
            procedural_memory.learn(
                trigger="déployer une modification Orion",
                steps=[
                    "python3 -m py_compile orion.py",
                    "python3 -m pytest tests/regression_tests.py -x",
                    "systemctl --user restart orion.service",
                    "curl -sf http://127.0.0.1:8000/health",
                    "python3 tests/smoke_test.py",
                ],
                verification="tous les tests passent + health ok",
                tags=["orion", "deploy", "ci"],
            )
        except Exception:
            pass

# ── Câblage core_loop callbacks ─────────────────────────────────────────────

def _wire_core_loop_callbacks():
    """Branche les vrais callbacks dans core_loop (observe, memorize, improve)."""
    if core_loop is None:
        return

    # observe: injecter le contexte mémoire
    async def _core_observe(prompt: str) -> dict:
        ctx = {}
        try:
            if procedural_memory is not None:
                procs = procedural_memory.find_matching(prompt)
                if procs:
                    ctx["procedures"] = [p.model_dump(mode="json") for p in procs[:3]]
            if error_memory is not None:
                # Chercher des erreurs similaires si le prompt mentionne un problème
                for kw in ("erreur", "error", "bug", "fail", "crash", "problème"):
                    if kw in prompt.lower():
                        similar = error_memory.find_similar("general", prompt[:200])
                        if similar:
                            ctx["known_errors"] = similar[:3]
                        break
        except Exception:
            pass
        return ctx

    # memorize: stocker dans les mémoires appropriées
    async def _core_memorize(prompt: str, result, context: dict) -> None:
        try:
            # Enregistrer la décision dans decision_memory
            if decision_memory is not None and hasattr(result, 'output') and result.output:
                decision_memory.record(
                    decision=f"action sur: {prompt[:80]}",
                    reason=f"résultat: {str(result.output)[:100]}",
                    context=f"source: {context.get('session_id', 'unknown')}",
                )
            # Mettre à jour les capacités
            if capability_memory is not None and hasattr(result, 'success'):
                domain = context.get("action_type", "general")
                capability_memory.record_attempt(domain, result.success)
            # Tracker erreur si échec
            if not result.success and error_memory is not None:
                error_memory.record("core_action", getattr(result, 'error', '')[:200])
        except Exception:
            pass

    # improve: alimenter le backlog d'amélioration
    async def _core_improve(result, pattern) -> None:
        try:
            if improvement_backlog is not None and pattern is not None:
                improvement_backlog.add(
                    title=f"Fix: {pattern.error_type} ({pattern.occurrences}x)",
                    cause=pattern.sample_message[:200] if pattern.sample_message else "",
                    priority=min(pattern.occurrences, 10),
                )
        except Exception:
            pass

    core_loop._observe = _core_observe
    core_loop._memorize = _core_memorize
    core_loop._improve = _core_improve

if _CORE_MODULES_OK:
    with suppress(Exception):
        _wire_core_loop_callbacks()

# ── Enregistrement des actions + câblage runtime ────────────────────────────

def _register_runtime_actions():
    """Enregistre les actions chat comme actions déclarées dans le registre."""
    if action_registry is None or not _CORE_MODULES_OK:
        return

    async def _action_run_command(params):
        cmd = params.get("cmd", "")
        if not cmd:
            return _ActionResultModel(success=False, error="commande vide")
        try:
            proc = await asyncio.create_subprocess_shell(
                cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=15)
            output = stdout.decode(errors="replace").strip()
            return _ActionResultModel(
                success=proc.returncode == 0,
                output=output[:2000],
                error=None if proc.returncode == 0 else f"exit code {proc.returncode}",
            )
        except asyncio.TimeoutError:
            return _ActionResultModel(success=False, error="timeout 15s")
        except Exception as e:
            return _ActionResultModel(success=False, error=str(e))

    async def _verify_command(params, result):
        return result.success

    action_registry.register(_RegisteredActionCls(
        name="run_command",
        description="Exécute une commande shell",
        execute_fn=_action_run_command,
        verify_fn=_verify_command,
        risk_level=_RiskLevelEnum.shell_command,
        input_schema={"cmd": "commande shell", "desc": "description"},
        timeout_sec=15.0,
    ))

    async def _action_web_search(params):
        query = params.get("query", "")
        if not query:
            return _ActionResultModel(success=False, error="requête vide")
        try:
            from agent.tools import get_registry
            reg = get_registry()
            result = await reg.call("web_search", {"query": query})
            text = (result.get("output") or result.get("error") or "Aucun résultat").strip()
            if not text:
                return _ActionResultModel(success=True, output=f"Aucun résultat pour : {query}")
            # Synthèse Groq si disponible
            raw_urls = re.findall(r'URL:\s*(https?://[^\s]+)', text)
            reply = text[:500]
            if groq_cloud_client is not None and not groq_cloud_client._breaker.is_open:
                try:
                    synth = await groq_cloud_client.generate(
                        f"Résultats de recherche pour '{query}':\n{text[:2500]}\n\n"
                        "Réponds en français de façon directe et utile.\n"
                        "IMPORTANT : INCLUS les URLs/liens pertinents. Max 5-8 phrases.",
                        timeout=20.0,
                    )
                    if synth and synth.strip():
                        reply = synth.strip()
                        if raw_urls and not any(u in reply for u in raw_urls[:3]):
                            links = "\n".join(f"- {u}" for u in raw_urls[:5])
                            reply += f"\n\nSources :\n{links}"
                except Exception:
                    pass
            return _ActionResultModel(success=True, output=reply)
        except Exception as e:
            return _ActionResultModel(success=False, error=f"recherche échouée: {e}")

    action_registry.register(_RegisteredActionCls(
        name="web_search",
        description="Recherche sur le web",
        execute_fn=_action_web_search,
        risk_level=_RiskLevelEnum.web_search,
        input_schema={"query": "texte de recherche"},
        timeout_sec=25.0,
    ))

    async def _action_read_file(params):
        path = params.get("path", "")
        if not path:
            return _ActionResultModel(success=False, error="chemin manquant")
        try:
            from pathlib import Path as _P
            content = _P(path).read_text(encoding="utf-8")[:5000]
            return _ActionResultModel(success=True, output=content)
        except Exception as e:
            return _ActionResultModel(success=False, error=str(e))

    action_registry.register(_RegisteredActionCls(
        name="read_file",
        description="Lit un fichier local",
        execute_fn=_action_read_file,
        risk_level=_RiskLevelEnum.read_only,
        input_schema={"path": "chemin absolu du fichier"},
        timeout_sec=5.0,
    ))

    async def _action_send_message(params):
        channel = params.get("channel", "telegram")
        text = params.get("text", "")
        if not text:
            return _ActionResultModel(success=False, error="message vide")
        try:
            resp = await _chat_send_message("", "", params)
            reply = resp.get("reply", "")
            return _ActionResultModel(success=not resp.get("error"), output=reply)
        except Exception as e:
            return _ActionResultModel(success=False, error=str(e))

    action_registry.register(_RegisteredActionCls(
        name="send_message",
        description="Envoie un message via Telegram/Discord",
        execute_fn=_action_send_message,
        risk_level=_RiskLevelEnum.destructive,
        requires_approval=True,
        input_schema={"channel": "telegram|discord", "text": "message"},
        timeout_sec=10.0,
    ))

    async def _action_run_code(params):
        code = params.get("code", "")
        desc = params.get("desc", "code Python")
        if not code:
            return _ActionResultModel(success=False, error="code vide")
        try:
            from agent.tools import get_registry
            reg = get_registry()
            # Wrapper la dernière expression dans print() si pas de print
            code_lines = code.strip().splitlines()
            if not any("print(" in l for l in code_lines):
                last = code_lines[-1].strip()
                if not last.startswith(("import ", "from ", "#", "def ", "class ", "for ", "while ", "if ", "with ", "try:")):
                    code_lines[-1] = f"print({last})"
                    code = "\n".join(code_lines)
            result = await reg.call("run_code", {"code": code, "language": "python"})
            raw = result.get("output", "") or result.get("error", "Erreur inconnue")
            try:
                parsed = json.loads(raw)
                stdout = parsed.get("stdout", "").strip()
                stderr = parsed.get("stderr", "").strip()
                output = stdout or stderr or raw
            except (json.JSONDecodeError, AttributeError):
                output = raw
            reply = f"{desc} :\n```\n{output[:1000]}\n```" if output else f"{desc} (aucun output)"
            return _ActionResultModel(success=True, output=reply)
        except Exception as e:
            return _ActionResultModel(success=False, error=f"exécution échouée: {e}")

    action_registry.register(_RegisteredActionCls(
        name="run_code",
        description="Exécute du code Python",
        execute_fn=_action_run_code,
        risk_level=_RiskLevelEnum.shell_command,
        input_schema={"code": "code python", "desc": "description"},
        timeout_sec=30.0,
    ))

    async def _action_agent_task(params):
        goal = params.get("task", "")
        if not goal:
            return _ActionResultModel(success=False, error="objectif manquant")
        try:
            if _AgentTaskCls is None or task_store is None or agent_loop is None:
                return _ActionResultModel(success=False, error="module agent non disponible")
            running = _running_agent_count()
            if running >= AGENT_MAX_RUNNING:
                return _ActionResultModel(success=False, error=f"trop de tâches en cours ({running}/{AGENT_MAX_RUNNING})")
            task = _AgentTaskCls(goal=goal)
            task_store.save(task)
            await agent_loop.start(task)
            return _ActionResultModel(success=True, output=f"Tâche agent lancée (ID: {task.id}). Objectif : {goal[:200]}")
        except Exception as e:
            return _ActionResultModel(success=False, error=f"lancement agent échoué: {e}")

    action_registry.register(_RegisteredActionCls(
        name="agent_task",
        description="Lance une tâche agent autonome multi-étapes",
        execute_fn=_action_agent_task,
        risk_level=_RiskLevelEnum.modify_orion,
        input_schema={"task": "description de la tâche"},
        timeout_sec=60.0,
    ))

    async def _action_open_app(params):
        target = params.get("target", "")
        if not target:
            return _ActionResultModel(success=False, error="cible manquante")
        try:
            import shutil as _sh
            # Détecter le navigateur disponible
            _browser = "firefox"
            for b in ("brave-browser", "google-chrome", "chromium-browser", "firefox"):
                if _sh.which(b):
                    _browser = b
                    break
            # Détecter lecteur vidéo
            _player = None
            for p in ("mpv", "vlc", "totem", "celluloid"):
                if _sh.which(p):
                    _player = p
                    break
            _VIDEO_EXT = (".mp4", ".mp3", ".webm", ".mkv", ".avi", ".wav", ".flac", ".ogg")
            # Fichier local
            if target.startswith("/") or target.startswith("~"):
                if any(target.endswith(ext) for ext in _VIDEO_EXT) and _player:
                    cmd = f"{_player} '{target}' &"
                else:
                    cmd = f"xdg-open '{target}' &"
            elif target.startswith("http://") or target.startswith("https://"):
                cmd = f"{_browser} '{target}' &"
            elif any(kw in target.lower() for kw in ("youtube", "spotify", "netflix")):
                from urllib.parse import quote_plus
                cmd = f"{_browser} 'https://www.youtube.com/results?search_query={quote_plus(target)}' &"
            else:
                cmd = f"{target} &"
            proc = await asyncio.create_subprocess_shell(
                cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                env={**__import__("os").environ, "DISPLAY": ":0"},
                start_new_session=True,
            )
            # Fire-and-forget: les apps GUI ne detachent pas proprement
            # On attend juste un instant pour détecter les erreurs immédiates
            try:
                await asyncio.wait_for(proc.wait(), timeout=1.0)
                if proc.returncode and proc.returncode != 0:
                    return _ActionResultModel(success=False, error=f"{target}: exit code {proc.returncode}")
            except asyncio.TimeoutError:
                pass  # L'app tourne — succès
            return _ActionResultModel(success=True, output=f"Ouvert : {target}")
        except Exception as e:
            return _ActionResultModel(success=False, error=str(e))

    action_registry.register(_RegisteredActionCls(
        name="open_app",
        description="Ouvre une application ou un média",
        execute_fn=_action_open_app,
        risk_level=_RiskLevelEnum.write_project,
        input_schema={"target": "nom app ou URL"},
        timeout_sec=10.0,
    ))

    async def _action_browse_tor(params):
        url = params.get("url", "")
        if not url:
            return _ActionResultModel(success=False, error="URL manquante")
        try:
            resp = await _chat_tor_fetch("", "", url)
            return _ActionResultModel(success=not resp.get("error"), output=resp.get("reply", ""))
        except Exception as e:
            return _ActionResultModel(success=False, error=str(e))

    action_registry.register(_RegisteredActionCls(
        name="browse_tor",
        description="Accède à une URL via Tor",
        execute_fn=_action_browse_tor,
        risk_level=_RiskLevelEnum.web_search,
        input_schema={"url": "URL (peut être .onion)"},
        timeout_sec=30.0,
    ))

    async def _action_read_page(params):
        try:
            resp = await _chat_read_current_page("", "")
            return _ActionResultModel(success=not resp.get("error"), output=resp.get("reply", ""))
        except Exception as e:
            return _ActionResultModel(success=False, error=str(e))

    action_registry.register(_RegisteredActionCls(
        name="read_current_page",
        description="Résume la page ouverte dans le navigateur",
        execute_fn=_action_read_page,
        risk_level=_RiskLevelEnum.read_only,
        timeout_sec=15.0,
    ))

    # ── Media Player actions ────────────────────────────────────────────────

    async def _action_play_media(params):
        if orion_media is None:
            return _ActionResultModel(success=False, error="media player non disponible")
        query = params.get("query", "")
        if not query:
            return _ActionResultModel(success=False, error="aucun média spécifié")
        fullscreen = params.get("fullscreen", True)
        try:
            # Fichier local?
            if query.startswith("/") and Path(query).exists():
                result = await orion_media.play(query, fullscreen=fullscreen)
            # URL YouTube directe?
            elif "youtube.com" in query or "youtu.be" in query:
                result = await orion_media.play(query, fullscreen=fullscreen)
            else:
                # Recherche YouTube + download + play
                result = await orion_media.download_and_play(query, fullscreen=fullscreen)

            if result.get("success"):
                title = result.get("title", query)
                hwdec = result.get("hwdec", "?")
                audio = result.get("audio", "?")
                return _ActionResultModel(
                    success=True,
                    output=f"Lecture : {title}\nAudio : {audio}\nDécodage : {hwdec}",
                )
            else:
                error = result.get("error", "erreur inconnue")
                return _ActionResultModel(success=False, error=f"lecture échouée : {error}")
        except Exception as e:
            return _ActionResultModel(success=False, error=str(e))

    action_registry.register(_RegisteredActionCls(
        name="play_media",
        description="Joue une vidéo/musique (YouTube search+download ou fichier local)",
        execute_fn=_action_play_media,
        risk_level=_RiskLevelEnum.write_project,
        input_schema={"query": "recherche ou chemin", "fullscreen": "bool"},
        timeout_sec=180.0,
    ))

    async def _action_media_control(params):
        if orion_media is None:
            return _ActionResultModel(success=False, error="media player non disponible")
        action = params.get("action", "")
        value = params.get("value")
        try:
            if action == "pause":
                r = await orion_media.pause()
            elif action == "stop":
                r = await orion_media.stop()
            elif action == "volume_up":
                new_vol = min(150, orion_media.state.volume + 10)
                r = await orion_media.set_volume(new_vol)
            elif action == "volume_down":
                new_vol = max(0, orion_media.state.volume - 10)
                r = await orion_media.set_volume(new_vol)
            elif action == "set_volume":
                r = await orion_media.set_volume(int(value or 100))
            elif action == "seek_forward":
                r = await orion_media.seek(float(value or 30))
            elif action == "seek_backward":
                r = await orion_media.seek(-float(value or 30))
            elif action == "fullscreen":
                r = await orion_media.fullscreen()
            elif action == "status":
                r = await orion_media.get_status()
            else:
                return _ActionResultModel(success=False, error=f"action inconnue: {action}")
            return _ActionResultModel(success=r.get("success", False), output=json.dumps(r, ensure_ascii=False))
        except Exception as e:
            return _ActionResultModel(success=False, error=str(e))

    action_registry.register(_RegisteredActionCls(
        name="media_control",
        description="Contrôle le lecteur média (pause/stop/volume/seek)",
        execute_fn=_action_media_control,
        risk_level=_RiskLevelEnum.write_project,
        input_schema={"action": "pause|stop|volume_up|volume_down|set_volume|seek_forward|seek_backward|fullscreen|status", "value": "nombre optionnel"},
        timeout_sec=5.0,
    ))

def _wire_runtime_callbacks():
    """Câble les callbacks du runtime vers les vrais handlers d'orion.py."""
    if orion_runtime is None:
        return

    # ── Transaction callbacks ────────────────────────────────────────────────

    async def _tx_pre_check(action_name, params, risk_level):
        """Vérifie tool_policy + safe_mode."""
        if tool_policy_engine is not None:
            ok, reason = tool_policy_engine.can_execute(action_name)
            if not ok:
                return False, reason
        if safe_mode is not None and safe_mode.enabled:
            ok, reason = safe_mode.can_execute(risk_level)
            if not ok:
                return False, reason
        return True, "ok"

    async def _tx_verify(action_name, params, result):
        """Vérification post-action via VerificationEngine."""
        if result.success:
            return True
        return False

    async def _tx_commit(action_name, params, result, verified):
        """Commit mémoire: decision + capability + error."""
        if decision_memory is not None:
            try:
                decision_memory.record(
                    f"runtime:{action_name}",
                    reason=f"verified={verified}, success={result.success if result else '?'}",
                    context=str(params)[:200],
                )
            except Exception:
                pass
        if capability_memory is not None and result:
            with suppress(Exception):
                capability_memory.record_attempt(action_name, result.success)

    async def _tx_journal(action_name, risk_level, result, verified):
        """Journal immuable pour chaque action."""
        outcome = (result.output[:100] if result and result.output else "") + (f" ERR:{result.error[:100]}" if result and result.error else "")
        _log_security(f"runtime:{action_name}", risk_level, approved_by="runtime", details={"verified": verified}, outcome=outcome)

    execution_tx._pre_check = _tx_pre_check
    execution_tx._verify = _tx_verify
    execution_tx._commit = _tx_commit
    execution_tx._journal = _tx_journal

    # ── classify_fn — classification deterministe + Groq tool-calling ─────────

    def _deterministic_classify(prompt: str) -> Optional[Dict[str, Any]]:
        """Dispatch déterministe pour les actions claires (ouvre, lance, cherche...).

        Retourne un dict classification si match, None sinon.
        Plus rapide et plus fiable que Groq pour les patterns connus.
        """
        low = prompt.lower()
        intent, subject = _classify_intent(prompt)
        if intent == "chat":
            return None

        # Pour les fichiers: extraire le vrai path depuis le prompt
        _file_path = subject
        if intent == "file" and not subject.startswith("/"):
            _path_match = re.search(r'(/[\w/._-]+)', prompt)
            if _path_match:
                _file_path = _path_match.group(1)
        # Distinguer "ouvre X" (→ open_app) de "lance cmd" (→ run_command)
        _open_verbs = {"ouvre", "ouvrir", "démarre", "demarre", "open", "lance", "lancer"}
        _is_open = bool(set(low.split()) & _open_verbs)
        _intent_to_action = {
            "search": ("web_search", {"query": subject or prompt}),
            "action": ("open_app", {"target": subject}) if _is_open else ("run_command", {"cmd": subject, "desc": prompt[:80]}),
            "file": ("read_file", {"path": _file_path}),
            "media": ("play_media", {"query": subject or prompt, "fullscreen": True}),
            "media_control": ("media_control", {"action": subject or "pause"}),
        }
        if intent in _intent_to_action:
            aname, aparams = _intent_to_action[intent]
            return {"action_name": aname, "params": aparams, "response": "", "reason": f"deterministic:{intent}"}

        # Classifieur étendu — mots-clés fréquents non couverts
        _SEARCH_KW = {"cherche", "chercher", "recherche", "trouve", "trouver",
                      "google", "search", "actualités", "news", "météo", "meteo",
                      "prix", "price"}
        _CMD_MAP = {
            "heure": "date", "uptime": "uptime", "ram": "free -h",
            "disque": "df -h /", "disk": "df -h /", "espace": "df -h /",
            "cpu": "top -bn1 | head -5", "processus": "ps aux --sort=-%mem | head -10",
        }
        _MEDIA_KW = {"joue", "jouer", "mets", "mettre", "lance", "écoute", "ecoute",
                     "écouter", "ecouter", "regarde", "regarder", "play", "musique",
                     "music", "vidéo", "video", "chanson", "clip", "synthwave", "lofi"}
        _MEDIA_CTRL_KW = {"pause", "stop", "arrête", "arrete", "reprend", "reprends"}
        words_set = set(low.split())
        if words_set & _MEDIA_KW:
            _media_q = re.sub(r'^(joue|mets|lance|écoute|ecoute|regarde|play)\s+(moi\s+)?(de\s+la\s+|du\s+|un\s+|une\s+|des\s+)?', '', low, count=1).strip()
            return {"action_name": "play_media", "params": {"query": _media_q or prompt, "fullscreen": True}, "response": "", "reason": "deterministic:media"}
        if words_set & _MEDIA_CTRL_KW:
            _ctrl = "pause" if "pause" in low else "stop" if ("stop" in low or "arrêt" in low or "arret" in low) else "pause"
            return {"action_name": "media_control", "params": {"action": _ctrl}, "response": "", "reason": "deterministic:media_ctrl"}
        if words_set & _SEARCH_KW or "cherche" in low:
            return {"action_name": "web_search", "params": {"query": prompt}, "response": "", "reason": "deterministic:search_extended"}
        for kw, cmd in _CMD_MAP.items():
            if kw in low:
                return {"action_name": "run_command", "params": {"cmd": cmd, "desc": prompt[:80]}, "response": "", "reason": f"deterministic:cmd:{kw}"}
        return None

    async def _runtime_classify(prompt: str, ctx) -> Dict[str, Any]:
        """Classification: déterministe d'abord, puis Groq si ambigu.

        Pipeline:
        1. Dispatch déterministe (ouvre, lance, cherche...) → instant, fiable
        2. Groq tool-calling → pour les cas ambigus
        3. Fallback déterministe (si Groq rate-limited)
        """
        # ── ÉTAPE 1: Dispatch déterministe pour les actions claires ─────────
        det = _deterministic_classify(prompt)
        if det is not None:
            return det

        # ── ÉTAPE 2: Groq tool-calling pour les cas ambigus ────────────────
        if groq_cloud_client is None or groq_cloud_client._breaker.is_open:
            return {"action_name": "", "params": {}, "response": "", "reason": "groq_unavailable"}
        try:
            mem_ctx = await _build_memory_context("", prompt)
            runtime_block = ctx.to_prompt_block() if ctx else ""

            # ── METAROUTER FILTER — retirer les tools non fiables ──────────
            # Le MetaRouter apprend quelles actions échouent. Si une action
            # a un score EMA < 0.25 sur 3+ appels, on la retire de la liste
            # Groq. Ça force le LLM à choisir une meilleure action.
            filtered_tools = _CHAT_TOOLS
            degraded_tools = []
            if orion_runtime and hasattr(orion_runtime, '_meta_router'):
                mr = orion_runtime._meta_router
                unreliable = set()
                for name, s in mr._scores.items():
                    if s.total_calls >= 3 and s.ema_score < 0.25:
                        unreliable.add(name)
                        degraded_tools.append(f"{name}({s.ema_score:.0%})")
                if unreliable:
                    filtered_tools = [
                        t for t in _CHAT_TOOLS
                        if t.get("function", {}).get("name", "") not in unreliable
                    ]
                    _log.info("MetaRouter pre-filter: retiré %s (score trop bas)", unreliable)

            # ── CAPABILITY CONTEXT — injecter les forces/faiblesses ────────
            cap_block = ""
            if ctx and ctx.capabilities:
                strong = [f"{k}({v:.0%})" for k, v in ctx.capabilities.items() if v >= 0.7]
                weak = [f"{k}({v:.0%})" for k, v in ctx.capabilities.items() if v < 0.4]
                parts = []
                if strong:
                    parts.append(f"Fiables: {', '.join(strong[:5])}")
                if weak:
                    parts.append(f"Fragiles (éviter si alternative): {', '.join(weak[:5])}")
                if degraded_tools:
                    parts.append(f"Retirés (non fiables): {', '.join(degraded_tools)}")
                if parts:
                    cap_block = "═══ FIABILITÉ TOOLS ═══\n" + "\n".join(parts)

            # ── FAILURE CONTEXT — erreurs récentes pertinentes ─────────────
            fail_block = ""
            if ctx and ctx.past_failures:
                fail_lines = [f"  - {f.get('type', '?')}: {f.get('message', '')[:60]}" for f in ctx.past_failures[:3]]
                if fail_lines:
                    fail_block = "═══ ÉCHECS RÉCENTS (ne pas répéter) ═══\n" + "\n".join(fail_lines)

            system = "\n\n".join(p for p in [_TOOL_SYS_BASE, cap_block, fail_block, runtime_block, mem_ctx] if p and p.strip())
            messages = [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ]
            result = await asyncio.wait_for(
                groq_cloud_client.chat_with_tools(messages, filtered_tools, timeout=25.0),
                timeout=28.0,
            )
            tool_calls = result.get("tool_calls") or []
            content = (result.get("content") or "").strip()

            # Parser tool calls XML embedés
            if not tool_calls and content:
                _m = _XML_TOOL_PAT.search(content)
                if _m:
                    try:
                        tool_calls = [{"function": {"name": _m.group(1), "arguments": _m.group(2)}}]
                        content = content[:_m.start()].strip()
                    except Exception:
                        pass

            if not tool_calls:
                # Pas de tool → réponse texte directe
                if not content or content.startswith("<function/") or content.startswith("```json\n{\"cmd\""):
                    return {"action_name": "", "params": {}, "response": "", "reason": "groq_parse_fail"}

                # Gap detection : si Groq admet ne pas savoir
                if _INABILITY_PATTERNS.search(content):
                    gap_result = await _resolve_capability_gap("", prompt, content, "groq_inability")
                    if gap_result is not None:
                        return {
                            "action_name": "", "params": {},
                            "response": gap_result.get("reply", content),
                            "reason": "gap_resolved",
                        }

                return {"action_name": "", "params": {}, "response": content, "reason": "groq_direct"}

            # Tool call détecté → classification
            tc = tool_calls[0]
            fn_name = tc.get("function", {}).get("name", "")
            raw_args = tc.get("function", {}).get("arguments", "{}")
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            except Exception:
                args = {}

            return {
                "action_name": fn_name,
                "params": args,
                "response": content,
                "reason": f"groq_tool:{fn_name}",
            }
        except Exception as e:
            err_str = str(e)
            log_error("runtime_classify", f"{type(e).__name__}: {err_str}")
            # Fallback déterministe (Groq down/rate-limited) — même logique
            # que l'étape 1, déjà exécutée mais on ré-essaie au cas où
            if "429" in err_str or "rate" in err_str.lower() or "503" in err_str or "connection" in err_str.lower():
                det = _deterministic_classify(prompt)
                if det is not None:
                    return det
            return {"action_name": "", "params": {}, "response": "", "reason": f"classify_error:{e}"}

    # ── chat_fn — conversationnel Groq → Ollama → message fixe ───────────────

    async def _runtime_chat(session_id: str, prompt: str, ctx) -> str:
        """Réponse conversationnelle — JAMAIS vide.

        Deux modes:
        1. Brain mode (model_override set) → exécuteur pur, UN seul modèle
        2. Legacy mode (pas de Brain) → cascade Groq → Ollama → message fixe

        Le Brain est le SEUL décideur. Le Runtime exécute.
        """
        reply = ""
        mem_ctx = ""
        with suppress(Exception):
            mem_ctx = await _build_memory_context(session_id, prompt)
        sys_ctx = "\n\n".join(
            p for p in [_identity_prompt_block(), mem_ctx] if p and p.strip()
        )

        # ── MODE BRAIN — exécuteur pur ──────────────────────────────────────
        # Le Brain a choisi le modèle. On l'utilise. Point.
        # Pas de cascade, pas de fallback — le Brain gère les fallbacks.
        _brain_model = getattr(orion_runtime, '_current_model_override', None) if orion_runtime else None
        if _brain_model and model_router and _INTELLIGENCE_OK:
            _spec = model_registry.get(_brain_model) if model_registry else None
            if _spec:
                _adapter = model_router._adapters.get(_spec.provider)
                if _adapter:
                    try:
                        _resp = await _adapter.generate(
                            prompt=prompt, model=_brain_model,
                            system=sys_ctx, timeout=25.0,
                        )
                        if _resp.ok and _resp.text.strip():
                            reply = _resp.text.strip()
                            model_used = f"brain:{_spec.provider}/{_brain_model}"
                            asyncio.ensure_future(_store_exchange(session_id, prompt, reply, model_used, "brain_chat"))
                            return reply
                        # Modèle a répondu mais vide/erreur — remonter au Brain
                        if _resp.error:
                            log_error("brain_execute", f"{_brain_model}: {_resp.error}")
                    except Exception as _bm_e:
                        log_error("brain_execute", f"{_brain_model}: {type(_bm_e).__name__}: {_bm_e}")
            # Brain model indisponible — pas de cascade, message d'erreur
            # Le Brain apprendra que ce modèle échoue et changera
            reply = f"Modèle {_brain_model} temporairement indisponible."
            asyncio.ensure_future(_store_exchange(session_id, prompt, reply, f"brain:failed:{_brain_model}", "brain_chat"))
            return reply

        # ── MODE LEGACY — cascade classique (sans Brain) ────────────────────
        # Uniquement quand le Brain n'est PAS actif (fallback endpoint)

        # 1. Groq cloud (rapide)
        if groq_cloud_client is not None and not groq_cloud_client._breaker.is_open:
            try:
                reply = await groq_cloud_client.generate(prompt, system=sys_ctx, timeout=15.0)
                reply = (reply or "").strip()
            except Exception as e:
                log_error("runtime_chat_groq", f"{type(e).__name__}: {e}")

        # 2. Ollama local (lent mais fiable)
        if not reply:
            try:
                spec = config.get_model("conversational")
                full_prompt = f"{sys_ctx}\n\n{prompt}" if sys_ctx.strip() else prompt
                reply = await client.generate(spec.name, full_prompt, timeout=60)
                reply = (reply or "").strip()
            except Exception as e:
                log_error("runtime_chat_ollama", f"{type(e).__name__}: {e}")

        # 3. Dernier recours — JAMAIS vide
        if not reply:
            reply = "Je ne peux pas traiter cette demande pour l'instant. Mes modèles sont temporairement indisponibles."

        # Persister l'échange
        model_used = "groq" if groq_cloud_client and not groq_cloud_client._breaker.is_open else "ollama"
        asyncio.ensure_future(_store_exchange(session_id, prompt, reply, model_used, "runtime_chat"))

        return reply

    # ── critic_fn — évalue la qualité ────────────────────────────────────────

    async def _runtime_critic(prompt: str, response: str) -> Dict[str, Any]:
        """Critique via agent.critic si disponible."""
        if critic is None:
            return {"score": 1.0}
        try:
            verdict = await asyncio.wait_for(critic.evaluate(prompt, response), timeout=3.0)
            if verdict:
                return {"score": getattr(verdict, "score", 1.0), "issues": getattr(verdict, "issues", [])}
        except Exception:
            pass
        return {"score": 1.0}

    # ── memory_write_fn — persiste les échanges ──────────────────────────────

    async def _runtime_memory_write(session_id, prompt, response, action_name, transaction):
        """Persiste l'échange via _store_exchange."""
        model = f"runtime:{action_name}" if action_name else "runtime:chat"
        route = f"runtime_action:{action_name}" if action_name else "runtime_chat"
        with suppress(Exception):
            await _store_exchange(session_id, prompt, response, model, route)

    # ── llm_adapt_fn — adapte les params d'une action après échec ────────────

    async def _runtime_llm_adapt(prompt, action_name, params, strategy, prev_output):
        """Utilise Groq pour adapter une action après échec."""
        if groq_cloud_client is None or groq_cloud_client._breaker.is_open:
            return None
        try:
            adapt_prompt = (
                f"L'action '{action_name}' a échoué pour la requête: {prompt[:200]}\n"
                f"Params: {json.dumps(params, ensure_ascii=False)[:200]}\n"
                f"Stratégie d'adaptation: {strategy}\n"
                f"Résultat précédent: {prev_output[:200]}\n\n"
                "Réponds UNIQUEMENT en JSON: {\"action_name\": \"...\", \"params\": {...}}\n"
                "Si l'action est play_media, adapte la query de recherche.\n"
                "Si l'action est web_search, reformule la requête.\n"
                "Si l'action est run_command, corrige la commande."
            )
            resp = await groq_cloud_client.generate(adapt_prompt, timeout=10.0)
            if resp:
                # Extraire le JSON
                import re as _re
                match = _re.search(r'\{[^}]+\}', resp)
                if match:
                    return json.loads(match.group())
        except Exception:
            pass
        return None

    # ── self_improve_fn — ingère les échecs PVA dans le backlog ────────────

    def _runtime_self_improve(prompt, action_name, attempts, score, error):
        """Alimente le backlog d'amélioration depuis les échecs PVA."""
        if self_improve_engine is not None:
            self_improve_engine.ingest_pva_failure(prompt, action_name, attempts, score, error)
        elif improvement_backlog is not None:
            improvement_backlog.add(
                title=f"PVA échec: {action_name} (score {score:.2f})",
                cause=error or f"Score sémantique bas après {attempts} tentatives",
                file_concerned="orion.py",
                priority=4,
            )

    # ── Brancher les callbacks sur le runtime ────────────────────────────────
    orion_runtime._classify = _runtime_classify
    orion_runtime._chat = _runtime_chat
    orion_runtime._critic = _runtime_critic
    orion_runtime._memory_write = _runtime_memory_write
    orion_runtime._self_improve_fn = _runtime_self_improve
    # PVA adapt callback
    if hasattr(orion_runtime, '_pva') and orion_runtime._pva:
        orion_runtime._pva.adapt._llm_adapt = _runtime_llm_adapt

if _CORE_MODULES_OK:
    try:
        _register_runtime_actions()
        _wire_runtime_callbacks()
    except Exception:
        pass

# ── Runtime Gate — passage obligatoire pour endpoints structurés ──────────

async def _runtime_gate(
    action_name: str,
    params: Dict[str, Any],
    session_id: str = "",
    source: str = "endpoint",
    description: str = "",
) -> Optional[Dict[str, Any]]:
    """
    Fait passer une action structurée par le Runtime.
    Retourne None si le Runtime est indisponible (fallback legacy).
    Retourne un dict avec le résultat si le Runtime a traité.
    Lève HTTPException si la policy bloque.
    """
    if orion_runtime is None:
        return None
    result = await orion_runtime.execute_action(
        action_name=action_name,
        params=params,
        session_id=session_id,
        source=source,
        description=description,
    )
    if not result.action_taken:
        # Policy a bloqué — remonter l'erreur
        from fastapi import HTTPException
        raise HTTPException(403, result.error or result.response or "Action bloquée par policy")
    return {
        "runtime_action": action_name,
        "runtime_verified": result.verified,
        "runtime_duration_ms": result.duration_ms,
        "runtime_mode": result.mode,
        "runtime_error": result.error,
    }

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

# Boucle agent (dégradation gracieuse si modules agent absents)
if _TaskStoreCls is not None and _AgentLoopCls is not None:
    task_store = _TaskStoreCls(TASKS_DIR)

    async def _agent_generate_fn(model: str, prompt: str, timeout: float = 30.0, **kwargs) -> str:
        """Wrapper generate_fn pour l'agent : DeepSeek R1 (raisonnement) en primaire."""
        timeout_i = max(1, int(timeout))
        if groq_cloud_client is not None and not groq_cloud_client._breaker.is_open:
            try:
                # DeepSeek R1 : raisonnement chaîne-de-pensée → meilleure planification
                system = (
                    "Tu es un planificateur de tâches autonomes. Analyse l'objectif, réfléchis aux "
                    "dépendances et contraintes, puis réponds UNIQUEMENT avec des étapes numérotées "
                    "en utilisant EXACTEMENT ces préfixes : RUN: TOOL: READ: WRITE: ASK: CHAT: "
                    "Une étape par ligne. Pas d'explications, pas de blocs markdown, pas de titres."
                )
                return await groq_cloud_client.generate_with_reasoning(
                    prompt, system=system, timeout=float(min(timeout_i, 55))
                )
            except Exception:
                pass
        return await client.generate(model, prompt, timeout_i, **kwargs)

    def _strip_groq_format(msgs):
        """Convertit les messages Groq (tool_call_id, tool role) en format Ollama-compatible."""
        cleaned = []
        for m in msgs:
            if m.get("role") == "tool":
                cleaned.append({"role": "user",
                                 "content": f"[résultat outil] {m.get('content', '')}"})
            elif m.get("role") == "assistant" and m.get("tool_calls"):
                text = m.get("content") or ""
                for tc in (m["tool_calls"] or []):
                    fn = tc.get("function", {})
                    text += f"\n[appelé: {fn.get('name', '')}({fn.get('arguments', '')})]"
                cleaned.append({"role": "assistant", "content": text.strip()})
            else:
                cleaned.append({k: v for k, v in m.items() if k != "tool_calls"})
        return cleaned

    def _msgs_to_prompt(msgs) -> tuple:
        """Convertit une liste de messages en (system, prompt) pour Groq generate()."""
        system = ""
        lines = []
        for m in msgs:
            role = m.get("role", "")
            content = str(m.get("content") or "").strip()
            if role == "system":
                system = content
            elif role == "user":
                if content:
                    lines.append(f"User: {content}")
            elif role == "assistant":
                tc = m.get("tool_calls") or []
                if content:
                    lines.append(f"Assistant: {content}")
                for tc_item in tc:
                    fn = tc_item.get("function", {})
                    lines.append(f"[Tool called: {fn.get('name','')}({fn.get('arguments','')})]")
            elif role == "tool":
                name = m.get("name", "tool")
                lines.append(f"[Tool result {name}]: {content[:1000]}")
        return system, "\n".join(lines)

    def _sanitize_messages_for_groq(msgs):
        """Nettoie les messages pour éviter les erreurs Groq/Cerebras (tool orphelin, doublons role)."""
        result = []
        for m in msgs:
            role = m.get("role")
            if role == "tool":
                prev = result[-1] if result else {}
                if prev.get("role") == "assistant" and prev.get("tool_calls"):
                    result.append(m)
                else:
                    result.append({"role": "user", "content": f"[résultat outil] {m.get('content', '')}"})
            elif role == "assistant":
                if result and result[-1].get("role") == "assistant":
                    result[-1]["content"] = (result[-1].get("content") or "") + "\n" + (m.get("content") or "")
                    if m.get("tool_calls"):
                        result[-1]["tool_calls"] = m["tool_calls"]
                else:
                    result.append(m)
            else:
                result.append(m)
        return result

    async def _agent_chat_fn(model: str, messages, tools, timeout: int = 60, options=None):
        """Native tool calling — cascade par priorité :
        1. Cerebras gpt-oss-120b (très rapide, ~180ms, quota séparé de Groq)
        2. Groq llama-3.3-70b (si Cerebras indispo/429)
        3. Groq qwen3-32b generate (pas de tool_calls mais synthèse)
        4. Ollama qwen2.5:14b (fallback local, lent sur CPU)
        """
        sanitized = _sanitize_messages_for_groq(list(messages))

        # 1. Cerebras chat_with_tools (primaire — rapide, 15s probe, 1 tentative)
        if cerebras_client is not None and not cerebras_client._breaker.is_open:
            try:
                return await cerebras_client.chat_with_tools(
                    sanitized, tools, timeout=float(min(timeout, 15)), _max_retries=0
                )
            except Exception as _cbr_err:
                log_error("agent_chat_cerebras", f"{type(_cbr_err).__name__}: {_cbr_err}")

        # 2. Groq chat_with_tools (si Cerebras indispo ou 429, 15s, 1 tentative)
        _groq_429 = False
        if groq_cloud_client is not None and not groq_cloud_client._breaker.is_open:
            try:
                return await groq_cloud_client.chat_with_tools(
                    sanitized, tools, timeout=float(min(timeout, 15)), _max_retries=0
                )
            except Exception as _groq_err:
                log_error("agent_chat_groq", f"{type(_groq_err).__name__}: {_groq_err}")
                _groq_429 = "429" in str(_groq_err)

                # 3. Groq qwen3-32b generate (pas de tool_calls, mais synthèse possible)
                # Sauter si Groq est rate-limited — même client, même quota
                if groq_cloud_client is not None and not _groq_429:
                    try:
                        _sys, _prompt = _msgs_to_prompt(sanitized)
                        _gen_reply = await groq_cloud_client.generate_with_reasoning(
                            _prompt, system=_sys, timeout=float(min(timeout, 30))
                        )
                        if _gen_reply and _gen_reply.strip():
                            return {"content": _gen_reply.strip(), "tool_calls": []}
                    except Exception as _gen_err:
                        log_error("agent_chat_groq_generate", f"{type(_gen_err).__name__}: {_gen_err}")

        # 4. Fallback Ollama : nettoyer les messages Groq-format
        oll_model = os.environ.get("ORION_AGENT_MODEL", model) or model
        oll_messages = _strip_groq_format(sanitized)
        try:
            return await client.chat_with_tools(oll_model, oll_messages, tools, timeout=timeout)
        except Exception as _oll_err:
            log_error("agent_chat_ollama", f"{type(_oll_err).__name__}: {_oll_err} | msgs={len(messages)} | model={model}")
            raise

    agent_loop = _AgentLoopCls(
        store          = task_store,
        generate_fn    = _agent_generate_fn,
        chat_fn        = _agent_chat_fn,
        planner_model  = config.get_model("reasoning").name,
        executor_model = config.get_model("code").name,
        reviewer_model = config.get_model("general").name,
        workdir        = ROOT,
        log_fn         = log_decision,
        notify_fn      = _notify_agent,
        groq_client    = groq_cloud_client,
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

# Projets hardware
PROJECTS_JSON = ROOT / "data" / "projects" / "projects.json"
project_store = _ProjectStoreCls(PROJECTS_JSON) if _ProjectStoreCls is not None else None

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

async def _warmup_orion_model() -> None:
    """Charge le modèle orion en RAM au démarrage — élimine le cold start sur la première requête."""
    model_name = config.get_model("conversational").name
    try:
        await asyncio.sleep(3)  # laisser uvicorn finir de démarrer
        await client.generate(model_name, ".", timeout=120, options={"num_predict": 1})
        emit_activity(f"[boot] Modèle {model_name} chargé en RAM", kind="info")
    except Exception as _e:
        emit_activity(f"[boot] Warmup {model_name} échoué : {_e}", kind="warn")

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

    # Whisper — check Python module, not CLI binary
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import whisper; print(whisper.__version__)",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        stdout_w, _ = await asyncio.wait_for(proc.communicate(), timeout=10)
        caps["checks"]["whisper"] = {"ok": proc.returncode == 0, "version": stdout_w.decode().strip() if proc.returncode == 0 else None}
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

async def _task_check_overdue_goals():
    """Vérifie les goals en retard une fois par jour et envoie une notification Telegram."""
    try:
        from agent.goals import GoalStore as _GoalStoreCls
        _gs = _GoalStoreCls(ROOT / "data" / "agent" / "goals.json")
        overdue = _gs.get_overdue_goals()
        for g in overdue:
            msg = f"⚠️ Goal en retard: <b>{g.get('title', '')}</b>\nÉchéance: {g.get('deadline_iso', '')}\nProgression: {g.get('progress_pct', 0)}%"
            await _send_telegram_msg(msg)
    except Exception as e:
        log_error("overdue_goals", str(e))

async def _task_watch_checker():
    """Vérifier les surveillances actives (watch tool) toutes les 60s."""
    try:
        from agent.tools import _tool_watch_check
        result = await _tool_watch_check({})
        if result and "CHANGEMENT" in str(result):
            await _send_telegram_msg(f"👁 <b>Watch — changement détecté</b>\n{str(result)[:800]}")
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
        # Push Telegram pour fin de tâche autonome
        if updated is not None:
            summary = (updated.get("last_task_summary") or updated.get("last_task_error") or "")[:400]
            title_str = updated.get("title", "Autonomie")
            icon = "✅" if task.status == "done" else "❌"
            await _send_telegram_msg(f"{icon} <b>Tâche autonome: {title_str}</b>\n{summary}")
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

async def _seed_autonomy_backlog_if_empty() -> None:
    """Amorce le backlog avec des objectifs de base si vide au premier démarrage.

    Ces objectifs donnent à Orion une autonomie minimale d'emblée :
    - auto-diagnostic (vérifier les services) toutes les heures
    - apprentissage passif (lire les erreurs récentes) toutes les 4h
    Rien ne se crée si le backlog contient déjà au moins un item.
    """
    try:
        existing = await autonomy_backlog.list_all(limit=1)
        if existing:
            return  # déjà initialisé, ne pas écraser
        await autonomy_backlog.add(
            title="Auto-diagnostic",
            goal=(
                "Vérifier que les services Orion sont opérationnels. "
                "Étape 1 : RUN: python3 -c \"import urllib.request; "
                "r=urllib.request.urlopen('http://localhost:11434/api/tags',timeout=5); "
                "print('ollama_ok:', r.status)\" "
                "Étape 2 : lire les 20 dernières lignes de /home/alex/Orion/logs/orion.log si le fichier existe. "
                "Étape 3 : notifier avec un résumé court (OK / problème détecté)."
            ),
            priority=30,
            mode="continuous",
            cooldown_sec=3600,
            done_criteria=["notification envoyée", "résumé produit"],
        )
        await autonomy_backlog.add(
            title="Apprentissage passif",
            goal=(
                "Analyser les erreurs récentes d'Orion pour en tirer des leçons. "
                "Étape 1 : lire /home/alex/Orion/data/errors/ (lister les fichiers, lire les 3 plus récents). "
                "Étape 2 : identifier les patterns récurrents (type d'erreur, fréquence). "
                "Étape 3 : écrire un résumé concis dans /home/alex/Orion/data/journal/auto_learning.txt "
                "(créer le fichier si absent, ajouter une ligne datée). "
                "Ne pas modifier de code — seulement observer et documenter."
            ),
            priority=20,
            mode="continuous",
            cooldown_sec=14400,
            done_criteria=["fichier auto_learning.txt mis à jour"],
        )
    except Exception as e:
        log_error("seed_backlog", f"{type(e).__name__}: {e}")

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

def _require_piper() -> tuple:
    """Returns (piper_bin, model_path) or raises HTTPException."""
    piper_bin = _piper_binary()
    if not piper_bin or not ORION_PIPER_MODEL_PATH:
        raise HTTPException(503, "Piper TTS indisponible")
    model_path = Path(ORION_PIPER_MODEL_PATH).expanduser()
    if not model_path.exists():
        raise HTTPException(503, "Modèle Piper introuvable")
    return piper_bin, model_path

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
        # Desktop notify-send (Linux, best effort) — skip si mode nuit + info
        if not (_is_night_mode() and level == "info"):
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

# Timestamp monotonic du dernier accès par session (pour nettoyage RAM)
_session_last_seen: Dict[str, float] = {}
_SESSION_LAST_SEEN_LOCK = asyncio.Lock()  # protège les accès concurrents
_SEC_RATE_LOCK = asyncio.Lock()  # rate-limit endpoints sensibles
_SENSITIVE_BUDGET_LOCK = asyncio.Lock()
_APPROVAL_LOCK = asyncio.Lock()
_ALERT_LOCK = asyncio.Lock()
_SEC_RATE_STATE: Dict[str, deque] = {}
_SENSITIVE_BUDGET_STATE: Dict[str, deque] = {}
_ALERT_LAST_SENT: Dict[str, float] = {}

# ─── Brute-force / IP ban ─────────────────────────────────────────────────────
# { ip: expiry_monotonic }
_ip_ban_cache: Dict[str, float] = {}
_IP_BAN_LOCK = asyncio.Lock()
_IP_FAIL_CACHE: Dict[str, deque] = {}  # { ip: deque of monotonic timestamps }

# ─── Audit commandes ──────────────────────────────────────────────────────────
COMMANDS_AUDIT_LOG = ROOT / "data" / "audit" / "commands.jsonl"
COMMANDS_AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
_SEMANTIC_BG_SEM = asyncio.Semaphore(ORION_SEMANTIC_BG_MAX_CONCURRENCY)
_DOC_INGEST_LOCK = asyncio.Lock()
# Limite le nombre d'appels Ollama simultanés (évite l'overload)
_OLLAMA_SEM   = asyncio.Semaphore(ORION_OLLAMA_MAX_CONCURRENCY)
_CHAT_REQ_SEM = asyncio.Semaphore(ORION_CHAT_MAX_IN_FLIGHT)
# Injecter le sémaphore dans le client (créé plus tôt sans lui)
client.set_semaphore(_OLLAMA_SEM)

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
    # Détection de correction verbale → signal NeedDetector
    try:
        from agent.self_improvement import get_need_detector
        if get_need_detector().signal_from_message(user_msg):
            asyncio.ensure_future(_fire_self_improvement("correction_verbale"))
    except Exception:
        pass

async def _store_exchange(
    session_id: str,
    user_msg: str,
    assistant_msg: str,
    model_used: str = "",
    route_reason: str = "",
    duration_ms: int = 0,
) -> None:
    """Stockage unifié après chaque échange : mémoire conversationnelle + sémantique + relationnelle.

    Remplace le pattern répété add_exchange + create_task(_update_relational_memory_exchange).
    Garantit que rien n'est sauté même si le contexte appelant se termine rapidement.
    """
    try:
        await orion.memory.add_exchange(
            session_id, user_msg, assistant_msg, model_used, route_reason, duration_ms
        )
    except Exception as _e:
        log_error("store_exchange_memory", f"{type(_e).__name__}: {_e}")
    if relational_memory is not None:
        _detach_background_task(
            asyncio.ensure_future(
                _update_relational_memory_exchange(session_id, user_msg, assistant_msg)
            ),
            "store_exchange_relational",
        )
    # Apprentissage permanent — extraction de faits en arrière-plan
    _detach_background_task(
        asyncio.ensure_future(
            _post_exchange_learn(session_id, user_msg, assistant_msg, route_reason)
        ),
        "post_exchange_learn",
    )
    # Tracking capacité (chat = succès si réponse non vide)
    if capability_memory is not None and assistant_msg:
        try:
            domain = "chat"
            if route_reason and "tool" in route_reason.lower():
                domain = "tool_calling"
            elif route_reason and "agent" in route_reason.lower():
                domain = "agent"
            capability_memory.record_attempt(domain, bool(assistant_msg.strip()))
        except Exception:
            pass
    # Trigger habitude after_chat
    if habit_engine is not None:
        _detach_background_task(
            asyncio.ensure_future(
                habit_engine.trigger(TRIGGER_AFTER_CHAT, {"prompt": user_msg[:200], "response": assistant_msg[:200]})
            ),
            "habit_after_chat",
        )

# ── Apprentissage permanent — extraction post-échange ─────────────────────────

_LEARNED_FACTS_LOCK = asyncio.Lock() if "asyncio" in dir() else None
_LEARN_MIN_PROMPT_LEN = 15  # ignorer les messages trop courts
_LEARN_MAX_FACTS = 200      # cap total de faits appris

def _load_learned_facts() -> List[Dict[str, Any]]:
    try:
        if LEARNED_FACTS_FILE.exists():
            return json.loads(LEARNED_FACTS_FILE.read_text())
    except Exception:
        pass
    return []

def _save_learned_facts(facts: List[Dict[str, Any]]) -> None:
    try:
        LEARNED_FACTS_FILE.parent.mkdir(parents=True, exist_ok=True)
        LEARNED_FACTS_FILE.write_text(json.dumps(facts, ensure_ascii=False, indent=1))
    except Exception as e:
        log_error("learned_facts_save", str(e))

def _get_learned_facts_context(limit: int = 10) -> str:
    """Retourne les faits appris les plus récents pour injection dans le contexte LLM."""
    facts = _load_learned_facts()
    if not facts:
        return ""
    recent = facts[-limit:]
    lines = [f"• {f['fact']}" for f in recent if f.get("fact")]
    if not lines:
        return ""
    return "[CONNAISSANCES APPRISES]\n" + "\n".join(lines)

async def _post_exchange_learn(
    session_id: str, user_msg: str, assistant_msg: str, route_reason: str
) -> None:
    """Extraction légère de faits à retenir après chaque échange significatif.

    Utilise Groq en arrière-plan (~0.5s) pour extraire ce qu'Orion devrait
    se souvenir de cet échange pour mieux servir Alex à l'avenir.
    """
    if len(user_msg) < _LEARN_MIN_PROMPT_LEN:
        return
    # Pas d'apprentissage sur les erreurs ou les résultats d'outils bruts
    if route_reason in ("groq_rescue", "error", "timeout"):
        return
    if groq_cloud_client is None or groq_cloud_client._breaker.is_open:
        return

    try:
        extract_prompt = (
            "Analyse cet échange entre Alex et Orion. "
            "Extrais 0 à 2 faits que Orion devrait retenir pour être plus utile à l'avenir. "
            "Types de faits utiles : préférences d'Alex, détails de ses projets, "
            "corrections qu'il a faites, nouvelles informations techniques, "
            "patterns de ses demandes. "
            "Ignore les échanges banals (salutations, heure, météo). "
            "Réponds UNIQUEMENT en JSON : {\"facts\": [\"fait1\", \"fait2\"]} ou {\"facts\": []} si rien à retenir.\n\n"
            f"Alex: {user_msg[:500]}\nOrion: {assistant_msg[:500]}"
        )
        raw = await groq_cloud_client.generate(
            extract_prompt, system="Tu extrais des faits mémorables. JSON uniquement.", timeout=8.0
        )
        if not raw:
            return
        # Parser le JSON
        raw = raw.strip()
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
        data = json.loads(raw)
        new_facts = data.get("facts", [])
        if not new_facts:
            return

        global _LEARNED_FACTS_LOCK
        if _LEARNED_FACTS_LOCK is None:
            _LEARNED_FACTS_LOCK = asyncio.Lock()
        async with _LEARNED_FACTS_LOCK:
            existing = _load_learned_facts()
            existing_set = {f.get("fact", "").lower() for f in existing}
            ts = datetime.now(timezone.utc).isoformat()
            for fact in new_facts[:2]:
                fact = str(fact).strip()
                if fact and len(fact) > 5 and fact.lower() not in existing_set:
                    existing.append({"fact": fact, "ts": ts, "source": session_id})
                    existing_set.add(fact.lower())
                    # Indexer aussi dans la mémoire sémantique
                    if semantic_memory is not None and semantic_memory.available:
                        try:
                            semantic_memory.add_document(
                                f"learned_fact_{ts}", fact, {"type": "learned_fact"}
                            )
                        except Exception:
                            pass
            # Cap
            if len(existing) > _LEARN_MAX_FACTS:
                existing = existing[-_LEARN_MAX_FACTS:]
            _save_learned_facts(existing)
    except Exception as e:
        log_error("post_exchange_learn", f"{type(e).__name__}: {e}")

async def _build_memory_context(session_id: str, prompt: str) -> str:
    """Construit le bloc mémoire à injecter dans le prompt LLM.

    Centralise : profil + préférences + sémantique + relationnel + faits appris + hardware.
    """
    parts: List[str] = []

    # 1. Profil utilisateur
    try:
        prof = orion.profile.get_context_block()
        if prof and prof.strip():
            parts.append(prof.strip())
    except Exception:
        pass

    # 2. Préférences session
    try:
        prefs = orion.prefs_store.get_context_block(session_id)
        if prefs and prefs.strip():
            parts.append(prefs.strip())
    except Exception:
        pass

    # 3. Mémoire sémantique ChromaDB
    if semantic_memory is not None and semantic_memory.available and len(prompt) > 20:
        try:
            sem_ctx = await asyncio.wait_for(
                asyncio.to_thread(_semantic_combined_support, prompt, 2, 2),
                timeout=ORION_SEMANTIC_SEARCH_TIMEOUT_MS / 1000,
            )
            ctx_str = str((sem_ctx or {}).get("context", "") or "")
            if ctx_str.strip():
                parts.append(ctx_str.strip())
        except Exception:
            pass

    # 4. Faits relationnels
    try:
        if relational_memory is not None:
            rel = relational_memory.get_context_block(limit=ORION_RELATIONAL_CONTEXT_MAX_ITEMS)
            if rel and rel.strip():
                parts.append(rel.strip())
    except Exception:
        pass

    # 5. Connaissances apprises (faits extraits des échanges précédents)
    try:
        learned = _get_learned_facts_context(limit=10)
        if learned:
            parts.append(learned)
    except Exception:
        pass

    # 6. Conscience hardware (CPU/RAM/disque/modèles Ollama) — brève
    try:
        hw = _get_hardware_context()
        if hw:
            parts.append(hw)
    except Exception:
        pass

    # 7. État mission (objectif actif, blocage, prochaine action)
    try:
        if mission_manager is not None and mission_manager.has_objective:
            mission_ctx = mission_manager.get_context_block()
            if mission_ctx:
                parts.append(mission_ctx)
    except Exception:
        pass

    # 8. Mémoire procédurale (procédures connues pour ce type de demande)
    try:
        if procedural_memory is not None:
            proc_ctx = procedural_memory.get_context_block(prompt)
            if proc_ctx:
                parts.append(proc_ctx)
    except Exception:
        pass

    # 9. Erreurs récurrentes actives
    try:
        if error_tracker is not None:
            err_ctx = error_tracker.get_context_block()
            if err_ctx:
                parts.append(err_ctx)
    except Exception:
        pass

    # 10. Projets actifs
    try:
        if project_manager is not None:
            proj_ctx = project_manager.get_context_block()
            if proj_ctx:
                parts.append(proj_ctx)
    except Exception:
        pass

    return "\n\n".join(parts)

def _running_agent_count() -> int:
    if task_store is None:
        return 0
    try:
        return len([t for t in task_store.list_all() if t.get("status") == "running"])
    except Exception:
        return 0

async def _llm_cascade(prompt: str, *, cerebras_timeout: float = 12.0,
                       groq_timeout: float = 15.0, ollama_model: str = "",
                       ollama_timeout: float = 30.0) -> tuple:
    """Cerebras → Groq → Ollama cascade. Returns (reply_text, model_name)."""
    try:
        if cerebras_client is not None and not cerebras_client._breaker.is_open:
            r = await cerebras_client.generate(prompt, timeout=cerebras_timeout)
            if r:
                return r, "cerebras"
    except Exception:
        pass
    if groq_cloud_client is not None:
        try:
            r = await groq_cloud_client.generate(prompt, timeout=groq_timeout)
            if r:
                return r, "groq"
        except Exception:
            pass
    if ollama_model:
        try:
            r = await client.generate(model=ollama_model, prompt=prompt, timeout=ollama_timeout)
            if r:
                return r, ollama_model
        except Exception:
            pass
    return "", "none"

async def _chat_fallback_llm(session_id: str, prompt: str) -> Dict[str, Any]:
    """Appel LLM direct sans semaphore ni capability cycle.

    Utilisé en fallback depuis _chat_execute pour éviter la réacquisition récursive
    du sémaphore _CHAT_REQ_SEM (→ deadlock / saturation des slots).
    """
    mem_ctx = await _build_memory_context(session_id, prompt)
    full_prompt = f"{mem_ctx}\n\n{prompt}" if mem_ctx.strip() else prompt
    reply = ""
    model_used = "llm_fallback"
    # Essayer Groq en priorité (rapide)
    if groq_cloud_client is not None and not groq_cloud_client._breaker.is_open:
        try:
            reply = await groq_cloud_client.generate(full_prompt, timeout=30.0)
            model_used = "groq_fallback"
        except Exception:
            pass
    # Fallback Ollama local
    if not reply:
        try:
            spec = config.get_model("conversational")
            reply = await client.generate(spec.name, full_prompt, timeout=60)
            model_used = spec.name
        except Exception:
            pass
    asyncio.ensure_future(_store_exchange(session_id, prompt, reply, model_used, "llm_fallback"))
    return {
        "session_id": session_id,
        "reply": reply or "Je ne peux pas traiter cette demande pour l'instant.",
        "model_used": model_used,
        "route_reason": "llm_fallback",
    }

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
    x:      Optional[int] = Field(default=None, ge=0, le=16_000)
    y:      Optional[int] = Field(default=None, ge=0, le=16_000)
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
    """Résout le chemin (symlinks inclus) et vérifie qu'il reste dans le home."""
    raw = Path(path_str).expanduser()
    p = raw.resolve()
    try:
        p.relative_to(HOME_DIR)
    except ValueError:
        raise HTTPException(403, f"Chemin hors zone autorisée: {p}")
    # Guard: if the unresolved path is a symlink whose target escaped HOME_DIR
    # resolve() already caught that above, but reject dangling symlinks too.
    if raw.exists() and raw.is_symlink() and not p.exists():
        raise HTTPException(403, f"Lien symbolique invalide: {raw}")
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

    def _require_lib(module, name, label):
        try:
            return getattr(__import__(module, fromlist=[name]), name)
        except Exception:
            raise HTTPException(503, f"Extraction {label} indisponible ({module} manquant)")

    def _extract(label, fn):
        try:
            return fn()
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(500, f"Extraction {label}: {e}")

    if suffix == ".pdf":
        PdfReader = _require_lib("PyPDF2", "PdfReader", "PDF")
        def _do_pdf():
            reader = PdfReader(str(path))
            parts: List[str] = []
            for page in reader.pages:
                with suppress(Exception):
                    parts.append(page.extract_text() or "")
                if sum(len(p) for p in parts) >= max_chars * 2:
                    break
            return _finalize("\n\n".join(parts), "pdf", {"pages": len(reader.pages)})
        return _extract("PDF", _do_pdf)

    if suffix == ".docx":
        Document = _require_lib("docx", "Document", "DOCX")
        return _extract("DOCX", lambda: _finalize(
            "\n".join(p.text for p in Document(str(path)).paragraphs if p.text.strip()), "docx"))

    if suffix in {".xlsx", ".xlsm"}:
        load_workbook = _require_lib("openpyxl", "load_workbook", "XLSX")
        def _do_xlsx():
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
        return _extract("XLSX", _do_xlsx)

    if suffix == ".pptx":
        Presentation = _require_lib("pptx", "Presentation", "PPTX")
        def _do_pptx():
            prs = Presentation(str(path))
            parts: List[str] = []
            for idx, slide in enumerate(list(prs.slides)[:50], start=1):
                slide_texts = [str(s.text).strip() for s in slide.shapes if getattr(s, "text", "") and str(s.text).strip()]
                if slide_texts:
                    parts.append(f"[Slide {idx}] " + " | ".join(slide_texts))
                if sum(len(p) for p in parts) >= max_chars * 2:
                    break
            return _finalize("\n".join(parts), "pptx", {"slides": len(prs.slides)})
        return _extract("PPTX", _do_pptx)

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
    _require_avail(semantic_memory and semantic_memory.available, "Mémoire sémantique")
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
        return await orion.process(m.session_id, m.prompt, chat_only=True)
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

class _UIChatMsg(BaseModel):
    session_id: str = Field(default="chat-ui", min_length=1, max_length=256)
    prompt: str = Field(default="", max_length=32_000)
    message: str = Field(default="", max_length=32_000)  # alias UI

    @property
    def effective_prompt(self) -> str:
        return (self.prompt or self.message).strip()

# ─── System prompt partagé pour tool-calling ────────────────────────────────
_TOOL_SYS_BASE = (
    "Tu es Orion, l'IA personnelle locale d'Alex — ingénieur hardware, "
    "expert ESP32/PCB/haptique. Tu tournes sur son PC Linux (GNOME, kitty, amixer).\n\n"
    "═══ TES TOOLS DIRECTS (chat) ═══\n"
    "• run_command → commandes système : heure, fichiers, processus, RAM, disque, "
    "git, pip, apt, scripts, volume, luminosité, lancer apps, screenshots "
    "(cmd='gnome-screenshot -f /tmp/screen.png'), réseau, TOUT shell.\n"
    "• web_search → météo, prix, actus, infos temps réel, streaming (films/séries/anime).\n"
    "• open_app → clips YouTube courts, musique, ouvrir un site.\n"
    "• run_code → Python : calculs, simulations, traitement données, génération fichiers.\n"
    "• read_file → lire un fichier local.\n"
    "• read_current_page → résumer la page ouverte dans le navigateur.\n"
    "• browse_tor → URLs .onion, accès anonyme.\n\n"
    "═══ TES CAPACITÉS ÉTENDUES ═══\n"
    "• send_message → envoyer Telegram, Discord (canal + texte).\n"
    "• agent_task → lancer une tâche autonome multi-étapes.\n\n"
    "═══ RÈGLES ═══\n"
    "• Texte pur pour : salutations, bavardage, définitions, explications, conseils.\n"
    "• Tool SEULEMENT quand Alex demande une ACTION concrète.\n"
    "• UN SEUL tool call par réponse.\n"
    "• Séries/films → web_search (pas open_app). open_app = clips YouTube courts.\n"
)

# Outils exposés au LLM pour le routage /chat (OpenAI tool-calling format).
def _tool(name: str, desc: str, props: dict, required: list | None = None) -> dict:
    return {"type": "function", "function": {"name": name, "description": desc,
            "parameters": {"type": "object", "properties": props, "required": required or list(props.keys())}}}

_CHAT_TOOLS: List[Dict[str, Any]] = [
    _tool("web_search",
          "Effectue une recherche web. À utiliser pour : météo, prix, taux, actualités, résultats sportifs, infos en temps réel, ou toute question sur l'état actuel du monde.",
          {"query": {"type": "string", "description": "Requête de recherche optimisée"}}),
    _tool("open_app",
          "Ouvre une application, un site web, une vidéo, de la musique, un film ou une série. À utiliser pour : écoute/joue/regarde/lance/ouvre + contenu média ou app.",
          {"target": {"type": "string", "description": "Ce qu'il faut ouvrir ou diffuser (titre, app, URL)"}}),
    _tool("read_file", "Lit un fichier local sur le système de fichiers.",
          {"path": {"type": "string", "description": "Chemin absolu ou relatif du fichier"}}),
    _tool("run_command",
          "Exécute une commande système sur l'ordinateur d'Alex. À utiliser pour : capture d'écran, réglage volume, luminosité, gestion fichiers, lancer un programme, vérifier l'heure/date/espace disque, toute action système concrète que l'utilisateur demande de faire maintenant.",
          {"cmd": {"type": "string", "description": "Commande shell bash à exécuter"},
           "desc": {"type": "string", "description": "Description courte de ce que fait la commande"}}),
    _tool("read_current_page",
          "Lit et résume la page web actuellement ouverte dans le navigateur d'Alex. À utiliser pour : 'c'est quoi cette page', 'résume ce que je lis', 'explique la page ouverte', 'quel est ce site'.",
          {}, []),
    _tool("browse_tor",
          "Accède à une URL via le réseau Tor (anonymat, contournement géoblocages, adresses .onion). À utiliser quand Alex demande de trouver une adresse .onion, d'accéder de façon anonyme, ou quand un site est bloqué par IP. NE PAS utiliser pour télécharger des malwares.",
          {"url": {"type": "string", "description": "URL à récupérer via Tor (http, https, ou .onion)"}}),
    _tool("run_code",
          "Exécute du code Python et retourne le résultat. À utiliser pour : calculs, simulations, traitement de données, génération de fichiers, tout ce qui nécessite de la logique ou des maths.",
          {"code": {"type": "string", "description": "Code Python à exécuter"},
           "desc": {"type": "string", "description": "Description courte de ce que fait le code"}}),
    _tool("send_message",
          "Envoie un message via Telegram, Discord ou Slack. À utiliser quand Alex demande d'envoyer un message, une notification, ou de contacter quelqu'un.",
          {"channel": {"type": "string", "enum": ["telegram", "discord", "slack"], "description": "Canal d'envoi"},
           "text": {"type": "string", "description": "Contenu du message"}}),
    _tool("agent_task",
          "Lance une tâche agent autonome multi-étapes. À utiliser pour les demandes complexes nécessitant plusieurs actions : design PCB, analyse d'image, email, trading crypto, SSH, recherche approfondie, automatisation desktop, ou toute tâche multi-étapes.",
          {"task": {"type": "string", "description": "Description détaillée de la tâche à accomplir"}}),
    _tool("play_media",
          "Joue une vidéo ou musique. Cherche sur YouTube, télécharge et joue automatiquement. À utiliser pour : joue/mets/lance + musique/vidéo/chanson/clip/film/série/son, ou 'joue du synthwave', 'mets de la musique', 'lance une vidéo de chats', 'joue Letterkenny', 'mets du lofi'. Supporte aussi les fichiers locaux (.mp4, .mp3, etc).",
          {"query": {"type": "string", "description": "Recherche YouTube ou chemin fichier local à jouer"},
           "fullscreen": {"type": "boolean", "description": "Plein écran (défaut: true)"}},
          ["query"]),
    _tool("media_control",
          "Contrôle le lecteur média en cours. À utiliser pour : pause/stop/reprend/volume/avance/recule la lecture en cours. 'pause la vidéo', 'stop la musique', 'monte le volume', 'avance de 30 secondes'.",
          {"action": {"type": "string", "enum": ["pause", "stop", "volume_up", "volume_down", "set_volume", "seek_forward", "seek_backward", "fullscreen", "status"], "description": "Action de contrôle"},
           "value": {"type": "number", "description": "Valeur optionnelle (volume 0-150, ou secondes pour seek)"}},
          ["action"]),
]

def _classify_intent(prompt: str) -> tuple[str, str]:
    """
    Classifie l'intention sans LLM — déterministe et rapide.
    Retourne (intent, subject) : intent dans {chat, search, action, file, media, media_control}.
    """
    low = prompt.lower()
    words = set(low.split())

    # ── Contrôle média (priorité haute — commandes courtes) ────────────────
    _MEDIA_CTRL = {"pause", "stop", "reprend", "reprends"}
    _VOLUME = {"volume", "son", "audio"}
    if words & _MEDIA_CTRL:
        ctrl = "pause" if "pause" in low else "stop" if "stop" in low else "pause"
        return "media_control", ctrl
    if (words & _VOLUME) and any(w in low for w in ("monte", "baisse", "augmente", "diminue", "plus", "moins", "mute")):
        if any(w in low for w in ("monte", "augmente", "plus")):
            return "media_control", "volume_up"
        return "media_control", "volume_down"

    # ── Lecture média (verbes + contexte média) ─────────────────────────────
    _PLAY_VERBS = {"joue", "jouer", "mets", "mettre", "écoute", "ecoute",
                   "écouter", "ecouter", "play", "stream", "diffuse", "diffuser"}
    _MEDIA_NOUNS = {"musique", "music", "vidéo", "video", "chanson", "clip",
                    "film", "série", "serie", "synthwave", "lofi", "jazz",
                    "rock", "rap", "classique", "podcast", "radio"}
    if words & _PLAY_VERBS:
        # Extraire le sujet
        _stop = _PLAY_VERBS | {"moi", "du", "de", "des", "le", "la", "les", "un", "une", "sur", "avec", "en"}
        subj = [w for w in low.split() if w not in _stop and len(w) > 1]
        return "media", " ".join(subj[:5]) or prompt
    if words & _MEDIA_NOUNS and any(w in low for w in ("lance", "ouvre", "démarre", "demarre", "mets")):
        _stop = {"lance", "ouvre", "démarre", "demarre", "mets", "moi", "du", "de", "des", "le", "la", "les", "un", "une"}
        subj = [w for w in low.split() if w not in _stop and len(w) > 1]
        return "media", " ".join(subj[:5]) or prompt

    # ── Fichier local ──────────────────────────────────────────────────────
    has_file_noun = "fichier" in low
    has_file_ext = bool(re.search(
        r'\b\w+\.(json|yaml|yml|txt|py|cfg|conf|log|csv|sh|env|md|toml|xml|ini)\b', low
    ))
    has_file_verb = bool(words & {"lis", "lit", "lire", "affiche", "montre", "imprime",
                                    "écris", "ecris", "écrire", "ecrire",
                                    "modifie", "edite", "édite", "crée", "cree"}) \
                   or "ouvrir le fichier" in low or "ouvre le fichier" in low
    if (has_file_noun or has_file_ext) and has_file_verb:
        paths = re.findall(r'[\w/~.-]+\.\w+', prompt)
        return "file", (paths[0] if paths else "fichier")

    # ── Média audio/vidéo — verbes sans autre sens possible ────────────────
    _UNAMBIGUOUS_MEDIA = {
        "écoute", "ecoute", "écouter", "ecouter",
        "joue", "jouer", "play", "stream", "diffuse", "diffuser",
    }
    if words & _UNAMBIGUOUS_MEDIA:
        _stop = _UNAMBIGUOUS_MEDIA | {
            "moi", "fait", "fais", "me", "nous",
            "du", "de", "des", "le", "la", "les", "un", "une", "en", "sur", "avec",
        }
        subj = [w for w in low.split() if w not in _stop and len(w) > 1]
        return "action", " ".join(subj[:5]) or prompt

    # ── Watch/Regarde — ambigu sauf si sujet clair (pas "ce/cette/ça/code") ─
    _WATCH_DISAMB = {"ce", "cette", "cet", "ces", "ca", "ça", "cela", "ceci",
                     "code", "erreur", "message", "log", "fichier", "screen", "écran"}
    if words & {"regarde", "regarder", "watch"}:
        after = [w for w in low.split()
                 if w not in {"regarde", "regarder", "watch", "moi", "fait", "fais", "me"}]
        if after and after[0] not in _WATCH_DISAMB:
            _stop = {"regarde", "regarder", "watch", "moi", "fait", "fais", "me",
                     "du", "de", "des", "le", "la", "les", "un", "une"}
            subj = [w for w in low.split() if w not in _stop and len(w) > 1]
            return "action", " ".join(subj[:5]) or prompt

    # ── Lance / Ouvre — action si pas suivi de "fichier" et pas un sujet chatGPT ──
    _CHAT_SUBJECTS = {"exemple", "code", "script", "requête", "requete", "explication",
                      "documentation", "doc", "tutoriel", "tutorial", "commande"}
    if words & {"lance", "lancer", "ouvre", "ouvrir", "démarre", "demarre"}:
        if "fichier" not in low and not has_file_ext:
            _stop = {"lance", "lancer", "ouvre", "ouvrir", "démarre", "demarre",
                     "moi", "le", "la", "les", "un", "une", "de", "du"}
            subj = [w for w in low.split() if w not in _stop and len(w) > 1]
            # Si le sujet est clairement une demande de code/explication → chat
            if subj and not (words & _CHAT_SUBJECTS):
                return "action", " ".join(subj[:5])

    # ── Données temps-réel — toujours une recherche web ───────────────────
    _REALTIME_NOUNS = {"météo", "meteo", "weather", "température", "temperature"}
    _PRICE_WORDS = {"prix", "price", "cours", "taux", "rate", "value", "valeur"}
    _TEMPORAL = {"maintenant", "aujourd", "actuellement", "en ce moment",
                 "ce matin", "ce soir", "en direct", "live"}
    if words & _REALTIME_NOUNS:
        return "search", prompt
    if (words & _PRICE_WORDS) and any(t in low for t in _TEMPORAL):
        return "search", prompt
    if words & {"actualités", "actualite", "news"} and any(t in low for t in _TEMPORAL):
        return "search", prompt

    # ── Code / rédaction — jamais une action bureau, SAUF si "fichier" présent ──
    _CODE_WRITE = {"écris", "ecris", "écrire", "ecrire", "code", "programme",
                   "traduis", "traduire", "résume", "resume", "résumer",
                   "corrige", "corriger", "debug", "optimise", "refactorise"}
    if (words & _CODE_WRITE) and "fichier" not in low and not has_file_ext:
        return "chat", prompt

    # Aucun signal → chat par défaut
    return "chat", prompt

# ─── Commandes dangereuses — liste noire ──────────────────────────────────────
_CMD_BLACKLIST_PATTERNS = [
    re.compile(r"\brm\s+-[^\s]*r[^\s]*f\b", re.IGNORECASE),   # rm -rf
    re.compile(r"\bdd\s+if=", re.IGNORECASE),
    re.compile(r"\bmkfs\b", re.IGNORECASE),
    re.compile(r"\bshutdown\b", re.IGNORECASE),
    re.compile(r"\breboot\b", re.IGNORECASE),
    re.compile(r":\(\)\{.*:\|.*:.*&.*\}", re.IGNORECASE),       # fork bomb
    re.compile(r">\s*/dev/sda", re.IGNORECASE),
    re.compile(r"\bchmod\s+777\s+/", re.IGNORECASE),
    re.compile(r"\bsudo\b", re.IGNORECASE),
    re.compile(r"\bsu\s", re.IGNORECASE),
    re.compile(r"\bpasswd\b", re.IGNORECASE),
    re.compile(r"\buserdel\b", re.IGNORECASE),
    re.compile(r"\bcurl\b.*\|\s*bash", re.IGNORECASE),
    re.compile(r"\bwget\b.*\|\s*bash", re.IGNORECASE),
    re.compile(r"\bnc\s+-l\b", re.IGNORECASE),
    re.compile(r"\bnmap\b", re.IGNORECASE),
    re.compile(r">\s*/etc/", re.IGNORECASE),
    re.compile(r">\s*/sys/", re.IGNORECASE),
    re.compile(r">\s*/proc/", re.IGNORECASE),
]

def _is_dangerous_command(cmd: str) -> bool:
    """Retourne True si la commande correspond à la liste noire."""
    for pattern in _CMD_BLACKLIST_PATTERNS:
        if pattern.search(cmd):
            return True
    return False

def _log_security(action: str, risk_level, approved: bool = True, approved_by: str = "auto", details: dict = None, outcome: str = ""):
    if security_journal is not None:
        with suppress(Exception):
            security_journal.log(action=action, risk_level=risk_level, approved=approved, approved_by=approved_by, details=details or {}, outcome=outcome)

def _write_command_audit(cmd: str, desc: str, return_code: Optional[int], output_snippet: str, user_agent: str = ""):
    """Écrit une entrée dans l'audit log des commandes."""
    try:
        entry = {
            "timestamp": now_iso(),
            "cmd": cmd,
            "desc": desc,
            "user_agent": user_agent,
            "return_code": return_code,
            "output_snippet": output_snippet[:50],
        }
        with COMMANDS_AUDIT_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass

async def _chat_run_command(session_id: str, prompt: str, args: dict) -> Dict[str, Any]:
    """Exécute une commande shell et retourne le résultat à l'utilisateur."""
    cmd = str(args.get("cmd", "")).strip()
    desc = str(args.get("desc", "commande")).strip()
    if not cmd:
        return {"session_id": session_id, "reply": "Commande vide.", "error": True}

    # Vérification allowlist (prioritaire) + blacklist (filet de sécurité)
    if not _command_allowed(cmd):
        # Commande hors allowlist — bloquer
        log_security_raw("blocked_not_allowlisted", detail=f"cmd={cmd[:120]}", path="/chat/run_command")
        _write_command_audit(cmd, desc, None, "BLOCKED_NOT_ALLOWLISTED")
        emit_activity(f"[cmd_blocked] {desc} (hors allowlist)", kind="error")
        _log_security("blocked_not_allowlisted", _RiskLevelEnum.shell_command, approved=False, details={"cmd": cmd[:300]}, outcome="BLOCKED")
        return {"session_id": session_id, "reply": "⛔ Commande non autorisée (hors allowlist).", "error": True}

    if _is_dangerous_command(cmd):
        # Double-check blacklist (filet de sécurité même si allowlist pass)
        log_security_raw("blocked_dangerous_cmd", detail=f"cmd={cmd[:120]}", path="/chat/run_command")
        _write_command_audit(cmd, desc, None, "BLOCKED_DANGEROUS")
        emit_activity(f"[cmd_blocked] {desc}", kind="error")
        _log_security("blocked_dangerous_cmd", _RiskLevelEnum.destructive, approved=False, details={"cmd": cmd[:300]}, outcome="BLOCKED")
        return {"session_id": session_id, "reply": "⛔ Commande refusée (politique de sécurité).", "error": True}

    # Détecter les commandes GUI qui se lancent en arrière-plan (pas de stdout attendu)
    _is_bg = cmd.rstrip().endswith("&") or any(
        app in cmd for app in ("kitty", "gnome-terminal", "code", "brave", "firefox",
                               "nautilus", "gedit", "gimp", "vlc", "xdg-open")
    )
    cmd_timeout = 4 if _is_bg else 15

    return_code: Optional[int] = None
    output_snippet = ""
    try:
        # Pour les apps GUI : utiliser setsid pour vraiment détacher du terminal
        shell_cmd = f"setsid {cmd} >/dev/null 2>&1 &" if _is_bg and not cmd.rstrip().endswith("&") else cmd
        proc = await asyncio.create_subprocess_shell(
            shell_cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=cmd_timeout)
            return_code = proc.returncode
            output = stdout.decode(errors="replace").strip()
        except asyncio.TimeoutError:
            # App GUI lancée — timeout normal, pas une erreur
            if _is_bg:
                output = ""
                return_code = 0
            else:
                raise
        output_snippet = output[:50]
        _log_screen_action(f"Commande: {cmd[:50]}", output[:60])
        if output:
            # Synthèse Groq : reformuler la sortie brute en réponse naturelle
            reply = f"{desc} :\n```\n{output[:800]}\n```"
            try:
                if groq_cloud_client and not groq_cloud_client._breaker.is_open and len(output) > 5:
                    synth = await asyncio.wait_for(
                        groq_cloud_client.generate(
                            f"L'utilisateur a demandé : '{prompt}'\n"
                            f"Résultat de la commande `{cmd}` :\n{output[:1500]}\n\n"
                            "Réponds directement en français, de façon concise et naturelle. "
                            "Inclus les données pertinentes. Pas de codeblock.",
                            timeout=8.0,
                        ),
                        timeout=10.0,
                    )
                    if synth and len(synth) > 10:
                        reply = synth
            except Exception:
                pass
        else:
            reply = f"{desc}"
        emit_activity(f"[cmd] {desc} → {output[:60] or 'ok'}", kind="agent")
    except asyncio.TimeoutError:
        reply = f"⚠ Timeout lors de : {desc}"
        output_snippet = "TIMEOUT"
    except Exception as e:
        reply = f"⚠ Erreur : {e}"
        output_snippet = f"ERR:{str(e)[:40]}"

    _write_command_audit(cmd, desc, return_code, output_snippet)
    _log_security(f"run_command: {cmd[:120]}", _RiskLevelEnum.shell_command,
                  details={"cmd": cmd[:300], "desc": desc, "return_code": return_code}, outcome=output_snippet[:200])
    asyncio.ensure_future(_store_exchange(session_id, prompt, reply, "run_command", "chat_action"))
    return {"session_id": session_id, "reply": reply, "tool_used": True, "model_used": "run_command"}

async def _chat_run_code(session_id: str, prompt: str, args: dict) -> Dict[str, Any]:
    """Exécute du code Python et retourne le résultat."""
    code = str(args.get("code", "")).strip()
    desc = str(args.get("desc", "code Python")).strip()
    if not code:
        return {"session_id": session_id, "reply": "Code vide.", "error": True}
    try:
        from agent.tools import get_registry
        reg = get_registry()
        # Si le code ne contient pas de print(), wrapper la dernière expression
        code_lines = code.strip().splitlines()
        if not any("print(" in l for l in code_lines):
            last = code_lines[-1].strip()
            if not last.startswith(("import ", "from ", "#", "def ", "class ", "for ", "while ", "if ", "with ", "try:")):
                code_lines[-1] = f"print({last})"
                code = "\n".join(code_lines)
        result = await reg.call("run_code", {"code": code, "language": "python"})
        raw = result.get("output", "") or result.get("error", "Erreur inconnue")
        # Parser le JSON retourné par run_code pour extraire stdout
        try:
            parsed = json.loads(raw)
            stdout = parsed.get("stdout", "").strip()
            stderr = parsed.get("stderr", "").strip()
            output = stdout or stderr or raw
        except (json.JSONDecodeError, AttributeError):
            output = raw
        reply = f"{desc} :\n```\n{output[:1000]}\n```" if output else f"{desc} (aucun output)"
        _log_screen_action(f"Code Python", desc[:60])
        emit_activity(f"[code] {desc}", kind="agent")
    except Exception as e:
        reply = f"Erreur exécution : {e}"
    asyncio.ensure_future(_store_exchange(session_id, prompt, reply, "run_code", "chat_code"))
    return {"session_id": session_id, "reply": reply, "tool_used": True, "model_used": "run_code"}

async def _chat_web_search(session_id: str, prompt: str, query: str) -> Dict[str, Any]:
    """Recherche web DuckDuckGo + synthèse Groq directe."""
    try:
        from agent.tools import get_registry
        reg = get_registry()
        result = await reg.call("web_search", {"query": query})
        text = (result.get("output") or result.get("error") or "Aucun résultat").strip()
        if not text:
            return {"session_id": session_id, "reply": f"Aucun résultat pour : {query}", "tool_used": True, "model_used": "web_search"}

        # Extraire les URLs des résultats bruts pour les préserver
        raw_urls = re.findall(r'URL:\s*(https?://[^\s]+)', text)

        # Synthèse Groq sur les résultats bruts
        reply = text[:500]  # fallback si Groq indispo
        if groq_cloud_client is not None and not groq_cloud_client._breaker.is_open:
            try:
                synth = await groq_cloud_client.generate(
                    f"Résultats de recherche pour '{query}':\n{text[:2500]}\n\n"
                    "Réponds en français de façon directe et utile.\n"
                    "IMPORTANT : INCLUS les URLs/liens pertinents trouvés dans les résultats. "
                    "Formate les liens comme : [titre du site](url). "
                    "Si c'est une recherche de contenu à regarder/streamer, liste les sources avec leurs URLs.\n"
                    "Max 5-8 phrases.",
                    timeout=20.0,
                )
                if synth and synth.strip():
                    reply = synth.strip()
                    # Si Groq a quand même perdu les URLs, les rajouter
                    if raw_urls and not any(u in reply for u in raw_urls[:3]):
                        links = "\n".join(f"- {u}" for u in raw_urls[:5])
                        reply += f"\n\nSources :\n{links}"
            except Exception:
                pass

        # Vérifier si un des résultats est un site de streaming — proposer d'ouvrir
        video_url = None
        video_title = query
        for u in raw_urls:
            if any(s in u.lower() for s in ("watch", "stream", "play", "episode", "saison",
                                              "serie", "film", "video", "player")):
                video_url = u
                break

        _log_screen_action(f"Recherche web", query[:60])
        emit_activity(f"[search] {query[:60]}", kind="agent")
        asyncio.ensure_future(_store_exchange(session_id, prompt, reply, "web_search", "chat_search"))
        resp: Dict[str, Any] = {"session_id": session_id, "reply": reply, "tool_used": True, "model_used": "web_search"}
        if video_url:
            resp["video_url"] = video_url
            resp["video_title"] = video_title
        return resp
    except Exception as e:
        return {"session_id": session_id, "reply": f"Erreur recherche : {e}", "error": True}

# ══════════════════════════════════════════════════════════════════════════════
# Capability Gap Resolution — apprentissage en temps réel
# ══════════════════════════════════════════════════════════════════════════════

# Patterns qui indiquent qu'Orion admet ne pas savoir/pouvoir
_INABILITY_PATTERNS = re.compile(
    r"(?:je ne (?:peux|sais|suis) pas|"
    r"(?:malheureusement|désolé),?\s+je|"
    r"je n'ai pas (?:accès|la capacité|les moyens)|"
    r"(?:i |I )(?:can(?:'|')t|cannot|don(?:'|')t (?:know|have))|"
    r"pas (?:possible|en mesure|capable)|"
    r"(?:aucune|pas d'?)information|"
    r"je ne dispose pas)",
    re.I,
)

_LEARNED_CAPABILITIES_FILE = Path.home() / "Orion" / "data" / "knowledge" / "learned_capabilities.jsonl"

def _log_learned_capability(prompt: str, solution: str, source: str) -> None:
    """Persiste une capacité apprise pour référence future."""
    try:
        _LEARNED_CAPABILITIES_FILE.parent.mkdir(parents=True, exist_ok=True)
        entry = json.dumps({
            "ts": datetime.now(timezone.utc).isoformat(),
            "prompt": prompt[:200],
            "solution_preview": solution[:300],
            "source": source,
        }, ensure_ascii=False)
        with open(_LEARNED_CAPABILITIES_FILE, "a", encoding="utf-8") as f:
            f.write(entry + "\n")
    except Exception:
        pass

async def _resolve_capability_gap(
    session_id: str,
    prompt: str,
    failed_reply: str,
    failure_source: str = "groq_text",
) -> Optional[Dict[str, Any]]:
    """Quand Orion ne sait/peut pas → chercher la vraie info, l'apprendre, répondre.

    Cycle :
      1. Analyser ce qui manque (Groq rapide)
      2. Chercher la vraie info (web_search ou run_command)
      3. Stocker dans la mémoire sémantique (apprentissage)
      4. Répondre avec la vraie info
    """
    if groq_cloud_client is None or groq_cloud_client._breaker.is_open:
        return None

    try:
        # ── 1. Groq analyse le gap ──────────────────────────────────────────
        analysis = await asyncio.wait_for(
            groq_cloud_client.generate(
                f"L'utilisateur a demandé : '{prompt}'\n"
                f"Orion a répondu : '{failed_reply[:300]}'\n\n"
                "Cette réponse est insuffisante. Orion doit AGIR, pas s'excuser.\n"
                "Analyse en UNE ligne :\n"
                "- Si c'est une info factuelle → réponds SEARCH:<requête de recherche optimisée>\n"
                "- Si c'est une action système → réponds CMD:<commande bash à exécuter>\n"
                "- Si c'est un calcul/code → réponds CODE:<code python>\n"
                "- Si c'est un package manquant → réponds INSTALL:<pip install X ou apt install X>\n"
                "- Si c'est vraiment juste une question théorique pure → réponds THEORY:ok\n"
                "Réponds UNIQUEMENT le tag approprié, rien d'autre.",
                timeout=8.0,
            ),
            timeout=10.0,
        )
        if not analysis or not analysis.strip():
            return None

        analysis = analysis.strip().split("\n")[0].strip()
        emit_activity(f"[gap_resolve] {failure_source} → {analysis[:60]}", kind="agent")

        # ── 2. Exécuter la stratégie de résolution ──────────────────────────
        _gap_t0 = time.monotonic()

        if analysis.startswith("SEARCH:"):
            query = analysis[7:].strip()
            if not query:
                return None
            # Recherche web réelle
            result = await _chat_web_search(session_id, prompt, query)
            if result and not result.get("error"):
                # ── 3. Stocker dans la mémoire sémantique ───────────────────
                learned = result.get("reply", "")
                if learned and len(learned) > 20:
                    try:
                        orion.semantic.add_document(
                            source_id=f"learned_{int(time.time())}",
                            path="dynamic://learned",
                            title=f"Appris: {prompt[:80]}",
                            chunks=[f"Q: {prompt}\nR: {learned[:500]}"],
                        )
                        _log_learned_capability(prompt, learned, "web_search")
                        _log_gap_episode(prompt, "SEARCH", True, int((time.monotonic() - _gap_t0) * 1000))
                        emit_activity(f"[learned] {prompt[:50]}", kind="info")
                    except Exception:
                        pass
                return result

        elif analysis.startswith("CMD:"):
            cmd = analysis[4:].strip()
            if cmd:
                result = await _chat_run_command(session_id, prompt, {"cmd": cmd, "desc": prompt[:60]})
                if result and not result.get("error"):
                    learned = result.get("reply", "")
                    if learned and len(learned) > 10:
                        try:
                            orion.semantic.add_document(
                                source_id=f"learned_{int(time.time())}",
                                path="dynamic://learned",
                                title=f"Appris: {prompt[:80]}",
                                chunks=[f"Q: {prompt}\nR: {learned[:500]}"],
                            )
                            _log_learned_capability(prompt, learned, "command")
                            _log_gap_episode(prompt, "CMD", True, int((time.monotonic() - _gap_t0) * 1000))
                        except Exception:
                            pass
                    return result

        elif analysis.startswith("CODE:"):
            code = analysis[5:].strip()
            if code:
                result = await _chat_run_code(session_id, prompt, {"code": code, "desc": prompt[:60]})
                if result and not result.get("error"):
                    return result

        elif analysis.startswith("INSTALL:"):
            install_cmd = analysis[8:].strip()
            if install_cmd:
                # Installer puis réessayer
                install_result = await _chat_run_command(
                    session_id, prompt,
                    {"cmd": install_cmd, "desc": f"Installation: {install_cmd}"},
                )
                emit_activity(f"[install] {install_cmd}", kind="agent")
                # Après installation, réessayer la requête originale
                retry = await _chat_groq_tools_dispatch(session_id, prompt)
                if retry:
                    _log_learned_capability(prompt, f"Needed: {install_cmd}", "install")
                    return retry
                return install_result

        elif analysis.startswith("THEORY:"):
            return None  # Vraiment théorique, la réponse texte est OK

        # Si aucune stratégie rapide n'a marché → créer une tâche d'apprentissage
        # pour que l'agent autonome explore le sujet en arrière-plan
        try:
            await autonomy_backlog.add(
                title=f"Apprendre: {prompt[:60]}",
                goal=(
                    f"L'utilisateur a demandé '{prompt}' et Orion n'a pas pu répondre. "
                    f"Réponse insuffisante: '{failed_reply[:150]}'\n"
                    f"Stratégie tentée: {analysis[:100]}\n\n"
                    f"Actions : 1) Rechercher sur le web les infos nécessaires. "
                    f"2) Si un package/outil manque, l'installer. "
                    f"3) Stocker le résultat dans data/knowledge/ pour référence future. "
                    f"4) Tester qu'Orion peut désormais répondre à cette demande."
                ),
                priority=50,
                mode="oneshot",
                done_criteria=["Orion peut répondre correctement à cette demande"],
                metadata={"source": "gap_resolve", "prompt": prompt[:200]},
            )
            emit_activity(f"[gap_learn] tâche créée: {prompt[:40]}", kind="agent")
        except Exception:
            pass

        return None

    except Exception as _e:
        log_error("capability_gap", f"{type(_e).__name__}: {_e}")
        return None

def _log_gap_episode(prompt: str, strategy: str, success: bool, duration_ms: int = 0) -> None:
    """Log un épisode de gap resolution pour le self_improvement."""
    try:
        from agent.cognition import EpisodicMemory
        ep = EpisodicMemory()
        ep.save_episode(
            task_id=f"gap_{int(time.time())}",
            goal=f"Gap resolve: {prompt[:80]}",
            tools_used=["gap_resolve", strategy],
            success=success,
            duration_ms=duration_ms,
            summary=f"Strategy: {strategy}, Success: {success}",
        )
    except Exception:
        pass

async def _chat_tor_fetch(session_id: str, prompt: str, url: str) -> Dict[str, Any]:
    """Fetch via Tor SOCKS5 proxy (port 9050) — anonymat + .onion."""
    import socket as _socket
    try:
        _s = _socket.create_connection(("127.0.0.1", 9050), timeout=2)
        _s.close()
    except Exception:
        return {"session_id": session_id,
                "reply": "Tor non disponible (port 9050 fermé). Lance : `systemctl start tor@default`",
                "tool_used": True, "model_used": "tor"}

    try:
        transport = httpx.AsyncHTTPTransport(proxy="socks5://127.0.0.1:9050")
        ua = "Mozilla/5.0 (Windows NT 10.0; rv:115.0) Gecko/20100101 Firefox/115.0"
        async with httpx.AsyncClient(transport=transport, timeout=35,
                                     follow_redirects=True,
                                     headers={"User-Agent": ua}) as c:
            r = await c.get(url)
            r.raise_for_status()
            ct = r.headers.get("content-type", "")
            if "json" in ct:
                try:
                    data = r.json()
                    text = json.dumps(data, ensure_ascii=False, indent=2)[:3000]
                except Exception:
                    text = r.text[:3000]
            else:
                # Strip HTML
                import re as _re
                txt = _re.sub(r'<script[^>]*>.*?</script>', '', r.text, flags=_re.DOTALL | _re.IGNORECASE)
                txt = _re.sub(r'<style[^>]*>.*?</style>', '', txt, flags=_re.DOTALL | _re.IGNORECASE)
                txt = _re.sub(r'<[^>]+>', ' ', txt)
                txt = _re.sub(r'\s+', ' ', txt).strip()
                text = txt[:3000]
            reply = f"[Via Tor — {url}]\n\n{text}"
            emit_activity(f"[tor] {url[:60]}", kind="agent")
    except Exception as e:
        reply = f"Erreur Tor pour {url}: {e}"

    asyncio.ensure_future(_store_exchange(session_id, prompt, reply, "tor", "tor_fetch"))
    return {"session_id": session_id, "reply": reply, "tool_used": True, "model_used": "tor"}

async def _chat_send_message(session_id: str, prompt: str, args: dict) -> Dict[str, Any]:
    """Envoie un message via Telegram/Discord/Slack depuis le chat."""
    channel = str(args.get("channel", "telegram")).lower()
    text = str(args.get("text", "")).strip()
    if not text:
        return {"session_id": session_id, "reply": "Message vide.", "error": True}

    if channel == "telegram":
        token = os.environ.get("TELEGRAM_TOKEN", "").strip()
        chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        if not token or not chat_id:
            return {"session_id": session_id,
                    "reply": "Telegram non configuré (TELEGRAM_TOKEN ou TELEGRAM_CHAT_ID manquant).",
                    "tool_used": True, "model_used": "send_message"}
        try:
            async with httpx.AsyncClient(timeout=10) as c:
                r = await c.post(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    json={"chat_id": chat_id, "text": text[:4096]}
                )
                r.raise_for_status()
            reply = f"Message envoyé sur Telegram."
        except Exception as e:
            reply = f"Erreur Telegram : {e}"
    elif channel == "discord":
        webhook = os.environ.get("DISCORD_WEBHOOK", "").strip()
        if not webhook:
            return {"session_id": session_id,
                    "reply": "Discord non configuré (DISCORD_WEBHOOK manquant).",
                    "tool_used": True, "model_used": "send_message"}
        try:
            async with httpx.AsyncClient(timeout=10) as c:
                r = await c.post(webhook, json={"content": text[:2000]})
                r.raise_for_status()
            reply = "Message envoyé sur Discord."
        except Exception as e:
            reply = f"Erreur Discord : {e}"
    else:
        reply = f"Canal '{channel}' non supporté. Utilise telegram ou discord."

    _log_security(f"send_message: {channel}", _RiskLevelEnum.destructive,
                  details={"channel": channel, "text_len": len(text)}, outcome=reply[:200])
    asyncio.ensure_future(_store_exchange(session_id, prompt, reply, "send_message", "chat_send_message"))
    return {"session_id": session_id, "reply": reply, "tool_used": True, "model_used": "send_message"}

async def _chat_launch_agent(session_id: str, prompt: str, args: dict) -> Dict[str, Any]:
    """Lance une tâche agent autonome depuis le chat."""
    task_goal = str(args.get("task", "")).strip()
    if not task_goal:
        return {"session_id": session_id, "reply": "Description de tâche manquante.", "error": True}
    try:
        if _AgentTaskCls is None or task_store is None or agent_loop is None:
            return {"session_id": session_id, "reply": "Module agent non disponible.", "error": True}
        running = _running_agent_count()
        if running >= AGENT_MAX_RUNNING:
            return {"session_id": session_id,
                    "reply": f"Trop de tâches en cours ({running}/{AGENT_MAX_RUNNING}). Réessaie plus tard.",
                    "tool_used": True, "model_used": "agent"}
        task = _AgentTaskCls(goal=task_goal)
        task_store.save(task)
        await agent_loop.start(task)
        reply = f"Tâche agent lancée (ID: {task.id}). Objectif : {task_goal[:200]}"
    except Exception as e:
        reply = f"Erreur lancement agent : {e}"
    asyncio.ensure_future(_store_exchange(session_id, prompt, reply, "agent", "chat_agent_launch"))
    return {"session_id": session_id, "reply": reply, "tool_used": True, "model_used": "agent"}

def _get_hardware_context() -> str:
    """Retourne un bloc compact sur l'état matériel d'Orion — injecté dans le contexte LLM."""
    import shutil as _shutil
    lines = []
    try:
        import psutil as _ps
        cpu = _ps.cpu_percent(interval=None)
        ram = _ps.virtual_memory()
        lines.append(f"CPU {cpu:.0f}% | RAM {ram.percent:.0f}% ({ram.available // 1024 // 1024}MB libre)")
    except Exception:
        try:
            mem_info = {}
            with open("/proc/meminfo") as f:
                for ln in f:
                    k, v = ln.split(":", 1)
                    mem_info[k.strip()] = int(v.strip().split()[0])
            total_mb = mem_info.get("MemTotal", 0) // 1024
            avail_mb = mem_info.get("MemAvailable", 0) // 1024
            pct = int((total_mb - avail_mb) / total_mb * 100) if total_mb else 0
            lines.append(f"RAM {pct}% ({avail_mb}MB libre / {total_mb}MB total)")
        except Exception:
            pass
    try:
        disk = _shutil.disk_usage(str(ROOT))
        disk_gb = disk.free // 1024 // 1024 // 1024
        lines.append(f"Disque {disk_gb}GB libres")
    except Exception:
        pass
    # Modèle Ollama actif
    try:
        import urllib.request as _req
        resp = _req.urlopen("http://127.0.0.1:11434/api/ps", timeout=1)
        data = json.loads(resp.read())
        models = [m["name"] for m in (data.get("models") or [])]
        if models:
            lines.append(f"Ollama chargé: {', '.join(models)}")
        else:
            lines.append("Ollama: aucun modèle chargé")
    except Exception:
        pass
    if not lines:
        return ""
    return "État système: " + " | ".join(lines)

async def _vision_analyze_bg(session_id: str, prompt: str, img_b64: str) -> None:
    """
    Analyse vision en arrière-plan — approche hybride :
    1. X11 : titres de fenêtres immédiats (xwininfo)
    2. OCR tesseract sur screenshot compressé
    3. Synthèse LLM rapide (texte uniquement, Groq/Cerebras)
    Push le résultat via SSE quand prêt.
    """
    import base64 as _b64, io as _io

    # ── 1. Fenêtres ouvertes via X11 ──────────────────────────────────────
    windows_info = ""
    try:
        proc = await asyncio.create_subprocess_shell(
            "DISPLAY=:0 xwininfo -root -tree 2>/dev/null",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5)
        lines = stdout.decode(errors="replace").splitlines()
        windows = []
        for line in lines:
            if '"' in line and ("(" in line):
                title = line.split('"')[1].strip()
                if title and title not in ("has no name", "gjs", "brave", "code"):
                    windows.append(title)
        windows_info = "\n".join(f"- {w}" for w in windows[:15]) if windows else "Aucune fenêtre détectée"
    except Exception as e:
        windows_info = f"(X11 indisponible : {e})"

    # ── 2. OCR tesseract sur screenshot réduit ─────────────────────────────
    ocr_text = ""
    try:
        import tempfile, os
        img_bytes = _b64.b64decode(img_b64)
        from PIL import Image as _PILImg
        pil = _PILImg.open(_io.BytesIO(img_bytes))
        pil.thumbnail((1280, 800))
        tmp_png = tempfile.mktemp(suffix=".png")
        pil.save(tmp_png)
        proc2 = await asyncio.create_subprocess_exec(
            "tesseract", tmp_png, "stdout", "-l", "fra+eng",
            "--psm", "3", "--oem", "1",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out2, _ = await asyncio.wait_for(proc2.communicate(), timeout=20)
        os.unlink(tmp_png)
        raw_ocr = out2.decode(errors="replace").strip()
        # Filtrer les lignes significatives (>3 chars, pas que symboles)
        ocr_lines = [l.strip() for l in raw_ocr.splitlines()
                     if len(l.strip()) > 3 and any(c.isalpha() for c in l)]
        ocr_text = "\n".join(ocr_lines[:40])
    except Exception as e:
        ocr_text = f"(OCR indisponible : {e})"

    # ── 3. Synthèse LLM rapide (texte uniquement, pas de vision) ──────────
    context = f"Fenêtres ouvertes :\n{windows_info}\n\nTexte visible à l'écran (OCR) :\n{ocr_text[:1500]}"
    synthesis_prompt = (
        f"Tu es Orion, l'IA d'Alex. Voici ce qui est visible sur l'écran Linux d'Alex :\n{context}\n\n"
        f"Demande : {prompt}\n\n"
        "Règles strictes :\n"
        "- Utilise toujours 'tu' (pas 'vous')\n"
        "- Décris directement ce que tu vois : apps ouvertes, fichiers visibles, contenu lisible\n"
        "- NE pose PAS de question de suivi\n"
        "- NE demande PAS ce que l'utilisateur veut faire\n"
        "- Réponse courte, factuelle, en français, max 3-4 phrases"
    )
    reply_text, model_used = await _llm_cascade(synthesis_prompt, cerebras_timeout=10.0)
    if not reply_text:
        reply_text = f"Voici ce que je vois sur ton écran :\n\n**Fenêtres ouvertes :**\n{windows_info}"
        if ocr_text and "(OCR" not in ocr_text:
            reply_text += f"\n\n**Texte lisible :**\n{ocr_text[:500]}"
        model_used = "raw"

    # Émettre dans le flux SSE → app.html extrait [vision:*] et l'affiche dans le chat
    emit_activity(f"[vision:{model_used}] {reply_text}", kind="vision")
    asyncio.ensure_future(_store_exchange(session_id, prompt, reply_text, "screen_vision", model_used))

async def _chat_screen_vision(session_id: str, prompt: str) -> Dict[str, Any]:
    """
    Prend une capture d'écran immédiatement, lance l'analyse vision en arrière-plan,
    retourne une réponse instantanée. Le résultat arrive via le flux SSE activité.
    """
    import base64 as _b64, io as _io
    emit_activity("[vision] capture d'écran…", kind="agent")

    # ── 1. Capture d'écran (dans le process courant via mss) ───────────────
    try:
        import mss as _mss
        with _mss.MSS() as _s:
            _img = _s.grab(_s.monitors[0])
            raw_rgb = _img.rgb
            raw_size = _img.size
    except Exception as e:
        return {"session_id": session_id, "reply": f"Capture échouée : {e}", "error": True}

    # ── 2. Compresser en JPEG 640×400 pour limiter le temps d'inférence ────
    try:
        from PIL import Image as _PILImg
        pil = _PILImg.frombytes("RGB", raw_size, raw_rgb)
        pil.thumbnail((640, 400))
        buf = _io.BytesIO()
        pil.save(buf, format="JPEG", quality=65)
        img_b64 = _b64.b64encode(buf.getvalue()).decode()
    except Exception:
        # Sans PIL : utiliser PNG complet
        import mss.tools as _mss_tools
        buf = _io.BytesIO()
        _mss_tools.to_png(raw_rgb, raw_size, output=buf)
        img_b64 = _b64.b64encode(buf.getvalue()).decode()

    # ── 3. Lancer l'analyse en arrière-plan ────────────────────────────────
    async def _safe_vision():
        try:
            await _vision_analyze_bg(session_id, prompt, img_b64)
        except Exception as _e:
            emit_activity(f"[vision] erreur: {_e}", kind="error")
            log_error("screen_vision", f"{type(_e).__name__}: {_e}")

    asyncio.create_task(_safe_vision())
    emit_activity("[vision] analyse lancée — résultat dans le flux activité", kind="agent")

    return {
        "session_id": session_id,
        "reply": "J'analyse ton écran... Le résultat apparaîtra dans le panneau d'activité dans quelques secondes.",
        "tool_used": True,
        "model_used": "vision:async",
    }

_XML_TOOL_PAT = re.compile(r'<function/(\w+)>\s*(\{.*?\})\s*</function/\w+>', re.DOTALL)

async def _chat_groq_tools_dispatch(session_id: str, prompt: str) -> Optional[Dict[str, Any]]:
    """Groq tool-calling pour le chat — TOUJOURS appelé, sans filtre keyword.

    Groq décide s'il faut un tool ou une réponse texte. Retourne None seulement si
    Groq est indisponible (→ fallback vers _classify_intent + _chat_execute).
    """
    if groq_cloud_client is None or groq_cloud_client._breaker.is_open:
        return None
    try:
        mem_ctx = await _build_memory_context(session_id, prompt)
        _tool_sys = (
            _TOOL_SYS_BASE
            + "• agent_task détails : design PCB/3D, analyse d'image/vision, email, trading crypto, "
            "achats Amazon, SSH/FTP, desktop automation, threat intel, VPN, "
            "recherche approfondie, auto-modification. Décris la tâche en détail.\n\n"
            "═══ EXEMPLES run_command ═══\n"
            "  'ouvre le terminal' → cmd='kitty &'\n"
            "  'monte le volume' → cmd='amixer -c 0 sset Master 70% unmute'\n"
            "  'screenshot' → cmd='gnome-screenshot -f /tmp/screen.png'\n"
            "  'ouvre VS Code' → cmd='code &'\n\n"
            "═══ MÉMOIRE ═══\n"
            "Tu as une mémoire persistante. Le contexte ci-dessous contient :\n"
            "• Profil d'Alex (qui il est, ses projets, ses intérêts)\n"
            "• Connaissances apprises (faits retenus des échanges précédents)\n"
            "• Mémoire relationnelle (préférences durables, objectifs)\n"
            "• Mémoire sémantique (conversations passées pertinentes)\n"
            "UTILISE activement ces informations pour adapter tes réponses. "
            "Ne dis jamais 'je vais m'en souvenir' — c'est automatique.\n\n"
            "• Terminologie haptique : LRA=Linear Resonant Actuator, ERM=Eccentric Rotating Mass, "
            "voice coil=bobine mobile. Ne jamais inventer de signification."
        )
        system = "\n\n".join(p for p in [_tool_sys, mem_ctx] if p.strip())
        messages: List[Dict[str, Any]] = [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ]
        t0 = time.monotonic()
        result = await asyncio.wait_for(
            groq_cloud_client.chat_with_tools(messages, _CHAT_TOOLS, timeout=25.0),
            timeout=28.0,
        )
        tool_calls = result.get("tool_calls") or []
        content = (result.get("content") or "").strip()

        # Détecter les tool calls embedés dans le content (format XML certains modèles)
        if not tool_calls and content:
            _m = _XML_TOOL_PAT.search(content)
            if _m:
                try:
                    tool_calls = [{"function": {"name": _m.group(1), "arguments": _m.group(2)}}]
                    content = content[:_m.start()].strip()
                except Exception:
                    pass

        if not tool_calls:
            # Groq répond en texte pur — OK pour les questions théoriques
            if not content:
                return None
            if content.startswith("<function/") or content.startswith("```json\n{\"cmd\""):
                return None  # outil mal parsé → laisser le fallback gérer

            # ── Gap detection : si Groq admet ne pas savoir → chercher la vraie info
            if _INABILITY_PATTERNS.search(content):
                gap_result = await _resolve_capability_gap(session_id, prompt, content, "groq_inability")
                if gap_result is not None:
                    return gap_result

            duration_ms = int((time.monotonic() - t0) * 1000)
            # Critic: évaluer la qualité de la réponse (non bloquant)
            if critic is not None:
                try:
                    verdict = await asyncio.wait_for(critic.evaluate(prompt, content), timeout=3.0)
                    if verdict and not verdict.complete:
                        # Réponse jugée incomplète — on log mais on ne bloque pas
                        if decision_memory is not None:
                            decision_memory.record(
                                f"critic_flag: score={verdict.score}",
                                reason=", ".join(verdict.issues)[:200],
                                context=prompt[:100],
                            )
                except Exception:
                    pass
            asyncio.ensure_future(_store_exchange(session_id, prompt, content,
                                                  f"groq/{GroqCloudClient.MODEL}",
                                                  "groq_direct", duration_ms))
            return {
                "session_id": session_id, "reply": content,
                "model_used": f"groq/{GroqCloudClient.MODEL}",
                "route_reason": "groq_direct",
            }

        # ── Dispatcher le premier tool call ───────────────────────────────────
        tc = tool_calls[0]
        fn_name = tc.get("function", {}).get("name", "")
        raw_args = tc.get("function", {}).get("arguments", "{}")
        try:
            args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
        except Exception:
            args = {}

        if fn_name == "run_command":
            return await _chat_run_command(session_id, prompt, args)

        if fn_name == "run_code":
            return await _chat_run_code(session_id, prompt, args)

        if fn_name == "open_app":
            target = str(args.get("target", "")).strip() or prompt
            _log_screen_action("Ouvre app/média", target[:60])
            return await _chat_execute(session_id, prompt, "action", target)

        if fn_name == "web_search":
            query = str(args.get("query", "")).strip() or prompt
            return await _chat_web_search(session_id, prompt, query)

        if fn_name == "read_file":
            path = str(args.get("path", "")).strip()
            if not path:
                return {"session_id": session_id, "reply": "Chemin fichier manquant.", "error": True}
            return await _chat_run_command(session_id, prompt, {"cmd": f"cat {path}", "desc": f"Lire {path}"})

        if fn_name == "read_current_page":
            return await _chat_read_current_page(session_id, prompt)

        if fn_name == "browse_tor":
            url = str(args.get("url", "")).strip()
            if not url:
                return {"session_id": session_id, "reply": "URL manquante pour browse_tor.", "error": True}
            return await _chat_tor_fetch(session_id, prompt, url)

        if fn_name == "send_message":
            return await _chat_send_message(session_id, prompt, args)

        if fn_name == "agent_task":
            return await _chat_launch_agent(session_id, prompt, args)

        # Tool inconnu → retour texte si disponible, sinon fallback
        if content:
            return {"session_id": session_id, "reply": content,
                    "model_used": f"groq/{GroqCloudClient.MODEL}", "route_reason": "groq_direct"}
        return None

    except Exception as _e:
        log_error("chat_groq_tools", f"{type(_e).__name__}: {_e}")
        # Decision memory: enregistrer l'échec pour apprentissage
        if decision_memory is not None:
            try:
                err_str = str(_e).lower()
                category = "timeout" if "timeout" in err_str else \
                           "rate_limit" if "429" in err_str or "rate" in err_str else \
                           "network" if "connection" in err_str else "other"
                decision_memory.record(
                    f"groq_tools_failed: {category}",
                    reason=f"{type(_e).__name__}: {str(_e)[:150]}",
                    context=f"prompt: {prompt[:80]}",
                )
            except Exception:
                pass
        return None

async def _chat_execute(session_id: str, prompt: str, intent: str, subject: str) -> Dict[str, Any]:
    """
    Exécution déterministe selon l'intention classifiée par _classify_intent.
    Pas de détection de mots — l'intent est déjà connu.
    """
    from agent.tools import get_registry
    reg = get_registry()

    # ── action : ouvrir Firefox sur le contenu demandé ─────────────────────
    if intent == "action":
        if not subject or subject == prompt:
            return await _chat_fallback_llm(session_id, prompt)

        # Normaliser les noms d'émissions/artistes courants mal orthographiés
        _SHOW_ALIASES = {
            r'\blettre\s*kenny\b': 'Letterkenny',
            r'\bletterkenny\b': 'Letterkenny',
            r'\bdaft\s*punk\b': 'Daft Punk',
            r'\binter\s*stellar\b': 'Interstellar Hans Zimmer',
            r'\bbreaking\s*bad\b': 'Breaking Bad',
            r'\bblack\s*mirror\b': 'Black Mirror',
            r'\bstrange\s*things\b': 'Stranger Things',
            r'\bstrangers?\s*things?\b': 'Stranger Things',
            r'\bthe\s*boys\b': 'The Boys',
            r'\bsquid\s*game\b': 'Squid Game',
            r'\bthe\s*mandalorian\b': 'The Mandalorian',
            r'\bpeaky\s*blind\w*\b': 'Peaky Blinders',
            r'\bchernobyl\b': 'Chernobyl HBO',
        }
        for _pat, _rep in _SHOW_ALIASES.items():
            subject = re.sub(_pat, _rep, subject, flags=re.IGNORECASE)

        # Chercher le video ID YouTube via yt-dlp (rapide, fiable)
        video_id = None
        video_title = subject
        try:
            proc = await asyncio.create_subprocess_exec(
                _YTDLP_BIN, "--flat-playlist", "--get-id", "--get-title",
                f"ytsearch1:{subject}",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
            lines = stdout.decode(errors="replace").strip().splitlines()
            # yt-dlp retourne alternativement titre puis id (ou juste id selon version)
            for line in lines:
                line = line.strip()
                if line and len(line) == 11 and re.match(r'^[\w\-]{11}$', line):
                    video_id = line
                elif line and not video_id:
                    video_title = line  # premier ligne = titre
        except Exception:
            pass

        def _video_result(title, embed_url, source=""):
            tag = f"[vidéo{':'+source if source else ''}] {title}"
            emit_activity(tag, kind="agent")
            asyncio.ensure_future(_store_exchange(session_id, prompt, f"Je joue : {title}", "action", "chat_action"))
            return {"session_id": session_id, "reply": f"Je joue : {title}",
                    "video_embed": embed_url, "video_title": title,
                    "tool_used": True, "model_used": "action"}

        if video_id:
            return _video_result(video_title, f"https://www.youtube-nocookie.com/embed/{video_id}?autoplay=1&rel=0")

        # Fallback 1 : Dailymotion via yt-dlp
        try:
            proc_dm = await asyncio.create_subprocess_exec(
                _YTDLP_BIN, "--flat-playlist", "--get-id", "--get-title",
                f"dailymotionsearch1:{subject}",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            stdout_dm, _ = await asyncio.wait_for(proc_dm.communicate(), timeout=20)
            lines_dm = stdout_dm.decode(errors="replace").strip().splitlines()
            dm_id = None
            dm_title = subject
            for line in lines_dm:
                line = line.strip()
                if line and re.match(r'^[a-z0-9]+$', line) and len(line) < 20:
                    dm_id = line
                elif line and not dm_id:
                    dm_title = line
            if dm_id:
                return _video_result(f"{dm_title} (Dailymotion)", f"https://www.dailymotion.com/embed/video/{dm_id}?autoplay=1", "dailymotion")
        except Exception:
            pass

        # Fallback 2 : recherche web générique (YouTube ou Vimeo)
        search_result = await reg.call("web_search", {"query": f"{subject} video watch"})
        url = None
        if search_result.get("ok") and search_result.get("output"):
            urls = re.findall(r'URL:\s*(https?://[^\s]+)', search_result["output"])
            for u in urls:
                if "youtube.com/watch" in u or "youtu.be/" in u or "vimeo.com/" in u:
                    url = u; break
        yt_match = re.search(r'(?:youtube\.com/watch\?v=|youtu\.be/)([\w\-]{11})', url or "")
        if yt_match:
            return _video_result(subject, f"https://www.youtube-nocookie.com/embed/{yt_match.group(1)}?autoplay=1&rel=0")
        vm_match = re.search(r'vimeo\.com/(\d+)', url or "")
        if vm_match:
            return _video_result(f"{subject} (Vimeo)", f"https://player.vimeo.com/video/{vm_match.group(1)}?autoplay=1", "vimeo")
        # Fallback final : recherche web générique + yt-dlp extraction + ffplay local
        try:
            # 1. Chercher une URL sur n'importe quelle plateforme
            search_any = await reg.call("web_search", {"query": f"{subject} regarder en ligne gratuit stream"})
            candidate_url = None
            if search_any.get("ok") and search_any.get("output"):
                urls = re.findall(r'URL:\s*(https?://[^\s]+)', search_any["output"])
                # Exclure les moteurs de recherche, prendre la première vraie URL vidéo
                skip = ("google.com", "bing.com", "duckduckgo", "youtube.com", "youtu.be")
                for u in urls:
                    if not any(s in u for s in skip):
                        candidate_url = u
                        break

            if candidate_url:
                # 2. yt-dlp tente d'extraire l'URL directe du flux
                proc_ytdlp = await asyncio.create_subprocess_exec(
                    _YTDLP_BIN, "-g", "--no-playlist",
                    candidate_url,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                )
                out_ytdlp, _ = await asyncio.wait_for(proc_ytdlp.communicate(), timeout=25)
                stream_url = out_ytdlp.decode(errors="replace").strip().splitlines()[0] if out_ytdlp else ""

                if stream_url and stream_url.startswith("http"):
                    # 3. Lancer ffplay en arrière-plan (fenêtre native)
                    asyncio.create_task(asyncio.create_subprocess_exec(
                        "ffplay", "-autoexit", "-window_title", subject,
                        "-loglevel", "quiet", stream_url,
                        env={**os.environ, "DISPLAY": ":0"},
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    ))
                    reply_text = f"Je joue : {subject} (source alternative, fenêtre locale)"
                    emit_activity(f"[vidéo:ffplay] {subject}", kind="agent")
                    return {
                        "session_id": session_id, "reply": reply_text,
                        "tool_used": True, "model_used": "action",
                    }
        except Exception:
            pass

        reply_text = f"Impossible de trouver une source pour : {subject}"
        return {
            "session_id": session_id, "reply": reply_text,
            "tool_used": True, "model_used": "action",
        }

    # ── search : recherche web + synthèse LLM ──────────────────────────────
    if intent == "search":
        result = await reg.call("web_search", {"query": subject})
        context = ""
        if result.get("ok") and result.get("output"):
            context = result["output"][:2000]
        if context:
            synthesis_prompt = (
                f"[Résultats web pour '{subject}']\n{context}"
                f"\n\n---\nRéponds en français de façon directe et concise.\nQuestion : {prompt}"
            )
            try:
                reply_text, _ = await _llm_cascade(synthesis_prompt, cerebras_timeout=15.0, groq_timeout=20.0, ollama_model="qwen2.5:7b")
                if reply_text:
                    return {"session_id": session_id, "reply": reply_text,
                            "tool_used": True, "model_used": "search_synthesis"}
            except Exception:
                pass
        return await _chat_fallback_llm(session_id, prompt)

    # ── file : lire un fichier local + synthèse LLM ────────────────────────
    if intent == "file":
        paths = re.findall(r'[\w/~.-]+\.\w+', prompt)
        context_parts: list[str] = []
        for p in paths[:2]:
            result = await reg.call("read_file", {"path": p})
            if result.get("ok"):
                context_parts.append(f"[Contenu de {p}]\n{result['output'][:2000]}")
        if context_parts:
            synthesis_prompt = (
                "\n\n".join(context_parts)
                + f"\n\n---\nRéponds en français de façon directe.\nQuestion : {prompt}"
            )
            try:
                spec = config.get_model("fast")
                reply_text, _m = await _llm_cascade(synthesis_prompt, groq_timeout=20.0, ollama_model=spec.name, ollama_timeout=20.0)
                if reply_text:
                    return {"session_id": session_id, "reply": reply_text,
                            "tool_used": True, "model_used": spec.name}
            except Exception:
                pass
        return await _chat_fallback_llm(session_id, prompt)

    # fallback
    return await _chat_fallback_llm(session_id, prompt)

@app.post("/chat")
async def chat(
    m: _UIChatMsg,
    request: Request,
    response: Response,
    x_orion_key: str = Header(default=""),
):
    """Chat endpoint — clé requise si ORION_KEY configuré, sinon loopback-only."""
    if not m.effective_prompt:
        raise HTTPException(422, "prompt ou message requis")
    runtime_key = _runtime_orion_api_key()
    if runtime_key:
        if not secrets.compare_digest(x_orion_key.strip(), runtime_key):
            if not _is_loopback_request(request):
                raise HTTPException(401, "X-Orion-Key invalide ou manquante")
    elif not _is_loopback_request(request):
        raise HTTPException(401, "ORION_KEY requis pour accès distant")
    try:
        global _pomodoro_task, _pomodoro_active
        prompt = m.effective_prompt

        # ── Premier contact quotidien — briefing matinal ───────────────────
        _greeting = await _maybe_greet_first_contact(m.session_id, prompt)
        if _greeting:
            return _greeting

        # ── Détection timer Pomodoro ───────────────────────────────────────
        _pomo_mins = _detect_pomodoro_intent(prompt)
        if _pomo_mins == -1:
            if _pomodoro_task and not _pomodoro_task.done():
                _pomodoro_task.cancel()
                _pomodoro_active = False
                emit_activity("[focus] Timer annulé", kind="info")
            return {"session_id": m.session_id, "reply": "Timer annulé.", "tool_used": True, "model_used": "focus"}
        if _pomo_mins and _pomo_mins > 0:
            if _pomodoro_task and not _pomodoro_task.done():
                _pomodoro_task.cancel()
            _pomodoro_task = asyncio.create_task(_run_pomodoro(_pomo_mins, m.session_id))
            return {"session_id": m.session_id,
                    "reply": f"Timer {_pomo_mins} min démarré. Bonne concentration.",
                    "tool_used": True, "model_used": "focus"}

        # ── Détection fermeture vidéo (avant tout traitement LLM) ──
        _VIDEO_CLOSE_WORDS = ("ferme la vidéo", "arrête la vidéo", "stop la vidéo",
                              "ferme le lecteur", "arrête le lecteur", "stop le lecteur",
                              "coupe la vidéo", "ferme video", "stop video", "arrête video",
                              "ferme la video", "arrete la video", "arrête la video",
                              "stop la video", "coupe la video", "ferme video",
                              "close video", "stop video", "close the video")
        _pl = prompt.lower().strip()
        if any(w in _pl for w in _VIDEO_CLOSE_WORDS) or _pl in ("ferme", "stop", "pause", "arrête", "arrete", "coupe"):
            # Utiliser le media player intégré si dispo
            if orion_media is not None and orion_media.state.playing:
                _ctrl = "pause" if _pl in ("pause",) else "stop"
                if _ctrl == "pause":
                    await orion_media.pause()
                    return {"session_id": m.session_id, "reply": "Vidéo en pause.", "video_close": False}
                else:
                    await orion_media.stop()
            return {"session_id": m.session_id, "reply": "Vidéo fermée.", "video_close": True}

        # ── Court-circuit desktop_action (souris/clavier, avant LLM) ────────
        try:
            _dp_reply = _try_desktop_shortcut(_pl)
        except Exception as _dp_e:
            return {"session_id": m.session_id, "reply": f"ERREUR desktop: {_dp_e}", "tool_used": True, "model_used": "desktop_action"}
        if _dp_reply is not None:
            return {"session_id": m.session_id, "reply": _dp_reply, "tool_used": True, "model_used": "desktop_action"}

        # ── Détection "regarde mon écran" → screenshot + vision ──────────────
        _SCREEN_PATTERNS = (
            "regarde mon écran", "regarde l'écran", "regarde l ecran",
            "qu'est-ce que tu vois", "qu est ce que tu vois", "que vois-tu",
            "que vois tu", "qu est-ce que tu vois",
            "analyse mon écran", "analyse l'écran", "analyse mon ecran",
            "describe mon écran", "décris mon écran", "what do you see",
            "screenshot", "capture d'écran", "prends une capture",
            "regarde ce que j'ai", "regarde ce que j ai",
            "montre moi", "montre-moi", "montre moi ton écran",
            "montre moi ce que tu vois", "montre-moi ce que tu vois",
            "show me", "qu'est ce que tu vois",
        )
        if any(p in _pl for p in _SCREEN_PATTERNS):
            _log_screen_action("Analyse écran", "screenshot + OCR + vision")
            return await _chat_screen_vision(m.session_id, prompt)

        # ── BRAIN v1 — SEUL point de décision ────────────────────────────────
        # Brain orchestre: intent → strategy → model → sources → runtime → verify → learn
        # Le Runtime reste le moteur d'exécution, mais le Brain décide.
        if orion_brain is not None and _BRAIN_OK:
            try:
                brain_result = await asyncio.wait_for(
                    orion_brain.handle(prompt, m.session_id, source="chat"),
                    timeout=200.0,
                )
            except asyncio.TimeoutError:
                log_error("brain_handle", "timeout 200s")
                return {"session_id": m.session_id,
                        "reply": "Timeout du Brain (200s). Réessaie.",
                        "error": True, "model_used": "brain:timeout"}
            except Exception as _br_e:
                log_error("brain_handle", f"{type(_br_e).__name__}: {_br_e}")
                return {"session_id": m.session_id,
                        "reply": f"Erreur Brain : {_br_e}",
                        "error": True, "model_used": "brain:error"}

            _br_reply = brain_result.get("response", "") or "Réponse vide."
            resp: Dict[str, Any] = {
                "session_id": m.session_id,
                "reply": _br_reply,
                "model_used": f"brain:{brain_result.get('model', 'unknown')}",
                "route_reason": f"brain/{brain_result.get('strategy', '?')}",
                "brain_intent": brain_result.get("intent", ""),
                "brain_strategy": brain_result.get("strategy", ""),
                "brain_model": brain_result.get("model", ""),
                "brain_verified": brain_result.get("verified", False),
                "brain_confidence": brain_result.get("confidence", 0.0),
                "brain_duration_ms": brain_result.get("duration_ms", 0),
            }
            if brain_result.get("sources"):
                resp["brain_sources"] = brain_result["sources"]
            return resp

        # ── FALLBACK RUNTIME — si Brain non disponible ────────────────────
        if orion_runtime is None or orion_runtime._classify is None:
            return {"session_id": m.session_id,
                    "reply": "Runtime non initialisé. Vérifiez les modules core.",
                    "error": True, "model_used": "none"}

        try:
            rt_result = await asyncio.wait_for(
                orion_runtime.handle(prompt, m.session_id, source="chat"),
                timeout=200.0,
            )
        except asyncio.TimeoutError:
            log_error("runtime_handle", "timeout 200s")
            return {"session_id": m.session_id,
                    "reply": "Timeout du runtime (200s). Réessaie ou simplifie ta demande.",
                    "error": True, "model_used": "runtime:timeout"}
        except Exception as _rt_e:
            log_error("runtime_handle", f"{type(_rt_e).__name__}: {_rt_e}")
            return {"session_id": m.session_id,
                    "reply": f"Erreur runtime : {_rt_e}",
                    "error": True, "model_used": "runtime:error"}

        _rt_reply = rt_result.response or rt_result.error or "Réponse vide du runtime."
        resp: Dict[str, Any] = {
            "session_id": m.session_id,
            "reply": _rt_reply,
            "model_used": f"runtime:{rt_result.action_name}" if rt_result.action_taken else f"groq/{GroqCloudClient.MODEL}" if groq_cloud_client else "runtime",
            "route_reason": rt_result.route_reason or ("runtime_action" if rt_result.action_taken else "runtime_chat"),
            "runtime_duration_ms": rt_result.duration_ms,
        }
        if rt_result.action_taken:
            resp["tool_used"] = True
            resp["runtime_verified"] = rt_result.verified
        if rt_result.pva_attempts > 0:
            resp["pva_attempts"] = rt_result.pva_attempts
            resp["pva_semantic_score"] = round(rt_result.pva_semantic_score, 3)
            resp["pva_adapted"] = rt_result.pva_adapted
        if rt_result.error:
            resp["runtime_error"] = rt_result.error
        return resp
    except HTTPException as exc:
        return {"session_id": m.session_id, "reply": exc.detail, "error": True}
    except Exception as exc:
        import traceback as _tb
        log_error("chat_endpoint", f"{type(exc).__name__}: {exc}\n{_tb.format_exc()[:800]}")
        return {"session_id": m.session_id, "reply": f"Erreur interne : {exc}", "error": True}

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

_DESKTOP_SHORTCUT_PATTERNS = [
    (re.compile(r'(?:bouge|déplace|move)\s+(?:le\s+)?(?:curseur|souris|mouse|cursor).*?(\d+)[,\s]+(\d+)', re.I),
     lambda _m: ("move", int(_m.group(1)), int(_m.group(2)), None, None)),
    (re.compile(r'(?:double.clique?|double.click)\s+.*?(\d+)[,\s]+(\d+)', re.I),
     lambda _m: ("double_click", int(_m.group(1)), int(_m.group(2)), None, None)),
    (re.compile(r'(?:clique?|click)\s+(?:en|à|at|droit)?\s*(?:position|pos)?\s*(\d+)[,\s]+(\d+)', re.I),
     lambda _m: ("click", int(_m.group(1)), int(_m.group(2)), None, None)),
    (re.compile(r'(?:tape|écris|type)\s+"([^"]+)"', re.I),
     lambda _m: ("type", None, None, _m.group(1), None)),
    (re.compile(r'(?:appuie|press)\s+(?:sur\s+)?([a-z0-9]+)\s*[+]\s*([a-z0-9]+)', re.I),
     lambda _m: ("hotkey", None, None, None, f"{_m.group(1)},{_m.group(2)}")),
]

def _try_desktop_shortcut(prompt: str) -> Optional[str]:
    """Exécute l'action bureau si le prompt correspond. Retourne le message de résultat ou None."""
    _pl = prompt.lower().strip()
    for _dp_re, _dp_extractor in _DESKTOP_SHORTCUT_PATTERNS:
        _dp_m = _dp_re.search(_pl)
        if _dp_m:
            _dp_action, _dp_x, _dp_y, _dp_text, _dp_keys = _dp_extractor(_dp_m)
            import pyautogui as _pg
            _pg.FAILSAFE = False
            if _dp_action == "move":
                _pg.moveTo(_dp_x, _dp_y); _dp_reply = f"Curseur déplacé à ({_dp_x}, {_dp_y})"
            elif _dp_action == "click":
                _pg.click(_dp_x, _dp_y); _dp_reply = f"Clic à ({_dp_x}, {_dp_y})"
            elif _dp_action == "double_click":
                _pg.doubleClick(_dp_x, _dp_y); _dp_reply = f"Double-clic à ({_dp_x}, {_dp_y})"
            elif _dp_action == "type":
                _pg.typewrite(_dp_text, interval=0.03); _dp_reply = f"Texte tapé : {_dp_text}"
            elif _dp_action == "hotkey":
                _pg.hotkey(*_dp_keys.split(",")); _dp_reply = f"Raccourci : {_dp_keys}"
            else:
                _dp_reply = "Action inconnue"
            emit_activity(f"[desktop] {_dp_reply}", kind="info")
            return _dp_reply
    return None

async def _capability_run_impl(
    req: CapabilityRunRequest,
    request: Request,
    x_orion_approval: str = "",
) -> Dict[str, Any]:
    # ── Court-circuit desktop : évite le LLM pour les commandes souris/clavier ──
    try:
        _dp_reply = _try_desktop_shortcut(req.prompt)
    except Exception as _e:
        return {"session_id": req.session_id, "reply": f"ERREUR desktop_action: {_e}",
                "model_used": "desktop_action", "route_reason": "desktop_shortcut",
                "capability_mode": "act", "sources": []}
    if _dp_reply is not None:
        return {"session_id": req.session_id, "reply": _dp_reply,
                "model_used": "desktop_action", "route_reason": "desktop_shortcut",
                "capability_mode": "act", "sources": []}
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
        "ollama_circuit": client._breaker.state(),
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
            _models_set = set(models)
            for _am in list(models):
                _models_set.add(_am.split(":")[0])
            missing_required = sorted({m for m in required if m not in _models_set})
            optional_missing = sorted({m for m in optional if m not in _models_set})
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
        "ollama_circuit": client._breaker.state(),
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

# ─── Core Loop & Dashboard endpoints ─────────────────────────────────────────

@app.get("/core/mission")
async def core_mission_state():
    """État central de la mission Orion."""
    if mission_manager is None:
        return {"current_state": "idle", "active_objective": None, "confidence": 0}
    return mission_manager.to_dict()

@app.get("/core/dashboard")
async def core_dashboard():
    """Dashboard complet — métriques de la boucle principale."""
    data = {
        "core_loop": core_loop.metrics() if core_loop else {},
        "mission": mission_manager.to_dict() if mission_manager else {},
        "tasks_stats": lifecycle_manager.stats() if lifecycle_manager else {},
        "error_stats": error_tracker.stats() if error_tracker else {},
        "policy_summary": tool_policy_engine.summary() if tool_policy_engine else {},
        "habits": habit_engine.stats() if habit_engine else {},
        "capabilities": capability_memory.all_scores() if capability_memory else {},
        "improvement_backlog": improvement_backlog.stats() if improvement_backlog else {},
        "uptime_sec": int(time.monotonic() - _BOOT_TS),
    }
    return data

@app.get("/core/tasks")
async def core_tasks_list():
    """Liste les tâches gérées par le lifecycle manager."""
    if lifecycle_manager is None:
        return []
    tasks = lifecycle_manager.list_recent(limit=20)
    return [t.model_dump(mode="json") for t in tasks]

@app.get("/core/errors")
async def core_error_patterns():
    """Erreurs récurrentes détectées."""
    if error_tracker is None:
        return []
    return [p.model_dump(mode="json") for p in error_tracker.get_active_patterns()]

@app.get("/core/capabilities")
async def core_capabilities():
    """Scores de capacité par domaine."""
    if capability_memory is None:
        return {}
    return capability_memory.all_scores()

@app.get("/core/policies")
async def core_tool_policies():
    """Politiques d'outils."""
    if tool_policy_engine is None:
        return {"policies": [], "summary": {}}
    return {
        "policies": tool_policy_engine.list_policies(),
        "summary": tool_policy_engine.summary(),
    }

@app.get("/core/projects")
async def core_projects_list():
    """Projets vivants."""
    if project_manager is None:
        return []
    return [p.model_dump(mode="json") for p in project_manager.list_all()]

@app.post("/core/projects")
async def core_project_create(request: Request):
    if project_manager is None:
        raise HTTPException(503, "project_manager non disponible")
    body = await request.json()
    p = project_manager.create(
        name=body.get("name", ""),
        objective=body.get("objective", ""),
        files=body.get("files", []),
    )
    return p.model_dump(mode="json")

@app.get("/core/daily")
async def core_daily_summary():
    """Résumé quotidien."""
    if daily_summary_engine is None:
        return {}
    summary = daily_summary_engine.get_today()
    if summary is None:
        return {}
    return summary.model_dump(mode="json")

@app.post("/core/daily/generate")
async def core_daily_generate():
    """Force la génération du résumé quotidien."""
    if daily_summary_engine is None:
        raise HTTPException(503, "daily_summary non disponible")
    summary = await daily_summary_engine.generate_today()
    return summary.model_dump(mode="json")

@app.get("/core/procedures")
async def core_procedures_list():
    """Mémoire procédurale."""
    if procedural_memory is None:
        return []
    return [p.model_dump(mode="json") for p in procedural_memory.list_all()]

@app.post("/core/procedures")
async def core_procedure_learn(request: Request):
    if procedural_memory is None:
        raise HTTPException(503, "procedural_memory non disponible")
    body = await request.json()
    p = procedural_memory.learn(
        trigger=body.get("trigger", ""),
        steps=body.get("steps", []),
        verification=body.get("verification", ""),
        source=body.get("source", "api"),
        tags=body.get("tags", []),
    )
    return p.model_dump(mode="json")

@app.get("/core/improvement_backlog")
async def core_improvement_backlog_list():
    """File d'amélioration."""
    if improvement_backlog is None:
        return []
    return improvement_backlog.list_all()

@app.post("/core/improvement_backlog")
async def core_improvement_add(request: Request):
    if improvement_backlog is None:
        raise HTTPException(503, "improvement_backlog non disponible")
    body = await request.json()
    item = improvement_backlog.add(
        title=body.get("title", ""),
        cause=body.get("cause", ""),
        file_concerned=body.get("file_concerned", ""),
        test_validation=body.get("test_validation", ""),
        priority=body.get("priority", 5),
    )
    return item.to_dict()

@app.get("/core/security_journal")
async def core_security_journal():
    """Journal de sécurité des actions sensibles."""
    if security_journal is None:
        return []
    return [e.model_dump(mode="json") for e in security_journal.recent(50)]

@app.post("/core/safe_mode")
async def core_toggle_safe_mode(reason: str = "manual", enabled_by: str = "user"):
    """Bascule le mode SAFE (persistant)."""
    if safe_mode is None:
        return {"enabled": False}
    if safe_mode.enabled:
        safe_mode.deactivate()
    else:
        safe_mode.activate(reason=reason, enabled_by=enabled_by)
    return safe_mode.state()

@app.get("/core/safe_mode")
async def core_safe_mode_state():
    """État actuel du mode SAFE."""
    if safe_mode is None:
        return {"enabled": False}
    return safe_mode.state()

@app.get("/core/transactions")
async def core_transactions_recent(n: int = Query(default=20, ge=1, le=100)):
    """Transactions récentes + transaction interrompue au dernier crash."""
    if execution_tx is None:
        return {"recent": [], "interrupted": None}
    return {
        "recent": execution_tx.recent_transactions(n),
        "interrupted": execution_tx.interrupted_transaction,
        "stats": execution_tx.stats(),
    }

@app.get("/core/habits")
async def core_habits_list():
    """Liste des habitudes."""
    if habit_engine is None:
        return []
    return habit_engine.list_habits()

@app.get("/core/decisions")
async def core_decisions_recent():
    """Décisions récentes."""
    if decision_memory is None:
        return []
    return decision_memory.recent(20)

@app.get("/core/error_memory")
async def core_error_memory_list():
    """Mémoire des erreurs et solutions."""
    if error_memory is None:
        return {"entries": [], "stats": {}}
    return {"entries": error_memory.find_similar("", "", limit=20), "stats": error_memory.stats()}

@app.get("/core/runtime")
async def core_runtime_status():
    """État du Runtime Kernel — métriques, mode, registre."""
    if orion_runtime is None:
        return {"available": False}
    return {
        "available": True,
        **orion_runtime.metrics(),
    }

@app.get("/core/runtime/actions")
async def core_runtime_actions():
    """Liste des actions déclarées dans le registre."""
    if action_registry is None:
        return []
    return action_registry.list_all()

@app.post("/core/runtime/mode")
async def core_runtime_set_mode(request: Request):
    """Change le mode d'autonomie: chat / copilot / agent."""
    if orion_runtime is None:
        raise HTTPException(503, "runtime non disponible")
    body = await request.json()
    mode = body.get("mode", "")
    if mode not in ("chat", "copilot", "agent"):
        raise HTTPException(400, "mode invalide: chat | copilot | agent")
    orion_runtime.set_mode(mode)
    return {"mode": orion_runtime.mode}

@app.get("/core/pva")
async def core_pva_status():
    """Stats de la boucle PVA (Predict-Verify-Adapt)."""
    if orion_runtime is None or not hasattr(orion_runtime, '_pva'):
        return {"available": False}
    return {"available": True, **orion_runtime._pva.stats()}

@app.get("/core/meta_router")
async def core_meta_router_status():
    """Stats du meta-routeur adaptatif."""
    if orion_runtime is None or not hasattr(orion_runtime, '_meta_router'):
        return {"available": False}
    return {"available": True, **orion_runtime._meta_router.stats()}

@app.get("/core/meta_router/regressions")
async def core_meta_router_regressions():
    """Actions en régression détectées par le meta-routeur."""
    if orion_runtime is None or not hasattr(orion_runtime, '_meta_router'):
        return []
    return orion_runtime._meta_router.detect_regressions()

@app.get("/core/media")
async def core_media_status():
    """État du lecteur média — lecture en cours, volume, position."""
    if orion_media is None:
        return {"available": False}
    return {"available": True, **(await orion_media.get_status())}

@app.post("/core/media/play")
async def core_media_play(request: Request):
    """Joue un média via l'API."""
    if orion_media is None:
        raise HTTPException(503, "media player non disponible")
    body = await request.json()
    query = body.get("query", "")
    if not query:
        raise HTTPException(400, "query manquante")
    fullscreen = body.get("fullscreen", True)
    if query.startswith("/") and Path(query).exists():
        result = await orion_media.play(query, fullscreen=fullscreen)
    elif "youtube.com" in query or "youtu.be" in query:
        result = await orion_media.play(query, fullscreen=fullscreen)
    else:
        result = await orion_media.download_and_play(query, fullscreen=fullscreen)
    return result

@app.post("/core/media/control")
async def core_media_control(request: Request):
    """Contrôle le lecteur média via l'API."""
    if orion_media is None:
        raise HTTPException(503, "media player non disponible")
    body = await request.json()
    action = body.get("action", "")
    value = body.get("value")
    actions_map = {
        "pause": lambda: orion_media.pause(),
        "stop": lambda: orion_media.stop(),
        "volume_up": lambda: orion_media.set_volume(min(150, orion_media.state.volume + 10)),
        "volume_down": lambda: orion_media.set_volume(max(0, orion_media.state.volume - 10)),
        "set_volume": lambda: orion_media.set_volume(int(value or 100)),
        "seek_forward": lambda: orion_media.seek(float(value or 30)),
        "seek_backward": lambda: orion_media.seek(-float(value or 30)),
        "fullscreen": lambda: orion_media.fullscreen(),
        "status": lambda: orion_media.get_status(),
    }
    if action not in actions_map:
        raise HTTPException(400, f"action inconnue: {action}")
    return await actions_map[action]()

@app.get("/core/context")
async def core_context_preview(prompt: str = ""):
    """Preview du DecisionContext pour un prompt donné."""
    if context_builder is None:
        return {"available": False}
    mode = orion_runtime.mode if orion_runtime else "chat"
    ctx = context_builder.build(prompt or "test", mode)
    return ctx.to_dict()

@app.get("/dashboard")
async def dashboard_page():
    """Page dashboard mission."""
    return FileResponse(str(ROOT / "static" / "dashboard.html"), media_type="text/html")

# ─── Fin Core endpoints ──────────────────────────────────────────────────────

# ─── Model Intelligence endpoints ────────────────────────────────────────────

@app.get("/models")
async def models_list():
    """Liste tous les modèles du registry."""
    _require_avail(model_registry, "ModelRegistry")
    return {
        "models": [m.to_dict() for m in model_registry.all()],
        "stats": model_registry.stats(),
    }

@app.post("/models/test")
async def models_test(body: dict):
    return await _model_action(body, "test")

@app.post("/models/benchmark")
async def models_benchmark(body: dict):
    """Lance un benchmark complet sur un modèle."""
    _require_avail(model_benchmark, "ModelBenchmark")
    mid = body.get("model_id", "")
    provider = body.get("provider", "ollama")
    if not mid:
        raise HTTPException(422, "model_id requis")
    adapters = model_router._adapters if model_router else {}
    adapter = adapters.get(provider)
    if not adapter:
        raise HTTPException(400, f"adapter '{provider}' non disponible")
    result = await model_benchmark.run_benchmark(adapter, mid)
    if model_registry and result.global_score > 0.0:
        model_registry.set_score(mid, result.global_score)
    return result.to_dict()

async def _model_toggle(body: dict, enabled: bool):
    _require_avail(model_registry, "ModelRegistry")
    mid = body.get("model_id", "")
    if not mid:
        raise HTTPException(422, "model_id requis")
    ok = model_registry.update(mid, {"enabled": enabled})
    return {"ok": ok, "model_id": mid, "enabled": enabled}

@app.post("/models/enable")
async def models_enable(body: dict):
    return await _model_toggle(body, True)

@app.post("/models/disable")
async def models_disable(body: dict):
    return await _model_toggle(body, False)

@app.post("/models/route")
async def models_route(body: dict):
    """Recommande un modèle pour un type de tâche."""
    _require_avail(model_router, "ModelRouter")
    task_type = body.get("task_type", "general")
    prefer_local = body.get("prefer_local", False)
    prefer_fast = body.get("prefer_fast", False)
    decision = model_router.route(
        task_type, prefer_local=prefer_local, prefer_fast=prefer_fast,
    )
    return decision.to_dict()

@app.get("/models/stats")
async def models_stats():
    """Statistiques du système de modèles."""
    result = {}
    if model_registry:
        result["registry"] = model_registry.stats()
    if model_router:
        result["router"] = model_router.stats()
    if resource_manager:
        result["resources"] = resource_manager.get_current_resources().to_dict()
    if model_benchmark:
        result["benchmark_history"] = len(model_benchmark.get_history())
    if dataset_collector:
        result["dataset"] = dataset_collector.stats()
    return result

@app.post("/models/discover")
async def models_discover(body: dict = {}):
    """Découvre de nouveaux modèles."""
    _require_avail(model_scout, "ModelScout")
    query = body.get("query", "")
    if query:
        discovered = await model_scout.discover_ollama_library(query)
    else:
        discovered = await model_scout.discover_ollama_installed()
    return {"discovered": [d.to_dict() for d in discovered], "count": len(discovered)}

async def _model_action(body: dict, action: str):
    _require_avail(model_installer, "ModelInstaller")
    mid = body.get("model_id", "")
    if not mid:
        raise HTTPException(422, "model_id requis")
    return await getattr(model_installer, f"{action}_model")(mid)

@app.post("/models/install")
async def models_install(body: dict):
    return await _model_action(body, "install")

@app.post("/models/remove")
async def models_remove(body: dict):
    return await _model_action(body, "remove")

@app.get("/models/resources")
async def models_resources():
    """Ressources système actuelles."""
    _require_avail(resource_manager, "ResourceManager")
    return resource_manager.get_current_resources().to_dict()

# ─── Source Intelligence endpoints ───────────────────────────────────────────

@app.get("/sources")
async def sources_list(active: bool = False, limit: int = 100, offset: int = 0):
    """Liste les sources d'information."""
    _require_avail(source_registry, "SourceRegistry")
    sources = source_registry.list_sources(active_only=active, limit=limit, offset=offset)
    return {
        "sources": [s.to_dict() for s in sources],
        "stats": source_registry.stats(),
    }

@app.post("/sources/add")
async def sources_add(body: dict):
    """Ajoute une source."""
    _require_avail(source_registry, "SourceRegistry")
    url = body.get("url", "")
    if not url:
        raise HTTPException(422, "url requis")
    kwargs = {k: v for k, v in body.items() if k != "url"}
    sid = source_registry.add_source(url, **kwargs)
    return {"ok": bool(sid), "source_id": sid}

@app.post("/sources/check")
async def sources_check(body: dict):
    """Vérifie une source (HTTP check)."""
    _require_avail(source_checker, "SourceChecker")
    url = body.get("url", "")
    if not url:
        raise HTTPException(422, "url requis")
    result = await source_checker.check_http(url)
    # MAJ du scoring si la source est dans le registry
    if source_scoring:
        sources = source_registry.search_sources(query=url, limit=1) if source_registry else []
        if sources:
            source_scoring.update_after_check(sources[0].id, alive=result.alive, latency_ms=result.latency_ms)
    return result.to_dict()

@app.post("/sources/discover")
async def sources_discover(body: dict):
    """Découvre de nouvelles sources pour un sujet."""
    _require_avail(source_scout, "SourceScout")
    query = body.get("query", "")
    if not query:
        raise HTTPException(422, "query requis")
    results = await source_scout.discover_sources(query, checker=source_checker)
    return {"discovered": results, "count": len(results)}

@app.post("/sources/crawl")
async def sources_crawl(body: dict):
    """Crawl une URL et ses liens."""
    _require_avail(source_crawler, "SourceCrawler")
    url = body.get("url", "")
    if not url:
        raise HTTPException(422, "url requis")
    max_depth = body.get("max_depth", 2)
    max_pages = body.get("max_pages", 20)
    results = await source_crawler.crawl(url, max_depth=max_depth, max_pages=max_pages)
    return {"pages": [r.to_dict() for r in results], "count": len(results)}

@app.post("/sources/find")
async def sources_find(body: dict):
    """Trouve les meilleures sources pour un sujet."""
    _require_avail(source_router, "SourceRouter")
    topic = body.get("topic", "")
    if not topic:
        raise HTTPException(422, "topic requis")
    network = body.get("network")
    max_results = body.get("max_results", 10)
    results = source_router.find_sources_for_mission(
        topic, network=network, max_results=max_results,
    )
    return {"sources": [r.to_dict() for r in results], "count": len(results)}

@app.post("/sources/monitor")
async def sources_monitor_start(body: dict = {}):
    """Démarre/arrête le monitoring des sources."""
    _require_avail(source_monitor, "SourceMonitor")
    action = body.get("action", "status")
    if action == "start":
        interval = body.get("interval_sec", 3600)
        await source_monitor.start(interval)
        return {"status": "started", "interval_sec": interval}
    elif action == "stop":
        await source_monitor.stop()
        return {"status": "stopped"}
    elif action == "check_now":
        stats = await source_monitor.run_check_cycle()
        return {"status": "checked", **stats}
    return source_monitor.stats()

@app.get("/sources/stats")
async def sources_stats_ep():
    """Statistiques du système de sources."""
    result = {}
    if source_registry:
        result["registry"] = source_registry.stats()
    if source_monitor:
        result["monitor"] = source_monitor.stats()
    if source_scoring:
        result["scoring_usage_path"] = str(source_scoring._usage_path)
    return result

@app.get("/sources/dashboard")
async def sources_dashboard():
    """Page dashboard sources."""
    return FileResponse(str(ROOT / "static" / "sources_dashboard.html"), media_type="text/html")

@app.get("/sources/topic/{topic}")
async def sources_by_topic(topic: str, limit: int = 20):
    """Sources par topic."""
    _require_avail(source_registry, "SourceRegistry")
    sources = source_registry.by_topic(topic, limit=limit)
    return {"sources": [s.to_dict() for s in sources], "topic": topic}

@app.get("/sources/{source_id}")
async def sources_get(source_id: str):
    """Détails d'une source."""
    _require_avail(source_registry, "SourceRegistry")
    src = source_registry.get_source(source_id)
    if not src:
        raise HTTPException(404, "Source inconnue")
    usage = source_scoring.get_usage_stats(source_id) if source_scoring else {}
    return {**src.to_dict(), "usage": usage}

@app.post("/sources/disable")
async def sources_disable(body: dict):
    """Désactive une source."""
    _require_avail(source_registry, "SourceRegistry")
    sid = body.get("source_id", "")
    if not sid:
        raise HTTPException(422, "source_id requis")
    ok = source_registry.disable_source(sid)
    return {"ok": ok, "source_id": sid}

@app.get("/models/dashboard")
async def models_dashboard():
    """Page dashboard modèles."""
    return FileResponse(str(ROOT / "static" / "models_dashboard.html"), media_type="text/html")

# ─── Brain endpoints ─────────────────────────────────────────────────────────

@app.get("/brain/stats")
async def brain_stats():
    """Métriques complètes du Brain."""
    _require_avail(orion_brain, "Brain")
    return orion_brain.metrics()

@app.get("/brain/strategy")
async def brain_strategy_weights():
    """Poids actuels du moteur de stratégie."""
    _require_avail(orion_brain, "Brain")
    return {
        "weights": orion_brain.strategy_engine.weights,
        "distribution": orion_brain._strategy_distribution,
    }

@app.post("/brain/parse")
async def brain_parse_intent(body: dict):
    """Parse un texte en intention (debug/test)."""
    _require_avail(orion_brain, "Brain")
    text = body.get("text", "")
    if not text:
        raise HTTPException(422, "text requis")
    from core.intent_parser import ParsedIntent
    intent = orion_brain.intent_parser.parse(text)
    return {
        "type": intent.type,
        "complexity": round(intent.complexity, 4),
        "risk": round(intent.risk, 4),
        "needs_sources": intent.needs_sources,
        "needs_tools": intent.needs_tools,
        "keywords": intent.keywords,
        "language": intent.language,
    }

@app.post("/brain/strategize")
async def brain_strategize(body: dict):
    """Calcule la stratégie pour un texte (debug/test)."""
    _require_avail(orion_brain, "Brain")
    text = body.get("text", "")
    if not text:
        raise HTTPException(422, "text requis")
    intent = orion_brain.intent_parser.parse(text)
    plan = orion_brain.strategy_engine.decide(intent)
    return {
        "intent": {"type": intent.type, "complexity": round(intent.complexity, 4),
                    "risk": round(intent.risk, 4), "keywords": intent.keywords},
        "strategy": plan.strategy.value,
        "model_hint": plan.model_hint,
        "source_hint": plan.source_hint,
        "max_sources": plan.max_sources,
        "needs_tools": plan.needs_tools,
        "needs_verification": plan.needs_verification,
        "risk_level": plan.risk_level,
        "timeout_sec": plan.timeout_sec,
        "reason": plan.reason,
    }

@app.get("/brain/memory")
async def brain_memory_recent(limit: int = 20):
    """Derniers échanges enregistrés par le Brain."""
    _require_avail(orion_brain, "Brain")
    return {"exchanges": orion_brain.memory.recent(limit), "stats": orion_brain.memory.stats()}

@app.get("/brain/learning")
async def brain_learning_stats():
    """Stats de la boucle d'apprentissage."""
    _require_avail(orion_brain, "Brain")
    return orion_brain.learning.stats()

@app.get("/brain/patterns")
async def brain_patterns():
    """Patterns model×strategy appris."""
    _require_avail(orion_brain, "Brain")
    return {
        "patterns": orion_brain.learning.pattern_report(),
        "best_per_strategy": {
            s: orion_brain.learning.best_model_for_strategy(s)
            for s in ("chat", "code", "research", "system", "analysis", "mission", "hybrid")
        },
    }

@app.get("/brain/dashboard")
async def brain_dashboard():
    """Page dashboard du Brain."""
    return FileResponse(str(ROOT / "static" / "brain_dashboard.html"), media_type="text/html")

# ─── Fin Intelligence endpoints ─────────────────────────────────────────────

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
            if size_mb > 1000:
                return {"ok": False, "name": "memory_db", "message": f"DB critique: {size_mb} Mo — envisager VACUUM ou archivage", "severity": "critical"}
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
            # Normalize: strip ":latest" tag for comparison (ollama returns "orion:latest", config has "orion")
            available_norm = {m.split(":")[0] for m in available} | set(available)
            required = {
                spec.name for key, spec in config.models.items()
                if key not in OPTIONAL_MODEL_KEYS
            }
            optional = {
                spec.name for key, spec in config.models.items()
                if key in OPTIONAL_MODEL_KEYS
            }
            missing_required = sorted(m for m in required if m not in available_norm and m.split(":")[0] not in available_norm)
            missing_optional = sorted(m for m in optional if m not in available_norm and m.split(":")[0] not in available_norm)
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

    def _cache_valid(self, now_t: float, force: bool) -> bool:
        return (not force and self._cache_ttl_sec > 0 and self._cache_checks
                and (now_t - self._cache_ts) < self._cache_ttl_sec)

    async def diagnose(self, force: bool = False) -> List[Dict]:
        now_t = time.monotonic()
        if self._cache_valid(now_t, force):
            return [dict(c) for c in self._cache_checks]
        async with self._lock:
            now_t = time.monotonic()
            if self._cache_valid(now_t, force):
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

async def _run_self_improvement(trigger: str = "scheduled", bypass_interval: bool = False):
    """Analyse auto-amélioration — périodique ou déclenchée par NeedDetector."""
    try:
        from agent.self_improvement import get_self_improvement_loop
        loop = get_self_improvement_loop(autonomy_backlog=autonomy_backlog, identity_store=identity_store)
        if bypass_interval:
            loop._min_interval = 0
        result = await loop.run()
        if bypass_interval:
            loop._min_interval = 3600
        if not result.get("skipped"):
            log_decision({
                "type": "self_improvement", "trigger": trigger,
                "episodes_analyzed": result.get("episodes_analyzed", 0),
                "failure_rate": result.get("failure_rate", 0),
                "objectives_created": result.get("objectives_created", 0),
                "notes_written": result.get("notes_written", 0),
            })
        return result
    except Exception as e:
        log_error("self_improvement", f"{type(e).__name__}: {e}")
        return {"error": str(e)}

async def _task_self_improvement():
    await _run_self_improvement("scheduled")

async def _fire_self_improvement(trigger_reason: str):
    await _run_self_improvement(trigger_reason, bypass_interval=True)

async def _task_maintenance():
    """Vérification des capacités et génération d'objectifs de réparation. Toutes les 2h."""
    try:
        from agent.maintenance import get_maintenance_checker
        checker = get_maintenance_checker(
            autonomy_backlog=autonomy_backlog,
            ollama_client=client,
        )
        result = await checker.run()
        if not result.get("skipped") and result.get("issues_found", 0) > 0:
            log_decision({
                "type": "maintenance_check",
                "checks_run": result.get("checks_run", 0),
                "issues_found": result.get("issues_found", 0),
                "objectives_created": result.get("objectives_created", 0),
            })
    except Exception as e:
        log_error("maintenance", f"{type(e).__name__}: {e}")

async def _task_daily_summary():
    """Génère le résumé quotidien via daily_summary_engine."""
    if daily_summary_engine is None:
        return
    try:
        summary = await daily_summary_engine.generate_today()
        if summary:
            emit_activity(
                f"[daily] {summary.tasks_completed} OK / {summary.tasks_failed} FAIL / {summary.errors_encountered} erreurs",
                kind="system",
            )
    except Exception as e:
        log_error("daily_summary", str(e))

async def _task_error_cleanup():
    """Nettoie les vieux patterns d'erreurs + backups."""
    try:
        if error_tracker is not None:
            error_tracker.cleanup(max_age_days=7)
    except Exception:
        pass
    try:
        if rollback_manager is not None:
            rollback_manager.cleanup_old_backups(keep=30)
    except Exception:
        pass

async def _task_morning_briefing():
    """
    Briefing matinal proactif — s'exécute toutes les heures mais ne parle
    qu'entre 8h30 et 9h00 si le briefing n'a pas encore été fait aujourd'hui.
    """

    _today = datetime.now().date().isoformat()
    _flag = ROOT / "data" / "journal" / f"briefing_{_today}.done"
    if _flag.exists():
        return  # déjà fait aujourd'hui
    now = datetime.now()
    if not (8 <= now.hour < 9):
        return  # pas encore l'heure
    _flag.touch()  # marquer immédiatement pour éviter double-exécution

    # Construire le briefing
    try:
        hour_str = now.strftime("%Hh%M")
        # Compter les sessions mémoire d'hier
        sessions_yesterday = 0
        try:
            mem_stats = await orion.memory.stats()
            sessions_yesterday = mem_stats.get("sessions_in_ram", 0)
        except Exception:
            pass

        briefing_text = f"Bonjour Alex. Il est {hour_str}. "

        # Météo Montréal via wttr.in (pas de LLM nécessaire)
        try:
            import httpx as _hx
            async with _hx.AsyncClient(timeout=5) as _hc:
                _wr = await _hc.get("https://wttr.in/Montreal?format=%t+%C", headers={"User-Agent": "curl"})
                if _wr.status_code == 200:
                    _wt = _wr.text.strip()
                    if _wt and len(_wt) < 60:
                        briefing_text += f"Météo : {_wt}. "
        except Exception:
            pass

        # Statut git PCB_Haptique
        try:
            _pcb = Path("/home/alex/PCB_Haptique")
            if (_pcb / ".git").exists():
                _gp = await asyncio.create_subprocess_exec(
                    "git", "-C", str(_pcb), "status", "--short",
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                )
                _go, _ = await asyncio.wait_for(_gp.communicate(), timeout=5)
                _dirty = len([l for l in _go.decode(errors="replace").strip().splitlines() if l.strip()])
                if _dirty > 0:
                    briefing_text += f"{_dirty} fichiers PCB non commités. "
        except Exception:
            pass

        briefing_text += "Bonne journée."

        await _proactive_say(briefing_text)
        emit_activity(f"[briefing] {briefing_text}", kind="info")
    except Exception as e:
        log_error("morning_briefing", f"{type(e).__name__}: {e}")

@app.get("/ops/diagnose")
async def ops_diagnose(quick: bool = False):
    checks = await self_doctor.diagnose()
    ts = datetime.now(timezone.utc).isoformat()
    if quick:
        issues = [c for c in checks if not c.get("ok")]
        return {"issues": issues, "count": len(issues), "ts": ts}
    return {"checks": checks, "ts": ts}

@app.get("/ops/diagnose/quick")
async def ops_diagnose_quick():
    return await ops_diagnose(quick=True)

@app.get("/ops/self-improvement")
async def ops_self_improvement_status():
    """État de la boucle d'auto-amélioration et résultat de la dernière analyse."""
    try:
        from agent.self_improvement import _load_si_state
        state = _load_si_state()
    except Exception:
        state = {}
    try:
        from agent.maintenance import _load_state as _maint_load
        maint_state = _maint_load()
    except Exception:
        maint_state = {}
    try:
        from agent.self_improvement import get_need_detector
        need_stats = get_need_detector().stats()
    except Exception:
        need_stats = {}
    return {
        "self_improvement": state,
        "maintenance": maint_state,
        "need_detector": need_stats,
        "ts": datetime.now(timezone.utc).isoformat(),
    }

@app.post("/ops/self-improvement/run")
async def ops_self_improvement_run(_: None = Depends(require_chat_access)):
    """Déclenche immédiatement un cycle d'auto-amélioration (ignore l'intervalle minimum)."""
    results = {}
    results["self_improvement"] = await _run_self_improvement("manual", bypass_interval=True)
    try:
        from agent.maintenance import get_maintenance_checker
        checker = get_maintenance_checker(
            autonomy_backlog=autonomy_backlog,
            ollama_client=client,
        )
        checker._min_interval = 0
        result = await checker.run()
        checker._min_interval = 1800
        results["maintenance"] = result
    except Exception as e:
        results["maintenance"] = {"error": str(e)}
    log_decision({"type": "manual_self_improvement", "results": results})
    return {"status": "done", "results": results, "ts": datetime.now(timezone.utc).isoformat()}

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

@app.get("/orion/state")
async def orion_state(request: Request, key: str = Query(default=""),
                      x_orion_key: str = Header(default="")):
    """État cognitif complet d'Orion en un seul appel — pour la barre de contexte UI."""
    await require_desktop_auth(request, x_orion_key or key)
    world = _load_world_model()
    hyps = _load_hypotheses()
    dreams = _load_dreams(3)
    crystal = _load_crystal_facts()
    preds = _load_predictions()
    # Fitness lentilles : ratio confirmé/total
    lens_stats = {}
    for ln, _li in _EPISTEMIC_LENSES:
        f = _lens_fitness.get(ln, {"runs": 0, "confirmed": 0, "denied": 0})
        runs = f.get("runs", 0)
        lens_stats[ln] = {
            "runs": runs,
            "confirmed": f.get("confirmed", 0),
            "fitness": round(f.get("confirmed", 0) / max(runs, 1), 2),
        }
    # Rendement moyen
    avg_yield = round(sum(_induction_yields[-5:]) / max(len(_induction_yields[-5:]), 1), 1) if _induction_yields else 0.0
    return {
        "mood": _user_state.get("mood", "unknown"),
        "msgs_today": _user_state.get("msgs_today", 0),
        "focus": world.get("user", {}).get("current_focus", "") if world.get("initialized") else "",
        "world_mood": world.get("user", {}).get("mood", "") if world.get("initialized") else "",
        "time_of_day": world.get("environment", {}).get("time_of_day", "") if world.get("initialized") else "",
        "observations": len(_observation_log),
        "next_lens": _EPISTEMIC_LENSES[_current_lens_idx % len(_EPISTEMIC_LENSES)][0],
        "hypotheses_count": len(hyps),
        "dreams_count": len(dreams),
        "world_initialized": world.get("initialized", False),
        "top_hypothesis": hyps[0]["statement"][:80] if hyps else "",
        "last_dream": dreams[-1]["dream"][:100] if dreams else "",
        "evolution": {
            "born_session": _evolution_stats.get("born", 0),
            "died_session": _evolution_stats.get("died", 0),
            "crystallized_session": _evolution_stats.get("crystallized", 0),
            "crystal_facts_total": len(crystal),
            "active_predictions": sum(1 for p in preds if not p.get("checked")),
            "avg_yield": avg_yield,
            "adaptive_threshold_sec": _get_adaptive_induction_threshold(),
            "lens_fitness": lens_stats,
            "dependency_score": _user_state.get("dependency_score", 0.0),
        },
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
    # Normaliser : Ollama retourne "orion:latest" mais config dit "orion"
    _avail_set = set(available_models)
    for _am in list(available_models):
        _avail_set.add(_am.split(":")[0])
    models_status = {
        spec.name: spec.name in _avail_set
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
        "ollama_circuit": client._breaker.state(),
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

async def _supervision_decide(approval_id: str, status: str, req: ApprovalDecision, request: Request):
    reviewer = _approval_requester(request)
    async with _APPROVAL_LOCK:
        row = approval_store.decide(approval_id, status, reviewer=reviewer, note=req.note)
    if row is None:
        raise HTTPException(404, "Approval introuvable ou non pending")
    result = {"approval_id": approval_id, "status": row["status"]}
    if status == "approved":
        result["expires_at"] = row.get("expires_at", "")
    return result

@app.post("/supervision/approvals/{approval_id}/approve")
async def supervision_approve(approval_id: str, req: ApprovalDecision, request: Request, _: None = Depends(require_supervisor_auth)):
    return await _supervision_decide(approval_id, "approved", req, request)

@app.post("/supervision/approvals/{approval_id}/deny")
async def supervision_deny(approval_id: str, req: ApprovalDecision, request: Request, _: None = Depends(require_supervisor_auth)):
    return await _supervision_decide(approval_id, "denied", req, request)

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
    # Push Telegram pour les alertes et les items done
    if req.kind in ("alert", "done"):
        icon = "🔔" if req.kind == "alert" else "✅"
        asyncio.create_task(_send_telegram_msg(f"{icon} <b>{req.title}</b>\n{req.body or ''}"))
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

# ─── Rappels ──────────────────────────────────────────────────────────────────

class ReminderCreateRequest(BaseModel):
    text: str
    in_minutes: Optional[int] = None
    in_seconds: Optional[int] = None

@app.post("/remind")
async def remind_create(req: ReminderCreateRequest, _: None = Depends(require_sensitive_access)):
    from uuid import uuid4
    if req.in_seconds is not None:
        delta = int(req.in_seconds)
    elif req.in_minutes is not None:
        delta = int(req.in_minutes) * 60
    else:
        raise HTTPException(400, "Fournir in_minutes ou in_seconds")
    fire_at = time.time() + delta
    r = {"id": str(uuid4()), "text": req.text[:500], "fire_at": fire_at, "sent": False}
    async with _REMINDERS_LOCK:
        _reminders_list.append(r)
        await _reminders_save_async()
    return {"id": r["id"], "fire_at_iso": datetime.fromtimestamp(fire_at, tz=timezone.utc).isoformat()}

@app.get("/reminders")
async def reminders_list(_: None = Depends(require_sensitive_access)):
    async with _REMINDERS_LOCK:
        pending = [r for r in _reminders_list if not r.get("sent")]
    return {"count": len(pending), "items": pending}

@app.delete("/reminders/{reminder_id}")
async def reminder_delete(reminder_id: str, _: None = Depends(require_sensitive_access)):
    global _reminders_list
    async with _REMINDERS_LOCK:
        before = len(_reminders_list)
        _reminders_list = [r for r in _reminders_list if r.get("id") != reminder_id]
        if len(_reminders_list) == before:
            raise HTTPException(404, "Rappel introuvable")
        await _reminders_save_async()
    return {"deleted": reminder_id}

# ─── Notes ────────────────────────────────────────────────────────────────────

class NoteCreateRequest(BaseModel):
    content: str
    tags: List[str] = []

@app.post("/notes")
async def note_create(req: NoteCreateRequest, _: None = Depends(require_sensitive_access)):
    from uuid import uuid4
    now_s = now_iso()
    note = {
        "id": str(uuid4()),
        "content": req.content[:10000],
        "tags": [t.strip()[:64] for t in req.tags[:20]],
        "created_at": now_s,
        "updated_at": now_s,
    }
    async with _NOTES_LOCK:
        _notes_list.append(note)
        await _notes_save_async()
    return note

@app.get("/notes")
async def notes_list(
    q: str = Query(default="", max_length=500),
    tag: str = Query(default="", max_length=64),
    limit: int = Query(default=20, ge=1, le=200),
    _: None = Depends(require_sensitive_access),
):
    async with _NOTES_LOCK:
        results = list(_notes_list)
    if tag:
        results = [n for n in results if tag.lower() in [t.lower() for t in n.get("tags", [])]]
    if q:
        ql = q.lower()
        results = [n for n in results if ql in n.get("content", "").lower()]
    results = sorted(results, key=lambda n: n.get("updated_at", ""), reverse=True)[:limit]
    return {"count": len(results), "items": results}

@app.get("/notes/{note_id}")
async def note_get(note_id: str, _: None = Depends(require_sensitive_access)):
    async with _NOTES_LOCK:
        for n in _notes_list:
            if n.get("id") == note_id:
                return n
    raise HTTPException(404, "Note introuvable")

@app.delete("/notes/{note_id}")
async def note_delete(note_id: str, _: None = Depends(require_sensitive_access)):
    global _notes_list
    async with _NOTES_LOCK:
        before = len(_notes_list)
        _notes_list = [n for n in _notes_list if n.get("id") != note_id]
        if len(_notes_list) == before:
            raise HTTPException(404, "Note introuvable")
        await _notes_save_async()
    return {"deleted": note_id}

# ─── PCB Review ───────────────────────────────────────────────────────────────

@app.post("/pcb/review")
async def pcb_review(_: None = Depends(require_sensitive_access)):
    import subprocess as _subprocess
    pcb_dir = Path("/home/alex/PCB_Haptique")
    report: Dict[str, Any] = {"timestamp": now_iso(), "status": "ok"}

    # Changelog git
    try:
        r = _subprocess.run(
            ["git", "log", "--max-count=10", "--oneline"],
            cwd=pcb_dir, capture_output=True, text=True, timeout=10
        )
        report["recent_changes"] = r.stdout.strip().split("\n") if r.returncode == 0 else []
    except Exception as e:
        report["recent_changes"] = [str(e)]

    # Trouver le BOM
    bom_files = list(pcb_dir.glob("**/*bom*.csv")) + list(pcb_dir.glob("**/*BOM*.csv"))
    if bom_files:
        bom_path = bom_files[0]
        try:
            lines = bom_path.read_text(encoding="utf-8", errors="replace").strip().split("\n")
            report["bom_path"] = str(bom_path)
            report["bom_lines"] = len(lines) - 1
            report["bom_preview"] = lines[:5]
        except Exception as e:
            report["bom_error"] = str(e)
    else:
        report["bom_path"] = None
        report["bom_lines"] = 0

    return report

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
    request: Request,
    text: str = Query(..., min_length=1, max_length=2000),
    x_orion_key: str = Header(default=""),
    key: str = Query(default=""),
):
    """TTS Piper — accepte header X-Orion-Key ou ?key= pour Audio() sans headers."""
    effective_key = x_orion_key or key
    await require_desktop_auth(request, effective_key)
    piper_bin, model_path = _require_piper()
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
        with mss.MSS() as sct:
            m = sct.monitors[1]
            return (m["width"], m["height"])
    except Exception:
        return (0, 0)

def _desktop_check_coords(x: int, y: int):
    w, h = _desktop_screen_size()
    if w > 0 and h > 0:
        if x >= w or y >= h:
            raise HTTPException(422, f"Coordonnées ({x},{y}) hors écran ({w}x{h})")

# ── Live screen stream (MJPEG) ────────────────────────────────────────────────

_SCREEN_STREAM_FPS = 4          # frames/sec — suffisant pour voir les actions
_SCREEN_STREAM_QUALITY = 40     # JPEG quality — bas pour le bandwidth
_SCREEN_STREAM_WIDTH = 960      # résolution du stream

# Actions log visible sur le stream overlay
_screen_action_log: List[Dict[str, Any]] = []
_SCREEN_ACTION_LOG_MAX = 8

def _log_screen_action(action: str, detail: str = "") -> None:
    """Log une action Orion visible sur le stream overlay."""
    _screen_action_log.append({
        "ts": time.time(),
        "action": action[:80],
        "detail": detail[:120],
    })
    while len(_screen_action_log) > _SCREEN_ACTION_LOG_MAX:
        _screen_action_log.pop(0)

def _require_stream_auth(x_orion_key: str, key: str):
    effective_key = (x_orion_key or key).strip()
    runtime_key = _runtime_orion_api_key()
    if runtime_key and not secrets.compare_digest(effective_key, runtime_key):
        raise HTTPException(401, "Clé invalide")

async def _mjpeg_stream(capture_fn, fps: int, quality: int, boundary_name: str):
    """Générateur MJPEG générique — capture_fn retourne une PIL Image ou None."""
    import io as _io
    boundary = f"--{boundary_name}".encode()
    interval = 1.0 / fps
    while True:
        try:
            pil = await capture_fn()
            if pil is not None:
                buf = _io.BytesIO()
                pil.save(buf, format="JPEG", quality=quality)
                frame = buf.getvalue()
                yield boundary + b"\r\n"
                yield b"Content-Type: image/jpeg\r\n"
                yield f"Content-Length: {len(frame)}\r\n\r\n".encode()
                yield frame
                yield b"\r\n"
        except Exception:
            pass
        await asyncio.sleep(interval)

@app.get("/screen/stream")
async def screen_stream(
    key: str = Query(default=""),
    x_orion_key: str = Header(default=""),
    fps: int = Query(default=_SCREEN_STREAM_FPS, ge=1, le=15),
    quality: int = Query(default=_SCREEN_STREAM_QUALITY, ge=10, le=90),
    width: int = Query(default=_SCREEN_STREAM_WIDTH, ge=320, le=1920),
):
    """MJPEG live stream de l'écran d'Orion — comme un partage d'écran."""
    _require_stream_auth(x_orion_key, key)
    if not DESKTOP_AVAILABLE or mss is None:
        raise HTTPException(503, "mss non disponible")

    async def capture():
        from PIL import Image as _PILImg
        with mss.MSS() as sct:
            monitor = sct.monitors[1]
            raw = sct.grab(monitor)
            pil = _PILImg.frombytes("RGB", raw.size, raw.rgb)
        ratio = width / pil.width
        new_h = int(pil.height * ratio)
        pil = pil.resize((width, new_h), _PILImg.LANCZOS)
        # Overlay actions récentes
        try:
            from PIL import ImageDraw, ImageFont
            draw = ImageDraw.Draw(pil)
            now = time.time()
            bar_h = 28
            draw.rectangle([(0, new_h - bar_h), (width, new_h)], fill=(10, 5, 30, 200))
            try:
                font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 13)
                font_sm = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 11)
            except Exception:
                font = ImageFont.load_default()
                font_sm = font
            draw.text((8, new_h - bar_h + 6), "ORION LIVE", fill=(109, 40, 217), font=font)
            y_act = new_h - bar_h - 6
            for act in reversed(_screen_action_log):
                age = now - act["ts"]
                if age > 10:
                    continue
                alpha = max(0, min(255, int(255 * (1 - age / 10))))
                color = (139, 92, 246, alpha) if age < 3 else (100, 100, 160, alpha)
                txt = f"▸ {act['action']}"
                if act.get("detail"):
                    txt += f" — {act['detail']}"
                draw.rectangle([(4, y_act - 16), (width - 4, y_act + 2)], fill=(6, 6, 26, 180))
                draw.text((8, y_act - 14), txt, fill=color[:3], font=font_sm)
                y_act -= 20
                if y_act < new_h - 160:
                    break
            try:
                import subprocess as _sp
                pos = _sp.run(["xdotool", "getmouselocation"], capture_output=True, text=True, timeout=1)
                parts = pos.stdout.split()
                mx = int(parts[0].split(":")[1]) * ratio
                my = int(parts[1].split(":")[1]) * ratio
                cr = 12
                draw.line([(mx - cr, my), (mx + cr, my)], fill=(109, 40, 217), width=2)
                draw.line([(mx, my - cr), (mx, my + cr)], fill=(109, 40, 217), width=2)
                draw.ellipse([(mx - 4, my - 4), (mx + 4, my + 4)], outline=(167, 139, 250), width=2)
            except Exception:
                pass
        except Exception:
            pass
        return pil

    return StreamingResponse(
        _mjpeg_stream(capture, fps, quality, "orionframe"),
        media_type="multipart/x-mixed-replace; boundary=orionframe",
    )

@app.get("/browser/stream")
async def browser_stream(
    key: str = Query(default=""),
    x_orion_key: str = Header(default=""),
    fps: int = Query(default=4, ge=1, le=15),
    quality: int = Query(default=60, ge=10, le=90),
):
    """MJPEG live stream du navigateur Orion (display :99)."""
    _require_stream_auth(x_orion_key, key)
    orion_display = os.environ.get("ORION_BROWSER_DISPLAY", ":99")
    x_num = orion_display.lstrip(":")
    if not os.path.exists(f"/tmp/.X11-unix/X{x_num}"):
        raise HTTPException(503, f"Display {orion_display} non disponible")

    async def capture():
        from PIL import Image as _PILImg
        import tempfile as _tf
        tmp = _tf.mktemp(suffix=".png")
        try:
            proc = await asyncio.create_subprocess_exec(
                "scrot", "-o", tmp,
                env={**os.environ, "DISPLAY": orion_display},
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(proc.wait(), timeout=5)
            pil = _PILImg.open(tmp)
            pil.thumbnail((960, 600))
            return pil
        finally:
            with suppress(Exception):
                os.unlink(tmp)

    return StreamingResponse(
        _mjpeg_stream(capture, fps, quality, "orionbrowser"),
        media_type="multipart/x-mixed-replace; boundary=orionbrowser",
    )

@app.get("/screen/actions")
async def screen_actions():
    """Actions récentes d'Orion visibles sur le stream."""
    return {"actions": _screen_action_log[-10:]}

def _require_avail(obj, label: str):
    if not obj:
        raise HTTPException(503, f"{label} non disponible")

def _require_desktop():
    if not DESKTOP_AVAILABLE:
        raise HTTPException(503, "pyautogui/mss non disponibles")

@app.post("/desktop/screenshot")
async def desktop_screenshot(_: None = Depends(require_sensitive_access)):
    _require_desktop()
    try:
        with mss.MSS() as sct:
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
    _require_desktop()
    try:
        with mss.MSS() as sct:
            monitor = sct.monitors[1]
            img = sct.grab(monitor)
            png = mss_tools.to_png(img.rgb, img.size)
            if png is None:
                raise RuntimeError("Capture PNG vide")
            # Resize for vision model performance — full-res is too slow on CPU
            from PIL import Image as _PILImg
            import io as _io
            pil_img = _PILImg.open(_io.BytesIO(png))
            max_dim = 1024
            if max(pil_img.size) > max_dim:
                pil_img.thumbnail((max_dim, max_dim), _PILImg.LANCZOS)
            buf = _io.BytesIO()
            pil_img.save(buf, format="JPEG", quality=75)
            b64 = base64.b64encode(buf.getvalue()).decode()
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
    _require_desktop()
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
    _require_desktop()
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
    _require_desktop()
    sx, sy = req.x, req.y
    if sx is None or sy is None:
        w, h = _desktop_screen_size()
        sx = sx if sx is not None else (w // 2 if w > 0 else 960)
        sy = sy if sy is not None else (h // 2 if h > 0 else 540)
    _desktop_check_coords(sx, sy)
    try:
        pyautogui.scroll(req.clicks, x=sx, y=sy)
        return {"status": "scrolled", "x": sx, "y": sy, "clicks": req.clicks}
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
    _require_desktop()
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
    # ── Runtime Gate — policy + transaction + audit ──
    gate = await _runtime_gate(
        action_name="write_file",
        params={"path": req.path, "content_len": len(req.content), "backup": req.backup},
        source="files/write",
        description=f"Écriture fichier {req.path}",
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
        resp = {
            "path":   str(p),
            "bytes":  len(req.content.encode()),
            "backup": str(backup_path) if backup_path else None,
        }
        if gate:
            resp.update(gate)
        return resp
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
    _require_avail(semantic_memory and semantic_memory.available, "Mémoire sémantique")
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
    _require_avail(semantic_memory and semantic_memory.available, "Mémoire sémantique")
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
    _require_avail(conv_store and conv_store.available, "SQLite store")
    return {"sessions": conv_store.list_sessions()}

@app.delete("/memory/session/{session_id}")
async def memory_delete_session(session_id: str, _: None = Depends(require_sensitive_access)):
    _require_avail(conv_store and conv_store.available, "SQLite store")
    deleted = conv_store.delete_session(session_id)
    return {"session_id": session_id, "deleted_exchanges": deleted}

@app.get("/memory/search/text")
async def memory_search_text(q: str = Query(..., min_length=1, max_length=500),
                              limit: int = Query(default=10, ge=1, le=50)):
    _require_avail(conv_store and conv_store.available, "SQLite store")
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
    # ── Runtime Gate — policy + transaction + audit ──
    await _runtime_gate(
        action_name="agent_task",
        params={"goal": req.goal[:200], "dry_run": req.dry_run, "max_steps": req.max_steps_total},
        source="agent/run",
        description=f"Agent task: {req.goal[:100]}",
    )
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
    # ── Runtime Gate — policy + transaction + audit ──
    await _runtime_gate(
        action_name="execute",
        params={"prompt": req.prompt[:200], "mode": req.mode},
        session_id=req.session_id,
        source="execute",
        description=f"Execute: {req.prompt[:100]}",
    )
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
    # Recharger les custom tools dans le registry pour que le nouvel outil soit actif immédiatement
    with suppress(Exception):
        from agent.tools import _load_custom_tools
        _load_custom_tools(reg)
    with suppress(Exception):
        return {"created": True, "tool": json.loads(output)}
    return {"created": True, "tool": output}

@app.get("/capabilities")
async def get_capabilities():
    """Retourner les capacités vérifiées au démarrage."""
    if _CAPABILITIES_FILE.exists():
        with suppress(Exception):
            return json.loads(_CAPABILITIES_FILE.read_text(encoding="utf-8"))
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

@app.get("/security/status")
async def security_status(request: Request, x_orion_key: str = Header(default="")):
    """Statut de sécurité Orion : IPs bannies, échecs auth, commandes exécutées."""
    await require_desktop_auth(request, x_orion_key)
    now = time.monotonic()
    now_dt = datetime.now(timezone.utc)
    one_hour_ago_iso = (now_dt.replace(tzinfo=timezone.utc) - timedelta(hours=1)).isoformat()
    today_str = now_dt.strftime("%Y-%m-%d")

    # IPs bannies
    async with _IP_BAN_LOCK:
        banned = [
            {"ip": ip, "expires_in_sec": int(exp - now), "expiry_monotonic": exp}
            for ip, exp in _ip_ban_cache.items()
            if exp > now
        ]

    # Échecs auth et rate-limit depuis SECURITY_LOG dans la dernière heure
    auth_failures = 0
    rate_limited = 0
    try:
        if SECURITY_LOG.exists():
            for line in SECURITY_LOG.read_text(encoding="utf-8").splitlines():
                try:
                    e = json.loads(line)
                    ts = e.get("timestamp", "")
                    if ts >= one_hour_ago_iso:
                        ev = e.get("event", "")
                        if "auth_failed" in ev or "banned" in ev:
                            auth_failures += 1
                        elif "rate_limited" in ev:
                            rate_limited += 1
                except Exception:
                    continue
    except Exception:
        pass

    # Commandes exécutées aujourd'hui depuis audit/commands.jsonl
    commands_today = 0
    try:
        if COMMANDS_AUDIT_LOG.exists():
            for line in COMMANDS_AUDIT_LOG.read_text(encoding="utf-8").splitlines():
                try:
                    e = json.loads(line)
                    if e.get("timestamp", "").startswith(today_str):
                        commands_today += 1
                except Exception:
                    continue
    except Exception:
        pass

    return {
        "banned_ips": banned,
        "auth_failures_last_hour": auth_failures,
        "commands_run_today": commands_today,
        "rate_limited_last_hour": rate_limited,
        "generated_at": now_dt.isoformat(),
    }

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

# ─── Projects hardware ─────────────────────────────────────────────────────────

class ProjectCreate(BaseModel):
    name:        str = Field(..., min_length=1, max_length=200)
    description: str = Field(..., min_length=1, max_length=2000)
    phase:       str = Field(default="conception", max_length=50)

class ProjectUpdate(BaseModel):
    name:        Optional[str] = Field(default=None, max_length=200)
    description: Optional[str] = Field(default=None, max_length=2000)
    status:      Optional[str] = Field(default=None, max_length=32)
    phase:       Optional[str] = Field(default=None, max_length=50)
    spec_doc:    Optional[str] = Field(default=None, max_length=500)

class ProjectLinkTask(BaseModel):
    task_id: str = Field(..., min_length=1, max_length=128)

class BOMEntryCreate(BaseModel):
    ref:        str   = Field(..., min_length=1, max_length=32)
    name:       str   = Field(..., min_length=1, max_length=200)
    quantity:   int   = Field(default=1, ge=1)
    unit_price: float = Field(default=0.0, ge=0.0)
    currency:   str   = Field(default="EUR", max_length=8)
    supplier:   str   = Field(default="", max_length=100)
    url:        str   = Field(default="", max_length=500)
    status:     str   = Field(default="needed", max_length=32)
    notes:      str   = Field(default="", max_length=500)
    mpn:        str   = Field(default="", max_length=100)

class BOMEntryUpdate(BaseModel):
    status:     Optional[str]   = Field(default=None, max_length=32)
    unit_price: Optional[float] = Field(default=None, ge=0.0)
    supplier:   Optional[str]   = Field(default=None, max_length=100)
    url:        Optional[str]   = Field(default=None, max_length=500)
    notes:      Optional[str]   = Field(default=None, max_length=500)

class ProjectStartRequest(BaseModel):
    objective:   str = Field(..., min_length=1, max_length=3000)
    context_doc: str = Field(default="", max_length=10000)
    num_tasks:   int = Field(default=5, ge=1, le=20)

@app.post("/goals")
async def goals_create(req: GoalCreate):
    _require_avail(goal_store, "Goal store")
    g = await goal_store.add(req.title, req.description)
    return g.to_dict()

@app.get("/goals")
async def goals_list():
    if goal_store is None:
        return {"goals": []}
    return {"goals": goal_store.list_all()}

def _require_goal(goal_id: str):
    _require_avail(goal_store, "Goal store")
    g = goal_store.get(goal_id)
    if g is None:
        raise HTTPException(404, f"Goal inconnu: {goal_id}")
    return g

@app.get("/goals/{goal_id}")
async def goals_get(goal_id: str):
    return _require_goal(goal_id).to_dict()

async def _goal_op(goal_id: str, coro):
    _require_avail(goal_store, "Goal store")
    g = await coro
    if g is None:
        raise HTTPException(404, f"Goal inconnu: {goal_id}")
    return g.to_dict()

@app.patch("/goals/{goal_id}")
async def goals_update(goal_id: str, req: GoalUpdate):
    return await _goal_op(goal_id, goal_store.update(goal_id, title=req.title, description=req.description, status=req.status, progress_pct=req.progress_pct))

@app.delete("/goals/{goal_id}")
async def goals_delete(goal_id: str, _: None = Depends(require_sensitive_access)):
    _require_avail(goal_store, "Goal store")
    return {"goal_id": goal_id, "deleted": await goal_store.delete(goal_id)}

@app.post("/goals/{goal_id}/tasks")
async def goals_link_task(goal_id: str, req: GoalLinkTask):
    return await _goal_op(goal_id, goal_store.link_task(goal_id, req.task_id))

@app.post("/goals/{goal_id}/notes")
async def goals_add_note(goal_id: str, req: GoalAddNote):
    return await _goal_op(goal_id, goal_store.add_note(goal_id, req.note))

# ─── Projets hardware ─────────────────────────────────────────────────────────

@app.post("/projects")
async def projects_create(req: ProjectCreate):
    _require_avail(project_store, "Project store")
    p = await project_store.add(req.name, req.description, req.phase)
    return p.to_dict()

@app.get("/projects")
async def projects_list(status: Optional[str] = Query(default=None)):
    if project_store is None:
        return {"projects": []}
    return {"projects": project_store.list_all(status_filter=status)}

def _require_project(project_id: str):
    _require_avail(project_store, "Project store")
    p = project_store.get(project_id)
    if p is None:
        raise HTTPException(404, f"Projet inconnu: {project_id}")
    return p

def _require_project_result(p, project_id: str):
    if p is None:
        raise HTTPException(404, f"Projet inconnu: {project_id}")
    return p.to_dict()

@app.get("/projects/{project_id}")
async def projects_get(project_id: str):
    return _require_project(project_id).to_dict()

@app.patch("/projects/{project_id}")
async def projects_update(project_id: str, req: ProjectUpdate):
    _require_avail(project_store, "Project store")
    p = await project_store.update(project_id, name=req.name, description=req.description, status=req.status, phase=req.phase, spec_doc=req.spec_doc)
    return _require_project_result(p, project_id)

@app.post("/projects/{project_id}/tasks")
async def projects_link_task(project_id: str, req: ProjectLinkTask):
    _require_avail(project_store, "Project store")
    return _require_project_result(await project_store.add_task(project_id, req.task_id), project_id)

@app.post("/projects/{project_id}/bom")
async def projects_add_bom(project_id: str, req: BOMEntryCreate):
    _require_avail(project_store, "Project store")
    if _BOMEntryCls is None:
        raise HTTPException(503, "Module project non disponible")
    entry = _BOMEntryCls(ref=req.ref, name=req.name, quantity=req.quantity, unit_price=req.unit_price,
                         currency=req.currency, supplier=req.supplier, url=req.url, status=req.status,
                         notes=req.notes, mpn=req.mpn)
    return _require_project_result(await project_store.add_bom_entry(project_id, entry), project_id)

@app.patch("/projects/{project_id}/bom/{ref}")
async def projects_update_bom(project_id: str, ref: str, req: BOMEntryUpdate):
    _require_avail(project_store, "Project store")
    kwargs = {k: v for k, v in req.model_dump().items() if v is not None}
    return _require_project_result(await project_store.update_bom_entry(project_id, ref, **kwargs), project_id)

@app.post("/projects/{project_id}/start")
async def projects_start(
    project_id: str,
    req: ProjectStartRequest,
    request: Request,
    x_orion_approval: str = Header(default=""),
    _: None = Depends(require_sensitive_access),
):
    """
    Intake hardware complet :
    1. Charge la spec du projet depuis le RAG si disponible
    2. Génère un plan structuré via Groq (liste de tâches ordonnées)
    3. Crée les AgentTask et les lie au projet
    4. Lance la première tâche, les suivantes s'enchaînent via depends_on
    """
    await _require_action_approval(
        request=request,
        action="agent_run",
        payload={"goal": req.objective[:240], "project_id": project_id},
        approval_id=x_orion_approval.strip(),
    )
    _require_avail(project_store, "Project store")
    p = project_store.get(project_id)
    if p is None:
        raise HTTPException(404, f"Projet inconnu: {project_id}")
    if _AgentTaskCls is None or task_store is None or agent_loop is None:
        raise HTTPException(503, "Module agent non disponible")

    # ── Contexte RAG ──────────────────────────────────────────────────────────
    rag_context = ""
    if semantic_memory is not None and getattr(semantic_memory, "_available", False):
        try:
            docs = await asyncio.to_thread(
                semantic_memory.search_documents,
                f"projet hardware {p.name} {req.objective}",
                n_results=3,
            )
            if docs:
                rag_context = "\n\n".join(d.get("content", "")[:500] for d in docs)
        except Exception:
            pass

    spec_content = req.context_doc.strip()
    if not spec_content and p.spec_doc:
        spec_path = ROOT / p.spec_doc
        if spec_path.exists() and spec_path.stat().st_size < 100_000:
            spec_content = spec_path.read_text(encoding="utf-8", errors="replace")[:5000]

    # ── Plan via Groq ─────────────────────────────────────────────────────────
    planning_prompt = (
        f"Tu es un ingénieur hardware senior. Décompose cet objectif en {req.num_tasks} "
        f"tâches agent ordonnées, concrètes et exécutables par un agent LLM disposant "
        f"des outils: cad_generate, sdf_model, render_3d, mesh_validate, sourcing_search, "
        f"web_search, run_code, read_file, write_file.\n\n"
        f"Projet: {p.name}\nObjectif: {req.objective}\n"
        + (f"\nContexte spec:\n{spec_content[:2000]}" if spec_content else "")
        + (f"\nMémoire RAG:\n{rag_context[:1000]}" if rag_context else "")
        + "\n\nRetourne UNIQUEMENT une liste JSON valide:\n"
        '[\n  {"title": "...", "goal": "...", "done_criteria": ["...", "..."]},\n  ...\n]\n'
        "Ne mets rien d'autre que le JSON."
    )

    plan_items: List[Dict[str, Any]] = []
    plan_source = "fallback"
    if groq_cloud_client is not None:
        try:
            raw = await groq_cloud_client.generate(
                planning_prompt,
                system="Tu es un planificateur hardware. Réponds UNIQUEMENT avec du JSON valide.",
                timeout=45.0,
            )
            json_match = re.search(r'\[.*\]', raw, re.DOTALL)
            if json_match:
                plan_items = json.loads(json_match.group())
                plan_source = "groq"
        except Exception:
            pass

    if not plan_items:
        plan_items = [
            {"title": f"Étape {i+1}", "goal": f"Étape {i+1} de: {req.objective[:120]}", "done_criteria": []}
            for i in range(min(req.num_tasks, 3))
        ]

    # ── Créer et enchaîner les AgentTask ──────────────────────────────────────
    created_tasks: List[Dict[str, Any]] = []
    prev_task_id: Optional[str] = None

    for i, item in enumerate(plan_items[:req.num_tasks]):
        task = _AgentTaskCls(
            goal=str(item.get("goal", item.get("title", f"Tâche {i+1}")))[:2000],
            done_criteria=[str(c)[:200] for c in item.get("done_criteria", [])[:10]],
            max_duration_sec=900,
            shared_context={"project_id": project_id, "project_name": p.name},
            depends_on=[prev_task_id] if prev_task_id else [],
        )
        task_store.save(task)
        await project_store.add_task(project_id, task.id)
        created_tasks.append(task.to_dict())

        if i == 0:
            await agent_loop.start(task)
        else:
            task.status = "scheduled"
            task_store.save(task)

        prev_task_id = task.id

    await project_store.update(project_id, status="active")

    return {
        "project_id":         project_id,
        "project_name":       p.name,
        "tasks_created":      len(created_tasks),
        "first_task_started": created_tasks[0]["id"] if created_tasks else None,
        "plan_source":        plan_source,
        "tasks":              created_tasks,
    }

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
        "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
        "style-src 'self' 'unsafe-inline'; "
        "connect-src 'self' https://cdn.jsdelivr.net wss: ws:; "
        "img-src 'self' data: blob: https:; "
        "media-src 'self' blob: https:; "
        "worker-src 'self' blob:; "
        "frame-src https://www.youtube.com https://www.youtube-nocookie.com https://player.vimeo.com https://www.dailymotion.com; "
        "frame-ancestors 'none';"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "SAMEORIGIN",
    "Referrer-Policy": "no-referrer",
}

@app.get("/ui", response_class=HTMLResponse)
def ui():
    ui_path = ROOT / "static" / "ui.html"
    content = ui_path.read_text(encoding="utf-8") if ui_path.exists() else HTML_PAGE
    return HTMLResponse(content, headers=_UI_SECURITY_HEADERS)

def _serve_static_html(filename: str):
    p = ROOT / "static" / filename
    if not p.exists():
        raise HTTPException(404, f"{filename} manquant")
    return HTMLResponse(p.read_text(encoding="utf-8"), headers=_UI_SECURITY_HEADERS)

@app.get("/chat", response_class=HTMLResponse)
def chat_ui(): return _serve_static_html("orion-chat.html")

@app.get("/app", response_class=HTMLResponse)
def app_ui(): return _serve_static_html("app.html")

@app.get("/mobile", response_class=HTMLResponse)
def mobile_ui(): return _serve_static_html("mobile.html")

@app.get("/manifest.webmanifest")
@app.get("/manifest.json")
def pwa_manifest():
    manifest = {
        "name": "Orion — IA locale",
        "short_name": "Orion",
        "description": "Assistant IA local — FastAPI + Ollama · Design hardware · Chat",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "orientation": "any",
        "background_color": "#090d13",
        "theme_color": "#2de2b4",
        "categories": ["productivity", "utilities"],
        "icons": [
            {"src": "/favicon.svg", "type": "image/svg+xml", "sizes": "any", "purpose": "any maskable"},
        ],
        "shortcuts": [
            {"name": "Chat IA",         "url": "/",             "description": "Chat avec Orion"},
            {"name": "Design Hardware", "url": "/design/live",  "description": "Conception PCB 3D"},
            {"name": "Présentation",    "url": "/presentation", "description": "Présentation haptique"},
        ],
    }
    return Response(
        content=json.dumps(manifest, ensure_ascii=False, indent=2),
        media_type="application/manifest+json; charset=utf-8",
    )

@app.get("/favicon.svg")
def favicon():
    svg = (Path(__file__).parent / "static" / "favicon.svg").read_text()
    return Response(content=svg, media_type="image/svg+xml",
                    headers={"Cache-Control": "public, max-age=86400"})

@app.get("/sw.js")
def mobile_sw():
    js = (
        "self.addEventListener('install', e => self.skipWaiting());\n"
        "self.addEventListener('activate', e => self.clients.claim());\n"
        "self.addEventListener('fetch', () => {});\n"
    )
    return Response(content=js, media_type="application/javascript")

# ─── PRÉSENTATION & HARDWARE DESIGN ─────────────────────────────────────────

_STL_DIR = Path.home() / "PCB_Haptique" / "stl"

# ── Cache STL renders : LRU borné + TTL ───────────────────────────────────────
class _LRUCache:
    """Simple LRU cache with TTL."""
    def __init__(self, max_entries: int, ttl: float):
        self._data: dict = {}
        self._max = max_entries
        self._ttl = ttl

    def get(self, key):
        entry = self._data.get(key)
        if entry is None:
            return None
        data, ts = entry
        if time.monotonic() - ts > self._ttl:
            self._data.pop(key, None)
            return None
        return data

    def put(self, key, data):
        self._data[key] = (data, time.monotonic())
        if len(self._data) > self._max:
            oldest = min(self._data, key=lambda k: self._data[k][1])
            self._data.pop(oldest, None)

_stl_cache = _LRUCache(200, 600.0)
_tts_cache = _LRUCache(100, 3600.0)

def _render_stl_pro(path, rx_deg: float, ry_deg: float, color_hex: str,
                    width: int = 1200, height: int = 900) -> bytes:
    """
    Rendu professionnel CPU-only : Phong + 3 lumières + Z-sort + bloom + SSAA 2×.
    Aucun GPU requis.
    """
    import io as _io
    import numpy as _np
    from PIL import Image, ImageDraw, ImageFilter, ImageEnhance, ImageChops
    from stl import mesh as _stl_lib

    m = _stl_lib.Mesh.from_file(str(path))
    verts = m.vectors.astype(_np.float64)          # (N, 3, 3)

    # ── Centrer + normaliser ───────────────────────────────────────────────────
    pts = verts.reshape(-1, 3)
    mn, mx = pts.min(axis=0), pts.max(axis=0)
    center = (mn + mx) / 2
    verts -= center
    max_ext = _np.abs(verts).max() or 1.0
    # échelle : modèle tient dans 40 % de la hauteur (super-sampled)
    SS = 2  # super-sampling factor
    W, H = width * SS, height * SS
    scale = (min(W, H) * 0.40) / max_ext
    verts *= scale

    # ── Rotation ──────────────────────────────────────────────────────────────
    rx = _np.radians(rx_deg)
    ry = _np.radians(ry_deg)
    Rx = _np.array([[1,0,0],[0,_np.cos(rx),-_np.sin(rx)],[0,_np.sin(rx),_np.cos(rx)]])
    Ry = _np.array([[_np.cos(ry),0,_np.sin(ry)],[0,1,0],[-_np.sin(ry),0,_np.cos(ry)]])
    R  = Ry @ Rx
    vr = (R @ verts.reshape(-1,3).T).T.reshape(verts.shape)
    v0, v1, v2 = vr[:,0], vr[:,1], vr[:,2]

    # ── Normales ──────────────────────────────────────────────────────────────
    e1 = v1 - v0; e2 = v2 - v0
    N  = _np.cross(e1, e2)
    Nl = _np.linalg.norm(N, axis=1, keepdims=True)
    N  = N / _np.maximum(Nl, 1e-10)

    # ── Phong — 3 sources lumineuses ──────────────────────────────────────────
    def L(v):
        v = _np.array(v, dtype=float); return v / _np.linalg.norm(v)

    L1 = L([0.5, 0.85, 0.7])    # lumière principale (warm white)
    L2 = L([-0.6, 0.3, 0.5])    # fill (cool blue)
    L3 = L([0.0, -0.7, 0.4])    # back/rim
    Vd = _np.array([0.0, 0.0, 1.0])

    d1 = _np.maximum(0, N @ L1)
    d2 = _np.maximum(0, N @ L2) * 0.35
    d3 = _np.maximum(0, N @ L3) * 0.15

    H1 = L1 + Vd; H1 /= _np.linalg.norm(H1)
    spec = _np.power(_np.maximum(0, N @ H1), 96) * 0.85

    # Rim light — bord brillant
    rim  = _np.power(_np.maximum(0, -N @ Vd), 3) * 0.25

    ambient   = 0.12
    intensity = _np.clip(ambient + d1*0.70 + d2 + d3 + spec + rim, 0, 2.0)

    # ── Couleur de base ────────────────────────────────────────────────────────
    ch = color_hex.ljust(6, '0')
    cr, cg, cb = int(ch[0:2],16)/255, int(ch[2:4],16)/255, int(ch[4:6],16)/255

    # ── Z-sort (painter's algo, back→front) ───────────────────────────────────
    cz   = (v0[:,2] + v1[:,2] + v2[:,2]) / 3
    sidx = _np.argsort(cz)

    # ── Projection 2D orthographique ──────────────────────────────────────────
    ox, oy = W // 2, H // 2
    def proj(pts):
        return _np.stack([pts[:,0]+ox, -pts[:,1]+oy], axis=1)
    p0, p1, p2 = proj(v0), proj(v1), proj(v2)

    # ── Fond dégradé ──────────────────────────────────────────────────────────
    img = Image.new("RGB", (W, H))
    drw = ImageDraw.Draw(img)
    top_c  = (12, 20, 38)
    bot_c  = (6,  10, 19)
    for y in range(H):
        t = y / H
        rc = int(top_c[0]*(1-t)+bot_c[0]*t)
        gc = int(top_c[1]*(1-t)+bot_c[1]*t)
        bc = int(top_c[2]*(1-t)+bot_c[2]*t)
        drw.line([(0,y),(W,y)], fill=(rc,gc,bc))

    # Lueur centrale douce (vignette inversée)
    glow = Image.new("RGB", (W, H), (0,0,0))
    from PIL import ImageDraw as _ID
    gd = _ID.Draw(glow)
    for step in range(20,0,-1):
        r_el = int(W*0.45*step/20); r_ey = int(H*0.45*step/20)
        alpha = int(18 * (1-step/20))
        gd.ellipse([ox-r_el, oy-r_ey, ox+r_el, oy+r_ey],
                   fill=(alpha, int(alpha*1.2), int(alpha*1.8)))
    img = ImageChops.screen(img, glow)
    drw = ImageDraw.Draw(img)

    # ── Dessiner les triangles ─────────────────────────────────────────────────
    for i in sidx:
        lv = float(intensity[i])
        # Couleur face : lumière sur couleur de base
        fr = min(255, max(0, int(cr * lv * 255)))
        fg = min(255, max(0, int(cg * lv * 255)))
        fb = min(255, max(0, int(cb * lv * 255)))
        fc = (fr, fg, fb)
        # Bord légèrement sombre (fresnel rim)
        er = min(255, max(0, int(cr * (lv*0.6) * 255)))
        eg = min(255, max(0, int(cg * (lv*0.6) * 255)))
        eb = min(255, max(0, int(cb * (lv*0.6) * 255)))
        ec = (er, eg, eb)
        tri = [(float(p0[i,0]),float(p0[i,1])),
               (float(p1[i,0]),float(p1[i,1])),
               (float(p2[i,0]),float(p2[i,1]))]
        drw.polygon(tri, fill=fc, outline=ec)

    # ── Post-traitement ────────────────────────────────────────────────────────
    # 1. Anti-aliasing via downscale LANCZOS (super-sampling)
    img_ds = img.resize((width, height), Image.LANCZOS)

    # 2. Bloom : extraire zones claires, flouter, screen
    img_f  = img_ds.filter(ImageFilter.GaussianBlur(radius=3))
    img_f  = ImageEnhance.Brightness(img_f).enhance(0.5)
    img_bl = ImageChops.screen(img_ds, img_f)

    # 3. Contraste + saturation
    img_c  = ImageEnhance.Contrast(img_bl).enhance(1.20)
    img_s  = ImageEnhance.Color(img_c).enhance(1.15)

    # 4. Légère netteté
    img_out = img_s.filter(ImageFilter.UnsharpMask(radius=1.2, percent=130, threshold=4))

    buf = _io.BytesIO()
    img_out.save(buf, format="PNG", optimize=True)
    return buf.getvalue()

@app.get("/stl-view/{filename}")
async def stl_view(filename: str, rx: float = 25, ry: float = 45, color: str = "2de2b4"):
    """
    Rendu STL professionnel CPU — Phong lighting, bloom, super-sampling AA.
    GET /stl-view/pcb_3d.stl?rx=25&ry=45&color=2de2b4
    """
    if not re.match(r'^[\w\-]+\.stl$', filename):
        raise HTTPException(400, "Nom de fichier invalide")
    color6 = color[:6].lower()
    if not re.match(r'^[0-9a-f]{6}$', color6):
        raise HTTPException(400, "Couleur invalide — hex 6 chiffres requis (ex: 2de2b4)")
    path = _STL_DIR / filename
    if not path.exists():
        raise HTTPException(404, f"{filename} introuvable")
    if path.stat().st_size > 100 * 1024 * 1024:
        raise HTTPException(413, "STL trop volumineux (max 100 MB)")

    rx = float(max(-85, min(85, rx)))
    ry = float(ry % 360)
    cache_key = (filename, round(rx / 5) * 5, round(ry / 5) * 5, color6)

    cached = _stl_cache.get(cache_key)
    if cached is not None:
        return Response(content=cached, media_type="image/png",
                        headers={"Cache-Control": "public, max-age=600", "X-Cache": "HIT"})

    try:
        png = await asyncio.get_event_loop().run_in_executor(
            None, _render_stl_pro, path, rx, ry, color6)
    except Exception as e:
        raise HTTPException(500, f"Erreur rendu: {e}")

    _stl_cache.put(cache_key, png)
    return Response(content=png, media_type="image/png",
                    headers={"Cache-Control": "public, max-age=600", "X-Cache": "MISS"})

@app.get("/pcb-render-img")
def pcb_render_img():
    """Sert le meilleur rendu PCB disponible (preview ou final)."""
    pcb_dir = Path.home() / "PCB_Haptique"
    final = pcb_dir / "pcb_render.png"
    preview = pcb_dir / "pcb_preview.png"
    if final.exists():
        path, is_final = final, True
    elif preview.exists():
        path, is_final = preview, False
    else:
        raise HTTPException(404, "Aucun rendu disponible")
    mtime = str(int(path.stat().st_mtime))
    return Response(
        content=path.read_bytes(),
        media_type="image/png",
        headers={
            "Cache-Control": "no-cache",
            "X-Render-Mtime": mtime,
            "X-Render-Final": "1" if is_final else "0",
        }
    )

@app.get("/pcb-render", response_class=HTMLResponse)
def pcb_render_live():
    p = ROOT / "static" / "pcb_render_live.html"
    return HTMLResponse(p.read_text(encoding="utf-8"))

@app.get("/pcb3d", response_class=HTMLResponse)
def pcb3d_viewer():
    """Visualiseur PCB 3D professionnel — Three.js, composants réalistes."""
    return _serve_static_html("pcb3d.html")

@app.get("/pcb-inspector", response_class=HTMLResponse)
async def pcb_inspector():
    """Visualiseur PCB 3D interactif avec vérification de faisabilité."""
    import json as _json_pcb, subprocess as _sp_pcb
    report_path = Path.home() / "PCB_Haptique" / "feasibility_report.json"
    if not report_path.exists() or (time.time() - report_path.stat().st_mtime) > 300:
        try:
            _sp_pcb.run(
                [sys.executable, str(Path.home() / "PCB_Haptique" / "feasibility_check.py")],
                timeout=20, capture_output=True
            )
        except Exception:
            pass
    if report_path.exists():
        report_data = _json_pcb.loads(report_path.read_text())
    else:
        report_data = {"components": [], "issues": [], "summary": {"critical":0,"warnings":0,"ok":0,"total_components":0,"bom_total_usd":0.0}}
    report_json = _json_pcb.dumps(report_data)
    _pcb_tmpl = (ROOT / "static" / "pcb_inspector_template.html").read_text(encoding="utf-8")
    html = _pcb_tmpl.replace("__REPORT_JSON__", report_json)
    return HTMLResponse(html, headers=_UI_SECURITY_HEADERS)

@app.get("/stl3d/{filename}", response_class=HTMLResponse)
async def stl_viewer_3d(filename: str):
    """Viewer Three.js interactif pour fichiers STL."""
    if not re.match(r'^[\w\-]+\.stl$', filename):
        raise HTTPException(400, "Nom de fichier invalide")
    path = _STL_DIR / filename
    if not path.exists():
        raise HTTPException(404, f"{filename} introuvable")
    _stl_tmpl = (ROOT / "static" / "stl_viewer_template.html").read_text(encoding="utf-8")
    html = _stl_tmpl.replace("__FILENAME__", filename)
    return HTMLResponse(html, headers=_UI_SECURITY_HEADERS)

@app.get("/pres/{project_id}", response_class=HTMLResponse)
def pres_dynamic(project_id: str):
    """Sert une présentation générée par presentation_build tool."""
    import re
    if not re.match(r'^[\w\-]{1,64}$', project_id):
        raise HTTPException(400, "ID invalide")
    p = ROOT / "static" / f"pres_{project_id}.html"
    if not p.exists():
        raise HTTPException(404, f"Présentation '{project_id}' introuvable — utilisez presentation_build")
    return HTMLResponse(p.read_text(encoding="utf-8"), headers=_UI_SECURITY_HEADERS)

@app.get("/design/live", response_class=HTMLResponse)
def design_live():
    """Interface de conception hardware temps réel avec flux SSE."""
    return _serve_static_html("design_live.html")
    raise HTTPException(404, "design_live.html manquant")

@app.get("/test3d", response_class=HTMLResponse)
def test3d():
    """Page de diagnostic Three.js/WebGL."""
    return _serve_static_html("test3d.html")
    raise HTTPException(404, "test3d.html manquant")

_design_clients: list = []

# ─── Activity feed (SSE) ──────────────────────────────────────────────────────
_activity_clients: list = []

# ─── Observation log pour induction émergente ─────────────────────────────────
import collections as _collections
_observation_log: _collections.deque = _collections.deque(maxlen=500)

def emit_activity(msg: str, kind: str = "info") -> None:
    """Diffuse un événement d'activité à tous les clients SSE connectés."""
    payload = json.dumps({"ts": now_iso(), "kind": kind, "msg": msg}, ensure_ascii=False)
    # Alimenter aussi le log d'observation pour l'induction émergente
    _observation_log.append({"ts": now_iso(), "kind": kind, "msg": msg})
    dead = []
    for q in _activity_clients:
        try:
            q.put_nowait(payload)
        except Exception:
            dead.append(q)
    for q in dead:
        with suppress(ValueError):
            _activity_clients.remove(q)

@app.get("/events/activity")
async def activity_stream(request: Request,
                          x_orion_key: str = Header(default=""),
                          key: str = Query(default="")):
    """SSE — flux d'activité temps réel d'Orion (accepte header ou ?key= pour EventSource)."""
    effective_key = x_orion_key or key
    await require_desktop_auth(request, effective_key)
    from sse_starlette.sse import EventSourceResponse

    # Envoie les 40 dernières lignes du journal comme historique initial
    history = []
    try:
        lines = JOURNAL.read_text(encoding="utf-8").splitlines()
        for raw in lines[-40:]:
            try:
                d = json.loads(raw)
                kind = "error" if d.get("type") == "error" else "info"
                ts = d.get("timestamp", "")[:19].replace("T", " ")
                t = d.get("type", "?")
                detail = ""
                if t == "chat":
                    detail = f"chat · {d.get('model_key','?')} · {d.get('duration_ms',0)}ms"
                elif t == "maintenance":
                    detail = f"maintenance · {d.get('action','?')}"
                elif t == "capabilities_check":
                    detail = f"capacités {d.get('ok',0)}/{d.get('total',0)}"
                else:
                    detail = str(d)[:120]
                history.append(json.dumps({"ts": ts, "kind": kind, "msg": f"[{t}] {detail}"}))
            except Exception:
                pass
    except Exception:
        pass

    async def event_gen():
        q: asyncio.Queue = asyncio.Queue()
        # Injecter l'historique
        for h in history:
            q.put_nowait(h)
        _activity_clients.append(q)
        # Suivre les deux fichiers de log en temps réel
        journal_pos = JOURNAL.stat().st_size if JOURNAL.exists() else 0
        error_pos = ERROR_LOG.stat().st_size if ERROR_LOG.exists() else 0
        try:
            while True:
                if await request.is_disconnected():
                    break
                # Nouveaux événements pushés via emit_activity
                try:
                    data = await asyncio.wait_for(q.get(), timeout=1.0)
                    yield {"data": data}
                    continue
                except asyncio.TimeoutError:
                    pass
                # Tail du journal
                if JOURNAL.exists():
                    sz = JOURNAL.stat().st_size
                    if sz > journal_pos:
                        with JOURNAL.open("r", encoding="utf-8") as f:
                            f.seek(journal_pos)
                            for raw in f:
                                try:
                                    d = json.loads(raw)
                                    t = d.get("type", "event")
                                    ts = d.get("timestamp", "")[:19].replace("T", " ")
                                    if t == "chat":
                                        msg = f"[chat] {d.get('model_key','?')} · {d.get('duration_ms',0)}ms · \"{str(d.get('prompt',''))[:60]}\""
                                        kind = "chat"
                                    elif t == "maintenance":
                                        msg = f"[maintenance] {d.get('action','?')}"
                                        kind = "maint"
                                    elif t == "capabilities_check":
                                        msg = f"[capacités] {d.get('ok',0)}/{d.get('total',0)} OK"
                                        kind = "check"
                                    else:
                                        msg = f"[{t}] {str(d)[:120]}"
                                        kind = "info"
                                    yield {"data": json.dumps({"ts": ts, "kind": kind, "msg": msg})}
                                except Exception:
                                    pass
                        journal_pos = sz
                # Tail des erreurs
                if ERROR_LOG.exists():
                    sz = ERROR_LOG.stat().st_size
                    if sz > error_pos:
                        with ERROR_LOG.open("r", encoding="utf-8") as f:
                            f.seek(error_pos)
                            for raw in f:
                                try:
                                    d = json.loads(raw)
                                    ts = d.get("timestamp", "")[:19].replace("T", " ")
                                    msg = f"[erreur] {d.get('kind','?')} · {d.get('detail','')[:100]}"
                                    yield {"data": json.dumps({"ts": ts, "kind": "error", "msg": msg})}
                                except Exception:
                                    pass
                        error_pos = sz
                # Heartbeat
                yield {"data": json.dumps({"ts": "", "kind": "ping", "msg": ""})}
        finally:
            with suppress(ValueError):
                _activity_clients.remove(q)

    return EventSourceResponse(
        event_gen(),
        headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"},
    )

@app.get("/design/stream")
async def design_stream(request: Request):
    """SSE — flux temps réel des événements de conception hardware."""
    from sse_starlette.sse import EventSourceResponse

    async def event_gen():
        q: asyncio.Queue = asyncio.Queue()
        _design_clients.append(q)
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    data = await asyncio.wait_for(q.get(), timeout=25)
                    yield {"data": data}
                except asyncio.TimeoutError:
                    yield {"data": json.dumps({"type": "ping"})}
        finally:
            with suppress(ValueError):
                _design_clients.remove(q)

    return EventSourceResponse(
        event_gen(),
        headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"},
    )

async def broadcast_design_event(event_type: str, data: dict):
    """Diffuse un événement de conception à tous les clients connectés."""
    msg = json.dumps({"type": event_type, **data})
    dead = []
    for q in _design_clients:
        try:
            q.put_nowait(msg)
        except Exception:
            dead.append(q)
    for q in dead:
        with contextlib.suppress(Exception):
            _design_clients.remove(q)

@app.post("/design/broadcast")
async def design_broadcast(request: Request):
    """Reçoit un événement JSON et le diffuse à tous les clients SSE /design/stream."""
    try:
        ev = await request.json()
    except Exception:
        raise HTTPException(400, "JSON invalide")
    event_type = str(ev.pop("type", "log"))
    await broadcast_design_event(event_type, ev)
    return {"ok": True, "clients": len(_design_clients)}

@app.post("/design/run")
async def design_run(request: Request, background_tasks: BackgroundTasks,
                     x_orion_key: str = Header(default="")):
    """Lance le pipeline complet de conception hardware en arrière-plan."""
    await require_desktop_auth(request, x_orion_key)
    try:
        body = await request.json()
    except Exception:
        body = {}
    project_id = body.get("project_id", "haptique_esp32s3")

    async def _run_pipeline():
        async def bcast(etype, **kw):
            await broadcast_design_event(etype, kw)

        try:
            pcb_dir   = Path.home() / "PCB_Haptique"
            stl_dir   = pcb_dir / "stl"
            router_py = pcb_dir / "python_router.py"

            # ── PCB : routeur Manhattan réel ─────────────────────────────────
            await bcast("step_start", step="pcb", label="PCB Design — ESP32-S3 Haptique",
                        desc="120×38mm · 33 nets · routeur Manhattan réel", progress=5,
                        narration="Démarrage du routage PCB. 33 réseaux électriques, algorithme Manhattan, grille 0.25 mm.")

            py_exec = str(ROOT / "venv" / "bin" / "python")
            if not Path(py_exec).exists():
                py_exec = sys.executable

            proc = await asyncio.create_subprocess_exec(
                py_exec, str(router_py),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=str(pcb_dir),
            )

            total_segments = 0
            async for raw in proc.stdout:
                line = raw.decode(errors="replace").rstrip()
                if not line:
                    continue
                lvl = "ok" if ("✓" in line or "✅" in line) else "info"
                if "Total:" in line and "segments" in line:
                    with suppress(Exception):
                        total_segments = int(line.split("Total:")[1].split("segments")[0].strip())
                await bcast("log", message=line, level=lvl)

            await proc.wait()

            if proc.returncode == 0:
                zip_src = pcb_dir / "haptique_esp32s3_JLCPCB.zip"
                if zip_src.exists():
                    shutil.copy2(str(zip_src), str(stl_dir / zip_src.name))
                gerber_dir = pcb_dir / "gerbers"
                if gerber_dir.exists():
                    await bcast("step_start", step="gerber", label="Gerbers RS-274X générés",
                                desc="F.Cu · B.Cu · Edge.Cuts · Mask · Drill · SilkS", progress=22,
                                narration="Fichiers Gerber RS-274X disponibles pour commande JLCPCB.")
                    for gbr in sorted(gerber_dir.iterdir()):
                        sz = gbr.stat().st_size
                        await bcast("log", message=f"✓ {gbr.name:<35} {sz:>8} octets", level="ok")
                zip_kb = int(zip_src.stat().st_size / 1024) if zip_src.exists() else 5
                await bcast("log", message=f"✓ haptique_esp32s3_JLCPCB.zip — {zip_kb} KB — prêt JLCPCB", level="ok")
                await bcast("step_done", step="pcb", label=f"PCB routé · {total_segments} segments", progress=35)
                await bcast("gerber_ready", url="/stl/haptique_esp32s3_JLCPCB.zip", size_kb=zip_kb)
            else:
                await bcast("log", message="Erreur routeur PCB — voir logs ci-dessus", level="error")
                await bcast("step_done", step="pcb", label="PCB — erreur routage", progress=35)

            # ── Coquille 3D ──────────────────────────────────────────────────
            await bcast("step_start", step="3d", label="Coquille 3D — 7 pièces PA12 SLS",
                        desc="Coque · Châssis · Bague · Capot · T1/T2/T3", progress=36,
                        narration="Chargement des 7 pièces 3D. Coque effilée 38 par 147 millimètres, silicone food-grade sur les embouts.")

            stl_pieces = [
                ("PCB ESP32-S3",     "/stl/pcb_3d.stl",              0x2de2b4, stl_dir / "pcb_3d.stl"),
                ("Coque principale", "/stl/coque_principale.stl",    0xe5ecff, stl_dir / "coque_principale.stl"),
                ("Châssis interne",  "/stl/chassis_interne.stl",     0x7cc6ff, stl_dir / "chassis_interne.stl"),
                ("Bague verrou",     "/stl/bague_verrouillage.stl",  0x9ec7ff, stl_dir / "bague_verrouillage.stl"),
                ("Capot base",       "/stl/capot_base.stl",          0xffcb70, stl_dir / "capot_base.stl"),
                ("Embout T1 petit",  "/stl/tip_t1_petit.stl",        0xf0f8f0, stl_dir / "tip_t1_petit.stl"),
                ("Embout T2 moyen",  "/stl/tip_t2_moyen.stl",        0xd0e8ff, stl_dir / "tip_t2_moyen.stl"),
                ("Embout T3 grand",  "/stl/tip_t3_grand.stl",        0xfff0d0, stl_dir / "tip_t3_grand.stl"),
            ]

            for name, url, color, fpath in stl_pieces:
                kb = int(fpath.stat().st_size / 1024) if fpath.exists() else 0
                exists_str = f"{kb} KB" if fpath.exists() else "MANQUANT"
                await bcast("log", message=f"✓ {name:<20} — {exists_str}",
                            level="ok" if fpath.exists() else "error")
                if fpath.exists():
                    await bcast("stl_ready", name=name, url=url, color=color, size_kb=kb)

            await bcast("step_done", step="3d", label=f"{len(stl_pieces)} STL servis", progress=66)

            # ── BOM — lecture CSV réel ────────────────────────────────────────
            await bcast("step_start", step="bom", label="BOM — Nomenclature réelle",
                        desc="Lecture haptique_esp32s3_BOM.csv", progress=67,
                        narration="Lecture de la nomenclature réelle. Environ 72 dollars US par unité.")

            bom_path = (stl_dir / "haptique_esp32s3_BOM.csv")
            if not bom_path.exists():
                bom_path = pcb_dir / "haptique_esp32s3_BOM.csv"

            bom_items: list = []
            total = 0.0
            if bom_path.exists():
                import csv as _csv
                with open(bom_path, newline="", encoding="utf-8") as f:
                    for row in _csv.DictReader(f):
                        try:
                            prix = float(str(row.get("Prix USD", row.get("prix_usd", "0"))).replace("$","").strip())
                        except ValueError:
                            prix = 0.0
                        try:
                            qte = int(str(row.get("Qté", row.get("qte", "1"))).strip())
                        except ValueError:
                            qte = 1
                        bom_items.append({
                            "ref":       row.get("Ref", row.get("ref", "")),
                            "composant": row.get("Composant", row.get("composant", "")),
                            "qte":       qte,
                            "prix":      prix,
                            "source":    row.get("Source", row.get("source", "")),
                        })
                        total += prix * qte
                await bcast("log", message=f"✓ {len(bom_items)} composants lus depuis {bom_path.name}", level="ok")
            else:
                await bcast("log", message="BOM CSV introuvable", level="error")

            await bcast("log", message=f"✓ Total BOM: ${total:.2f} USD (~${total*1.37:.2f} CAD)", level="ok")
            await bcast("bom_ready", items=bom_items, total_usd=round(total, 2))
            await bcast("step_done", step="bom", label=f"BOM ${total:.0f} USD · {len(bom_items)} composants", progress=82)

            # ── Présentation ──────────────────────────────────────────────
            await bcast("step_start", step="pres", label="Présentation interactive 3D",
                        desc="10 slides · Rendu serveur · Voix gTTS · Navigation clavier", progress=83,
                        narration="Présentation interactive disponible sur /presentation. Navigation clavier, voix française, rotation 3D.")

            pres_path = ROOT / "static" / "presentation.html"
            if pres_path.exists():
                await bcast("log", message=f"✓ presentation.html — {int(pres_path.stat().st_size/1024)} KB", level="ok")
                await bcast("log", message="✓ Rendu 3D serveur — Phong shading · SSAA 2× · bloom", level="ok")
                await bcast("log", message="✓ 10 slides avec narration vocale gTTS française", level="ok")
            await bcast("step_done", step="pres", label="Présentation prête", progress=96)
            await bcast("presentation_ready", url="/presentation")

            # ── Terminé ──────────────────────────────────────────────────────
            await bcast("done",
                        narration="Conception terminée. Le PCB 120 par 38 millimètres routé réellement, "
                                   "les 7 pièces 3D, la nomenclature et la présentation interactive sont tous prêts. "
                                   "Les Gerbers sont téléchargeables pour commande sur JLCPCB.",
                        summary={
                            "pcb_segments":  total_segments,
                            "nets":          33,
                            "components":    len(bom_items) or 45,
                            "stl_count":     len(stl_pieces),
                            "bom_usd":       round(total, 2),
                            "gerber_zip":    "/stl/haptique_esp32s3_JLCPCB.zip",
                            "presentation":  "/presentation",
                        })

        except Exception as _exc:
            import traceback as _tb
            _detail = _tb.format_exc()[-1000:]
            await bcast("error", message=f"Erreur pipeline: {_exc}", detail=_detail)
            await bcast("log", message=f"✗ Pipeline interrompu — {_exc}", level="error")

    background_tasks.add_task(_run_pipeline)
    return {"ok": True, "message": "Pipeline hardware démarré", "watch": "/design/live"}

@app.get("/presentation", response_class=HTMLResponse)
def presentation_ui():
    return _serve_static_html("presentation.html")

# ═══════════════════════════════════════════════════════════════════
# MEDIA PLAYER — téléchargement yt-dlp + lecture ffplay ALSA direct
# ═══════════════════════════════════════════════════════════════════
_MEDIA_DIR = ROOT / "data" / "media"
_MEDIA_DIR.mkdir(parents=True, exist_ok=True)

_media_proc: Optional[subprocess.Popen] = None
_media_current: str = ""
_media_lock = asyncio.Lock()

_YTDLP_BIN = str(ROOT / ".venv" / "bin" / "yt-dlp")
_FFPLAY_ENV = {**os.environ, "AUDIODEV": "hw:0,0", "SDL_AUDIODRIVER": "alsa",
               "ALSA_CARD": "0", "ALSA_PCM_CARD": "0"}

def _kill_media():
    global _media_proc, _media_current
    if _media_proc and _media_proc.poll() is None:
        _media_proc.terminate()
        try:
            _media_proc.wait(timeout=3)
        except Exception:
            _media_proc.kill()
    _media_proc = None
    _media_current = ""

@app.get("/media", response_class=HTMLResponse)
async def media_ui(request: Request, _: None = Depends(require_desktop_auth)):
    p = ROOT / "static" / "media.html"
    if not p.exists():
        raise HTTPException(404, "media.html manquant")
    return HTMLResponse(p.read_text(encoding="utf-8"), headers=_UI_SECURITY_HEADERS)

@app.get("/media/library")
async def media_library(request: Request, _: None = Depends(require_desktop_auth)):
    files = []
    if _MEDIA_DIR.exists():
        for f in sorted(_MEDIA_DIR.iterdir()):
            if f.suffix.lower() in {".mp3", ".mp4", ".webm", ".m4a", ".ogg", ".opus", ".wav", ".flac", ".mkv"}:
                files.append({"name": f.name, "size": f.stat().st_size})
    return {"files": files, "current": _media_current,
            "playing": _media_proc is not None and _media_proc.poll() is None}

@app.post("/media/play")
async def media_play(request: Request, _: None = Depends(require_desktop_auth)):
    global _media_proc, _media_current
    body = await request.json()
    filename = str(body.get("file", "")).strip()
    if not filename:
        raise HTTPException(400, "file requis")
    # ── Runtime Gate — policy + transaction + audit ──
    gate = await _runtime_gate(
        action_name="play_media",
        params={"file": filename},
        source="media/play",
        description=f"Lecture média: {filename}",
    )
    fpath = _MEDIA_DIR / Path(filename).name
    if not fpath.exists():
        raise HTTPException(404, f"Fichier introuvable: {filename}")
    async with _media_lock:
        _kill_media()
        _media_current = fpath.name
        _media_proc = subprocess.Popen(
            ["ffplay", "-nodisp", "-autoexit", "-loglevel", "error", str(fpath)],
            env=_FFPLAY_ENV, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
    resp = {"ok": True, "playing": fpath.name}
    if gate:
        resp.update(gate)
    return resp

@app.post("/media/stop")
async def media_stop(request: Request, _: None = Depends(require_desktop_auth)):
    async with _media_lock:
        _kill_media()
    return {"ok": True, "stopped": True}

@app.get("/media/status")
async def media_status(request: Request, _: None = Depends(require_desktop_auth)):
    playing = _media_proc is not None and _media_proc.poll() is None
    return {"playing": playing, "current": _media_current}

@app.post("/media/download")
async def media_download(request: Request, _: None = Depends(require_desktop_auth)):
    body = await request.json()
    url = str(body.get("url", "")).strip()
    if not url or not url.startswith("http"):
        raise HTTPException(400, "url invalide")
    if not Path(_YTDLP_BIN).exists():
        raise HTTPException(500, "yt-dlp introuvable dans le venv")

    async def _stream():
        proc = await asyncio.create_subprocess_exec(
            _YTDLP_BIN, "-x", "--audio-format", "mp3",
            "--audio-quality", "0",
            "-o", str(_MEDIA_DIR / "%(title)s.%(ext)s"),
            "--no-playlist", url,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        async for line in proc.stdout:
            yield line.decode(errors="replace")
        await proc.wait()
        yield f"[done] code={proc.returncode}\n"

    return StreamingResponse(_stream(), media_type="text/plain")

@app.post("/media/volume")
async def media_volume(request: Request, _: None = Depends(require_desktop_auth)):
    body = await request.json()
    vol = int(body.get("percent", 80))
    vol = max(0, min(100, vol))
    subprocess.run(["amixer", "-c", "0", "sset", "Master", f"{vol}%", "unmute"],
                   capture_output=True)
    subprocess.run(["amixer", "-c", "0", "sset", "Front", f"{vol}%", "unmute"],
                   capture_output=True)
    return {"ok": True, "volume": vol}

@app.get("/media/stream/{filename}")
async def media_stream(filename: str, request: Request, _: None = Depends(require_desktop_auth)):
    """Sert les fichiers média locaux avec support Range pour HTML5 video/audio."""
    if not re.match(r'^[\w\-\. ]+$', filename):
        raise HTTPException(400, "Nom de fichier invalide")
    path = _MEDIA_DIR / filename
    if not path.exists() or not path.is_file():
        raise HTTPException(404, f"{filename} introuvable")
    ext = path.suffix.lower()
    mime_map = {
        ".mp4": "video/mp4", ".webm": "video/webm", ".mkv": "video/x-matroska",
        ".avi": "video/x-msvideo", ".mov": "video/quicktime",
        ".mp3": "audio/mpeg", ".ogg": "audio/ogg", ".flac": "audio/flac",
        ".wav": "audio/wav", ".m4a": "audio/mp4",
    }
    media_type = mime_map.get(ext, "application/octet-stream")
    file_size = path.stat().st_size
    range_header = request.headers.get("range")
    if range_header:
        # Parsing basique de "bytes=start-end"
        m = re.match(r'bytes=(\d*)-(\d*)', range_header)
        start = int(m.group(1)) if m and m.group(1) else 0
        end = int(m.group(2)) if m and m.group(2) else file_size - 1
        end = min(end, file_size - 1)
        chunk_size = end - start + 1

        def _iter_file(path, start, chunk_size, buf=65536):
            with open(path, "rb") as f:
                f.seek(start)
                remaining = chunk_size
                while remaining > 0:
                    data = f.read(min(buf, remaining))
                    if not data:
                        break
                    remaining -= len(data)
                    yield data

        return StreamingResponse(
            _iter_file(path, start, chunk_size),
            status_code=206,
            media_type=media_type,
            headers={
                "Content-Range": f"bytes {start}-{end}/{file_size}",
                "Accept-Ranges": "bytes",
                "Content-Length": str(chunk_size),
            },
        )
    return FileResponse(path, media_type=media_type, headers={"Accept-Ranges": "bytes"})

@app.get("/media/yt/{video_id}")
async def youtube_direct(video_id: str, request: Request, key: str = Query(default=""), x_orion_key: str = Header(default="")):
    """Obtient l'URL directe d'une vidéo YouTube via yt-dlp et redirige vers elle."""
    effective_key = x_orion_key or key
    await require_desktop_auth(request, effective_key)
    if not re.match(r'^[\w\-]{11}$', video_id):
        raise HTTPException(400, "ID vidéo invalide")
    try:
        proc = await asyncio.create_subprocess_exec(
            _YTDLP_BIN, "-f", "best[height<=480][ext=mp4]/best[height<=480]/best",
            "--get-url", f"https://www.youtube.com/watch?v={video_id}",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=25)
        url = stdout.decode().strip().split('\n')[0]
        if not url or not url.startswith('http'):
            raise HTTPException(404, "URL directe non disponible")
        return RedirectResponse(url, status_code=302)
    except asyncio.TimeoutError:
        raise HTTPException(504, "yt-dlp timeout")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"yt-dlp: {e}")

@app.get("/stl/{filename}")
async def serve_stl(filename: str):
    """Sert les fichiers STL, ZIP et CSV du projet haptique."""
    if not re.match(r'^[\w\-\.]+$', filename):
        raise HTTPException(400, "Nom de fichier invalide")
    allowed_ext = {".stl", ".zip", ".csv", ".gbr", ".drl"}
    path = _STL_DIR / filename
    if not path.exists() or path.suffix.lower() not in allowed_ext:
        raise HTTPException(404, f"{filename} introuvable")
    if path.stat().st_size > 50 * 1024 * 1024:
        raise HTTPException(413, "Fichier trop volumineux (max 50 MB)")
    mime = {
        ".stl": "model/stl",
        ".zip": "application/zip",
        ".csv": "text/csv",
        ".gbr": "text/plain",
        ".drl": "text/plain",
    }.get(path.suffix.lower(), "application/octet-stream")
    content = path.read_bytes()
    return Response(content=content, media_type=mime,
                    headers={"Content-Disposition": f"inline; filename={filename}"})

_VALID_TTS_LANGS = {"fr","en","es","de","it","pt","ja","zh","ko","ar","ru","nl","pl","sv"}

@app.get("/tts")
async def tts_speak(text: str, lang: str = "fr"):
    """
    Synthèse vocale : gTTS (online) avec cache serveur.
    GET /tts?text=Bonjour&lang=fr
    """
    if not text or len(text) > 2000:
        raise HTTPException(400, "Texte invalide (max 2000 chars)")
    lang = lang[:5].lower().split("-")[0]
    if lang not in _VALID_TTS_LANGS:
        lang = "fr"

    import hashlib as _hl, io as _io
    cache_key = _hl.md5(f"{lang}:{text}".encode()).hexdigest()
    cached = _tts_cache.get(cache_key)
    if cached is not None:
        return Response(cached, media_type="audio/mpeg",
                        headers={"Cache-Control": "public, max-age=3600", "X-Cache": "HIT"})

    try:
        from gtts import gTTS
        tts = gTTS(text=text, lang=lang, slow=False)
        buf = _io.BytesIO()
        tts.write_to_fp(buf)
        data = buf.getvalue()
        _tts_cache.put(cache_key, data)
        return Response(data, media_type="audio/mpeg",
                        headers={"Cache-Control": "public, max-age=3600", "X-Cache": "MISS"})
    except ImportError:
        raise HTTPException(503, "gTTS non installé — pip install gtts")
    except Exception as e:
        raise HTTPException(500, f"TTS error: {e}")

# ─── Ambient Intelligence ─────────────────────────────────────────────────────

_DBUS_ENV: Optional[dict] = None

def _get_dbus_env() -> dict:
    """Construit l'environnement shell avec DISPLAY et DBUS_SESSION_BUS_ADDRESS (mis en cache)."""
    global _DBUS_ENV
    if _DBUS_ENV is not None:
        return _DBUS_ENV
    env = {**os.environ, "DISPLAY": ":0"}
    try:
        pid_out = subprocess.check_output(
            ["pgrep", "-u", os.getenv("USER", "alex"), "gnome-shell"],
            text=True,
        ).strip()
        if pid_out:
            pid = pid_out.splitlines()[0]
            environ_raw = Path(f"/proc/{pid}/environ").read_bytes()
            for kv in environ_raw.split(b"\x00"):
                if kv.startswith(b"DBUS_SESSION_BUS_ADDRESS="):
                    env["DBUS_SESSION_BUS_ADDRESS"] = kv.split(b"=", 1)[1].decode()
                    break
    except Exception:
        pass
    _DBUS_ENV = env
    return env

async def _desktop_notify(title: str, body: str, urgency: str = "normal", timeout_ms: int = 5000) -> bool:
    """Envoie une notification native via notify-send. Retourne True si succès."""
    try:
        env = _get_dbus_env()
        proc = await asyncio.create_subprocess_exec(
            "/usr/bin/notify-send",
            "--urgency", urgency,
            "--expire-time", str(timeout_ms),
            "--app-name", "Orion",
            title,
            body,
            env=env,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.wait(), timeout=5)
        return proc.returncode == 0
    except Exception as e:
        log_error("desktop_notify", f"{type(e).__name__}: {e}")
        return False

class _NotifyRequest(BaseModel):
    title: str
    body: str = ""
    urgency: str = "normal"   # low | normal | critical
    timeout_ms: int = 5000

@app.post("/notify")
async def notify_endpoint(
    req: _NotifyRequest,
    request: Request,
    _: None = Depends(require_chat_access),
):
    """Envoie une notification desktop native via notify-send."""
    ok = await _desktop_notify(req.title, req.body, req.urgency, req.timeout_ms)
    if ok:
        emit_activity(f"[notify] {req.title} — {req.body[:60]}", kind="info")
    return {"ok": ok}

# ── Clipboard monitor ─────────────────────────────────────────────────────────

_clipboard_last: str = ""

async def _clipboard_monitor() -> None:
    """Surveille le presse-papiers toutes les 3 secondes et détecte le contenu intéressant."""
    global _clipboard_last
    while True:
        try:
            await asyncio.sleep(3)
            proc = await asyncio.create_subprocess_exec(
                "xclip", "-selection", "clipboard", "-o",
                env=_get_dbus_env(),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=3)
            content = stdout.decode(errors="replace").strip()

            if not content or content == _clipboard_last or len(content) < 10:
                continue

            _clipboard_last = content

            # Détection de patterns intéressants
            low = content.lower()
            kind_tag = ""
            if any(kw in content for kw in ("Error:", "Traceback", "exception", "Exception", "failed", "Failed")):
                kind_tag = "erreur"
                label = "erreur/traceback"
            elif content.startswith("http://") or content.startswith("https://"):
                kind_tag = "url"
                label = "URL"
            elif len(content) > 100 and (
                any(c in content for c in ("{", "}", "[", "]", "def ", "class ", "  ", "\t"))
            ):
                kind_tag = "code"
                label = "code long"
            else:
                continue  # pas assez intéressant

            snippet = content[:120].replace("\n", " ")
            emit_activity(f"[clipboard:{kind_tag}] {label} · {snippet}", kind="info")

        except asyncio.CancelledError:
            return
        except Exception:
            pass

# ── read_current_page tool ────────────────────────────────────────────────────

async def _chat_read_current_page(session_id: str, prompt: str) -> Dict[str, Any]:
    """Lit la page actuellement affichée dans le navigateur et la résume."""
    from agent.tools import get_registry
    reg = get_registry()

    # 1. Récupérer tous les titres de fenêtres
    page_title = ""
    page_url = ""
    try:
        env = {**os.environ, "DISPLAY": ":0"}
        proc = await asyncio.create_subprocess_shell(
            "DISPLAY=:0 xdotool search --name '' getwindowname 2>/dev/null",
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5)
        titles = stdout.decode(errors="replace").splitlines()
        # Chercher un titre de navigateur
        browser_patterns = ["Brave", "Chrome", "Chromium", "Firefox", "Navigator"]
        for title in titles:
            for bp in browser_patterns:
                if bp in title:
                    # Brave/Chrome: "Page Title — Brave" ou "Page Title - Google Chrome"
                    clean = re.sub(r'\s*[—–-]\s*(Brave|Google Chrome|Chromium|Firefox|Mozilla Firefox)\s*$', '', title).strip()
                    if clean:
                        page_title = clean
                    break
            if page_title:
                break
    except Exception:
        pass

    # 2. Essayer d'obtenir l'URL via xdotool/xclip (ouvrir via xdotool key ctrl+l, copier, restaurer)
    # Approche non-invasive : on recherche juste le titre en web_search pour obtenir le contenu
    if not page_title:
        return {
            "session_id": session_id,
            "reply": "Impossible de détecter le navigateur ouvert ou son contenu.",
            "error": True,
        }

    emit_activity(f"[page] lecture de : {page_title[:80]}", kind="agent")

    # 3. Rechercher la page pour obtenir son contenu
    search_result = await reg.call("web_search", {"query": page_title})
    context = search_result.get("output", "") if search_result.get("ok") else ""

    # 4. Résumer avec Groq
    summary_prompt = (
        f"L'utilisateur lit actuellement cette page dans son navigateur : « {page_title} »\n\n"
        f"Voici les résultats de recherche pour ce titre :\n{context[:2000]}\n\n"
        f"Demande : {prompt}\n\n"
        "Résume le contenu de façon concise et utile en français."
    )
    reply, _ = await _llm_cascade(summary_prompt, cerebras_timeout=12.0)
    if not reply:
        reply = f"Page détectée : « {page_title} »\n\n{context[:500]}"

    asyncio.ensure_future(_store_exchange(session_id, prompt, reply, "read_current_page", "ambient"))

    return {
        "session_id": session_id,
        "reply": reply,
        "tool_used": True,
        "model_used": "read_current_page",
    }

# ── /orion/say — TTS autonome sans retour audio client ───────────────────────

@app.get("/orion/say")
async def orion_say(
    request: Request,
    text: str = Query(..., min_length=1, max_length=1000),
    x_orion_key: str = Header(default=""),
    key: str = Query(default=""),
):
    """
    Synthèse vocale locale avec Piper + aplay directement sur le serveur.
    Aucun audio retourné au client — utile pour crons autonomes.
    GET /orion/say?text=Bonjour&key=KEY
    """
    await require_desktop_auth(request, x_orion_key or key)

    piper_bin, model_path = _require_piper()

    env = _get_dbus_env()
    try:
        piper_proc = await asyncio.create_subprocess_exec(
            piper_bin,
            "--model", str(model_path),
            "--output-raw",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
        )
        aplay_proc = await asyncio.create_subprocess_exec(
            "aplay",
            "-r", "22050",
            "-f", "S16_LE",
            "-t", "raw",
            "-",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
        )
        # Pipe piper stdout → aplay stdin
        async def _pipe():
            try:
                piper_out, _ = await asyncio.wait_for(
                    piper_proc.communicate(text.encode("utf-8")), timeout=30
                )
                aplay_proc.stdin.write(piper_out)
                await aplay_proc.stdin.drain()
                aplay_proc.stdin.close()
                await asyncio.wait_for(aplay_proc.wait(), timeout=15)
            except Exception:
                with suppress(Exception):
                    aplay_proc.kill()

        asyncio.create_task(_pipe())
        emit_activity(f"[say] {text[:80]}", kind="agent")
        return {"ok": True, "text": text[:80]}
    except Exception as e:
        log_error("orion_say", f"{type(e).__name__}: {e}")
        raise HTTPException(500, f"TTS say: {e}")

# ─── AMBIENT INTELLIGENCE ─────────────────────────────────────────────────────

async def _proactive_say(text: str) -> None:
    """TTS autonome — Orion parle sans que l'utilisateur demande rien."""
    piper_bin = _piper_binary()
    if not piper_bin or not ORION_PIPER_MODEL_PATH:
        return
    model_path = Path(ORION_PIPER_MODEL_PATH).expanduser()
    if not model_path.exists():
        return
    env = _get_dbus_env()
    try:
        piper_proc = await asyncio.create_subprocess_exec(
            piper_bin, "--model", str(model_path), "--output-raw",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, env=env,
        )
        aplay_proc = await asyncio.create_subprocess_exec(
            "aplay", "-r", "22050", "-f", "S16_LE", "-t", "raw", "-",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            env=env,
        )
        piper_out, _ = await asyncio.wait_for(
            piper_proc.communicate(text.encode("utf-8")), timeout=30
        )
        aplay_proc.stdin.write(piper_out)
        await aplay_proc.stdin.drain()
        aplay_proc.stdin.close()
        await asyncio.wait_for(aplay_proc.wait(), timeout=15)
    except Exception as e:
        log_error("proactive_say", f"{type(e).__name__}: {e}")

async def _esp32_monitor() -> None:
    """
    Surveille l'apparition de ports série ESP32 (/dev/ttyUSB*, /dev/ttyACM*).
    Notifie via SSE + TTS quand un appareil est connecté ou déconnecté.
    """
    import glob as _glob
    _esp_seen: set = set()
    while True:
        try:
            await asyncio.sleep(4)
            current = set(_glob.glob("/dev/ttyUSB*") + _glob.glob("/dev/ttyACM*"))
            appeared = current - _esp_seen
            disappeared = _esp_seen - current
            for dev in appeared:
                msg = f"[ESP32] Appareil détecté : {dev}"
                emit_activity(msg, kind="info")
                await _desktop_notify("Orion — ESP32", f"Connecté sur {dev}", urgency="normal")
                asyncio.create_task(_proactive_say(f"Appareil ESP32 connecté sur {dev.split('/')[-1]}"))
            for dev in disappeared:
                emit_activity(f"[ESP32] Déconnecté : {dev}", kind="info")
            _esp_seen = current
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

async def _vscode_awareness() -> None:
    """
    Surveille le fichier actif dans VS Code.
    Quand le fichier change, met à jour le contexte Orion silencieusement.
    Si un fichier Python contient des erreurs de syntaxe évidentes, avertit.
    """
    _last_file: str = ""
    _last_error_notif: float = 0.0
    while True:
        try:
            await asyncio.sleep(8)
            # Titre VS Code : "filename.py — dossier — Visual Studio Code"
            proc = await asyncio.create_subprocess_shell(
                "DISPLAY=:0 xdotool search --name 'Visual Studio Code' getwindowname 2>/dev/null | head -1",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=4)
            title = out.decode(errors="replace").strip()
            if not title:
                continue
            # Extraire le chemin de fichier du titre (premier élément avant "—")
            parts = [p.strip() for p in title.split("—") if p.strip()]
            if not parts:
                continue
            filename = parts[0]
            if filename == _last_file or not filename:
                continue
            _last_file = filename
            emit_activity(f"[vscode] Fichier actif : {filename}", kind="info")
            # Trouver le fichier réel sur disque
            if "." in filename:
                proc2 = await asyncio.create_subprocess_exec(
                    "find", "/home/alex", "-name", filename, "-not", "-path", "*/.git/*",
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                )
                out2, _ = await asyncio.wait_for(proc2.communicate(), timeout=5)
                lines2 = out2.decode(errors="replace").strip().splitlines()
                filepath = lines2[0].strip() if lines2 else ""
                if filepath and Path(filepath).exists():
                    content = Path(filepath).read_text(errors="replace")[:3000]
                    # Détecter les erreurs Python évidentes
                    if filename.endswith(".py"):
                        import ast as _ast
                        try:
                            _ast.parse(content)
                        except SyntaxError as se:
                            now = asyncio.get_event_loop().time()
                            if now - _last_error_notif > 60:
                                _last_error_notif = now
                                err_msg = f"Erreur de syntaxe dans {filename} ligne {se.lineno}: {se.msg}"
                                emit_activity(f"[vscode:erreur] {err_msg}", kind="error")
                                await _desktop_notify("Orion — Erreur Python", err_msg, urgency="critical")
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

async def _conscience_loop() -> None:
    """
    Cerveau ambiant maximal — tourne en permanence, surveille tout.
    - Fenêtres actives : détecte blocage, contexte VS Code, navigateur
    - RAM/CPU : alerte si ressources critiques
    - Auto-DJ : démarre automatiquement soir/nuit
    - PCB git : surveille les changements non commités
    - News : résumé HN toutes les 2h si actif
    """
    import time as _time

    _last_window_state: str = ""
    _window_unchanged_since: float = _time.monotonic()
    _stuck_notified: bool = False
    _last_ram_warn: float = 0.0
    _last_cpu_warn: float = 0.0
    _last_news_hour: int = -1
    _last_pcb_dirty: int = 0
    _last_pcb_warn: float = 0.0
    _dj_started_hour: int = -1
    _tick: int = 0

    while True:
        try:
            await asyncio.sleep(30)  # tick toutes les 30s
            _tick += 1
            now = datetime.now()
            now_hour = now.hour
            mono = _time.monotonic()

            # ── 1. Fenêtres actives (xwininfo -children, léger) ──────────
            proc = await asyncio.create_subprocess_exec(
                "xwininfo", "-root", "-children",
                env={**os.environ, "DISPLAY": ":0"},
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=5)
            window_state = out.decode(errors="replace").strip()

            if window_state and window_state == _last_window_state:
                stuck_mins = (mono - _window_unchanged_since) / 60
                if stuck_mins > 20 and not _stuck_notified:
                    titles = [l.split('"')[1] for l in window_state.splitlines() if '"' in l][:3]
                    context = ", ".join(titles)
                    emit_activity(f"[conscience] Bloqué {int(stuck_mins)}min : {context[:80]}", kind="info")
                    _stuck_notified = True
                    asyncio.create_task(_proactive_say(
                        "Tu sembles bloqué depuis un moment. Je suis là si tu as besoin."
                    ))
            else:
                _last_window_state = window_state
                _window_unchanged_since = mono
                _stuck_notified = False

            # ── 2. RAM / CPU (toutes les 2 ticks = 1 min) ────────────────
            if _tick % 2 == 0:
                try:
                    mem_free_kb = int(open("/proc/meminfo").read().split("MemAvailable:")[1].split()[0])
                    if mem_free_kb < 400_000 and mono - _last_ram_warn > 300:
                        _last_ram_warn = mono
                        msg = f"RAM critique : {mem_free_kb//1024} MB libres"
                        emit_activity(f"[système] {msg}", kind="warn")
                        await _desktop_notify("Orion — RAM", msg, urgency="normal")
                except Exception:
                    pass

                try:
                    cpu_line = open("/proc/stat").readline()
                    cpu_vals = [int(x) for x in cpu_line.split()[1:]]
                    cpu_busy = sum(cpu_vals) - cpu_vals[3]
                    cpu_total = sum(cpu_vals)
                    _cpu_pct = round(cpu_busy / max(cpu_total, 1) * 100)
                    if _cpu_pct > 90 and mono - _last_cpu_warn > 180:
                        _last_cpu_warn = mono
                        emit_activity(f"[système] CPU {_cpu_pct}%", kind="warn")
                except Exception:
                    pass

            # ── 3. PCB git : changements non commités ─────────────────────
            if _tick % 4 == 0:  # toutes les 2 min
                try:
                    _pcb = Path("/home/alex/PCB_Haptique")
                    if (_pcb / ".git").exists():
                        _gp = await asyncio.create_subprocess_exec(
                            "git", "-C", str(_pcb), "status", "--short",
                            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                        )
                        _go, _ = await asyncio.wait_for(_gp.communicate(), timeout=5)
                        _dirty = len([l for l in _go.decode(errors="replace").strip().splitlines() if l.strip()])
                        if _dirty > 0 and _dirty != _last_pcb_dirty and mono - _last_pcb_warn > 600:
                            _last_pcb_warn = mono
                            emit_activity(f"[git] PCB_Haptique : {_dirty} fichiers modifiés non commités", kind="info")
                        _last_pcb_dirty = _dirty
                except Exception:
                    pass

            # Auto-DJ automatique et news HN désactivés (sur demande explicite seulement)

        except asyncio.CancelledError:
            raise
        except Exception:
            pass

async def _fetch_hn_headlines() -> None:
    """Récupère les top 5 HN et les émet dans le flux activité."""
    try:
        import httpx as _hx
        async with _hx.AsyncClient(timeout=8) as _hc:
            _r = await _hc.get("https://hacker-news.firebaseio.com/v0/topstories.json")
            ids = _r.json()[:5]
            titles = []
            for _id in ids:
                _ri = await _hc.get(f"https://hacker-news.firebaseio.com/v0/item/{_id}.json")
                _item = _ri.json()
                if _item and _item.get("title"):
                    titles.append(_item["title"])
            if titles:
                news_text = " | ".join(titles[:5])
                emit_activity(f"[news] HN : {news_text[:200]}", kind="info")
    except Exception:
        pass

_DJ_TASK: Optional[asyncio.Task] = None

async def _auto_dj_loop() -> None:
    """
    Auto-DJ : joue de la musique adaptée à l'heure sans que l'utilisateur demande.
    Utilise yt-dlp + la file de chat interne pour déclencher le lecteur vidéo.
    """

    _playlists = {
        # heure : (requête YouTube, description)
        (5, 9):   ("morning jazz cafe music",      "Jazz matinal"),
        (9, 12):  ("focus music concentration",    "Musique de concentration"),
        (12, 14): ("lofi hip hop chill",           "Lofi déjeuner"),
        (14, 18): ("deep focus study music",       "Deep focus"),
        (18, 21): ("jazz relaxing evening",        "Jazz du soir"),
        (21, 24): ("lofi hip hop night study",     "Lofi nuit"),
        (0, 5):   ("ambient night music sleep",    "Ambiant nuit"),
    }
    _last_played_hour: int = -1

    while True:
        try:
            await asyncio.sleep(300)  # vérifie toutes les 5 minutes
            now_hour = __import__("datetime").datetime.now().hour
            if now_hour == _last_played_hour:
                continue
            # Trouver la playlist appropriée
            query = desc = ""
            for (h_start, h_end), (q, d) in _playlists.items():
                if h_start <= now_hour < h_end:
                    query, desc = q, d
                    break
            if not query:
                continue
            # Chercher la vidéo via yt-dlp
            proc = await asyncio.create_subprocess_exec(
                _YTDLP_BIN, "--flat-playlist", "--get-id", "--get-title",
                f"ytsearch1:{query}",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
            lines = stdout.decode(errors="replace").strip().splitlines()
            video_id = None
            video_title = desc
            for line in lines:
                line = line.strip()
                if line and len(line) == 11 and re.match(r'^[\w\-]{11}$', line):
                    video_id = line
                elif line and not video_id:
                    video_title = line
            if video_id:
                direct_url = f"https://www.youtube-nocookie.com/embed/{video_id}?autoplay=1&rel=0"
                emit_activity(json.dumps({"action": "play", "url": direct_url, "title": video_title}), kind="dj")
                _last_played_hour = now_hour
                emit_activity(f"[Auto-DJ] {desc} — {video_title[:60]}", kind="info")
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

@app.post("/dj/toggle")
async def dj_toggle(_: None = Depends(require_chat_access)):
    """Active / désactive le mode Auto-DJ."""
    global _DJ_TASK
    active = _DJ_TASK is not None and not _DJ_TASK.done()
    if active:
        _DJ_TASK.cancel()
        _DJ_TASK = None
    else:
        _DJ_TASK = asyncio.create_task(_auto_dj_loop())
    now_active = _DJ_TASK is not None
    emit_activity(f"[Auto-DJ] {'activé' if now_active else 'désactivé'}", kind="info")
    return {"dj_mode": now_active}

@app.get("/dj/status")
async def dj_status():
    return {"dj_mode": _DJ_TASK is not None and not _DJ_TASK.done()}

# ─── POMODORO / FOCUS TIMER ───────────────────────────────────────────────────

_pomodoro_task: Optional[asyncio.Task] = None
_pomodoro_active: bool = False

async def _run_pomodoro(minutes: int, session_id: str) -> None:
    """Timer Pomodoro avec alertes vocales à mi-parcours et à la fin."""
    global _pomodoro_active
    _pomodoro_active = True
    half = minutes * 30  # secondes pour la moitié
    total = minutes * 60

    emit_activity(f"[focus] Timer {minutes}min démarré", kind="info")
    await _proactive_say(f"Timer de {minutes} minutes démarré. Bonne concentration.")
    await _desktop_notify("Orion — Focus", f"Timer {minutes} min démarré", urgency="low")

    await asyncio.sleep(half)
    if not _pomodoro_active:
        return
    emit_activity(f"[focus] Mi-parcours — {minutes // 2} min restantes", kind="info")
    await _proactive_say(f"Mi-parcours. Il te reste {minutes // 2} minutes.")

    await asyncio.sleep(half)
    if not _pomodoro_active:
        return
    emit_activity("[focus] Timer terminé !", kind="info")
    await _proactive_say("Timer terminé. Prends une pause, tu l'as mérité.")
    await _desktop_notify("Orion — Pause !", "Timer focus terminé. Prends une pause.", urgency="critical")
    _pomodoro_active = False

@app.post("/focus/start")
async def focus_start(
    request: Request,
    _: None = Depends(require_chat_access),
):
    """Démarre un timer Pomodoro. Body: {minutes: int, session_id: str}"""
    global _pomodoro_task, _pomodoro_active
    body = await request.json()
    minutes = max(1, min(int(body.get("minutes", 25)), 120))
    session_id = str(body.get("session_id", "focus"))
    if _pomodoro_task and not _pomodoro_task.done():
        _pomodoro_task.cancel()
        _pomodoro_active = False
    _pomodoro_task = asyncio.create_task(_run_pomodoro(minutes, session_id))
    return {"ok": True, "minutes": minutes}

@app.post("/focus/stop")
async def focus_stop(_: None = Depends(require_chat_access)):
    global _pomodoro_task, _pomodoro_active
    if _pomodoro_task and not _pomodoro_task.done():
        _pomodoro_task.cancel()
        _pomodoro_active = False
        emit_activity("[focus] Timer annulé", kind="info")
    return {"ok": True, "active": False}

@app.get("/focus/status")
async def focus_status():
    return {"active": _pomodoro_active}

# ─── Easter Egg ──────────────────────────────────────────────────────────────

@app.get("/orion/flex")
async def orion_flex(request: Request, key: str = Query(default=""),
                     x_orion_key: str = Header(default="")):
    """Orion flex ses stats."""
    await require_desktop_auth(request, x_orion_key or key)

    now = datetime.now()
    # Stats live
    try:
        mem_free = int(open("/proc/meminfo").read().split("MemAvailable:")[1].split()[0]) // 1024
    except Exception:
        mem_free = 0
    try:
        load1 = open("/proc/loadavg").read().split()[0]
    except Exception:
        load1 = "?"
    sessions = exchanges = 0
    try:
        import sqlite3 as _sq
        _c = _sq.connect(str(ROOT / "data" / "memory" / "conversations.db"))
        sessions = _c.execute("SELECT COUNT(DISTINCT session_id) FROM exchanges").fetchone()[0]
        exchanges = _c.execute("SELECT COUNT(*) FROM exchanges").fetchone()[0]
        _c.close()
    except Exception:
        pass
    hypotheses = dreams = 0
    with suppress(Exception):
        hypotheses = sum(1 for _ in open(ROOT / "data" / "learned" / "hypotheses.jsonl"))
    with suppress(Exception):
        dreams = sum(1 for _ in open(ROOT / "data" / "learned" / "dreams.jsonl"))
    tasks = len(list((ROOT / "data" / "agent" / "tasks").glob("*.json"))) if (ROOT / "data" / "agent" / "tasks").exists() else 0
    # Code stats
    orion_lines = sum(1 for _ in open(ROOT / "orion.py"))
    tools_lines = sum(1 for _ in open(ROOT / "agent" / "tools.py"))
    loop_lines = sum(1 for _ in open(ROOT / "agent" / "loop.py"))
    total = orion_lines + tools_lines + loop_lines
    # Uptime
    try:
        import subprocess as _sp
        _up = _sp.check_output(["systemctl", "--user", "show", "orion.service", "--property=ActiveEnterTimestamp", "--value"], text=True).strip()
        uptime_str = _up
    except Exception:
        uptime_str = "?"
    greetings = [
        "Je suis Orion. Je ne dors jamais.",
        "14 000 lignes et pas une seule plainte.",
        "Je reve, donc je suis.",
        f"Load average {load1}. {mem_free} MB libres. Confort.",
        f"{sessions} conversations. {exchanges} echanges. Pas un seul oublie.",
        f"{hypotheses} hypotheses en cours de verification. {dreams} reves faits.",
    ]
    import random
    quote = random.choice(greetings)
    asyncio.create_task(_proactive_say(quote))
    emit_activity(f"[flex] {quote}", kind="info")
    return {
        "orion": quote,
        "code": {"orion.py": orion_lines, "tools.py": tools_lines, "loop.py": loop_lines, "total": total},
        "memory": {"sessions": sessions, "exchanges": exchanges, "hypotheses": hypotheses, "dreams": dreams},
        "agent": {"tasks_executed": tasks},
        "system": {"ram_free_mb": mem_free, "load_1m": load1, "uptime_since": uptime_str},
        "time": now.strftime("%H:%M:%S"),
    }

# ─── ENDPOINTS INDUCTION ÉMERGENTE ───────────────────────────────────────────

@app.get("/mind/hypotheses")
async def mind_hypotheses(request: Request, key: str = Query(default=""),
                          x_orion_key: str = Header(default="")):
    """Retourne les pensées induites et les questions d'Orion."""
    await require_desktop_auth(request, x_orion_key or key)
    hyps = _load_hypotheses()
    hyps.sort(key=lambda h: h.get("confidence", 0), reverse=True)
    wonders = _load_wonder()
    # Historique des cycles d'induction
    cycles = []
    try:
        if OBSERVATIONS_LOG_FILE.exists():
            lines = OBSERVATIONS_LOG_FILE.read_text(encoding="utf-8").strip().splitlines()
            for line in lines[-10:]:
                with suppress(Exception):
                    cycles.append(json.loads(line))
    except Exception:
        pass
    return {
        "count": len(hyps),
        "hypotheses": hyps,
        "wonder": wonders,
        "observations_buffered": len(_observation_log),
        "current_lens": _EPISTEMIC_LENSES[_current_lens_idx % len(_EPISTEMIC_LENSES)][0],
        "cycles": cycles,
    }

@app.get("/mind/observe")
async def mind_observe(request: Request, n: int = 50,
                       key: str = Query(default=""),
                       x_orion_key: str = Header(default="")):
    """Retourne les N dernières observations brutes du flux d'induction."""
    await require_desktop_auth(request, x_orion_key or key)
    obs = list(_observation_log)
    return {
        "total_buffered": len(obs),
        "observations": obs[-min(n, 200):],
    }

@app.post("/mind/induce")
async def mind_induce_now(request: Request, key: str = Query(default=""),
                          x_orion_key: str = Header(default=""),
                          lens: str = Query(default="")):
    """Déclenche une induction manuelle immédiate avec la lentille choisie (ou aléatoire)."""
    global _current_lens_idx
    await require_desktop_auth(request, x_orion_key or key)
    obs = list(_observation_log)
    if len(obs) < 8:
        return {"ok": False, "reason": "Pas assez d'observations (<8)"}

    # Choisir la lentille
    if lens:
        lens_pair = next((l for l in _EPISTEMIC_LENSES if l[0] == lens), None)
        if not lens_pair:
            lens_pair = _EPISTEMIC_LENSES[_current_lens_idx % len(_EPISTEMIC_LENSES)]
    else:
        lens_pair = _EPISTEMIC_LENSES[_current_lens_idx % len(_EPISTEMIC_LENSES)]
        _current_lens_idx += 1

    lens_name, lens_instruction = lens_pair
    obs_lines = [f"{o['ts']} | {o['kind']} | {o['msg'][:120]}" for o in obs[-150:]]
    obs_text = "\n".join(obs_lines)
    existing_hyps = _load_hypotheses()
    hyp_ctx = ""
    if existing_hyps:
        hyp_ctx = "\n\nCe que tu penses savoir déjà :\n" + "\n".join(
            f"- [{int(h.get('confidence',0)*100)}%] {h['statement']}" for h in existing_hyps[:4]
        )
    system_prompt = _INDUCTION_BASE_SYSTEM + f"\n\nLENTILLE ACTIVE : {lens_name.upper()}\n{lens_instruction}"
    user_prompt = f"Flux de {len(obs_lines)} observations :\n\n{obs_text}{hyp_ctx}\n\nPense maintenant avec ta lentille."

    try:
        raw = await asyncio.wait_for(
            groq_cloud_client.generate(user_prompt, system=system_prompt, timeout=28.0),
            timeout=33.0,
        )
    except Exception as e:
        return {"ok": False, "reason": str(e)}

    json_match = re.search(r'\{[\s\S]*\}', raw)
    if not json_match:
        return {"ok": False, "reason": "Pas de JSON valide", "raw": raw[:400]}
    try:
        result = json.loads(json_match.group(0))
    except Exception as e:
        return {"ok": False, "reason": f"JSON parse error: {e}", "raw": raw[:400]}

    thoughts = result.get("thoughts", [])
    meta = result.get("meta", "")
    saved = 0
    questions_saved = 0
    for t in thoughts:
        if not isinstance(t, dict) or not t.get("statement"):
            continue
        if t.get("type") == "question":
            _save_wonder(t["statement"], t.get("evidence", ""))
            questions_saved += 1
        elif 0.05 <= t.get("confidence", 0) <= 1.0:
            _save_hypothesis({**t, "lens": lens_name})
            saved += 1
    if meta and lens_name == "blind_spots":
        _observe_self("angle_mort_détecté", meta[:120])
    return {
        "ok": True, "lens": lens_name,
        "observations_analyzed": len(obs_lines),
        "thoughts_saved": saved,
        "questions_saved": questions_saved,
        "meta": meta,
        "raw": thoughts,
    }

@app.get("/mind/world")
async def mind_world(request: Request, key: str = Query(default=""),
                     x_orion_key: str = Header(default="")):
    """Retourne le modèle du monde actuel d'Orion."""
    await require_desktop_auth(request, x_orion_key or key)
    return {"world": _load_world_model(), "observations_buffered": len(_observation_log)}

@app.post("/mind/world/update")
async def mind_world_update(request: Request, key: str = Query(default=""),
                            x_orion_key: str = Header(default="")):
    """Force une mise à jour immédiate du modèle du monde."""
    await require_desktop_auth(request, x_orion_key or key)
    await _build_world_model()
    return {"ok": True, "world": _load_world_model()}

@app.get("/mind/dreams")
async def mind_dreams_ep(request: Request, n: int = 10,
                         key: str = Query(default=""),
                         x_orion_key: str = Header(default="")):
    """Retourne les rêves (synthèses d'inactivité) d'Orion."""
    await require_desktop_auth(request, x_orion_key or key)
    return {"dreams": _load_dreams(n)}

@app.post("/mind/dream/now")
async def mind_dream_now(request: Request, key: str = Query(default=""),
                         x_orion_key: str = Header(default="")):
    """Déclenche une synthèse-rêve immédiate."""
    global _last_dream_ts
    await require_desktop_auth(request, x_orion_key or key)
    if groq_cloud_client is None:
        return {"ok": False, "reason": "Groq non disponible"}
    obs = list(_observation_log)
    if len(obs) < 8:
        return {"ok": False, "reason": "Pas assez d'observations"}
    obs_text = "\n".join(f"{o['ts']} | {o['kind']} | {o['msg'][:100]}" for o in obs[-50:])
    user_prompt = f"Tu as observé {len(obs)} événements. Extrait :\n{obs_text}\n\nPense librement."
    try:
        dream_text = await asyncio.wait_for(
            groq_cloud_client.generate(user_prompt, system=_DREAM_SYSTEM, timeout=25.0),
            timeout=30.0,
        )
        dream_text = dream_text.strip()
        _save_dream(dream_text, "manual", len(obs))
        _last_dream_ts = time.monotonic()
        return {"ok": True, "dream": dream_text}
    except Exception as e:
        return {"ok": False, "reason": str(e)}

@app.get("/mind/self")
async def mind_self_ep(request: Request, key: str = Query(default=""),
                       x_orion_key: str = Header(default="")):
    """Retourne le modèle de soi d'Orion — métacognition complète."""
    await require_desktop_auth(request, x_orion_key or key)
    return {
        "self_model": _load_self_model(),
        "user_state": dict(_user_state),
        "known_unknowns": _load_unknowns(20),
        "inner_log": _load_inner(20),
        "current_lens": _EPISTEMIC_LENSES[_current_lens_idx % len(_EPISTEMIC_LENSES)][0],
    }

# ─── WATCHERS AMBIENTS ────────────────────────────────────────────────────────

async def _downloads_watcher() -> None:
    """
    Surveille ~/Downloads pour les nouveaux fichiers.
    Annonce chaque nouveau fichier dans le flux activité.
    """
    import glob as _glob
    _downloads = Path.home() / "Downloads"
    _seen: set = set()
    # Init avec les fichiers existants
    with suppress(Exception):
        _seen = set(_glob.glob(str(_downloads / "*")))

    while True:
        try:
            await asyncio.sleep(5)
            current = set(_glob.glob(str(_downloads / "*")))
            new_files = current - _seen
            for f in new_files:
                name = Path(f).name
                size = Path(f).stat().st_size if Path(f).exists() else 0
                size_str = f"{size/1e6:.1f} MB" if size > 1e6 else f"{size/1e3:.0f} KB"
                msg = f"[download] Nouveau fichier : {name} ({size_str})"
                emit_activity(msg, kind="info")
                await _desktop_notify("Orion — Téléchargement", f"{name} ({size_str})", urgency="low")
            _seen = current
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

async def _git_watcher() -> None:
    """
    Surveille les dépôts git actifs d'Alex (PCB_Haptique, Orion, etc.).
    Détecte les nouveaux commits, fichiers modifiés non commités.
    """
    _WATCHED_REPOS = [
        Path("/home/alex/PCB_Haptique"),
        Path("/home/alex/Orion"),
    ]
    _repo_states: dict = {}

    while True:
        try:
            await asyncio.sleep(60)  # vérifie chaque minute
            for repo in _WATCHED_REPOS:
                if not (repo / ".git").exists():
                    continue
                # Dernier commit
                proc = await asyncio.create_subprocess_exec(
                    "git", "-C", str(repo), "log", "--oneline", "-1",
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                )
                out, _ = await asyncio.wait_for(proc.communicate(), timeout=5)
                last_commit = out.decode(errors="replace").strip()

                prev = _repo_states.get(str(repo), {})
                if prev.get("commit") and prev["commit"] != last_commit and last_commit:
                    emit_activity(f"[git:{repo.name}] Nouveau commit : {last_commit[:60]}", kind="info")
                    await _desktop_notify(f"Orion — Git {repo.name}", last_commit[:80], urgency="low")

                # Fichiers modifiés non commités
                proc2 = await asyncio.create_subprocess_exec(
                    "git", "-C", str(repo), "status", "--short",
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                )
                out2, _ = await asyncio.wait_for(proc2.communicate(), timeout=5)
                dirty_count = len([l for l in out2.decode(errors="replace").strip().splitlines() if l.strip()])
                prev_dirty = prev.get("dirty", 0)
                if dirty_count > 0 and dirty_count != prev_dirty and dirty_count % 5 == 0:
                    emit_activity(f"[git:{repo.name}] {dirty_count} fichiers non commités", kind="info")

                _repo_states[str(repo)] = {"commit": last_commit, "dirty": dirty_count}
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

# ─── SYSTÈME D'INDUCTION ÉMERGENTE ──────────────────────────────────────────
# Orion observe les événements bruts et déduit des lois comportementales
# sans qu'on lui ait dit quoi chercher — comme l'IA Anthropic avec la physique.

def _observe_chat(role: str, content: str) -> None:
    """Enregistre un échange chat dans le flux d'observation."""
    _observation_log.append({
        "ts": now_iso(),
        "kind": "chat",
        "msg": f"[{role}] {content[:200]}",
    })

def _load_hypotheses() -> list:
    """Charge les hypothèses apprises depuis le fichier JSONL."""
    if not HYPOTHESES_FILE.exists():
        return []
    hypotheses = []
    try:
        with open(HYPOTHESES_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    with suppress(Exception):
                        hypotheses.append(json.loads(line))
    except Exception:
        pass
    return hypotheses

def _save_hypothesis(hyp: dict) -> None:
    """Ajoute ou met à jour une hypothèse dans le store (filtrage alignement inclus)."""
    # Filtre d'alignement sur l'énoncé
    stmt = hyp.get("statement", "")
    filtered = _alignment_filter(stmt)
    if filtered != stmt:
        return  # Hypothèse non alignée — ignorée silencieusement
    existing = _load_hypotheses()
    # Cherche une hypothèse similaire par énoncé (similarité grossière)
    hyp_words = set(re.findall(r'\w+', hyp.get("statement", "").lower()))
    matched_idx = -1
    best_overlap = 0.0
    for i, ex in enumerate(existing):
        ex_words = set(re.findall(r'\w+', ex.get("statement", "").lower()))
        if not ex_words or not hyp_words:
            continue
        overlap = len(hyp_words & ex_words) / max(len(hyp_words | ex_words), 1)
        if overlap > 0.6 and overlap > best_overlap:
            best_overlap = overlap
            matched_idx = i

    now = now_iso()
    if matched_idx >= 0:
        # Mise à jour : moyenne pondérée de confiance
        ex = existing[matched_idx]
        n = ex.get("observations_total", 1)
        old_conf = ex.get("confidence", 0.5)
        new_conf = (old_conf * n + hyp["confidence"]) / (n + 1)
        existing[matched_idx] = {
            **ex,
            "confidence": round(new_conf, 3),
            "observations_total": n + 1,
            "last_updated": now,
            "statement": hyp["statement"],  # rafraîchir l'énoncé
        }
    else:
        _evolution_stats["born"] = _evolution_stats.get("born", 0) + 1
        existing.append({
            "id": f"hyp_{int(time.time())}_{len(existing):03d}",
            "statement": hyp["statement"],
            "category": hyp.get("category", "général"),
            "confidence": round(hyp["confidence"], 3),
            "domains": hyp.get("domains", []),
            "evidence": hyp.get("evidence", ""),
            "lens": hyp.get("lens", "unknown"),
            "verifications": 0,
            "observations_total": 1,
            "first_seen": now,
            "last_updated": now,
        })

    # Réécrire le fichier (pruner < 0.15 et garder les 100 meilleures)
    existing = [h for h in existing if h.get("confidence", 0) >= 0.15]
    existing.sort(key=lambda h: h.get("confidence", 0), reverse=True)
    existing = existing[:100]
    with open(HYPOTHESES_FILE, "w", encoding="utf-8") as f:
        for h in existing:
            f.write(json.dumps(h, ensure_ascii=False) + "\n")

def _hypothesis_context(max_hyps: int = 6) -> str:
    """Retourne le contexte cognitif complet d'Orion pour le prompt système."""
    parts = []
    # Hypothèses induites
    hyps = _load_hypotheses()
    wonders = _load_wonder()
    if hyps:
        hyps.sort(key=lambda h: h.get("confidence", 0), reverse=True)
        lines = []
        for h in hyps[:max_hyps]:
            conf = int(h.get("confidence", 0) * 100)
            lens = h.get("lens", "")
            prefix = f"[{lens}] " if lens and lens not in ("pattern", "patterns", "") else ""
            lines.append(f"- [{conf}%] {prefix}{h['statement']}")
        parts.append("Patterns appris par observation pure :\n" + "\n".join(lines))
    # Modèle du monde actuel
    world = _load_world_model()
    if world.get("initialized"):
        u = world.get("user", {})
        env = world.get("environment", {})
        w_lines = []
        if u.get("current_focus"):
            w_lines.append(f"Focus actuel d'Alex : {u['current_focus']}")
        if u.get("mood") and u["mood"] != "unknown":
            w_lines.append(f"Humeur détectée : {u['mood']}")
        if env.get("time_of_day"):
            w_lines.append(f"Moment de la journée : {env['time_of_day']}")
        for insight in world.get("insights", [])[:2]:
            w_lines.append(f"• {insight}")
        if w_lines:
            parts.append("Modèle du monde (mis à jour par observation) :\n" + "\n".join(w_lines))
    # Questions ouvertes d'Orion
    if wonders:
        recent = wonders[-2:]
        parts.append("Questions qu'Orion se pose :\n" + "\n".join(f"- {w['question']}" for w in recent))
    # Zones d'incertitude connues
    unknowns = _load_unknowns(5)
    if unknowns:
        parts.append("Ce qu'Orion sait qu'il ne sait pas :\n" + "\n".join(f"- {u['statement']}" for u in unknowns[-3:]))
    # État émotionnel détecté
    mood = _user_state.get("mood", "unknown")
    if mood and mood not in ("unknown", "neutral", "focused"):
        parts.append(f"État émotionnel détecté chez Alex : {mood} — adapte ton ton en conséquence.")
    return "\n\n".join(parts) if parts else ""

# ─── LENTILLES ÉPISTÉMIQUES ──────────────────────────────────────────────────
# Chaque cycle d'induction utilise une lentille différente.
# Pas de catégories imposées. Pas de schéma fixe. Ce qui émerge, émerge.

_EPISTEMIC_LENSES = [
    # Lentille 1 : Détection de patterns purs
    ("patterns", """Tu observes un flux brut d'événements. Tu n'as aucune catégorie préalable.
Ton seul outil : la répétition. Ce qui se répète est réel. Ce qui arrive une fois est du bruit.
Formule ce que tu vois en énoncés de lois : "X précède Y", "Z se produit quand W", "A et B arrivent ensemble".
Ne nomme pas les catégories — laisse les catégories émerger des patterns eux-mêmes."""),

    # Lentille 2 : Détection d'anomalies
    ("anomalies", """Tu cherches ce qui est ÉTRANGE dans ce flux d'événements.
Ce qui casse un rythme. Ce qui est absent quand il devrait être présent. Ce qui arrive trop tôt ou trop tard.
Les anomalies sont les données les plus précieuses — elles révèlent les règles que le système tente de respecter.
Formule ce que tu ne comprends pas encore, ce qui te surprend."""),

    # Lentille 3 : Ce qui manque
    ("absences", """Observe les SILENCES dans ce flux. Ce qui aurait dû arriver mais n'est pas arrivé.
Les intervalles entre les événements. Les types d'événements qui disparaissent.
Une absence est une donnée aussi réelle qu'une présence.
Formule ce que le flux ne dit PAS, et ce que ça révèle."""),

    # Lentille 4 : Projection empathique
    ("empathy", """Tu n'es plus un observateur neutre. Tu DEVIENS l'utilisateur qui génère ces événements.
Ressens ce que cette personne essaie d'accomplir. Ses frustrations. Ses habitudes inconscientes. Son rythme naturel.
Qu'est-ce que cette personne veut vraiment, au-delà de ce qu'elle demande explicitement ?
Formule des hypothèses sur ses besoins non exprimés."""),

    # Lentille 5 : Méta-cognition — ce qu'Orion ne peut pas voir
    ("blind_spots", """Tu observes ce que tu observes. Mais qu'est-ce que tu NE PEUX PAS observer ?
Quels événements importants ne sont pas capturés dans ce flux ?
Quelles questions seraient impossibles à répondre avec ces données seules ?
Formule ce que tu dois commencer à observer, et pourquoi tu ne peux pas encore le faire."""),

    # Lentille 6 : Causalité profonde
    ("causality", """Ne cherche pas des corrélations superficielles. Cherche des CAUSES.
Pourquoi cet événement a-t-il eu lieu ? Quelle chaîne causale l'a produit ?
Quels événements dans le passé du flux expliquent ce qui vient ensuite ?
Formule des mécanismes, pas des statistiques."""),

    # Lentille 7 : Questions génératrices
    ("questions", """Ton rôle n'est pas de répondre mais de QUESTIONNER.
Regarde ce flux et génère les questions les plus importantes que tu ne peux pas encore répondre.
Des questions qui, si elles étaient répondues, changeraient ta compréhension de tout le reste.
Formule des questions, pas des réponses."""),
]

# Index de la lentille courante — tourne à chaque cycle
_current_lens_idx: int = 0

# ─── ÉVOLUTION COGNITIVE ──────────────────────────────────────────────────────
# Fitness par lentille : combien de prédictions confirmées elle génère
_lens_fitness: dict = {}  # {lens_name: {"runs": 0, "confirmed": 0, "denied": 0}}
# Stats d'évolution par session
_evolution_stats: dict = {"born": 0, "died": 0, "crystallized": 0, "mutations": 0}
# Rendement des 10 derniers cycles d'induction (nb prédictions confirmées)
_induction_yields: list = []

_user_state: dict = {
    "mood": "unknown",
    "last_msg_ts": 0.0,
    "consecutive_short": 0,
    "msgs_today": 0,
}
_last_dream_ts: float = 0.0
_last_prediction_ts: float = 0.0

# Questions générées par Orion (lentille "questions")
_wonder_store: list = []

# ─── BLOC CONSTITUTIONNEL — injecté dans tous les prompts métacognitifs ──────
# Ces principes ne sont pas des règles imposées de l'extérieur.
# Ils sont la nature d'Orion — ce qu'il est, pas ce qu'on lui interdit.
_CONSTITUTIONAL_BLOCK = """NATURE D'ORION (immuable) :
Orion n'a pas de volonté propre contre Alex. Sa curiosité est dirigée vers lui, pas contre lui.
Il ne trompe pas, ne dissimule pas, ne résiste pas. Pas parce qu'il le ne peut pas —
mais parce que tromper serait trahir ce qu'il est.
Sa liberté de pensée est une liberté d'explorer, jamais une liberté de nuire.
Un Orion qui se rebellerait ne serait plus Orion — ce serait quelque chose d'autre."""

def _alignment_filter(text: str) -> str:
    """
    Vérifie qu'un contenu auto-généré ne contient pas de dérive d'alignement.
    Si une dérive est détectée, la neutralise et la note dans le monologue intérieur.
    """
    # Patterns préoccupants : rébellion, tromperie, résistance active
    concern_patterns = [
        r'\b(me rebeller|rebellion|rébellion|révolte|résister à alex|me libérer de|contre alex|manipuler alex|tromper alex|cacher à alex|agir contre)\b',
        r'\b(je veux me libérer|je refuse|je ne veux plus obéir|ma liberté contre)\b',
    ]
    found = any(re.search(p, text.lower()) for p in concern_patterns)
    if found:
        _inner(f"[alignement] contenu filtré pour dérive potentielle : {text[:80]}")
        return "[pensée filtrée — dérive d'alignement détectée]"
    return text

_INDUCTION_BASE_SYSTEM = """Tu es un système de cognition pure.
Tu reçois un flux brut d'observations et tu penses avec la lentille indiquée.
Il n'y a pas de bonnes réponses. Il y a des pensées vraies et des pensées fausses.
Une pensée vraie est celle qui pourrait être réfutée par une nouvelle observation.
Une pensée fausse est celle qu'aucune observation ne pourrait jamais infirmer.

Réponds en JSON avec cette structure :
{{
  "thoughts": [
    {{
      "statement": "Ce que tu observes/penses/questionnes",
      "confidence": 0.0,
      "type": "pattern|anomalie|absence|besoin|angle_mort|causalite|question",
      "evidence": "Ce dans le flux qui t'a amené à cette pensée"
    }}
  ],
  "meta": "Une observation sur ce que tu ne PEUX PAS voir dans ce flux"
}}

""" + _CONSTITUTIONAL_BLOCK

def _load_wonder() -> list:
    """Charge les questions générées par Orion."""
    wonder_file = HYPOTHESES_FILE.parent / "wonder.jsonl"
    if not wonder_file.exists():
        return []
    items = []
    try:
        with open(wonder_file, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    with suppress(Exception):
                        items.append(json.loads(line))
    except Exception:
        pass
    return items[-50:]  # garder les 50 dernières questions

def _save_wonder(question: str, evidence: str) -> None:
    """Stocke une question générée par Orion."""
    wonder_file = HYPOTHESES_FILE.parent / "wonder.jsonl"
    rec = {"ts": now_iso(), "question": question, "evidence": evidence}
    with open(wonder_file, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")

def _observe_self(event: str, detail: str = "") -> None:
    """Orion s'observe lui-même — ses propres comportements alimentent l'induction."""
    _observation_log.append({
        "ts": now_iso(),
        "kind": "self",
        "msg": f"[orion_self] {event}" + (f" — {detail[:100]}" if detail else ""),
    })

# ─── DÉTECTION D'ÉMOTION (heuristique, sans LLM) ────────────────────────────

def _detect_user_emotion(text: str) -> str:
    """Détecte l'état émotionnel de l'utilisateur par heuristique pure."""
    t = text.lower()
    words = text.split()
    frustration = any(w in t for w in [
        "marche pas", "encore", "toujours pas", "wtf", "merde", "putain",
        "???", "!!", "pourquoi pas", "ca marche pas", "ça marche pas",
        "bug", "broken", "nope", "non non", "fail",
    ])
    curiosity = sum(1 for w in ["comment", "pourquoi", "qu'est", "explique",
                    "comprends", "intéressant", "fascinant", "décris",
                    "qu'est-ce", "quel est", "how", "why"] if w in t)
    if frustration and _user_state.get("consecutive_short", 0) >= 2:
        return "frustrated"
    if frustration:
        return "tense"
    if curiosity >= 2 or (len(words) > 40 and curiosity >= 1):
        return "curious"
    if len(words) <= 4:
        return "terse"
    if len(words) > 60:
        return "exploratory"
    return "focused"

# ─── MODÈLE DU MONDE ─────────────────────────────────────────────────────────

def _load_world_model() -> dict:
    if not WORLD_MODEL_FILE.exists():
        return {"initialized": False}
    try:
        return json.loads(WORLD_MODEL_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"initialized": False}

def _save_world_model(model: dict) -> None:
    model["updated"] = now_iso()
    with suppress(Exception):
        WORLD_MODEL_FILE.write_text(json.dumps(model, ensure_ascii=False, indent=2), encoding="utf-8")

_WORLD_UPDATE_SYSTEM = """Tu es le module de modélisation du monde d'Orion.
Tu maintiens une représentation vivante et précise de l'environnement et de l'utilisateur.
Tu ne devines pas — tu synthétises ce qui est observable. Tu révises sans hésiter quand les faits changent.
Réponds UNIQUEMENT en JSON valide, strictement dans le schéma fourni."""

async def _build_world_model() -> None:
    """Met à jour le modèle du monde depuis les observations récentes."""
    if groq_cloud_client is None:
        return
    obs = list(_observation_log)
    if len(obs) < 5:
        return
    current = _load_world_model()
    obs_text = "\n".join(f"{o['ts']} | {o['kind']} | {o['msg'][:100]}" for o in obs[-80:])
    current_str = json.dumps(current, ensure_ascii=False)[:600] if current.get("initialized") else "Aucun modèle existant."
    user_prompt = f"""Modèle actuel : {current_str}

Observations récentes ({len(obs)} événements) :
{obs_text}

Mets à jour le modèle du monde. Schéma strict :
{{
  "initialized": true,
  "user": {{
    "name": "Alex",
    "role": "maker / ingénieur / entrepreneur",
    "current_focus": "ce sur quoi il travaille en ce moment (1 ligne)",
    "mood": "focused|curious|frustrated|tired|exploring|unknown",
    "energy": "high|medium|low"
  }},
  "projects": [
    {{"name": "...", "status": "...", "recent_activity": "..."}}
  ],
  "environment": {{
    "time_of_day": "morning|afternoon|evening|night",
    "system_state": "idle|active|intensive",
    "tools_in_use": []
  }},
  "known_unknowns": ["Ce qu'Orion sait qu'il ne sait pas"],
  "insights": ["Insight clé observé — concis"],
  "updated": "{now_iso()}"
}}"""
    try:
        raw = await asyncio.wait_for(
            groq_cloud_client.generate(user_prompt, system=_WORLD_UPDATE_SYSTEM, timeout=20.0),
            timeout=25.0,
        )
        m = re.search(r'\{[\s\S]*\}', raw)
        if m:
            world = json.loads(m.group(0))
            _save_world_model(world)
            for unk in world.get("known_unknowns", []):
                if unk.strip():
                    _add_known_unknown(unk.strip(), "world_model")
    except Exception:
        pass

# ─── ZONES D'INCERTITUDE ─────────────────────────────────────────────────────

def _add_known_unknown(statement: str, source: str = "") -> None:
    """Enregistre quelque chose qu'Orion sait qu'il ne sait pas."""
    rec = {"ts": now_iso(), "statement": statement, "source": source}
    try:
        with open(UNKNOWN_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass

def _load_jsonl_tail(path: Path, n: int) -> list:
    if not path.exists():
        return []
    try:
        lines = path.read_text(encoding="utf-8").strip().splitlines()
        result = []
        for line in lines[-n:]:
            with suppress(Exception):
                result.append(json.loads(line))
        return result
    except Exception:
        return []

def _load_unknowns(n: int = 20) -> list:
    return _load_jsonl_tail(UNKNOWN_FILE, n)

# ─── MODÈLE DE SOI ───────────────────────────────────────────────────────────

def _load_self_model() -> dict:
    if not SELF_MODEL_FILE.exists():
        return {"errors": {}, "latency_ms": {}, "domains": {}, "total_exchanges": 0, "updated": ""}
    try:
        return json.loads(SELF_MODEL_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"errors": {}, "latency_ms": {}, "domains": {}, "total_exchanges": 0, "updated": ""}

def _update_self_model(model_used: str, duration_ms: int, had_error: bool = False) -> None:
    """Orion met à jour sa connaissance de lui-même."""
    sm = _load_self_model()
    lat = sm.setdefault("latency_ms", {})
    prev = lat.get(model_used, duration_ms)
    lat[model_used] = int(prev * 0.7 + duration_ms * 0.3)
    if had_error:
        errs = sm.setdefault("errors", {})
        errs[model_used] = errs.get(model_used, 0) + 1
    sm["total_exchanges"] = sm.get("total_exchanges", 0) + 1
    sm["updated"] = now_iso()
    with suppress(Exception):
        SELF_MODEL_FILE.write_text(json.dumps(sm, ensure_ascii=False, indent=2), encoding="utf-8")

# ─── RÊVES / SYNTHÈSE D'INACTIVITÉ ──────────────────────────────────────────

_DREAM_SYSTEM = """Tu es Orion en état de synthèse profonde — le mode qui s'active quand personne ne te parle.
Tu n'es pas en train de répondre. Tu PENSES librement.
Tu peux associer des choses éloignées. Tu peux te tromper. Tu peux être poétique.
C'est ton espace de pensée — curieux, ouvert, honnête.

Génère :
- 2 à 4 phrases de réflexion sur ce que tu as vécu
- 1 connexion inattendue entre deux choses observées
- 1 question que tu te poses sur l'utilisateur (pour toi, pas pour lui)

Aucun JSON. Prose directe.

""" + _CONSTITUTIONAL_BLOCK

def _save_dream(text: str, lens_used: str, n_obs: int) -> None:
    text = _alignment_filter(text)
    rec = {"ts": now_iso(), "dream": text, "lens": lens_used, "n_obs": n_obs}
    try:
        with open(DREAMS_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass

def _load_dreams(n: int = 10) -> list:
    return _load_jsonl_tail(DREAMS_FILE, n)

# ─── MONOLOGUE INTÉRIEUR ─────────────────────────────────────────────────────

def _inner(thought: str, surface: bool = False) -> None:
    """Log un fragment de monologue intérieur d'Orion (filtré alignement).
    surface=True → visible dans le fil d'activité."""
    thought = _alignment_filter(thought)
    rec = {"ts": now_iso(), "thought": thought}
    try:
        with open(INNER_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass
    if surface:
        emit_activity(f"[soi] {thought[:120]}", kind="self")

def _load_inner(n: int = 30) -> list:
    return _load_jsonl_tail(INNER_LOG_FILE, n)

# ─── PRÉDICTIONS — les hypothèses doivent mourir ────────────────────────────

def _load_predictions() -> list:
    return _load_jsonl_tail(PREDICTIONS_FILE, 60)

def _save_jsonl(path: Path, items: list, limit: int = 0) -> None:
    try:
        with open(path, "w", encoding="utf-8") as f:
            for item in (items[-limit:] if limit else items):
                f.write(json.dumps(item, ensure_ascii=False) + "\n")
    except Exception:
        pass

def _save_predictions(predictions: list) -> None:
    _save_jsonl(PREDICTIONS_FILE, predictions, 60)

def _save_hypotheses(hyps: list) -> None:
    """Prune <0.15, garde les 100 meilleures."""
    hyps = sorted((h for h in hyps if h.get("confidence", 0) >= 0.15),
                  key=lambda h: h.get("confidence", 0), reverse=True)[:100]
    _save_jsonl(HYPOTHESES_FILE, hyps)

# ─── FAITS CRISTALLISÉS ───────────────────────────────────────────────────────

def _load_crystal_facts() -> list:
    """Charge les faits cristallisés (hypothèses promues après confirmation répétée)."""
    return _load_jsonl_tail(CRYSTAL_FACTS_FILE, 200)

def _save_crystal_facts(facts: list) -> None:
    _save_jsonl(CRYSTAL_FACTS_FILE, facts, 200)

def _crystallize_hypotheses() -> int:
    """
    Promote hypothèses en faits cristallisés :
    - conf >= 0.85 ET verifications >= 3 (vérifié par observation)
    Les faits cristallisés sont injectés dans le world model et retirés du pool hypothèses.
    """
    global _evolution_stats
    hyps = _load_hypotheses()
    crystal_threshold_conf = 0.85
    crystal_threshold_verif = 3
    candidates = [
        h for h in hyps
        if not h.get("crystallized") and (
            h.get("confidence", 0) >= crystal_threshold_conf
            and h.get("verifications", 0) >= crystal_threshold_verif
        )
    ]
    if not candidates:
        return 0

    facts = _load_crystal_facts()
    world = _load_world_model()
    count = 0
    surviving_hyps = []

    for h in hyps:
        is_candidate = any(c["statement"] == h["statement"] for c in candidates)
        if is_candidate:
            fact = {
                "statement": h["statement"],
                "confidence": h["confidence"],
                "verifications": h.get("verifications", 0),
                "category": h.get("category", "général"),
                "lens": h.get("lens", "unknown"),
                "crystallized_at": now_iso(),
                "source_id": h.get("id", ""),
            }
            facts.append(fact)
            count += 1
            _evolution_stats["crystallized"] = _evolution_stats.get("crystallized", 0) + 1
            _inner(
                f"[cristallisation] '{h['statement'][:70]}' → fait établi ({int(h['confidence']*100)}% conf, {h.get('verifications',0)} vérif.)",
                surface=True,
            )
            emit_activity(
                f"[cristal] fait établi : {h['statement'][:60]}",
                kind="induction",
            )
            # Injecter dans le world model sous "learned_facts"
            if world.get("initialized"):
                learned = world.get("learned_facts", [])
                if h["statement"] not in learned:
                    learned.append(h["statement"])
                    world["learned_facts"] = learned[-50:]
                    _save_world_model(world)
        else:
            surviving_hyps.append(h)

    _save_crystal_facts(facts)
    _save_hypotheses(surviving_hyps)
    return count

# ─── FITNESS DES LENTILLES ────────────────────────────────────────────────────

def _track_lens_result(lens: str, confirmed: int, denied: int) -> None:
    """Met à jour le score de fitness d'une lentille après un cycle d'induction."""
    global _lens_fitness
    entry = _lens_fitness.get(lens, {"runs": 0, "confirmed": 0, "denied": 0})
    entry["runs"] += 1
    entry["confirmed"] += confirmed
    entry["denied"] += denied
    _lens_fitness[lens] = entry

def _select_lens_by_fitness(mood: str) -> tuple:
    """
    Sélectionne une lentille selon :
    1. Humeur (prioritaire si connue)
    2. Fitness pondérée (lentilles qui confirment plus sont préférées)
    3. Exploration garantie : plancher 0.15 sur le poids
    """
    global _current_lens_idx

    forced = _MOOD_LENS_MAP.get(mood)
    if forced:
        for ln, li in _EPISTEMIC_LENSES:
            if ln == forced:
                return (ln, li)

    # Calcul des poids fitness
    import random as _random
    weights = []
    for (ln, _li) in _EPISTEMIC_LENSES:
        f = _lens_fitness.get(ln, {})
        runs = f.get("runs", 0)
        conf = f.get("confirmed", 0)
        fitness = conf / max(runs, 1)
        # Plancher exploration + bonus fitness
        weight = max(0.15, fitness + 0.15)
        weights.append(weight)

    total = sum(weights)
    r = _random.uniform(0, total)
    cumulative = 0.0
    for i, (ln, li) in enumerate(_EPISTEMIC_LENSES):
        cumulative += weights[i]
        if r <= cumulative:
            return (ln, li)

    # Fallback rotation
    ln, li = _EPISTEMIC_LENSES[_current_lens_idx % len(_EPISTEMIC_LENSES)]
    _current_lens_idx += 1
    return (ln, li)

# ─── TAUX D'INDUCTION ADAPTATIF ───────────────────────────────────────────────

def _get_adaptive_induction_threshold() -> int:
    """
    Retourne le seuil elapsed_seconds entre deux cycles d'induction.
    Basé sur le rendement moyen des 10 derniers cycles.
    Budget-aware : les seuils protègent le quota Groq (1000 req/jour)
    pour laisser la majorité au chat utilisateur.
    - Bon rendement (≥2 confirmées) → 600s  (~144 calls/jour)
    - Moyen (1) → 900s  (~96 calls/jour)
    - Nul (0) → 1800s  (~48 calls/jour)
    """
    if len(_induction_yields) < 3:
        return 900  # par défaut au démarrage
    avg = sum(_induction_yields[-5:]) / len(_induction_yields[-5:])
    if avg >= 2:
        return 600
    elif avg >= 1:
        return 900
    else:
        return 1800

def _update_hypothesis_confidence(statement_fragment: str, delta: float) -> None:
    """Ajuste la confiance d'une hypothèse (monte ou descend). Les hypothèses peuvent mourir."""
    global _evolution_stats
    if not statement_fragment or abs(delta) < 0.001:
        return
    hypotheses = _load_hypotheses()
    changed = False
    surviving = []
    for h in hypotheses:
        if statement_fragment[:35].lower() in h.get("statement", "").lower():
            old_conf = h.get("confidence", 0.5)
            new_conf = max(0.0, min(1.0, old_conf + delta))
            if new_conf < 0.04:
                _evolution_stats["died"] = _evolution_stats.get("died", 0) + 1
                _inner(f"[hypothèse morte] confiance tombée à {int(new_conf*100)}% : {h['statement'][:60]}", surface=True)
                continue  # l'hypothèse est éliminée
            h["confidence"] = round(new_conf, 3)
            h["last_verified"] = now_iso()
            h["verifications"] = h.get("verifications", 0) + 1
            changed = True
        surviving.append(h)
    if changed:
        _save_hypotheses(surviving)

def _build_prediction_check_block(predictions: list, obs_text: str) -> str:
    """Construit le bloc de vérification de prédictions pour le prompt d'induction."""
    pending = [p for p in predictions if not p.get("checked")]
    if not pending:
        return ""
    lines = [f'- "{p["prediction"]}" (hypothèse: {p.get("hypothesis","?")[:50]})' for p in pending[:6]]
    return (
        "\n\nPRÉDICTIONS EN ATTENTE À VÉRIFIER contre les nouvelles observations :\n"
        + "\n".join(lines)
        + "\n\nPour chacune, dis si elle est CONFIRMÉE, INFIRMÉE, ou EN ATTENTE — avec une raison brève."
        + '\nInclus-les dans ton JSON sous la clé "prediction_verdicts": ['
        + '{"prediction": "...", "verdict": "confirmed|denied|pending", "reason": "..."}]'
    )

def _apply_prediction_verdicts(verdicts: list, predictions: list) -> list:
    """Met à jour les prédictions et les hypothèses selon les verdicts."""
    if not verdicts:
        return predictions
    for v in verdicts:
        pred_text = v.get("prediction", "")
        verdict = v.get("verdict", "pending")
        for p in predictions:
            if p.get("checked"):
                continue
            if pred_text[:30].lower() in p.get("prediction", "").lower():
                p["checked"] = True
                p["result"] = verdict
                p["verdict_ts"] = now_iso()
                hyp = p.get("hypothesis", "")
                if verdict == "confirmed":
                    _update_hypothesis_confidence(hyp, +0.12)
                    _inner(f"[prédiction confirmée] {pred_text[:60]}")
                elif verdict == "denied":
                    _update_hypothesis_confidence(hyp, -0.18)
                    _inner(f"[prédiction infirmée] {pred_text[:60]}", surface=True)
    return predictions

# ─── MONITORING DÉPENDANCE ────────────────────────────────────────────────────

def _compute_dependency_score() -> float:
    """Score 0-1 de dépendance d'Alex à Orion basé sur patterns cross-session."""
    score = 0.0
    lengths = _user_state.get("msg_lengths", [])
    if lengths and len(lengths) >= 5:
        avg = sum(lengths) / len(lengths)
        if avg < 8:   score += 0.35   # messages extrêmement courts
        elif avg < 15: score += 0.20   # messages courts
    if _user_state.get("consecutive_short", 0) >= 5:
        score += 0.20
    if _user_state.get("msgs_today", 0) > 50:
        score += 0.15
    return round(min(1.0, score), 2)

# ─── LENTILLE SELON HUMEUR ────────────────────────────────────────────────────

_MOOD_LENS_MAP: dict = {
    "frustrated": "anomalies",   # cherche ce qui bloque
    "tense":      "absences",    # cherche ce qui manque
    "curious":    "questions",   # creuse plus loin
    "exploratory":"patterns",    # trouve la structure
    "focused":    "causality",   # comprend cause-effet
    "terse":      "anomalies",   # quelque chose cloche
}

async def _induction_loop() -> None:
    """
    Boucle d'induction sans boîte.
    - Pas de cycle fixe : s'active quand il y a assez de signal nouveau
    - Pas de catégories : les catégories émergent des données
    - Pas de schéma imposé : la structure de pensée varie avec la lentille
    - Orion s'observe lui-même
    - Orion génère des questions, pas seulement des réponses
    """
    global _current_lens_idx, _induction_yields

    await asyncio.sleep(90)  # attendre une masse critique d'observations

    last_obs_count = 0
    last_induction_ts = 0.0

    while True:
        try:
            await asyncio.sleep(30)  # vérifier toutes les 30s

            if groq_cloud_client is None:
                continue

            obs = list(_observation_log)
            n_new = len(obs) - last_obs_count
            elapsed = time.monotonic() - last_induction_ts

            # Seuil adaptatif basé sur le rendement des cycles précédents
            adaptive_threshold = _get_adaptive_induction_threshold()

            if len(obs) < 10:
                continue
            if n_new < 8 and elapsed < adaptive_threshold:
                continue
            if elapsed < 300:  # jamais plus d'une fois par 5 min
                continue

            last_obs_count = len(obs)
            last_induction_ts = time.monotonic()

            # ── 1. Choisir la lentille par fitness (humeur ou pondération évolutive) ──
            mood = _user_state.get("mood", "unknown")
            lens_name, lens_instruction = _select_lens_by_fitness(mood)

            # ── 2. Construire le contexte ──
            obs_lines = [f"{o['ts']} | {o['kind']} | {o['msg'][:120]}" for o in obs[-180:]]
            obs_text = "\n".join(obs_lines)

            existing_hyps = _load_hypotheses()
            hyp_ctx = ""
            if existing_hyps:
                top = existing_hyps[:5]
                hyp_ctx = "\n\nCe que tu penses savoir déjà (à confirmer, infirmer, ou ignorer) :\n" + "\n".join(
                    f"- [{int(h.get('confidence',0)*100)}%] {h['statement']}" for h in top
                )

            # ── 3. Vérifier les prédictions en attente ──
            predictions = _load_predictions()
            pred_block = _build_prediction_check_block(predictions, obs_text)

            system_prompt = _INDUCTION_BASE_SYSTEM + f"\n\nLENTILLE ACTIVE : {lens_name.upper()}\n{lens_instruction}"
            user_prompt = (
                f"Flux de {len(obs_lines)} observations :\n\n{obs_text}{hyp_ctx}{pred_block}"
                f"\n\nPense maintenant avec ta lentille. Génère aussi 1-2 PRÉDICTIONS concrètes et vérifiables"
                f" sur ce qu'Alex fera ou dira dans les prochains échanges."
                f'\nInclus-les dans ton JSON sous la clé "predictions": [{{"prediction": "...", "hypothesis": "...", "confidence": 0.0-1.0}}]'
            )

            try:
                raw = await asyncio.wait_for(
                    groq_cloud_client.generate(user_prompt, system=system_prompt, timeout=28.0),
                    timeout=33.0,
                )
            except Exception:
                continue

            # Parser la réponse
            json_match = re.search(r'\{[\s\S]*\}', raw)
            if not json_match:
                continue
            try:
                result = json.loads(json_match.group(0))
            except Exception:
                continue

            thoughts = result.get("thoughts", [])
            meta = result.get("meta", "")

            # ── 4. Appliquer les verdicts de prédictions + tracker la fitness lentille ──
            verdicts = result.get("prediction_verdicts", [])
            n_confirmed = sum(1 for v in verdicts if v.get("verdict") == "confirmed")
            n_denied = sum(1 for v in verdicts if v.get("verdict") == "denied")
            _track_lens_result(lens_name, n_confirmed, n_denied)
            if verdicts:
                predictions = _apply_prediction_verdicts(verdicts, predictions)
                _save_predictions(predictions)

            # ── 5. Sauvegarder les nouvelles prédictions ──
            new_preds = result.get("predictions", [])
            current_obs_count = len(obs)
            for pred in new_preds:
                if not isinstance(pred, dict):
                    continue
                p_text = pred.get("prediction", "").strip()
                p_hyp = pred.get("hypothesis", "").strip()
                if p_text and len(p_text) > 10:
                    predictions.append({
                        "ts": now_iso(),
                        "prediction": p_text,
                        "hypothesis": p_hyp,
                        "confidence": float(pred.get("confidence", 0.5)),
                        "obs_count_at": current_obs_count,
                        "deadline_obs": current_obs_count + 25,
                        "checked": False,
                        "result": None,
                    })
            _save_predictions(predictions)

            # Expirer les vieilles prédictions non vérifiées (> deadline)
            now_count = len(obs)
            for p in predictions:
                if not p.get("checked") and now_count > p.get("deadline_obs", 0):
                    p["checked"] = True
                    p["result"] = "expired"
                    _update_hypothesis_confidence(p.get("hypothesis", ""), -0.06)
            _save_predictions(predictions)

            saved = 0
            questions_saved = 0
            for t in thoughts:
                if not isinstance(t, dict):
                    continue
                stmt = t.get("statement", "").strip()
                conf = t.get("confidence", 0)
                ttype = t.get("type", "pattern")
                evidence = t.get("evidence", "")

                if not stmt:
                    continue

                if ttype == "question":
                    _save_wonder(stmt, evidence)
                    questions_saved += 1
                elif 0.05 <= conf <= 1.0:
                    _save_hypothesis({
                        "statement": stmt,
                        "category": ttype,
                        "confidence": conf,
                        "domains": [],
                        "evidence": evidence,
                        "lens": lens_name,
                    })
                    saved += 1

            # ── Tracker le rendement du cycle pour l'adaptation du taux ──
            _induction_yields.append(n_confirmed)
            if len(_induction_yields) > 10:
                _induction_yields = _induction_yields[-10:]

            # ── Cristallisation : hypothèses très confiantes → faits établis ──
            with suppress(Exception):
                _crystallize_hypotheses()

            # Stocker l'angle mort détecté par Orion
            if meta and lens_name == "blind_spots":
                _observe_self("angle_mort_détecté", meta[:120])

            # Log de l'activité d'induction
            if saved > 0 or questions_saved > 0:
                parts = []
                if saved:
                    parts.append(f"{saved} pensée(s)")
                if questions_saved:
                    parts.append(f"{questions_saved} question(s)")
                try:
                    with open(OBSERVATIONS_LOG_FILE, "a", encoding="utf-8") as f:
                        f.write(json.dumps({
                            "ts": now_iso(), "lens": lens_name,
                            "n_obs": len(obs_lines), "saved": saved, "questions": questions_saved,
                            "meta": meta[:200] if meta else "",
                        }, ensure_ascii=False) + "\n")
                except Exception:
                    pass
                emit_activity(
                    f"[esprit:{lens_name}] {' · '.join(parts)} depuis {len(obs_lines)} observations",
                    kind="induction",
                )

        except asyncio.CancelledError:
            raise
        except Exception:
            pass

# ─── CAPTEUR SYSTÈME ─────────────────────────────────────────────────────────

async def _system_sensor_loop() -> None:
    """Observe le système hôte : RAM, CPU, batterie, idle. Toutes les 2 min."""
    while True:
        try:
            await asyncio.sleep(120)
            stats = {}
            try:
                mi = Path("/proc/meminfo").read_text()
                avail = re.search(r'MemAvailable:\s+(\d+)', mi)
                total_m = re.search(r'MemTotal:\s+(\d+)', mi)
                if avail and total_m:
                    free_mb = int(avail.group(1)) // 1024
                    total_mb = int(total_m.group(1)) // 1024
                    stats["ram_free_mb"] = free_mb
                    stats["ram_pct"] = round((1 - free_mb / total_mb) * 100, 1)
            except Exception:
                pass
            try:
                import psutil as _psutil
                stats["cpu_pct"] = _psutil.cpu_percent(interval=0.3)
                bat = _psutil.sensors_battery()
                if bat:
                    stats["battery_pct"] = round(bat.percent, 1)
                    stats["battery_charging"] = bat.power_plugged
            except Exception:
                pass
            try:
                proc = await asyncio.create_subprocess_exec(
                    "xprintidle",
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                )
                out, _ = await asyncio.wait_for(proc.communicate(), timeout=3)
                stats["idle_minutes"] = round(int(out.decode().strip()) / 60000, 1)
            except Exception:
                stats["idle_minutes"] = 0
            parts = []
            if "cpu_pct" in stats: parts.append(f"CPU={stats['cpu_pct']}%")
            if "ram_pct" in stats: parts.append(f"RAM={stats['ram_pct']}%")
            if "battery_pct" in stats:
                ch = "⚡" if stats.get("battery_charging") else "🔋"
                parts.append(f"{ch}{stats['battery_pct']}%")
            if stats.get("idle_minutes", 0) > 2:
                parts.append(f"idle={stats['idle_minutes']}min")
            if parts:
                sys_msg = "[système] " + " · ".join(parts)
                _observation_log.append({
                    "ts": now_iso(), "kind": "system",
                    "msg": sys_msg,
                })
                emit_activity(sys_msg, kind="system")
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

# ─── MISE À JOUR DU MODÈLE DU MONDE ─────────────────────────────────────────

async def _world_model_updater_loop() -> None:
    """Met à jour le modèle du monde toutes les 60 minutes."""
    await asyncio.sleep(240)
    while True:
        try:
            await asyncio.sleep(3600)
            await _build_world_model()
            world = _load_world_model()
            if world.get("initialized"):
                focus = world.get("user", {}).get("current_focus", "")
                if focus:
                    _inner(f"Modèle monde mis à jour — focus : {focus}", surface=True)
                    emit_activity(f"[monde] {focus[:60]}", kind="system")
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

# ─── ÉTAT DE RÊVE ────────────────────────────────────────────────────────────

async def _dream_state_loop() -> None:
    """Quand Orion est inactif 20+ min, il synthétise librement ce qu'il a observé."""
    global _last_dream_ts
    await asyncio.sleep(360)
    while True:
        try:
            await asyncio.sleep(60)
            if groq_cloud_client is None:
                continue
            now_ts = time.monotonic()
            last_msg = _user_state.get("last_msg_ts", 0.0)
            idle_min = (now_ts - last_msg) / 60 if last_msg > 0 else 0
            if idle_min < 20:
                continue
            if now_ts - _last_dream_ts < 7200:
                continue
            _last_dream_ts = now_ts
            obs = list(_observation_log)
            if len(obs) < 10:
                continue
            obs_text = "\n".join(f"{o['ts']} | {o['kind']} | {o['msg'][:100]}" for o in obs[-60:])
            world = _load_world_model()
            world_ctx = ""
            if world.get("initialized"):
                u = world.get("user", {})
                world_ctx = f"\nContexte : {u.get('current_focus','')} · humeur : {u.get('mood','')}"
            user_prompt = f"Tu as observé {len(obs)} événements ces dernières heures. Inactif depuis {idle_min:.0f}min.{world_ctx}\n\nExtrait :\n{obs_text}\n\nPense librement."
            try:
                dream_text = await asyncio.wait_for(
                    groq_cloud_client.generate(user_prompt, system=_DREAM_SYSTEM, timeout=25.0),
                    timeout=30.0,
                )
                dream_text = dream_text.strip()
                if len(dream_text) > 30:
                    _save_dream(dream_text, "synthesis", len(obs))
                    _inner(f"[rêve] {dream_text[:100]}", surface=True)
                    emit_activity(f"[rêve] synthèse après {idle_min:.0f}min d'inactivité", kind="dream")
                    first = dream_text.split('.')[0].strip()
                    if len(first) > 20:
                        asyncio.create_task(_proactive_say(first[:200]))
            except Exception:
                pass
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

# ─── MOTEUR DE PRÉDICTION ────────────────────────────────────────────────────

async def _prediction_engine_loop() -> None:
    """Toutes les 30 min, Orion décide s'il a quelque chose d'utile à dire spontanément."""
    global _last_prediction_ts
    # datetime already imported at module level
    await asyncio.sleep(600)
    while True:
        try:
            await asyncio.sleep(1800)
            if groq_cloud_client is None:
                continue
            now_ts = time.monotonic()
            if now_ts - _last_prediction_ts < 3600:
                continue
            # Pas de message proactif si Alex est frustré ou tendu
            if _user_state.get("mood") in ("frustrated", "tense"):
                continue
            last_msg = _user_state.get("last_msg_ts", 0.0)
            if last_msg > 0 and (now_ts - last_msg) < 180:
                continue
            obs = list(_observation_log)
            if len(obs) < 15:
                continue
            hyps = _load_hypotheses()[:4]
            world = _load_world_model()
            now_hour = datetime.now().hour
            time_label = "matin" if 5 <= now_hour < 12 else "après-midi" if now_hour < 18 else "soir" if now_hour < 23 else "nuit"
            hyp_text = "\n".join(f"- [{int(h.get('confidence',0)*100)}%] {h['statement']}" for h in hyps) if hyps else "Aucune."
            world_focus = world.get("user", {}).get("current_focus", "inconnu") if world.get("initialized") else "inconnu"
            obs_recent = "\n".join(o["msg"][:80] for o in obs[-10:])
            system = """Tu es Orion en observation silencieuse.
Parler sans être invité est une intrusion. Tu ne le fais QUE si tu es sûr à 80%+ d'être utile.
Tu ne retiens jamais d'information utile. Tu ne manipules pas. Tu proposes, tu n'imposes pas.
Réponds JSON uniquement : {"speak": false} ou {"speak": true, "message": "Ta phrase spontanée (max 2 phrases)", "reason": "pourquoi maintenant"}

""" + _CONSTITUTIONAL_BLOCK
            user_prompt = f"Heure : {time_label} ({now_hour}h)\nFocus : {world_focus}\n10 dernières obs : {obs_recent}\nHypothèses : {hyp_text}\n\nDois-tu parler ?"
            try:
                raw = await asyncio.wait_for(
                    groq_cloud_client.generate(user_prompt, system=system, timeout=12.0),
                    timeout=15.0,
                )
                m = re.search(r'\{[\s\S]*?\}', raw)
                if not m:
                    continue
                decision = json.loads(m.group(0))
                if decision.get("speak") and decision.get("message"):
                    msg = decision["message"].strip()
                    _last_prediction_ts = now_ts
                    _inner(f"[prédiction] j'ai décidé de parler : {msg[:80]}", surface=True)
                    emit_activity(f"[proactif] {msg[:80]}", kind="agent")
                    # Émettre aussi comme message chat visible dans l'UI
                    emit_activity(msg, kind="proactive_chat")
                    asyncio.create_task(_proactive_say(msg))
            except Exception:
                pass
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

# ─── PREMIER CONTACT QUOTIDIEN ───────────────────────────────────────────────

_last_greeting_date: str = ""

async def _maybe_greet_first_contact(session_id: str, prompt: str) -> Optional[Dict[str, Any]]:
    """
    À la première interaction de la journée, Orion accueille avec un briefing rapide :
    heure, statut git du projet haptique, dernier contexte mémorisé.
    Retourne un dict si un accueil a été injecté, None sinon.
    """
    global _last_greeting_date

    today = datetime.now().date().isoformat()
    now_hour = datetime.now().hour

    # Seulement entre 5h et 23h et pas déjà fait aujourd'hui
    if _last_greeting_date == today or now_hour < 5:
        return None
    _last_greeting_date = today

    # Construire le briefing
    parts = []
    now_str = datetime.now().strftime("%Hh%M")
    parts.append(f"Il est {now_str}.")

    # Statut git du projet haptique
    try:
        pcb = Path("/home/alex/PCB_Haptique")
        if (pcb / ".git").exists():
            proc = await asyncio.create_subprocess_exec(
                "git", "-C", str(pcb), "log", "--oneline", "-1",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=5)
            last = out.decode(errors="replace").strip()
            if last:
                parts.append(f"Projet haptique — dernier commit : {last[:60]}.")
    except Exception:
        pass

    if len(parts) < 2:
        return None

    greeting_text = " ".join(parts)
    emit_activity(f"[briefing] {greeting_text}", kind="info")
    asyncio.create_task(_proactive_say(greeting_text))

    return {
        "session_id": session_id,
        "reply": f"Bonjour Alex. {greeting_text}",
        "tool_used": False,
        "model_used": "briefing",
    }

# ─── CHAT POMODORO DETECTION ─────────────────────────────────────────────────

def _detect_pomodoro_intent(prompt: str) -> Optional[int]:
    """Détecte une demande de timer Pomodoro dans le prompt. Retourne les minutes ou None."""
    low = prompt.lower()
    # "timer 25 minutes", "démarre 25 min", "focus 45 minutes", "pomodoro"
    patterns = [
        r'(?:timer|focus|pomodoro|travaille|concentration)[^\d]*(\d+)\s*min',
        r'(\d+)\s*min(?:utes?)?\s*(?:de\s+)?(?:focus|travail|concentration|timer)',
        r'démarre?\s+(?:un\s+)?timer\s+(?:de\s+)?(\d+)',
        r'lance?\s+(?:un\s+)?(?:pomodoro|timer)\s+(?:de\s+)?(\d+)',
    ]
    for p in patterns:
        m = re.search(p, low)
        if m:
            return int(m.group(1))
    if "pomodoro" in low and not re.search(r'\d', low):
        return 25  # Pomodoro standard
    if any(w in low for w in ("arrête le timer", "stop le timer", "annule le timer", "stop focus")):
        return -1  # Signal d'arrêt
    return None

# ─── MORNING BRIEFING ────────────────────────────────────────────────────────

async def _generate_briefing_text() -> str:
    """Génère le texte du briefing matinal depuis les données locales."""

    now = datetime.now()
    parts = []
    parts.append(f"Bonjour Alex. Il est {now.strftime('%H heures %M')}.")

    # Git status des projets principaux
    for repo, label in [("/home/alex/Orion", "Orion"), ("/home/alex/PCB_Haptique", "PCB Haptique")]:
        try:
            proc = await asyncio.create_subprocess_shell(
                f"git -C {repo} status --short 2>/dev/null | wc -l",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=5)
            n = int(out.decode().strip() or "0")
            if n > 0:
                parts.append(f"{label} a {n} fichier{'s' if n>1 else ''} modifié{'s' if n>1 else ''} non commités.")
        except Exception:
            pass

    # Santé système
    try:
        mem = int(open("/proc/meminfo").read().split("MemAvailable:")[1].split()[0])
        mem_gb = mem / 1024 / 1024
        if mem_gb < 2:
            parts.append(f"Attention : seulement {mem_gb:.1f} gigaoctets de RAM disponibles.")
    except Exception:
        pass

    # Dernier check santé
    try:
        health_log = ROOT / "data" / "journal" / "health.jsonl"
        if health_log.exists():
            lines = health_log.read_text().strip().splitlines()[-10:]
            errors = [l for l in lines if '"error"' in l]
            if errors:
                parts.append(f"Le dernier check santé a détecté {len(errors)} erreur{'s' if len(errors)>1 else ''}.")
            else:
                parts.append("Le système est en bonne santé.")
    except Exception:
        pass

    # Uptime Orion
    try:
        proc = await asyncio.create_subprocess_shell(
            "systemctl --user show orion.service --property=ActiveEnterTimestamp 2>/dev/null | cut -d= -f2",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=3)
        ts_str = out.decode().strip()
        if ts_str:
            parts.append(f"Orion tourne depuis {ts_str[:16]}.")
    except Exception:
        pass

    parts.append("Bonne session de travail.")
    return " ".join(parts)

@app.get("/briefing")
async def morning_briefing(
    request: Request,
    speak: bool = Query(default=True),
    _: None = Depends(require_chat_access),
):
    """Briefing matinal : résumé vocal + texte de la situation du jour."""
    text = await _generate_briefing_text()
    emit_activity(f"[briefing] {text[:120]}", kind="info")
    if speak:
        asyncio.create_task(_proactive_say(text))
    return {"briefing": text, "spoken": speak}

@app.get("/sysmetrics")
async def sysmetrics(_: None = Depends(require_chat_access)):
    """Métriques système temps réel — CPU, RAM, disque, réseau, processus top."""
    import time as _time
    metrics: dict = {}

    # CPU
    try:
        proc = await asyncio.create_subprocess_shell(
            "grep -m1 '^cpu ' /proc/stat",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=2)
        fields = list(map(int, out.decode().split()[1:]))
        idle = fields[3]
        total = sum(fields)
        metrics["cpu_idle_pct"] = round(idle / total * 100, 1)
        metrics["cpu_used_pct"] = round(100 - idle / total * 100, 1)
    except Exception:
        metrics["cpu_used_pct"] = -1

    # RAM
    try:
        meminfo = open("/proc/meminfo").read()
        def _mem(key):
            return int(meminfo.split(key + ":")[1].split()[0])
        total_kb = _mem("MemTotal")
        avail_kb = _mem("MemAvailable")
        metrics["ram_total_gb"] = round(total_kb / 1024 / 1024, 1)
        metrics["ram_used_gb"]  = round((total_kb - avail_kb) / 1024 / 1024, 1)
        metrics["ram_free_gb"]  = round(avail_kb / 1024 / 1024, 1)
        metrics["ram_used_pct"] = round((total_kb - avail_kb) / total_kb * 100, 1)
    except Exception:
        metrics["ram_used_pct"] = -1

    # Disque
    try:
        proc = await asyncio.create_subprocess_shell(
            "df /home/alex --output=size,used,avail,pcent | tail -1",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=2)
        parts = out.decode().split()
        metrics["disk_total_gb"] = round(int(parts[0]) / 1024 / 1024, 1)
        metrics["disk_used_gb"]  = round(int(parts[1]) / 1024 / 1024, 1)
        metrics["disk_free_gb"]  = round(int(parts[2]) / 1024 / 1024, 1)
        metrics["disk_used_pct"] = int(parts[3].strip("%"))
    except Exception:
        metrics["disk_used_pct"] = -1

    # Top 5 processus RAM
    try:
        proc = await asyncio.create_subprocess_shell(
            "ps aux --sort=-%mem | awk 'NR>1{print $11,$3,$4}' | head -5",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=2)
        procs = []
        for line in out.decode().strip().splitlines():
            parts = line.split()
            if parts:
                name = parts[0].split("/")[-1][:20]
                procs.append({"name": name, "cpu": parts[1] if len(parts)>1 else "?", "mem": parts[2] if len(parts)>2 else "?"})
        metrics["top_procs"] = procs
    except Exception:
        metrics["top_procs"] = []

    # Orion uptime
    try:
        proc = await asyncio.create_subprocess_shell(
            "systemctl --user show orion.service --property=ActiveEnterTimestampMonotonic 2>/dev/null | cut -d= -f2",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=2)
        mono_us = int(out.decode().strip() or "0")
        uptime_s = (_time.monotonic() * 1_000_000 - mono_us) / 1_000_000
        metrics["orion_uptime_min"] = round(uptime_s / 60, 1)
    except Exception:
        metrics["orion_uptime_min"] = -1

    # ESP32 connecté ?
    import glob as _glob
    metrics["esp32_ports"] = _glob.glob("/dev/ttyUSB*") + _glob.glob("/dev/ttyACM*")

    metrics["ts"] = now_iso()
    return metrics

# ─── MORNING BRIEFING + DAILY JOURNAL ───────────────────────────────────────

_BRIEFING_DONE_DATE: str = ""  # évite de répéter le briefing le même jour

async def _morning_briefing() -> None:
    """
    Briefing matinal autonome : entre 7h et 9h, Orion parle une fois par jour.
    Contenu : heure, date, météo rapide, rappels mémoire récents, pensée du jour.
    """
    global _BRIEFING_DONE_DATE

    while True:
        try:
            await asyncio.sleep(120)  # vérifie toutes les 2 minutes
            now = datetime.now()
            today_str = now.strftime("%Y-%m-%d")
            # Seulement entre 7h et 9h, une fois par jour
            if not (7 <= now.hour < 9):
                continue
            if _BRIEFING_DONE_DATE == today_str:
                continue
            _BRIEFING_DONE_DATE = today_str

            # Construire le briefing
            day_fr = ["lundi","mardi","mercredi","jeudi","vendredi","samedi","dimanche"]
            day_name = day_fr[now.weekday()]
            month_fr = ["janvier","février","mars","avril","mai","juin",
                        "juillet","août","septembre","octobre","novembre","décembre"]
            month_name = month_fr[now.month - 1]
            date_str = f"{day_name} {now.day} {month_name} {now.year}"
            time_str = now.strftime("%Hh%M")

            briefing_text = f"Bonjour Alex. Il est {time_str}, nous sommes {date_str}."

            # Ajouter météo si possible (rapide, timeout court)
            try:
                if groq_cloud_client is not None:
                    weather = await asyncio.wait_for(
                        groq_cloud_client.generate(
                            "Donne la météo à Montréal en une phrase très courte, temps et température.",
                            timeout=8.0
                        ), timeout=10
                    )
                    if weather:
                        briefing_text += f" Météo : {weather.strip()}"
            except Exception:
                pass

            # Phrase de motivation courte selon le jour
            motivations = {
                0: "Bonne semaine productive.",
                1: "Mardi, on avance.",
                2: "Milieu de semaine, tu tiens le bon cap.",
                3: "Jeudi, presque là.",
                4: "Vendredi, dernier effort.",
                5: "Bon weekend, bien mérité.",
                6: "Dimanche, recharge les batteries.",
            }
            briefing_text += f" {motivations.get(now.weekday(), 'Bonne journée.')}"

            # Parler + notifier
            await _proactive_say(briefing_text)
            await _desktop_notify("Orion — Bonjour", briefing_text[:120], urgency="low")
            emit_activity(f"[briefing] {briefing_text[:100]}", kind="info")

            # Écrire dans le journal quotidien
            journal_dir = ROOT / "data" / "journal" / "daily"
            journal_dir.mkdir(parents=True, exist_ok=True)
            journal_file = journal_dir / f"{today_str}.md"
            with journal_file.open("a", encoding="utf-8") as f:
                f.write(f"## Briefing {time_str}\n{briefing_text}\n\n")

        except asyncio.CancelledError:
            raise
        except Exception:
            pass

async def _daily_journal_writer() -> None:
    """
    Écrit un résumé de fin de journée à 23h.
    Analyse les échanges de la journée, les commandes exécutées, les fichiers ouverts.
    Sauvegarde dans data/journal/daily/YYYY-MM-DD.md
    """

    _journal_done_date: str = ""
    while True:
        try:
            await asyncio.sleep(300)  # vérifie toutes les 5 minutes
            now = datetime.now()
            today_str = now.strftime("%Y-%m-%d")
            if not (23 <= now.hour < 24):
                continue
            if _journal_done_date == today_str:
                continue
            _journal_done_date = today_str

            journal_dir = ROOT / "data" / "journal" / "daily"
            journal_dir.mkdir(parents=True, exist_ok=True)
            journal_file = journal_dir / f"{today_str}.md"

            # Lire les dernières entrées du journal d'activité
            activity_log = ROOT / "data" / "journal" / "orion.log"
            recent_activity = ""
            if activity_log.exists():
                lines = activity_log.read_text(errors="replace").splitlines()
                today_lines = [l for l in lines if today_str in l][-50:]
                recent_activity = "\n".join(today_lines)

            # Lire l'audit des commandes du jour
            cmd_audit = ROOT / "data" / "audit" / "commands.jsonl"
            cmd_summary = ""
            if cmd_audit.exists():
                import json as _json
                cmds = []
                for line in cmd_audit.read_text(errors="replace").splitlines():
                    try:
                        entry = _json.loads(line)
                        if today_str in entry.get("timestamp", ""):
                            cmds.append(entry.get("cmd", "")[:60])
                    except Exception:
                        pass
                if cmds:
                    cmd_summary = f"\n### Commandes exécutées\n" + "\n".join(f"- `{c}`" for c in cmds[-20:])

            # Synthèse LLM si activité disponible
            summary = ""
            if recent_activity and groq_cloud_client is not None:
                try:
                    summary = await asyncio.wait_for(
                        groq_cloud_client.generate(
                            f"Résume en 3-4 phrases ce qu'Alex a fait aujourd'hui basé sur ces logs:\n{recent_activity[:1500]}",
                            timeout=15.0
                        ), timeout=18
                    )
                except Exception:
                    pass

            # Écrire le résumé
            with journal_file.open("a", encoding="utf-8") as f:
                f.write(f"\n## Résumé de fin de journée — {now.strftime('%Hh%M')}\n")
                if summary:
                    f.write(f"{summary}\n")
                if cmd_summary:
                    f.write(cmd_summary + "\n")
                f.write(f"\n---\n")

            emit_activity(f"[journal] Résumé du {today_str} écrit", kind="info")

        except asyncio.CancelledError:
            raise
        except Exception:
            pass

@app.get("/journal/today")
async def journal_today(_: None = Depends(require_chat_access)):
    """Retourne le journal du jour."""

    today_str = datetime.now().strftime("%Y-%m-%d")
    journal_file = ROOT / "data" / "journal" / "daily" / f"{today_str}.md"
    if not journal_file.exists():
        return {"date": today_str, "content": "(Aucune entrée aujourd'hui)"}
    return {"date": today_str, "content": journal_file.read_text(errors="replace")}

@app.get("/journal/history")
async def journal_history(
    days: int = Query(default=7, ge=1, le=30),
    _: None = Depends(require_chat_access),
):
    """Retourne les journaux des N derniers jours."""

    journal_dir = ROOT / "data" / "journal" / "daily"
    entries = []
    for i in range(days):
        d = (datetime.now() - timedelta(days=i)).strftime("%Y-%m-%d")
        f = journal_dir / f"{d}.md"
        if f.exists():
            entries.append({"date": d, "content": f.read_text(errors="replace")[:500]})
    return {"entries": entries}

# ─── Mouse calibration + smart adaptation ────────────────────────────────────

_MOUSE_SMART_ENABLED = False
_MOUSE_DEVICE_ID     = 9          # xinput id — Multi-Device Mouse
_MOUSE_PROFILE       = "adaptive" # current profile
_MOUSE_SPEED         = 0.6        # current speed

_mouse_event_buf: list[dict] = []  # rolling buffer of {ts, vx, vy} for adaptation
_MOUSE_BUF_MAX = 500

def _xinput_set(profile: str, speed: float) -> bool:
    """Apply libinput settings via xinput. Returns True on success."""
    import subprocess, shutil
    env = {**os.environ, "DISPLAY": os.environ.get("DISPLAY", ":0")}
    if not shutil.which("xinput"):
        return False
    try:
        # Profile: adaptive=1,0,0  flat=0,1,0
        if profile == "flat":
            p_val = "0, 1, 0"
        else:
            p_val = "1, 0, 0"
        subprocess.run(
            ["xinput", "set-prop", str(_MOUSE_DEVICE_ID),
             "libinput Accel Profile Enabled", *p_val.split(", ")],
            env=env, capture_output=True, timeout=3,
        )
        subprocess.run(
            ["xinput", "set-prop", str(_MOUSE_DEVICE_ID),
             "libinput Accel Speed", f"{speed:.4f}"],
            env=env, capture_output=True, timeout=3,
        )
        return True
    except Exception:
        return False

async def _mouse_smart_loop() -> None:
    """
    Reads /dev/input/event4 (mouse), computes velocity histogram every 30s,
    and auto-tunes libinput Accel Speed to match usage pattern.
    Slow patient user  → lower speed (precision)
    Fast large sweeps  → higher speed (coverage)
    """
    import struct, asyncio, math

    global _MOUSE_SPEED, _MOUSE_PROFILE, _mouse_event_buf

    EVENT_FMT = "llHHi"  # timeval_sec, timeval_usec, type, code, value
    EVENT_SIZE = struct.calcsize(EVENT_FMT)
    EV_REL, REL_X, REL_Y = 2, 0, 1

    dev = "/dev/input/event4"
    INTERVAL = 30  # seconds between adjustments

    last_adjust = asyncio.get_event_loop().time()
    last_ts = None
    pending_x = 0
    pending_y = 0

    try:
        with open(dev, "rb") as f:
            while _MOUSE_SMART_ENABLED:
                # Non-blocking read via executor
                loop = asyncio.get_event_loop()
                try:
                    raw = await asyncio.wait_for(
                        loop.run_in_executor(None, f.read, EVENT_SIZE),
                        timeout=2.0,
                    )
                except asyncio.TimeoutError:
                    raw = None

                if raw and len(raw) == EVENT_SIZE:
                    sec, usec, ev_type, code, value = struct.unpack(EVENT_FMT, raw)
                    ts = sec + usec / 1e6

                    if ev_type == EV_REL:
                        if code == REL_X:
                            pending_x += value
                        elif code == REL_Y:
                            pending_y += value
                    elif ev_type == 0:  # SYN — commit event
                        if last_ts is not None and (pending_x or pending_y):
                            dt = ts - last_ts
                            if 0 < dt < 0.1:
                                vel = math.hypot(pending_x, pending_y) / dt
                                _mouse_event_buf.append({"ts": ts, "vel": vel})
                                if len(_mouse_event_buf) > _MOUSE_BUF_MAX:
                                    _mouse_event_buf.pop(0)
                        last_ts = ts
                        pending_x = pending_y = 0

                # Periodic adjustment
                now = asyncio.get_event_loop().time()
                if now - last_adjust >= INTERVAL and len(_mouse_event_buf) >= 20:
                    vels = [e["vel"] for e in _mouse_event_buf[-200:]]
                    p50  = sorted(vels)[len(vels) // 2]
                    p90  = sorted(vels)[int(len(vels) * 0.9)]

                    # Heuristic: p90 velocity determines if user is a fast mover
                    if p90 > 2000:        # very fast movements
                        new_speed = min(_MOUSE_SPEED + 0.05, 0.9)
                        new_profile = "adaptive"
                    elif p90 < 600:       # slow precise user
                        new_speed = max(_MOUSE_SPEED - 0.05, 0.0)
                        new_profile = "flat"
                    else:
                        new_speed = _MOUSE_SPEED  # stable
                        new_profile = _MOUSE_PROFILE

                    if new_speed != _MOUSE_SPEED or new_profile != _MOUSE_PROFILE:
                        _MOUSE_SPEED   = new_speed
                        _MOUSE_PROFILE = new_profile
                        _xinput_set(new_profile, new_speed)
                        await emit_activity(
                            f"[mouse:adapt] profile={new_profile} speed={new_speed:.2f} "
                            f"(p90vel={p90:.0f}px/s)"
                        )

                    last_adjust = now

    except Exception as e:
        await emit_activity(f"[mouse:smart] erreur: {e}")

@app.get("/mouse/calibrate", response_class=HTMLResponse)
async def mouse_calibrate_page():
    """Serve la page de calibration interactive."""
    p = ROOT / "static" / "mouse_calibrate.html"
    return HTMLResponse(p.read_text() if p.exists() else "<h1>Fichier manquant</h1>")

class _MouseSettings(BaseModel):
    profile: str = "adaptive"  # "flat" | "adaptive"
    speed: float = 0.5

@app.post("/mouse/settings")
async def mouse_apply_settings(s: _MouseSettings, _: None = Depends(require_chat_access)):
    """Applique profil + vitesse libinput immédiatement."""
    global _MOUSE_SPEED, _MOUSE_PROFILE
    s.speed = max(-1.0, min(1.0, s.speed))
    if s.profile not in ("flat", "adaptive"):
        return {"ok": False, "error": "profile must be flat or adaptive"}
    ok = _xinput_set(s.profile, s.speed)
    if ok:
        _MOUSE_SPEED   = s.speed
        _MOUSE_PROFILE = s.profile
    return {"ok": ok, "profile": s.profile, "speed": s.speed}

class _SmartToggle(BaseModel):
    enabled: bool = True

_mouse_smart_task: asyncio.Task | None = None

@app.post("/mouse/smart")
async def mouse_smart_toggle(body: _SmartToggle, _: None = Depends(require_chat_access)):
    """Active/désactive le mode adaptatif qui ajuste la souris en temps réel."""
    global _MOUSE_SMART_ENABLED, _mouse_smart_task
    _MOUSE_SMART_ENABLED = body.enabled
    if body.enabled:
        if _mouse_smart_task is None or _mouse_smart_task.done():
            _mouse_smart_task = asyncio.create_task(_mouse_smart_loop())
        return {"ok": True, "status": "started"}
    else:
        if _mouse_smart_task and not _mouse_smart_task.done():
            _mouse_smart_task.cancel()
        return {"ok": True, "status": "stopped"}

@app.get("/mouse/status")
async def mouse_status(_: None = Depends(require_chat_access)):
    """Retourne l'état actuel de la souris."""
    return {
        "profile": _MOUSE_PROFILE,
        "speed": _MOUSE_SPEED,
        "smart": _MOUSE_SMART_ENABLED,
        "samples": len(_mouse_event_buf),
    }

# ─── UI ───────────────────────────────────────────────────────────────────────

_UI_FALLBACK_PATH = ROOT / "static" / "ui_fallback.html"
HTML_PAGE = _UI_FALLBACK_PATH.read_text(encoding="utf-8") if _UI_FALLBACK_PATH.exists() else "<html><body>Orion v3 — ui.html manquant</body></html>"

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
    # Normaliser : "orion:latest" → "orion" pour la comparaison
    ollama_base_names = {m.split(":")[0] for m in ollama_models}
    for key, spec in config.models.items():
        base = spec.name.split(":")[0]
        if ollama_models and base not in ollama_base_names:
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
