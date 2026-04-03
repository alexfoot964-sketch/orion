#!/usr/bin/env python3
import asyncio, base64, hashlib, ipaddress, json, os, secrets, shlex, shutil, sys, signal, re, socket, time, unicodedata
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
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

# ─── Modules Orion ────────────────────────────────────────────────────────────
_SemanticMemoryCls: Optional[Any] = None
try:
    from memory.semantic import SemanticMemory as _SemanticMemory
    _SemanticMemoryCls = _SemanticMemory
    _SEMANTIC_IMPORT_OK = True
except ImportError:
    _SEMANTIC_IMPORT_OK = False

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

_GoalStoreCls: Optional[Any] = None
try:
    from agent.goals import GoalStore as _GoalStore
    _GoalStoreCls = _GoalStore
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
TASKS_DIR   = ROOT / "data" / "agent"   / "tasks"
OPS_DIR     = ROOT / "data" / "ops"
APPROVALS_FILE = OPS_DIR / "approvals.json"
ALERT_LOG = OPS_DIR / "alerts.jsonl"
ROUTING_WEIGHTS_FILE = OPS_DIR / "routing_weights.json"

for p in [JOURNAL.parent, MEMORY_FILE.parent, ERROR_LOG.parent, OPS_DIR]:
    p.mkdir(parents=True, exist_ok=True)
for f in [ERROR_LOG, SECURITY_LOG, ALERT_LOG]:
    if not f.exists():
        f.touch()

# ─── Runtime mode & policy ─────────────────────────────────────────────────────

ORION_MODE = os.environ.get("ORION_MODE", "dev").strip().lower()
STRICT_PROD = ORION_MODE in {"prod", "production"}
STRICT_LOCAL_AUTH = os.environ.get("ORION_STRICT_LOCAL_AUTH", "").strip().lower() in {"1", "true", "yes"}
REQUIRE_KEY_FOR_SENSITIVE = STRICT_PROD or STRICT_LOCAL_AUTH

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

AGENT_MAX_RUNNING = max(1, int(os.environ.get("ORION_AGENT_MAX_RUNNING", "2")))
AGENT_DEFAULT_MAX_DURATION_SEC = _env_int("ORION_AGENT_MAX_DURATION_SEC", 900, 30, 86_400)
AGENT_DEFAULT_MAX_STEPS_TOTAL = _env_int("ORION_AGENT_MAX_STEPS_TOTAL", 80, 1, 1000)
AGENT_DEFAULT_MAX_REPLANS = _env_int("ORION_AGENT_MAX_REPLANS", 3, 0, 100)
SEMANTIC_PREWARM = os.environ.get("ORION_SEMANTIC_PREWARM", "true").strip().lower() in {"1", "true", "yes"}

# ─── Prompts ──────────────────────────────────────────────────────────────────

BASE_SYSTEM = """IMPORTANT: Tu es Orion, l'orchestrateur IA personnel d'Oracle.
Ne parle jamais de NASA, capsules ou missions spatiales.

RÈGLES:
- Réponds court et direct, sans salutations.
- Si l'utilisateur demande une répétition exacte, recopie mot pour mot.
- Tu es instancié sur {model_name}.

{model_role}

PROFIL UTILISATEUR:
{profile_context}

PRÉFÉRENCES SESSION:
{prefs_context}

HISTORIQUE (derniers échanges):
{history}

QUESTION:
"""

MODEL_ROLES = {
    "code":          "RÔLE: Expert code. Fournis du code propre avec explications concises.",
    "reasoning":     "RÔLE: Analyste. Structure: contexte → analyse → conclusion.",
    "creative":      "RÔLE: Créatif. Réponds avec richesse stylistique et originalité.",
    "conversational":"RÔLE: Conversation naturelle. Sois direct et humain.",
    "fast":          "RÔLE: Réponse rapide et précise.",
    "general":       "RÔLE: Usage général. Équilibre précision et concision.",
    "lightweight":   "RÔLE: Réponse ultra-brève.",
}

DEFAULT_MODELS = {
    "fast":          {"name": "llama3.2:3b",       "timeout": 30},
    "general":       {"name": "llama3:latest",      "timeout": 60},
    "reasoning":     {"name": "mistral:latest",     "timeout": 90},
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

# ─── Router ───────────────────────────────────────────────────────────────────

@dataclass
class RouteResult:
    model_key: str
    model_name: str
    reason: str
    confidence: str

def _normalize(text: str) -> str:
    """Minuscules + supprime les accents pour une correspondance robuste."""
    return ''.join(
        c for c in unicodedata.normalize('NFD', text.lower())
        if unicodedata.category(c) != 'Mn'
    )

_SMALLTALK_PATTERNS = [
    re.compile(r"^(salut|bonjour|bonsoir|hello|hi|yo|coucou)[\s!.?]*$", re.I),
    re.compile(r"^(merci|thanks)[\s!.?]*$", re.I),
    re.compile(r"^(qui\s+es?\s+tu|tu\s+es\s+qui|who\s+are\s+you)[\s!.?]*$", re.I),
    re.compile(r"^(que\s+fais\s+tu|tu\s+fais\s+quoi|what\s+can\s+you\s+do)[\s!.?]*$", re.I),
]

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
            regexes = [
                re.compile(r'(?<!\w)' + re.escape(kw) + r'(?!\w)')
                for kw in norm_kws
            ]
            compiled.append((rule, norm_kws, regexes))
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
        except Exception:
            pass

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
        tokens = re.findall(r"[a-z0-9]+", norm_prompt)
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
        norm = _normalize(prompt)
        raw = prompt.strip()

        best_score = 0
        best_rule: Optional[RouteRule] = None
        best_hits: List[str] = []

        for rule, norm_kws, regexes in self._norm_rules:
            hits = [
                kw for kw, rgx in zip(norm_kws, regexes)
                if rgx.search(norm)
            ]
            score = len(hits) * rule.priority * self.dynamic_weight_for(rule.model)
            if score > best_score:
                best_score = score
                best_rule = rule
                best_hits = hits

        if best_rule is None or best_score == 0:
            fuzzy = self._classify_fuzzy(norm)
            if fuzzy is not None:
                return fuzzy
            # Petite conversation / identité: accélération uniquement si rien n'a matché.
            if raw and any(p.search(raw) for p in _SMALLTALK_PATTERNS):
                key = "fast" if "fast" in self._config.models else self._config.default_model
                spec = self._config.get_model(key)
                reason = "smalltalk_fast" if key == "fast" else "smalltalk"
                conf = "medium" if key == "fast" else "low"
                return RouteResult(key, spec.name, reason, conf)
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
    (re.compile(r'\b(court|bref|concis|brièvement)\b', re.I),                      "style", "court"),
    (re.compile(r'\b(détaillé|complet|exhaustif|développe|approfondi)\b', re.I),   "style", "long"),
    (re.compile(r'(pas\s+poli|sans\s+politesse|sans\s+formule|sois\s+direct)', re.I), "ton", "direct"),
    (re.compile(r'\b(formel|soutenu|professionnel)\b', re.I),                       "ton",  "formel"),
    (re.compile(r'\bréponds?\s+en\s+anglais\b', re.I),                             "langue", "en"),
    (re.compile(r'\bréponds?\s+en\s+fran[cç]ais\b', re.I),                        "langue", "fr"),
]

PREF_RESET = re.compile(
    r'\b(normal|réinitialis|reset\s+prefs?|par\s+défaut|oublie\s+mes\s+pr[eé]f[eé]rences)\b', re.I
)

PREF_LABELS = {
    ("style", "court"):  "Réponse courte (2-3 phrases max).",
    ("style", "long"):   "Réponse complète et détaillée.",
    ("ton",   "direct"): "Pas de politesse, sois direct.",
    ("ton",   "formel"): "Ton formel et professionnel.",
    ("langue","en"):     "Réponds en anglais.",
    ("langue","fr"):     "Réponds en français.",
}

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
            tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self._path)

    def get(self, session_id: str) -> Dict[str, str]:
        return self._data.get(session_id, {})

    async def detect_and_update(self, session_id: str, text: str) -> List[str]:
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
        import asyncio as _aio
        try:
            loop = _aio.get_running_loop()
            loop.create_task(self._save())
        except RuntimeError:
            # Hors contexte async (tests, CLI) : écriture synchrone
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self._path)

    def get_context_block(self, session_id: str) -> str:
        prefs = self.get(session_id)
        if not prefs:
            return "[Aucune préférence active]"
        lines = [PREF_LABELS.get((k, v), f"{k}={v}") for k, v in prefs.items()]
        return "\n".join(f"- {l}" for l in lines)

    def count(self, session_id: str) -> int:
        return len(self.get(session_id))

def _detect_hesitation(text: str) -> bool:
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

class UserProfile:
    def __init__(self, path: Path):
        self._path = path
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._facts: Dict[str, str] = {}
        self.load()

    def load(self):
        if not self._path.exists():
            self._facts = {}
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            raw = data.get("facts", {})
            self._facts = {k: v["value"] if isinstance(v, dict) else v
                           for k, v in raw.items()}
        except Exception:
            self._facts = {}

    async def save(self):
        async with _PROFILE_LOCK:
            tmp = self._path.with_suffix(".tmp")
            data = {
                "version": "1",
                "updated": datetime.now(timezone.utc).isoformat(),
                "facts": {k: {"value": v} for k, v in self._facts.items()}
            }
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self._path)

    def get_context_block(self) -> str:
        if not self._facts:
            return "[Aucun profil enregistré]"
        parts = [f"{k}={v}" for k, v in self._facts.items()]
        return ", ".join(parts)

    def count(self) -> int:
        return len(self._facts)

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
ORION_SESSION_SUMMARY_THRESHOLD = _env_int("ORION_SESSION_SUMMARY_THRESHOLD", 20, 5, 200)
_SUMMARIES_DIR = ROOT / "data" / "memory" / "summaries"
_SUMMARIES_DIR.mkdir(parents=True, exist_ok=True)


def _estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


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

    def _load_from_disk(self, session_id: str):
        if not self.path.exists():
            self.sessions[session_id] = []
            return
        exs = []
        with self.path.open("r", encoding="utf-8") as f:
            for line in f:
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
        self.sessions[session_id] = exs[-self.max_history:]

    def get_pairs(self, session_id: str) -> List[Dict]:
        if session_id not in self.sessions:
            self._load_from_disk(session_id)
        return self.sessions.get(session_id, [])

    def get_history_text(self, session_id: str) -> str:
        pairs = self.get_context_window(session_id)
        if not pairs:
            return "[Nouvelle conversation]"
        lines = []
        # Injecter résumé si disponible
        summary = _load_session_summary(session_id)
        if summary:
            lines.append(f"[RÉSUMÉ PRÉCÉDENT]\n{summary}\n\n[RÉCENT]")
        for ex in pairs:
            lines.append(f"Oracle: {ex['user']}")
            lines.append(f"Orion: {ex['assistant']}")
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
            result.insert(0, ex)
            used += t
        return result

    async def add_exchange(self, session_id: str, user_msg: str, assistant_msg: str,
                           model_used: str = "", route_reason: str = "", duration_ms: int = 0):
        if session_id not in self.sessions:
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
        async with _CONV_LOCK:
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        # Indexation sémantique hors chemin critique (ne bloque pas la réponse)
        if semantic_memory is not None and semantic_memory.available:
            asyncio.create_task(
                _index_semantic_exchange(
                    session_id=session_id,
                    user_msg=user_msg,
                    assistant_msg=assistant_msg,
                    model_used=model_used,
                    timestamp=rec["timestamp"],
                )
            )
        # Persistance SQLite long-terme (dégradation gracieuse)
        if conv_store is not None and conv_store.available:
            tok = (len(user_msg) + len(assistant_msg)) // 4
            conv_store.add_exchange(session_id, "user",      user_msg,      model_used, tok)
            conv_store.add_exchange(session_id, "assistant", assistant_msg, model_used, tok)

# ─── Ollama Client ────────────────────────────────────────────────────────────

# ─── Cache LRU réponses Ollama ────────────────────────────────────────────────

import hashlib as _hashlib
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
        h = _hashlib.sha256(f"{model}|{prompt[:1000]}".encode()).hexdigest()
        return h

    def _should_skip(self, prompt: str) -> bool:
        if self._max == 0:
            return True
        if len(prompt) > 1000:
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


class OllamaClient:
    BASE = "http://127.0.0.1:11434"

    def __init__(self):
        self._model_cache: List[str] = []
        self._cache_ts: float = 0.0
        self._http: Optional[httpx.AsyncClient] = None

    def _http_client(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            self._http = httpx.AsyncClient(
                base_url=self.BASE,
                timeout=httpx.Timeout(120.0, connect=5.0),
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
            )
        return self._http

    async def aclose(self):
        if self._http is not None and not self._http.is_closed:
            await self._http.aclose()

    def build_prompt(self, model_key: str, model_name: str,
                     history: str, profile: str, prefs: str, user_prompt: str,
                     extra: str = "") -> str:
        role = MODEL_ROLES.get(model_key, MODEL_ROLES["fast"])
        system = BASE_SYSTEM.format(
            model_name=model_name,
            model_role=role,
            profile_context=profile,
            prefs_context=prefs,
            history=history,
        )
        question = user_prompt
        if extra:
            question += f"\n[{extra}]"
        return system + question + "\n\nREPONSE:"

    async def generate(self, model: str, prompt: str, timeout: int = 60) -> str:
        cached = await response_cache.get(model, prompt)
        if cached is not None:
            return cached
        http = self._http_client()
        async with _OLLAMA_SEM:
            r = await http.post(
                "/api/generate",
                timeout=timeout,
                json={"model": model, "prompt": prompt, "stream": False},
            )
            r.raise_for_status()
            result = (r.json().get("response") or "").strip() or "Erreur"
        await response_cache.set(model, prompt, result)
        return result

    async def generate_stream(self, model: str, prompt: str,
                               timeout: int = 120) -> AsyncGenerator[str, None]:
        http = self._http_client()
        async with _OLLAMA_SEM:
            async with http.stream(
                "POST",
                "/api/generate",
                timeout=timeout,
                json={"model": model, "prompt": prompt, "stream": True},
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

    async def list_models(self) -> List[str]:
        now = time.monotonic()
        if now - self._cache_ts < 30 and self._model_cache:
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

# ─── Orchestrator ─────────────────────────────────────────────────────────────

class Orion:
    def __init__(self, config: OrionConfig, router: QueryRouter,
                 memory: ConversationMemory, profile: UserProfile,
                 prefs_store: PreferencesStore, client: OllamaClient):
        self.config      = config
        self.router      = router
        self.memory      = memory
        self.profile     = profile
        self.prefs_store = prefs_store
        self.client      = client

    async def _refresh_user_context(self, session_id: str, prompt: str) -> None:
        tasks = [self.prefs_store.detect_and_update(session_id, prompt)]
        triggers = self.config.profile_triggers
        if not triggers or any(t in prompt.lower() for t in triggers):
            tasks.append(self.profile.extract_and_store(prompt))
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for r in results:
            if isinstance(r, Exception):
                log_error("context_refresh", f"{type(r).__name__}: {r}")

    async def _semantic_extra_context(self, prompt: str) -> str:
        if semantic_memory is None or not semantic_memory.available:
            return ""
        try:
            sem_ctx = await asyncio.wait_for(
                asyncio.to_thread(semantic_memory.search_as_context, prompt, 2),
                timeout=ORION_SEMANTIC_SEARCH_TIMEOUT_MS / 1000,
            )
            return sem_ctx or ""
        except asyncio.TimeoutError:
            log_error(
                "semantic_timeout",
                f"search_as_context timeout>{ORION_SEMANTIC_SEARCH_TIMEOUT_MS}ms",
            )
            return ""
        except Exception as e:
            log_error("semantic_search", f"{type(e).__name__}: {e}")
            return ""

    async def process(self, session_id: str, prompt: str) -> dict:
        if KILL_SWITCH.exists():
            raise HTTPException(503, "Kill switch actif")

        route = self.router.classify(prompt)
        spec  = self.config.get_model(route.model_key)

        # Précharge en parallèle pour réduire la latence du chemin /chat.
        refresh_task = asyncio.create_task(self._refresh_user_context(session_id, prompt))
        sem_task = asyncio.create_task(self._semantic_extra_context(prompt))

        # Fallback automatique si le modèle choisi est absent d'Ollama
        _avail = await self.client.list_models()
        if _avail and spec.name not in _avail:
            _fb = self.config.get_model(self.config.default_model)
            log_decision({"type": "model_fallback", "from": spec.name,
                          "to": _fb.name, "reason": "model_absent"})
            spec = _fb

        await refresh_task

        history   = self.memory.get_history_text(session_id)
        prof_ctx  = self.profile.get_context_block()
        prefs_ctx = self.prefs_store.get_context_block(session_id)
        extra     = "L'utilisateur hésite. Propose exactement 2 options numérotées, sans introduction." \
                    if _detect_hesitation(prompt) else ""
        sem_ctx = await sem_task
        if sem_ctx:
            extra = (extra + "\n" + sem_ctx).strip() if extra else sem_ctx
        full      = self.client.build_prompt(route.model_key, spec.name,
                                             history, prof_ctx, prefs_ctx, prompt, extra)
        t0 = time.monotonic()
        try:
            reply = await self.client.generate(spec.name, full, spec.timeout)
        except HTTPException:
            raise
        except httpx.TimeoutException:
            log_error("timeout", f"Timeout {spec.timeout}s", spec.name)
            raise HTTPException(504, f"Timeout ({spec.timeout}s) — modèle {spec.name}")
        except httpx.ConnectError:
            log_error("connect", "Ollama non joignable")
            raise HTTPException(503, "Ollama non joignable")
        except Exception as e:
            log_error("ollama", f"{type(e).__name__}: {e}", spec.name)
            raise HTTPException(502, f"Ollama: {type(e).__name__}: {e}")

        duration_ms = int((time.monotonic() - t0) * 1000)
        await self.memory.add_exchange(session_id, prompt, reply,
                                       spec.name, route.reason, duration_ms)
        log_decision({
            "type": "chat",
            "session_id": session_id,
            "prompt": prompt[:120],
            "reply": reply[:120],
            "model_used": spec.name,
            "model_key": route.model_key,
            "route_reason": route.reason,
            "confidence": route.confidence,
            "duration_ms": duration_ms,
        })
        return {
            "session_id": session_id,
            "reply": reply,
            "model_used": spec.name,
            "model_key": route.model_key,
            "route_reason": route.reason,
            "confidence": route.confidence,
            "duration_ms": duration_ms,
        }

    async def process_stream(self, session_id: str, prompt: str) -> AsyncGenerator[str, None]:
        if KILL_SWITCH.exists():
            yield json.dumps({"type": "error", "message": "Kill switch actif"})
            return

        route = self.router.classify(prompt)
        spec  = self.config.get_model(route.model_key)

        refresh_task = asyncio.create_task(self._refresh_user_context(session_id, prompt))
        sem_task = asyncio.create_task(self._semantic_extra_context(prompt))

        # Fallback automatique si modèle absent
        _avail = await self.client.list_models()
        if _avail and spec.name not in _avail:
            _fb = self.config.get_model(self.config.default_model)
            log_decision({"type": "model_fallback", "from": spec.name,
                          "to": _fb.name, "reason": "model_absent"})
            spec = _fb

        await refresh_task

        history   = self.memory.get_history_text(session_id)
        prof_ctx  = self.profile.get_context_block()
        prefs_ctx = self.prefs_store.get_context_block(session_id)
        extra     = "L'utilisateur hésite. Propose exactement 2 options numérotées, sans introduction." \
                    if _detect_hesitation(prompt) else ""
        sem_ctx = await sem_task
        if sem_ctx:
            extra = (extra + "\n" + sem_ctx).strip() if extra else sem_ctx
        full      = self.client.build_prompt(route.model_key, spec.name,
                                             history, prof_ctx, prefs_ctx, prompt, extra)

        yield json.dumps({"type": "route", "model": spec.name,
                          "model_key": route.model_key,
                          "reason": route.reason,
                          "confidence": route.confidence})

        t0 = time.monotonic()
        full_reply_parts: List[str] = []
        try:
            async for token in self.client.generate_stream(spec.name, full, spec.timeout):
                full_reply_parts.append(token)
                yield json.dumps({"type": "token", "content": token})
        except httpx.TimeoutException:
            log_error("timeout", f"Stream timeout {spec.timeout}s", spec.name)
            yield json.dumps({"type": "error", "message": f"Timeout ({spec.timeout}s)"})
            return
        except httpx.ConnectError:
            log_error("connect", "Ollama non joignable", spec.name)
            yield json.dumps({"type": "error", "message": "Ollama non joignable"})
            return
        except Exception as e:
            log_error("stream", f"{type(e).__name__}: {e}", spec.name)
            yield json.dumps({"type": "error", "message": str(e)})
            return

        full_reply = "".join(full_reply_parts)
        duration_ms = int((time.monotonic() - t0) * 1000)
        await self.memory.add_exchange(session_id, prompt, full_reply,
                                       spec.name, route.reason, duration_ms)
        log_decision({
            "type": "chat_stream",
            "session_id": session_id,
            "prompt": prompt[:120],
            "reply": full_reply[:120],
            "model_used": spec.name,
            "model_key": route.model_key,
            "route_reason": route.reason,
            "duration_ms": duration_ms,
        })
        yield json.dumps({"type": "done", "duration_ms": duration_ms,
                          "model_used": spec.name,
                          "model_key": route.model_key,
                          "route_reason": route.reason,
                          "confidence": route.confidence})

# ─── Helpers ──────────────────────────────────────────────────────────────────

def now_iso():
    return datetime.now(timezone.utc).isoformat()

def log_decision(d: dict):
    try:
        with JOURNAL.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"timestamp": now_iso(), **d}, ensure_ascii=False) + "\n")
    except Exception:
        pass

def log_error(kind: str, detail: str, model: str = ""):
    try:
        with ERROR_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps({
                "timestamp": now_iso(), "kind": kind,
                "model": model, "detail": detail
            }, ensure_ascii=False) + "\n")
    except Exception:
        pass
    # Miroir runtime (best effort) pour l'observabilité
    try:
        _RUNTIME_METRICS["last_error"] = f"{kind}:{detail[:200]}"
        _RUNTIME_METRICS["last_error_ts"] = now_iso()
    except Exception:
        pass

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
        except Exception:
            pass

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
            await asyncio.sleep(60)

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
    runner = asyncio.create_task(scheduler._run_loop())
    await _recover_agent_tasks_on_boot()
    prewarm_task = None
    if SEMANTIC_PREWARM:
        prewarm_task = asyncio.create_task(_task_semantic_prewarm())
    try:
        yield
    finally:
        scheduler.stop()
        runner.cancel()
        if prewarm_task is not None and not prewarm_task.done():
            prewarm_task.cancel()
            with suppress(asyncio.CancelledError):
                await prewarm_task
        with suppress(asyncio.CancelledError):
            await runner
        with suppress(Exception):
            await client.aclose()

app = FastAPI(title="Orion v3.0", lifespan=lifespan)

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
}
_HEALTH_CACHE_LOCK = asyncio.Lock()
_HEALTH_CACHE: Dict[str, Any] = {
    "ts": 0.0,
    "session_id": "",
    "payload": None,
}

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

# ─── P0 : Kill switch universel ───────────────────────────────────────────────

_KS_EXEMPT = {
    "/",
    "/health",
    "/live",
    "/ready",
    "/kill",
    "/ops/metrics",
    "/ops/metrics/prometheus",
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
    return "other"

def _rate_limit_allow_state(state: Dict[str, deque], key: str, limit: int,
                            window_sec: int, now: float) -> tuple:
    q = state.setdefault(key, deque())
    cutoff = now - window_sec
    while q and q[0] <= cutoff:
        q.popleft()
    if len(q) >= limit:
        retry_after = max(1, int(window_sec - (now - q[0])))
        return False, retry_after
    q.append(now)
    return True, 0

def _is_loopback_request(request: Request) -> bool:
    """True si la requête provient de localhost/loopback."""
    host = (request.client.host if request.client else "").strip()
    if not host:
        return False
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.lower() == "localhost"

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
    return hashlib.sha256(base.encode("utf-8")).hexdigest()[:24]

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
orion       = Orion(config, router, memory, profile, prefs_store, client)
scheduler   = OrionScheduler(ROOT / "data" / "journal" / "scheduler_state.json")
approval_store = ApprovalStore(APPROVALS_FILE)

# Mémoire sémantique (dégradation gracieuse si ChromaDB absent)
semantic_memory = _SemanticMemoryCls(SEMANTIC_DB) if _SemanticMemoryCls is not None else None

# Boucle agent (dégradation gracieuse si modules agent absents)
if _TaskStoreCls is not None and _AgentLoopCls is not None:
    task_store = _TaskStoreCls(TASKS_DIR)
    agent_loop = _AgentLoopCls(
        store          = task_store,
        generate_fn    = client.generate,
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
        text = "\n".join(
            f"Oracle: {ex['user'][:200]}\nOrion: {ex['assistant'][:200]}"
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
    """Vérifie que les fichiers critiques ne sont pas corrompus."""
    issues = []
    for path in [PROFILE_FILE, PREFS_FILE]:
        if path.exists():
            try:
                json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                issues.append(str(path))
    if issues:
        log_error("integrity", f"Fichiers JSON corrompus: {issues}")
        await _emit_alert(
            event="integrity_check_failed",
            severity="high",
            message="Fichiers JSON critiques corrompus",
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
        chat = _RUNTIME_METRICS["by_path"].get("/chat", {})
        chat_count = int(chat.get("count", 0))
        chat_lat_total = int(chat.get("lat_ms_total", 0))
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
                message="Latence moyenne /chat au-dessus du SLO",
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

# ─── Locks & rate-limiting ────────────────────────────────────────────────────
# Protège les écritures fichier en cas de requêtes concurrentes
_CONV_LOCK    = asyncio.Lock()   # conversations.jsonl
_PREFS_LOCK   = asyncio.Lock()   # preferences.json
_PROFILE_LOCK = asyncio.Lock()   # user_profile.json
_SEC_RATE_LOCK = asyncio.Lock()  # rate-limit endpoints sensibles
_SENSITIVE_BUDGET_LOCK = asyncio.Lock()
_APPROVAL_LOCK = asyncio.Lock()
_ALERT_LOCK = asyncio.Lock()
_SEC_RATE_STATE: Dict[str, deque] = {}
_SENSITIVE_BUDGET_STATE: Dict[str, deque] = {}
_ALERT_LAST_SENT: Dict[str, float] = {}
_SEMANTIC_BG_SEM = asyncio.Semaphore(2)
# Limite le nombre d'appels Ollama simultanés (évite l'overload)
_OLLAMA_SEM   = asyncio.Semaphore(3)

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

def _running_agent_count() -> int:
    if task_store is None:
        return 0
    try:
        return len([t for t in task_store.list_all() if t.get("status") == "running"])
    except Exception:
        return 0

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

# ─── Endpoints ────────────────────────────────────────────────────────────────

@app.post("/chat")
async def chat(m: Msg):
    return await orion.process(m.session_id, m.prompt)

@app.post("/chat/stream")
async def chat_stream(m: Msg):
    async def event_gen():
        async for chunk in orion.process_stream(m.session_id, m.prompt):
            yield f"data: {chunk}\n\n"
    return StreamingResponse(event_gen(), media_type="text/event-stream")

@app.get("/live")
async def live():
    return {
        "alive": True,
        "version": state["version"],
        "mode": ORION_MODE,
        "uptime_sec": int(time.monotonic() - _BOOT_TS),
    }

@app.get("/ready")
async def ready(deep: bool = Query(False)):
    issues: List[str] = []
    models: List[str] = []
    if KILL_SWITCH.exists():
        issues.append("kill_switch_active")
    if not config.models:
        issues.append("config_models_empty")
    if REQUIRE_KEY_FOR_SENSITIVE and not _runtime_orion_api_key():
        issues.append("orion_key_missing_strict_mode")
    if deep:
        models = await client.list_models()
        if not models:
            issues.append("ollama_unreachable_or_empty")
        else:
            configured = [spec.name for spec in config.models.values()]
            missing = sorted({m for m in configured if m not in models})
            if missing:
                issues.append(f"models_missing:{','.join(missing[:5])}")
    return {
        "ready": len(issues) == 0,
        "issues": issues,
        "mode": ORION_MODE,
        "strict_prod": STRICT_PROD,
        "uptime_sec": int(time.monotonic() - _BOOT_TS),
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
                r = await c.get("http://127.0.0.1:11434/api/tags")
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
            configured = {spec.name for spec in config.models.values()}
            missing = [m for m in configured if m not in available]
            if missing:
                return {"ok": False, "name": "models",
                        "message": f"Modèles absents: {', '.join(missing)}",
                        "severity": "warning", "missing": missing}
            return {"ok": True, "name": "models",
                    "message": f"{len(available)} modèles disponibles", "severity": "info"}
        except Exception as e:
            return {"ok": False, "name": "models", "message": str(e), "severity": "warning"}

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
                    asyncio.create_task(_task_rotate_journal())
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
    if ORION_HEALTH_CACHE_SEC > 0:
        async with _HEALTH_CACHE_LOCK:
            cached = _HEALTH_CACHE.get("payload")
            if (
                cached is not None
                and _HEALTH_CACHE.get("session_id") == sid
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
    }
    if ORION_HEALTH_CACHE_SEC > 0:
        async with _HEALTH_CACHE_LOCK:
            _HEALTH_CACHE["ts"] = time.monotonic()
            _HEALTH_CACHE["session_id"] = sid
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
async def eval_models(req: EvalRequest):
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

@app.post("/vision")
async def vision(req: VisionRequest):
    if len(req.image_base64) > _VISION_MAX_B64:
        raise HTTPException(413, f"Image trop grande (max ~10 Mo)")
    available = await client.list_models()
    vision_model: str = ""
    if "vision" in config.models:
        vision_model = config.get_model("vision").name
    else:
        for m in (available or []):
            if "llava" in m.lower():
                vision_model = m
                break
        if not vision_model:
            raise HTTPException(503, "Aucun modèle llava disponible — lancez : ollama pull llava")
    if available and vision_model not in available:
        raise HTTPException(503, f"Modèle vision '{vision_model}' absent — lancez : ollama pull {vision_model}")
    try:
        async with httpx.AsyncClient(timeout=ORION_VISION_TIMEOUT) as c:
            r = await c.post(
                "http://127.0.0.1:11434/api/generate",
                json={"model": vision_model, "prompt": req.prompt,
                      "images": [req.image_base64], "stream": False},
            )
            r.raise_for_status()
            reply = (r.json().get("response") or "").strip() or "Pas de réponse"
    except httpx.TimeoutException:
        log_error("timeout", "Vision timeout", vision_model)
        raise HTTPException(504, f"Vision timeout ({ORION_VISION_TIMEOUT}s) — modèle {vision_model}")
    except HTTPException:
        raise
    except Exception as e:
        log_error("vision", str(e), vision_model)
        raise HTTPException(502, f"Vision: {e}")
    await memory.add_exchange(req.session_id, f"[IMAGE] {req.prompt}", reply, vision_model, "vision")
    return {"reply": reply, "model_used": vision_model, "session_id": req.session_id}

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
    vision_model = config.get_model("vision").name if "vision" in config.models else "llava:latest"
    try:
        async with httpx.AsyncClient(timeout=120) as c:
            r = await c.post(
                "http://127.0.0.1:11434/api/generate",
                json={"model": vision_model, "prompt": req.prompt,
                      "images": [b64], "stream": False},
            )
            r.raise_for_status()
            reply = (r.json().get("response") or "").strip() or "Pas de réponse"
    except Exception as e:
        log_error("vision", str(e), vision_model)
        raise HTTPException(502, f"Vision: {e}")
    await memory.add_exchange(req.session_id, f"[ÉCRAN] {req.prompt}", reply,
                              vision_model, "desktop_analyze")
    return {"reply": reply, "model_used": vision_model,
            "screen_size": f"{img.width}x{img.height}"}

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
        raw = p.read_bytes()
        size = p.stat().st_size
        truncated = size > req.max_bytes
        return {
            "path":      str(p),
            "size":      size,
            "truncated": truncated,
            "content":   raw[:req.max_bytes].decode(errors="replace"),
        }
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

@app.post("/agent/run")
async def agent_run(
    req: AgentRunRequest,
    request: Request,
    x_orion_approval: str = Header(default=""),
    _: None = Depends(require_sensitive_access),
):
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
    )
    task_store.save(task)
    await agent_loop.start(task)
    return task.to_dict()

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

@app.get("/agent/tools")
async def agent_tools_list():
    try:
        from agent.tools import get_registry
        return {"tools": get_registry().list_available()}
    except ImportError:
        return {"tools": [], "error": "module agent.tools non disponible"}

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

@app.get("/ui", response_class=HTMLResponse)
def ui():
    ui_path = ROOT / "static" / "ui.html"
    if ui_path.exists():
        return HTMLResponse(ui_path.read_text(encoding="utf-8"))
    return HTMLResponse(HTML_PAGE)

@app.get("/mobile", response_class=HTMLResponse)
def mobile_ui():
    p = ROOT / "static" / "mobile.html"
    if not p.exists():
        raise HTTPException(404, "mobile.html manquant")
    return HTMLResponse(p.read_text(encoding="utf-8"))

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
    const r = await fetch(BASE + "/chat", {
      method: "POST",
      headers: {"Content-Type":"application/json"},
      body: JSON.stringify({session_id: SID, prompt})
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
    const resp = await fetch(BASE + "/chat/stream", {
      method: "POST",
      headers: {"Content-Type":"application/json"},
      body: JSON.stringify({session_id: SID, prompt})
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
        with _ur.urlopen("http://127.0.0.1:11434/api/tags", timeout=3) as _r:
            ollama_models = [m["name"] for m in json.loads(_r.read()).get("models", [])]
    except Exception:
        warnings.append("Ollama non joignable sur :11434")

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
