"""
agent/tools.py — Registre d'outils pour l'AgentLoop.

Action dans les steps :
  TOOL: tool_name param1=val1 param2=val2

Outils pré-enregistrés : web_search, read_file, write_file, run_shell,
                          ollama_list, memory_search, browse_web, notify,
                          http_request, browser_action, crypto_trade,
                          purchase_item, track_order
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import html
import importlib.util
import ipaddress
import inspect
import json
import os
import re
import secrets
import shlex
import shutil
import sys
import time
import uuid
from datetime import datetime, timezone
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import parse_qs, quote_plus, unquote, urlparse

import httpx

HOME_DIR = Path.home().resolve()
ROOT_DIR = HOME_DIR / "Orion"
PROFILE_FILE = ROOT_DIR / "data" / "memory" / "user_profile.json"
SCREENSHOTS_DIR = ROOT_DIR / "data" / "screenshots"
EMAILS_SENT_FILE = ROOT_DIR / "data" / "journal" / "emails_sent.jsonl"
RUN_CODE_TMP_DIR = ROOT_DIR / "data" / "tmp"
RUN_CODE_VENVS_DIR = ROOT_DIR / "data" / "venvs"
_TOOLS_STARTED_MONO = time.monotonic()
_EMAIL_LOG_LOCK = asyncio.Lock()

# Whitelist partagée — doit rester synchronisée avec AGENT_SHELL_WHITELIST dans loop.py
SHELL_TOOL_WHITELIST = [
    ("ls",), ("cat",), ("echo",), ("pwd",), ("git",),
    ("python",), ("python3",), ("pip",), ("pip3",),
    ("grep",), ("find",), ("head",), ("tail",), ("wc",), ("pytest",),
    ("mkdir",), ("cp",), ("mv",), ("touch",), ("chmod",), ("curl",),
    # applications desktop
    ("xdg-open",), ("torbrowser-launcher",), ("firefox",), ("chromium",),
    ("chromium-browser",), ("google-chrome",), ("brave-browser",),
    ("xterm",), ("gnome-terminal",), ("konsole",),
    ("nautilus",), ("thunar",), ("nemo",),
    ("vlc",), ("mpv",), ("eog",), ("evince",),
    ("notify-send",), ("xclip",), ("xdotool",),
]
ORION_AGENT_ALLOW_UNSAFE_TOOLS = os.environ.get("ORION_AGENT_ALLOW_UNSAFE_TOOLS", "").strip().lower() in {"1", "true", "yes"}

_HTTP_SESSIONS: Dict[str, httpx.Cookies] = {}
_HTTP_SESSIONS_MAX = 200  # évite la fuite mémoire par accumulation de cookies

_PLAYWRIGHT_OBJ: Any = None
_PLAYWRIGHT_BROWSER: Any = None
_PLAYWRIGHT_TIMEOUT_EXC: Any = Exception
_BROWSER_SESSIONS: Dict[str, Dict[str, Any]] = {}
_BROWSER_LOCK = asyncio.Lock()
_BROWSER_SESSIONS_LOCK = asyncio.Lock()  # protège _BROWSER_SESSIONS (séparé de _BROWSER_LOCK)
CUSTOM_TOOLS_DIR = ROOT_DIR / "data" / "custom_tools"
TOOLS_CREATED_FILE = ROOT_DIR / "data" / "journal" / "tools_created.jsonl"
_CUSTOM_TOOL_NAME_RE = re.compile(r"^[a-z0-9_]{1,64}$")
_CUSTOM_CODE_BLOCK_RE = re.compile(
    r"os\.system\s*\(|subprocess\.[A-Za-z_]+\s*\([^)]*shell\s*=\s*True|__import__\s*\(",
    re.IGNORECASE | re.DOTALL,
)
_HTML_TAG_RE     = re.compile(r'<[^>]+>')
_WHITESPACE_RE   = re.compile(r'\s+')
_SCRIPT_STYLE_RE = re.compile(r'<(script|style)[^>]*>.*?</(script|style)>', re.DOTALL | re.I)
_EMAIL_SEP_RE      = re.compile(r'[;,]')
_TRACKING_NUM_RE   = re.compile(r"^[A-Z]{2}\d{9}[A-Z]{2}$")
_HANDLER_DECL_RE   = re.compile(r"async\s+def\s+handler\s*\(")
_CUSTOM_TOOL_LOCK = asyncio.Lock()


def _resolve_browser_alias(argv: List[str]) -> List[str]:
    """Résout les alias navigateur selon les binaires présents."""
    if not argv:
        return argv
    head = (argv[0] or "").lower()
    if head == "brave":
        if shutil.which("brave"):
            return argv
        if shutil.which("brave-browser"):
            return ["brave-browser", *argv[1:]]
    if head == "brave-browser":
        if shutil.which("brave-browser"):
            return argv
        if shutil.which("brave"):
            return ["brave", *argv[1:]]
    return argv


@dataclass
class Tool:
    name:        str
    description: str
    schema:      Dict
    handler:     Callable   # async fn(params: dict) -> str
    safe:        bool = True
    source:      str = "builtin"


class ToolRegistry:
    def __init__(self):
        self._tools: Dict[str, Tool] = {}

    def register(self, tool: Tool):
        self._tools[tool.name] = tool

    def get(self, name: str) -> Optional[Tool]:
        return self._tools.get(name)

    def list_available(self) -> List[Dict]:
        return [
            {"name": t.name, "description": t.description, "safe": t.safe, "source": t.source}
            for t in self._tools.values()
        ]

    def to_ollama_tools(self) -> List[Dict[str, Any]]:
        """Expose les outils au format function-calling d'Ollama /api/chat."""
        out: List[Dict[str, Any]] = []
        for t in self._tools.values():
            schema = t.schema if isinstance(t.schema, dict) else {}
            if not schema:
                schema = {"type": "object", "properties": {}}
            elif schema.get("type") != "object":
                # Normalise pour l'API tools Ollama
                schema = {
                    "type": "object",
                    "properties": schema.get("properties", {}) if isinstance(schema, dict) else {},
                    "required": schema.get("required", []) if isinstance(schema, dict) else [],
                }
            out.append(
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": schema,
                    },
                }
            )
        return out

    async def call(self, name: str, params: Dict[str, Any]) -> Dict:
        tool = self._tools.get(name)
        if tool is None:
            return {"ok": False, "output": "", "error": f"Outil inconnu: {name}"}
        if not tool.safe and not ORION_AGENT_ALLOW_UNSAFE_TOOLS:
            return {"ok": False, "output": "", "error": f"Outil non-safe bloqué: {name}"}
        ok, err = _validate_params(tool.schema, params)
        if not ok:
            return {"ok": False, "output": "", "error": err}
        try:
            output = await tool.handler(params)
            return {"ok": True, "output": str(output), "error": ""}
        except Exception as e:
            import traceback as _tb
            _trace = _tb.format_exc()
            import logging as _log
            _log.getLogger("orion.tools").error("Tool %s error:\n%s", name, _trace)
            return {"ok": False, "output": "", "error": f"{e}\n{_trace[-500:]}"}


def _validate_params(schema: Dict[str, Any], params: Dict[str, Any]) -> tuple[bool, str]:
    """Validation JSON-schema minimale (required + type primaire)."""
    if not isinstance(schema, dict):
        return True, ""
    required = schema.get("required", []) or []
    for k in required:
        if k not in params:
            return False, f"paramètre requis manquant: {k}"
    props = schema.get("properties", {}) or {}
    type_map = {
        "string": str,
        "integer": int,
        "number": (int, float),
        "boolean": bool,
        "object": dict,
        "array": list,
    }
    for k, spec in props.items():
        if k not in params or not isinstance(spec, dict):
            continue
        tname = spec.get("type")
        if not isinstance(tname, str):
            continue
        expected = type_map.get(tname)
        if expected is not None and not isinstance(params[k], expected):
            # Tolère conversion string->int/float/bool quand possible.
            v = params[k]
            if isinstance(v, str) and tname == "integer" and v.strip().lstrip("-").isdigit():
                params[k] = int(v)
                continue
            if isinstance(v, str) and tname == "number":
                try:
                    params[k] = float(v)
                    continue
                except Exception:
                    pass
            if isinstance(v, str) and tname == "boolean":
                vv = v.strip().lower()
                if vv in {"1", "true", "yes", "on"}:
                    params[k] = True
                    continue
                if vv in {"0", "false", "no", "off"}:
                    params[k] = False
                    continue
            return False, f"type invalide pour {k}: attendu {tname}"
    return True, ""


# ── Handlers ──────────────────────────────────────────────────────────────────

async def _tool_web_search(params: Dict) -> str:
    query = str(params.get("query", "")).strip()
    if not query:
        return "ERREUR: paramètre 'query' manquant"

    results: list[dict[str, str]] = []

    # ── ddgs (DuckDuckGo search library) ─────────────────────────────────────
    try:
        import asyncio as _aio
        from ddgs import DDGS
        def _sync_search():
            with DDGS() as ddgs:
                return list(ddgs.text(query, max_results=5))
        raw = await _aio.get_event_loop().run_in_executor(None, _sync_search)
        for item in raw:
            results.append({
                "title":   item.get("title", "")[:180],
                "url":     item.get("href", ""),
                "snippet": item.get("body", "")[:350],
            })
    except Exception as e:
        return f"ERREUR web_search: {e}"

    if not results:
        return f"Aucun résultat pour: {query}"

    lines: list[str] = []
    for idx, item in enumerate(results, start=1):
        lines.append(f"[{idx}] {item['title']}")
        lines.append(f"URL: {item['url']}")
        lines.append(f"Snippet: {item['snippet']}")
    return "\n".join(lines)


async def _tool_read_file(params: Dict) -> str:
    path_str = str(params.get("path", "")).strip()
    if not path_str:
        return "ERREUR: paramètre 'path' manquant"
    p = Path(path_str).expanduser().resolve()
    try:
        p.relative_to(HOME_DIR)
    except ValueError:
        return "REFUSÉ: chemin hors $HOME"
    if not p.exists():
        return f"FICHIER ABSENT: {p}"
    return p.read_text(encoding="utf-8", errors="replace")[:5000]


async def _tool_write_file(params: Dict) -> str:
    path_str = str(params.get("path", "")).strip()
    content  = str(params.get("content", ""))
    if not path_str:
        return "ERREUR: paramètre 'path' manquant"
    p = Path(path_str).expanduser().resolve()
    # Auto-remap: si le modèle écrit /home/<autre>/<rel> → ROOT_DIR/<rel>
    # (ex: /home/orion/data/results/x.txt → /home/alex/Orion/data/results/x.txt)
    try:
        p.relative_to(HOME_DIR)
    except ValueError:
        parts = p.parts  # ('/home', 'orion', 'data', ...)
        if len(parts) > 2 and parts[0] == "/" and parts[1] == "home":
            # Prendre le chemin après /home/<user>/
            rel = Path(*parts[3:]) if len(parts) > 3 else Path(parts[-1])
            p = (ROOT_DIR / rel).resolve()
        else:
            # Chemin relatif ou autre → ancré dans ROOT_DIR
            p = (ROOT_DIR / path_str).resolve()
        # Vérif finale
        try:
            p.relative_to(HOME_DIR)
        except ValueError:
            return "REFUSÉ: chemin hors $HOME"
    # Contenu minimal — refuser les placeholders et textes tronqués
    stripped = content.strip()
    _is_new_file = not p.exists()
    _min_chars = 250 if _is_new_file else 80
    if len(stripped) < _min_chars:
        return (f"REFUSÉ: contenu trop court ({len(stripped)} chars, minimum {_min_chars}). "
                f"Fournis le vrai contenu basé sur les résultats de recherche, "
                f"pas un placeholder. Appelle d'abord web_search pour collecter les données.")
    # Détecter les placeholders HTML/template (peu de texte réel, beaucoup de balises)
    _tag_count = len(_HTML_TAG_RE.findall(stripped))
    _text_only = _HTML_TAG_RE.sub('', stripped).strip()
    if _tag_count >= 3 and len(_text_only) < 200:
        return (f"REFUSÉ: contenu HTML template sans données réelles ({len(_text_only)} chars de texte). "
                f"Appelle web_search d'abord, puis écris les vrais résultats trouvés.")
    # Rollback: sauvegarder avant écrasement
    _backup_file_for_rollback(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(p)
    if not p.exists() or p.stat().st_size == 0:
        return "ERREUR: fichier absent ou vide après écriture"
    return f"Écrit: {p} ({len(content)} chars)"


async def _tool_run_shell(params: Dict) -> str:
    import shlex as _shlex
    cmd = str(params.get("cmd", "")).strip()
    if not cmd:
        return "ERREUR: paramètre 'cmd' manquant"
    if "&&" in cmd:
        parts = [p.strip() for p in cmd.split("&&")]
        if any(not p for p in parts):
            return f"ERREUR CMD: chaînage invalide: {cmd}"
        chunks: List[str] = []
        for part in parts:
            res = await _tool_run_shell({"cmd": part})
            chunks.append(f"$ {part}\n{res}")
            m_rc = re.search(r"^rc=(-?\d+)\b", res, re.MULTILINE)
            if m_rc and int(m_rc.group(1)) != 0:
                return "\n\n".join(chunks)
            if res.startswith(("BLOQUÉ", "REFUSÉ", "ERREUR", "TIMEOUT")):
                return "\n\n".join(chunks)
        return "\n\n".join(chunks)
    FORBIDDEN = re.compile(r"[;&|`]|(\$\()|[<>]|\r|\n")
    if FORBIDDEN.search(cmd):
        return f"BLOQUÉ (métacaractères): {cmd}"
    try:
        argv = _shlex.split(cmd, posix=True)
    except ValueError as e:
        return f"ERREUR CMD: {e}"
    argv = _resolve_browser_alias(argv)
    lower = tuple(a.lower() for a in argv)
    if not ORION_AGENT_ALLOW_UNSAFE_TOOLS and not any(len(lower) >= len(w) and lower[:len(w)] == w for w in SHELL_TOOL_WHITELIST):
        return f"REFUSÉ (whitelist): {cmd}"
    # Bloquer l'exécution arbitraire via flag -c sur les interpréteurs
    _INTERP_NO_C = {"python", "python3", "perl", "ruby", "node", "nodejs", "bash", "sh", "zsh", "ksh"}
    if not ORION_AGENT_ALLOW_UNSAFE_TOOLS and argv and argv[0].lower() in _INTERP_NO_C:
        if len(argv) > 1 and argv[1] in {"-c", "-e"}:
            return f"REFUSÉ (flag -c/-e interdit sur interpréteur): {cmd}"
    try:
        import os as _os
        _env = _os.environ.copy()
        _env.setdefault("DISPLAY", ":0")
        _env.setdefault("XAUTHORITY", str(HOME_DIR / ".Xauthority"))
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(HOME_DIR / "Orion"),
            env=_env,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
        out = stdout.decode(errors="replace")[:3000]
        err = stderr.decode(errors="replace")[:500]
        return f"rc={proc.returncode}\n{out}" + (f"\nSTDERR: {err}" if err else "")
    except asyncio.TimeoutError:
        return "TIMEOUT (30s)"
    except Exception as e:
        return f"ERREUR: {e}"


async def _tool_browse_web(params: Dict) -> str:
    import httpx as _httpx
    url = str(params.get("url", "")).strip()
    if not url:
        return "ERREUR: paramètre 'url' manquant"
    blocked_reason = _validate_browse_url(url)
    if blocked_reason:
        return f"REFUSÉ browse_web: {blocked_reason}"
    headers = {"User-Agent": "Orion/3.0 (local assistant)"}
    # Reddit → JSON API
    if "reddit.com" in url:
        clean = url.rstrip("/")
        if not clean.endswith(".json"):
            clean += ".json"
        url = clean
    blocked_reason = _validate_browse_url(url)
    if blocked_reason:
        return f"REFUSÉ browse_web: {blocked_reason}"
    try:
        async with _httpx.AsyncClient(timeout=15, follow_redirects=True) as c:
            r = await c.get(url, headers=headers)
            r.raise_for_status()
            ct = r.headers.get("content-type", "")
            if "json" in ct or url.endswith(".json"):
                return _parse_web_json(r.json(), url)[:4000]
            return _strip_html(r.text)[:4000]
    except Exception as e:
        return f"ERREUR browse_web: {e}"


async def _tool_browse_tor(params: Dict) -> str:
    """Récupère une URL via le réseau Tor (SOCKS5 127.0.0.1:9050).

    Utile pour : trouver des adresses de sites, accéder à des ressources qui bloquent les IP
    fixes, naviguer anonymement. NE PAS utiliser pour des activités malveillantes.
    Supporte http, https et .onion.
    """
    url = str(params.get("url", "")).strip()
    if not url:
        return "ERREUR: paramètre 'url' manquant"

    # .onion → toujours via Tor, autres → vérifier via _validate_browse_url sauf si onion
    is_onion = url.lower().endswith(".onion") or ".onion/" in url.lower()
    if not is_onion:
        blocked_reason = _validate_browse_url(url)
        if blocked_reason:
            return f"REFUSÉ browse_tor: {blocked_reason}"

    # Vérifier que Tor écoute sur 9050
    import socket as _socket
    try:
        _s = _socket.create_connection(("127.0.0.1", 9050), timeout=2)
        _s.close()
    except Exception:
        return "ERREUR: Tor non disponible (port 9050 fermé). Lance 'systemctl start tor@default'."

    try:
        import httpx as _httpx
        transport = _httpx.AsyncHTTPTransport(proxy="socks5://127.0.0.1:9050")
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; rv:115.0) Gecko/20100101 Firefox/115.0"}
        async with _httpx.AsyncClient(transport=transport, timeout=30, follow_redirects=True,
                                      headers=headers) as c:
            r = await c.get(url)
            r.raise_for_status()
            ct = r.headers.get("content-type", "")
            if "json" in ct:
                try:
                    return _parse_web_json(r.json(), url)[:4000]
                except Exception:
                    pass
            text = _strip_html(r.text)[:4000]
            return f"[Via Tor — {url}]\n{text}"
    except Exception as e:
        return f"ERREUR browse_tor: {e}"


def _strip_html(html: str) -> str:
    html = _SCRIPT_STYLE_RE.sub('', html)
    text = _HTML_TAG_RE.sub(' ', html)
    return _WHITESPACE_RE.sub(' ', text).strip()


def _validate_browse_url(url: str) -> str:
    try:
        parsed = urlparse(url)
    except Exception:
        return "URL invalide"
    if parsed.scheme not in {"http", "https"}:
        return "schéma non autorisé"
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return "hôte manquant"
    if host in {"localhost", "localhost.localdomain", "0.0.0.0", "::1"}:
        return "hôte local interdit"
    if host.endswith(".local"):
        return "domaine local interdit"
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return ""
    if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
        return "IP locale/privée interdite"
    return ""


def _parse_web_json(data: Any, url: str) -> str:
    if "reddit.com" in url:
        lines: list = []
        try:
            listing = data[0]["data"]["children"] if isinstance(data, list) else \
                      data.get("data", {}).get("children", [])
            for post in listing[:15]:
                d = post.get("data", {})
                title = (d.get("title") or d.get("body") or "")[:200]
                score = d.get("score", "?")
                author = d.get("author", "?")
                link = d.get("url", "")
                lines.append(f"[{score}] {title} — u/{author}")
                if link and not link.startswith("https://www.reddit.com"):
                    lines.append(f"  → {link}")
        except Exception:
            lines = [str(data)[:2000]]
        return "\n".join(lines) if lines else "Aucun résultat"
    import json as _json
    return _json.dumps(data, ensure_ascii=False)[:4000]


def _clip_text(value: Any, limit: int = 4000) -> str:
    return str(value)[:limit]


def _json_dump(payload: Dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _is_path_inside(base: Path, candidate: Path) -> bool:
    try:
        candidate.resolve().relative_to(base.resolve())
        return True
    except Exception:
        return False


def _safe_screenshot_path(raw: str) -> tuple[Optional[Path], str]:
    value = (raw or "").strip()
    if not value:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        value = f"screenshot_{stamp}.png"
    raw_path = Path(value).expanduser()
    if raw_path.is_absolute():
        p = raw_path.resolve()
    else:
        if ".." in raw_path.parts:
            return None, "chemin screenshot invalide"
        p = (SCREENSHOTS_DIR / raw_path).resolve()
    try:
        p.relative_to(SCREENSHOTS_DIR.resolve())
    except ValueError:
        return None, "chemin screenshot hors dossier autorisé"
    if p.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
        p = p.with_suffix(".png")
    return p, ""


def _default_delivery_address() -> Dict[str, str]:
    return {
        "first_name": "",
        "last_name": "",
        "street": "",
        "city": "",
        "postal_code": "",
        "country": "France",
    }


def _parse_delivery_address_env(raw: str) -> Dict[str, str]:
    addr = _default_delivery_address()
    if not raw.strip():
        return addr
    parts = [p.strip() for p in raw.split(";")]
    while len(parts) < 6:
        parts.append("")
    addr["first_name"] = parts[0]
    addr["last_name"] = parts[1]
    addr["street"] = parts[2]
    addr["city"] = parts[3]
    addr["postal_code"] = parts[4]
    addr["country"] = parts[5] or "France"
    return addr


def _load_delivery_address() -> Dict[str, str]:
    addr = _default_delivery_address()
    try:
        if PROFILE_FILE.exists():
            raw = json.loads(PROFILE_FILE.read_text(encoding="utf-8"))
            prof_addr = raw.get("delivery_address")
            if isinstance(prof_addr, dict):
                for k in addr.keys():
                    v = prof_addr.get(k)
                    if v is not None:
                        addr[k] = str(v).strip()
    except Exception:
        pass
    if not any(addr.get(k, "").strip() for k in ("first_name", "last_name", "street", "city", "postal_code")):
        env_addr = _parse_delivery_address_env(os.environ.get("DELIVERY_ADDRESS", ""))
        addr.update(env_addr)
    if not addr.get("country", "").strip():
        addr["country"] = "France"
    return addr


def _address_complete(addr: Dict[str, str]) -> bool:
    required = ("first_name", "last_name", "street", "city", "postal_code", "country")
    return all(str(addr.get(k, "")).strip() for k in required)


def _parse_float(v: Any) -> Optional[float]:
    if v is None:
        return None
    s = str(v).strip().replace(",", ".")
    if not s:
        return None
    try:
        return float(s)
    except Exception:
        return None


async def _ensure_playwright_browser() -> tuple[Any, str]:
    global _PLAYWRIGHT_OBJ, _PLAYWRIGHT_BROWSER, _PLAYWRIGHT_TIMEOUT_EXC
    try:
        from playwright.async_api import TimeoutError as PWTimeoutError
        from playwright.async_api import async_playwright
    except Exception:
        return None, "Playwright non installé (pip install playwright && python -m playwright install chromium)"

    async with _BROWSER_LOCK:
        if _PLAYWRIGHT_OBJ is None:
            _PLAYWRIGHT_OBJ = await async_playwright().start()
        if _PLAYWRIGHT_BROWSER is None:
            import os as _os
            _orion_display = _os.environ.get("ORION_BROWSER_DISPLAY", ":99")
            _headless = not _os.path.exists(f"/tmp/.X11-unix/X{_orion_display.lstrip(':')}")
            _launch_args = {}
            if not _headless:
                _os.environ["DISPLAY"] = _orion_display
                _launch_args["args"] = ["--no-sandbox", "--disable-gpu"]
            _PLAYWRIGHT_BROWSER = await _PLAYWRIGHT_OBJ.chromium.launch(headless=_headless, **_launch_args)
        _PLAYWRIGHT_TIMEOUT_EXC = PWTimeoutError
    return _PLAYWRIGHT_BROWSER, ""


async def _get_browser_page(session_id: Optional[str]) -> tuple[str, Any, str]:
    # Session par défaut partagée — assure la continuité navigate→screenshot→click
    sid = (session_id or "").strip() or "orion_browser_default"
    async with _BROWSER_SESSIONS_LOCK:
        sess = _BROWSER_SESSIONS.get(sid)
    if sess and sess.get("page") is not None:
        return sid, sess["page"], ""
    browser, err = await _ensure_playwright_browser()
    if browser is None:
        return sid, None, err
    try:
        context = await browser.new_context()
        page = await context.new_page()
        async with _BROWSER_SESSIONS_LOCK:
            # Double-check: une autre coroutine a peut-être déjà créé la session
            existing = _BROWSER_SESSIONS.get(sid)
            if existing and existing.get("page") is not None:
                with contextlib.suppress(Exception):
                    await context.close()
                return sid, existing["page"], ""
            _BROWSER_SESSIONS[sid] = {"context": context, "page": page}
        return sid, page, ""
    except Exception as e:
        return sid, None, f"browser init: {type(e).__name__}: {e}"


async def _close_browser_session(session_id: str) -> bool:
    sid = (session_id or "").strip()
    async with _BROWSER_SESSIONS_LOCK:
        sess = _BROWSER_SESSIONS.pop(sid, None)
    if not sess:
        return False
    with contextlib.suppress(Exception):
        page = sess.get("page")
        if page is not None:
            await page.close()
    with contextlib.suppress(Exception):
        ctx = sess.get("context")
        if ctx is not None:
            await ctx.close()
    return True


async def _tool_http_request(params: Dict) -> str:
    method = str(params.get("method", "GET")).strip().upper()
    if method not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
        return "ERREUR: method invalide (GET|POST|PUT|PATCH|DELETE)"
    url = str(params.get("url", "")).strip()
    if not url:
        return "ERREUR: paramètre 'url' manquant"
    blocked_reason = _validate_browse_url(url)
    if blocked_reason:
        return f"REFUSÉ http_request: {blocked_reason}"

    timeout = int(params.get("timeout", 20) or 20)
    headers = params.get("headers") if isinstance(params.get("headers"), dict) else {}
    body = params.get("body")
    form = bool(params.get("form", False))
    session_id = str(params.get("session_id", "")).strip()
    cookies = _HTTP_SESSIONS.get(session_id, httpx.Cookies()) if session_id else None

    req_kwargs: Dict[str, Any] = {"headers": headers or {}}
    if body is not None:
        if form:
            req_kwargs["data"] = body
        elif isinstance(body, (dict, list)):
            req_kwargs["json"] = body
        else:
            req_kwargs["content"] = str(body)

    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True, cookies=cookies) as c:
            r = await c.request(method, url, **req_kwargs)
            if session_id:
                if len(_HTTP_SESSIONS) >= _HTTP_SESSIONS_MAX:
                    # Éviction FIFO : supprime la première entrée
                    try:
                        _HTTP_SESSIONS.pop(next(iter(_HTTP_SESSIONS)))
                    except StopIteration:
                        pass
                _HTTP_SESSIONS[session_id] = httpx.Cookies(c.cookies)
        ct = r.headers.get("content-type", "")
        parsed_body: Any
        if "json" in ct.lower():
            try:
                parsed_body = r.json()
            except Exception:
                parsed_body = _clip_text(r.text, 4000)
        else:
            parsed_body = _clip_text(r.text, 4000)
        payload = {
            "status_code": int(r.status_code),
            "content_type": ct,
            "body": parsed_body if not isinstance(parsed_body, str) else parsed_body[:4000],
        }
        return _json_dump(payload)[:4000]
    except Exception as e:
        return _json_dump(
            {
                "status_code": 0,
                "content_type": "",
                "body": f"ERREUR http_request: {type(e).__name__}: {e}",
            }
        )[:4000]


async def _tool_browser_action(params: Dict) -> str:
    action = str(params.get("action", "")).strip().lower()
    if action not in {"navigate", "click", "fill", "screenshot", "get_text", "get_page_text", "wait", "select", "scroll", "submit", "close"}:
        return "ERREUR: action invalide"
    wait_ms = int(params.get("wait_ms", 1000) or 1000)
    session_id = str(params.get("session_id", "")).strip() or None

    if action == "close":
        if not session_id:
            return "ERREUR: session_id requis pour close"
        ok = await _close_browser_session(session_id)
        return _json_dump({"ok": ok, "action": "close", "session_id": session_id})

    sid, page, err = await _get_browser_page(session_id)
    if page is None:
        return f"ERREUR browser_action: {err}"

    selector = str(params.get("selector", "")).strip()
    value = str(params.get("value", ""))
    try:
        if action == "navigate":
            url = str(params.get("url", "")).strip()
            if not url:
                return "ERREUR: url requis pour navigate"
            blocked_reason = _validate_browse_url(url)
            if blocked_reason:
                return f"REFUSÉ browser_action: {blocked_reason}"
            await page.goto(url, wait_until="networkidle", timeout=15000)
            out = {"ok": True, "action": action, "session_id": sid, "url": page.url}
        elif action == "click":
            if not selector:
                return "ERREUR: selector requis pour click"
            await page.click(selector, timeout=15000)
            out = {"ok": True, "action": action, "session_id": sid}
        elif action == "fill":
            if not selector:
                return "ERREUR: selector requis pour fill"
            await page.fill(selector, value, timeout=15000)
            out = {"ok": True, "action": action, "session_id": sid}
        elif action == "get_text":
            if not selector:
                return "ERREUR: selector requis pour get_text"
            txt = await page.text_content(selector, timeout=15000)
            out = {"ok": True, "action": action, "session_id": sid, "text": _clip_text(txt or "", 3000)}
        elif action == "get_page_text":
            txt = await page.inner_text("body", timeout=15000)
            out = {"ok": True, "action": action, "session_id": sid, "text": _clip_text(txt or "", 5000)}
        elif action == "screenshot":
            SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
            _raw_ss_path = str(params.get("screenshot_path", "") or params.get("path", "") or "")
            target, perr = _safe_screenshot_path(_raw_ss_path)
            if target is None:
                # Chemin invalide/hors dossier fourni par le LLM → générer un path auto
                target, _ = _safe_screenshot_path("")
            await page.screenshot(path=str(target), full_page=True)
            out = {"ok": True, "action": action, "session_id": sid, "path": str(target)}
        elif action == "wait":
            await asyncio.sleep(max(0, wait_ms) / 1000)
            out = {"ok": True, "action": action, "session_id": sid, "wait_ms": wait_ms}
        elif action == "select":
            if not selector:
                return "ERREUR: selector requis pour select"
            await page.select_option(selector, value, timeout=15000)
            out = {"ok": True, "action": action, "session_id": sid}
        elif action == "scroll":
            if selector:
                await page.eval_on_selector(selector, "el => el.scrollIntoView({behavior:'smooth', block:'center'})")
            else:
                await page.evaluate("window.scrollBy(0, Math.max(600, window.innerHeight));")
            out = {"ok": True, "action": action, "session_id": sid}
        elif action == "submit":
            if not selector:
                return "ERREUR: selector requis pour submit"
            await page.eval_on_selector(selector, "el => (el.closest('form') || el).dispatchEvent(new Event('submit', {bubbles:true,cancelable:true}))")
            out = {"ok": True, "action": action, "session_id": sid}
        else:
            return "ERREUR: action non supportée"

        if action != "wait" and wait_ms > 0:
            await asyncio.sleep(wait_ms / 1000)
        return _json_dump(out)
    except _PLAYWRIGHT_TIMEOUT_EXC:
        with contextlib.suppress(Exception):
            await _close_browser_session(sid)
        return f"ERREUR browser_action: timeout (15s) action={action}"
    except Exception as e:
        with contextlib.suppress(Exception):
            await _close_browser_session(sid)
        return f"ERREUR browser_action: {type(e).__name__}: {e}"


async def _amazon_search_results(query: str, max_price_eur: Optional[float], session_id: str) -> List[Dict[str, Any]]:
    sid, page, err = await _get_browser_page(session_id)
    if page is None:
        raise RuntimeError(err)
    url = f"https://www.amazon.fr/s?k={quote_plus(query)}"
    blocked_reason = _validate_browse_url(url)
    if blocked_reason:
        raise RuntimeError(f"URL refusée: {blocked_reason}")
    await page.goto(url, wait_until="networkidle", timeout=15000)
    data = await page.eval_on_selector_all(
        "div.s-main-slot div[data-component-type='s-search-result']",
        """(nodes) => nodes.slice(0, 12).map((n) => {
            const titleEl = n.querySelector('h2 a span');
            const linkEl = n.querySelector('h2 a');
            const whole = n.querySelector('.a-price .a-price-whole');
            const frac = n.querySelector('.a-price .a-price-fraction');
            const ratingEl = n.querySelector('.a-icon-alt');
            const title = titleEl ? titleEl.textContent.trim() : '';
            const href = linkEl ? linkEl.getAttribute('href') : '';
            const url = href ? new URL(href, 'https://www.amazon.fr').toString() : '';
            const price = whole ? `${whole.textContent.trim()}${frac ? ',' + frac.textContent.trim() : ''}` : '';
            const rating = ratingEl ? ratingEl.textContent.trim() : '';
            return {title, price, url, rating};
        }).filter(x => x.title && x.url)""",
    )
    results: List[Dict[str, Any]] = []
    for item in data:
        price_num = _parse_float(str(item.get("price", "")).replace("€", "").replace(" ", ""))
        if max_price_eur is not None and price_num is not None and price_num > max_price_eur:
            continue
        results.append(
            {
                "title": _clip_text(item.get("title", ""), 220),
                "price": _clip_text(item.get("price", ""), 32),
                "url": _clip_text(item.get("url", ""), 500),
                "rating": _clip_text(item.get("rating", ""), 80),
                "session_id": sid,
            }
        )
        if len(results) >= 5:
            break
    return results


async def _tool_purchase_item(params: Dict) -> str:
    action = str(params.get("action", "")).strip().lower()
    if action not in {"search", "add_to_cart", "checkout", "get_order_id"}:
        return "ERREUR: action purchase_item invalide"
    session_id = str(params.get("session_id", "")).strip() or "amazon_session"

    if action == "search":
        query = str(params.get("query", "")).strip()
        if not query:
            return "ERREUR: query requis pour search"
        max_price = _parse_float(params.get("max_price_eur"))
        try:
            results = await _amazon_search_results(query, max_price, session_id)
            return _json_dump({"action": action, "results": results})
        except Exception as e:
            return f"ERREUR purchase_item search: {type(e).__name__}: {e}"

    amazon_email = os.environ.get("AMAZON_EMAIL", "").strip()
    if not amazon_email:
        return "ERREUR: AMAZON_EMAIL non configuré dans .env"

    sid, page, err = await _get_browser_page(session_id)
    if page is None:
        return f"ERREUR purchase_item: {err}"

    if action == "add_to_cart":
        product_url = str(params.get("product_url", "")).strip()
        if not product_url:
            return "ERREUR: product_url requis pour add_to_cart"
        blocked_reason = _validate_browse_url(product_url)
        if blocked_reason:
            return f"REFUSÉ purchase_item: {blocked_reason}"
        try:
            await page.goto(product_url, wait_until="networkidle", timeout=15000)
            await page.click("#add-to-cart-button", timeout=15000)
            await asyncio.sleep(1.0)
            body = (await page.text_content("body")) or ""
            ok = ("ajout" in body.lower() and "panier" in body.lower()) or ("added to cart" in body.lower())
            return _json_dump({"action": action, "ok": bool(ok), "session_id": sid, "message": "Ajouté" if ok else "Confirmation introuvable"})
        except Exception as e:
            return f"ERREUR purchase_item add_to_cart: {type(e).__name__}: {e}"

    if action == "checkout":
        confirm_flag = str(params.get("confirm", "")).strip().lower() in {"1", "true", "yes", "oui", "confirm"}
        addr = _load_delivery_address()
        summary = {
            "article": str(params.get("article", "inconnu")),
            "prix": str(params.get("price_eur", params.get("max_price_eur", "inconnu"))),
            "address": addr,
        }
        if not confirm_flag:
            return (
                "ASK: Confirmation achat requise avant paiement. "
                f"Récapitulatif={_json_dump(summary)}. "
                "Relancer TOOL: purchase_item action=checkout confirm=true après validation explicite."
            )
        if not _address_complete(addr):
            return "ERREUR: adresse de livraison incomplète (PROFILE_FILE.delivery_address ou DELIVERY_ADDRESS)"
        try:
            await page.goto("https://www.amazon.fr/gp/cart/view.html", wait_until="networkidle", timeout=15000)
            # Tentatives prudentes: checkout uniquement après confirmation explicite.
            with contextlib.suppress(Exception):
                await page.click("input[name='proceedToRetailCheckout'], #sc-buy-box-ptc-button input, #hlb-ptc-btn-native", timeout=7000)
            await asyncio.sleep(1.2)
            return _json_dump(
                {
                    "action": action,
                    "ok": True,
                    "session_id": sid,
                    "message": "Checkout initié après confirmation explicite",
                }
            )
        except Exception as e:
            return f"ERREUR purchase_item checkout: {type(e).__name__}: {e}"

    # get_order_id
    try:
        body = (await page.text_content("body")) or ""
        m = re.search(r"Commande\s*n[°o]\s*([0-9]{3}-[0-9]{7}-[0-9]{7})", body, re.I)
        if not m:
            return "ERREUR: numéro de commande introuvable"
        return _json_dump({"action": action, "order_id": m.group(1), "session_id": sid})
    except Exception as e:
        return f"ERREUR purchase_item get_order_id: {type(e).__name__}: {e}"


async def _tool_crypto_trade(params: Dict) -> str:
    action = str(params.get("action", "")).strip().lower()
    if action not in {"balance", "price", "buy", "sell", "order_status"}:
        return "ERREUR: action crypto_trade invalide"
    api_key = os.environ.get("BINANCE_API_KEY", "").strip()
    secret_key = os.environ.get("BINANCE_SECRET_KEY", "").strip()
    if not api_key or not secret_key:
        return "ERREUR: BINANCE_API_KEY ou BINANCE_SECRET_KEY non configurées dans .env"
    try:
        from binance import AsyncClient  # type: ignore
    except Exception:
        return "ERREUR: python-binance non installé"

    client = None
    try:
        client = await asyncio.wait_for(AsyncClient.create(api_key, secret_key), timeout=10)
        if action == "balance":
            account = await asyncio.wait_for(client.get_account(), timeout=10)
            balances = []
            for b in account.get("balances", []):
                free = _parse_float(b.get("free"))
                locked = _parse_float(b.get("locked"))
                if (free or 0.0) > 0.0 or (locked or 0.0) > 0.0:
                    balances.append({"asset": b.get("asset", ""), "free": b.get("free", "0"), "locked": b.get("locked", "0")})
            return _json_dump({"action": action, "balances": balances})

        if action == "price":
            symbol = str(params.get("symbol", "")).strip().upper()
            if not symbol:
                return "ERREUR: symbol requis pour price"
            price = await asyncio.wait_for(client.get_symbol_ticker(symbol=symbol), timeout=10)
            return _json_dump({"action": action, "symbol": symbol, "price": price.get("price", "")})

        if action == "buy":
            symbol = str(params.get("symbol", "")).strip().upper()
            quantity = params.get("quantity")
            quote_qty = params.get("quote_quantity")
            if not symbol:
                return "ERREUR: symbol requis pour buy"
            if quote_qty not in (None, ""):
                order = await asyncio.wait_for(
                    client.order_market_buy(symbol=symbol, quoteOrderQty=str(quote_qty)),
                    timeout=10,
                )
            elif quantity not in (None, ""):
                order = await asyncio.wait_for(
                    client.order_market_buy(symbol=symbol, quantity=str(quantity)),
                    timeout=10,
                )
            else:
                return "ERREUR: quantity ou quote_quantity requis pour buy"
            return _json_dump({"action": action, "order": order})

        if action == "sell":
            symbol = str(params.get("symbol", "")).strip().upper()
            quantity = params.get("quantity")
            if not symbol or quantity in (None, ""):
                return "ERREUR: symbol et quantity requis pour sell"
            order = await asyncio.wait_for(
                client.order_market_sell(symbol=symbol, quantity=str(quantity)),
                timeout=10,
            )
            return _json_dump({"action": action, "order": order})

        # order_status
        symbol = str(params.get("symbol", "")).strip().upper()
        order_id = str(params.get("order_id", "")).strip()
        if not symbol or not order_id:
            return "ERREUR: symbol et order_id requis pour order_status"
        status = await asyncio.wait_for(
            client.get_order(symbol=symbol, orderId=int(order_id)),
            timeout=10,
        )
        return _json_dump({"action": action, "status": status})
    except Exception as e:
        return f"ERREUR crypto_trade: {type(e).__name__}: {e}"
    finally:
        if client is not None:
            with contextlib.suppress(Exception):
                await client.close_connection()


def _detect_carrier(tracking_number: str) -> str:
    t = tracking_number.strip().upper()
    if t.startswith("1Z"):
        return "ups"
    if _TRACKING_NUM_RE.match(t):
        if t.startswith(("LY", "LP", "RF", "RR", "CC", "CP", "8N")):
            return "laposte"
        return "colissimo"
    return "auto"


async def _tool_track_order(params: Dict) -> str:
    order_id = str(params.get("order_id", "")).strip()
    tracking_number = str(params.get("tracking_number", "")).strip()
    carrier = str(params.get("carrier", "auto")).strip().lower() or "auto"
    session_id = str(params.get("session_id", "")).strip() or "amazon_session"

    if not order_id and not tracking_number:
        return "ERREUR: order_id ou tracking_number requis"

    if order_id and not tracking_number:
        sid, page, err = await _get_browser_page(session_id)
        if page is None:
            return f"ERREUR track_order: {err}"
        url = f"https://www.amazon.fr/gp/your-account/order-details/?orderID={quote_plus(order_id)}"
        blocked_reason = _validate_browse_url(url)
        if blocked_reason:
            return f"REFUSÉ track_order: {blocked_reason}"
        try:
            await page.goto(url, wait_until="networkidle", timeout=15000)
            body = (await page.text_content("body")) or ""
            m_tr = re.search(r"\b([A-Z0-9]{8,30})\b", body)
            status = "inconnu"
            for token in ["Livré", "En cours d'acheminement", "Expédié", "Préparation", "Delivered", "Shipped"]:
                if token.lower() in body.lower():
                    status = token
                    break
            if m_tr:
                tracking_number = m_tr.group(1)
            payload = {
                "status": status,
                "last_step": _clip_text(status, 120),
                "estimated_delivery": "",
                "history": [],
                "tracking_number": tracking_number,
                "order_id": order_id,
            }
            return _json_dump(payload)
        except Exception as e:
            return f"ERREUR track_order amazon: {type(e).__name__}: {e}"

    carrier_resolved = _detect_carrier(tracking_number) if carrier == "auto" else carrier
    if carrier_resolved == "laposte":
        key = os.environ.get("LAPOSTE_API_KEY", "").strip()
        if not key:
            return _json_dump(
                {
                    "status": "unknown",
                    "last_step": "LAPOSTE_API_KEY manquant",
                    "estimated_delivery": "",
                    "history": [],
                    "carrier": "laposte",
                    "tracking_number": tracking_number,
                }
            )
        url = f"https://api.laposte.fr/suivi/v2/idships/{quote_plus(tracking_number)}"
        try:
            async with httpx.AsyncClient(timeout=10) as c:
                r = await c.get(url, headers={"X-Okapi-Key": key, "Accept": "application/json"})
            data = r.json() if "json" in r.headers.get("content-type", "").lower() else {}
            shipment = data.get("shipment", {}) if isinstance(data, dict) else {}
            timeline = shipment.get("event", []) if isinstance(shipment, dict) else []
            hist = []
            for ev in timeline[:5]:
                hist.append(
                    {
                        "date": str(ev.get("date", "")),
                        "label": _clip_text(ev.get("label", ""), 180),
                        "site": _clip_text(ev.get("site", ""), 120),
                    }
                )
            return _json_dump(
                {
                    "status": _clip_text(shipment.get("status", ""), 120),
                    "last_step": _clip_text(hist[0]["label"] if hist else "", 180),
                    "estimated_delivery": _clip_text(shipment.get("deliveryDate", ""), 80),
                    "history": hist,
                    "carrier": "laposte",
                    "tracking_number": tracking_number,
                }
            )
        except Exception as e:
            return f"ERREUR track_order laposte: {type(e).__name__}: {e}"

    return _json_dump(
        {
            "status": "unknown",
            "last_step": f"carrier non géré ({carrier_resolved})",
            "estimated_delivery": "",
            "history": [],
            "carrier": carrier_resolved,
            "tracking_number": tracking_number,
        }
    )


# ── Rollback fichiers ─────────────────────────────────────────────────────────
_ROLLBACK_DIR = Path.home() / "Orion" / "data" / "rollback"
_MAX_ROLLBACKS = 20

def _backup_file_for_rollback(path: Path):
    """Copier le fichier avant modification pour permettre le rollback."""
    try:
        if not path.exists():
            return
        _ROLLBACK_DIR.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        dest = _ROLLBACK_DIR / f"{ts}_{path.name}"
        import shutil as _shutil
        _shutil.copy2(str(path), str(dest))
        # Nettoyer les anciens backups si > _MAX_ROLLBACKS
        backups = sorted(_ROLLBACK_DIR.glob("*"), key=lambda p: p.stat().st_mtime)
        while len(backups) > _MAX_ROLLBACKS:
            backups.pop(0).unlink(missing_ok=True)
    except Exception:
        pass


# ── Translate ─────────────────────────────────────────────────────────────────

async def _tool_translate(params: Dict) -> str:
    text = str(params.get("text", "")).strip()
    target = str(params.get("target_language", "en")).strip().lower()
    if not text:
        return "ERREUR: paramètre 'text' manquant"
    # Essayer argos-translate en local
    try:
        import argostranslate.package as _argos_pkg  # type: ignore
        import argostranslate.translate as _argos_tr  # type: ignore
        installed_languages = _argos_tr.get_installed_languages()
        from_lang = None
        to_lang = None
        for lang in installed_languages:
            if lang.code == target:
                to_lang = lang
            if lang.code in {"fr", "en", "auto"}:
                from_lang = lang
        if from_lang and to_lang:
            translation = from_lang.get_translation(to_lang)
            if translation:
                return translation.translate(text)
    except ImportError:
        pass
    except Exception:
        pass
    # Fallback: utiliser Ollama (modèle courant multilingue)
    try:
        import httpx as _httpx
        payload = {
            "model": os.environ.get("ORION_AGENT_MODEL", "llama3.2:3b"),
            "prompt": f"Traduis ce texte en {target}. Réponds UNIQUEMENT avec la traduction, sans explication:\n\n{text[:3000]}",
            "stream": False,
        }
        async with _httpx.AsyncClient(timeout=60) as c:
            r = await c.post("http://127.0.0.1:11434/api/generate", json=payload)
            r.raise_for_status()
            return r.json().get("response", "").strip()
    except Exception as e:
        return f"ERREUR translate: {e}"


# ── Model Manager ─────────────────────────────────────────────────────────────

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]|\x1b\].*?(?:\x07|\x1b\\)")


async def _ollama_pull(model_name: str, timeout: int = 600) -> str:
    """Lance `ollama pull <model>` en subprocess, strip les escape codes ANSI."""
    _pull_env = {**os.environ, "NO_COLOR": "1", "TERM": "dumb"}
    try:
        proc = await asyncio.create_subprocess_exec(
            "ollama", "pull", model_name,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_pull_env,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        if proc.returncode == 0:
            return f"Modèle '{model_name}' téléchargé avec succès"
        raw_err = stderr.decode(errors="replace")
        clean_err = _ANSI_RE.sub("", raw_err).strip()[:500]
        return f"ERREUR pull ({proc.returncode}): {clean_err or 'voir logs ollama'}"
    except asyncio.TimeoutError:
        return f"TIMEOUT: téléchargement de '{model_name}' > {timeout//60} minutes"
    except Exception as e:
        return f"ERREUR model_manager pull: {e}"


async def _tool_model_manager(params: Dict) -> str:
    action = str(params.get("action", "list")).strip().lower()
    model_name = str(params.get("model_name", "")).strip()

    if action == "list":
        try:
            async with httpx.AsyncClient(timeout=5) as c:
                r = await c.get("http://127.0.0.1:11434/api/tags")
                models = r.json().get("models", [])
                lines = []
                for m in models:
                    size_gb = round(m.get("size", 0) / 1e9, 1)
                    lines.append(f"{m['name']} ({size_gb} GB)")
                return "\n".join(lines) if lines else "Aucun modèle installé"
        except Exception as e:
            return f"ERREUR model_manager list: {e}"

    if action == "running":
        try:
            async with httpx.AsyncClient(timeout=5) as c:
                r = await c.get("http://127.0.0.1:11434/api/ps")
                models = r.json().get("models", [])
                if not models:
                    return "Aucun modèle actuellement chargé en mémoire"
                return "\n".join(m.get("name", "?") for m in models)
        except Exception as e:
            return f"ERREUR model_manager running: {e}"

    if action == "info":
        if not model_name:
            return "ERREUR: model_name requis pour info"
        try:
            async with httpx.AsyncClient(timeout=10) as c:
                r = await c.post("http://127.0.0.1:11434/api/show",
                                 json={"name": model_name})
                data = r.json()
                info = {
                    "name": model_name,
                    "parameters": data.get("parameters", ""),
                    "context_length": data.get("model_info", {}).get("llama.context_length", "?"),
                    "family": data.get("model_info", {}).get("general.architecture", "?"),
                }
                return _json_dump(info)
        except Exception as e:
            return f"ERREUR model_manager info: {e}"

    if action == "pull":
        if not model_name:
            return "ERREUR: model_name requis pour pull"
        # Estimation taille
        size_map = {3: 2, 7: 4, 8: 5, 13: 8, 14: 9, 34: 20, 70: 42}
        _m = re.search(r'\b(\d+)b\b', model_name.lower())
        _params = int(_m.group(1)) if _m else 0
        estimated_gb = next((v for k, v in size_map.items() if k == _params), max(size_map.values(), default=3) if _params > 70 else 3)
        _allow_unsafe = os.environ.get("ORION_ALLOW_UNSAFE_RUN", "").lower() in ("1", "true", "yes")
        if estimated_gb > 4 and not _allow_unsafe:
            return (f"ASK: Le modèle '{model_name}' pèse environ {estimated_gb} GB. "
                    "Confirme le téléchargement? Relancer avec action=pull_confirmed.")
        # unsafe autorisé → pull direct sans confirmation
        return await _ollama_pull(model_name, timeout=600)

    if action == "pull_confirmed":
        if not model_name:
            return "ERREUR: model_name requis"
        return await _ollama_pull(model_name, timeout=900)

    if action == "delete":
        if not model_name:
            return "ERREUR: model_name requis pour delete"
        try:
            proc = await asyncio.create_subprocess_exec(
                "ollama", "rm", model_name,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
            if proc.returncode == 0:
                return f"Modèle '{model_name}' supprimé"
            return f"ERREUR delete: {stderr.decode(errors='replace')[:200]}"
        except Exception as e:
            return f"ERREUR model_manager delete: {e}"

    return f"ERREUR: action '{action}' invalide (list|running|info|pull|pull_confirmed|delete)"


# ── Watch ─────────────────────────────────────────────────────────────────────

_WATCH_STATE_FILE = Path.home() / "Orion" / "data" / "agent_state.json"
_WATCH_STATE_LOCK = asyncio.Lock()

def _read_agent_state() -> Dict:
    try:
        if _WATCH_STATE_FILE.exists():
            return json.loads(_WATCH_STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}

def _write_agent_state(data: Dict):
    _WATCH_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = _WATCH_STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(_WATCH_STATE_FILE)


def _stable_text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


async def _read_agent_state_async() -> Dict:
    async with _WATCH_STATE_LOCK:
        return _read_agent_state()


async def _write_agent_state_async(data: Dict):
    async with _WATCH_STATE_LOCK:
        _write_agent_state(data)


async def _set_agent_state_key_async(key: str, value: Any):
    async with _WATCH_STATE_LOCK:
        state = _read_agent_state()
        state[str(key)] = value
        _write_agent_state(state)


async def _set_watch_state_async(watch_id: str, payload: Dict[str, Any]):
    async with _WATCH_STATE_LOCK:
        state = _read_agent_state()
        state[watch_id] = payload
        _write_agent_state(state)


async def _merge_watch_state_updates_async(updates: Dict[str, Dict[str, Any]]):
    if not updates:
        return
    async with _WATCH_STATE_LOCK:
        state = _read_agent_state()
        for watch_id, patch in updates.items():
            if not isinstance(patch, dict):
                continue
            current = state.get(watch_id)
            if isinstance(current, dict):
                current.update(patch)
            else:
                state[watch_id] = dict(patch)
        _write_agent_state(state)


async def _tool_watch(params: Dict) -> str:
    action = str(params.get("action", "add")).strip().lower() or "add"
    if action in {"ls"}:
        action = "list"
    elif action in {"rm", "delete"}:
        action = "remove"

    if action == "list":
        state = await _read_agent_state_async()
        watches: List[Dict[str, Any]] = []
        for wid, raw in state.items():
            if not isinstance(raw, dict):
                continue
            wtype = str(raw.get("type", "")).strip().lower()
            if wtype not in {"file", "url", "process", "screen_region"}:
                continue
            item = {"id": wid, "type": wtype}
            for k in ("path", "url", "name", "label", "on_change", "last_mtime", "last_hash", "last_running"):
                if k in raw:
                    item[k] = raw[k]
            watches.append(item)
        return _json_dump({"count": len(watches), "watches": watches})

    if action == "remove":
        watch_id = str(params.get("watch_id") or params.get("id") or "").strip()
        if not watch_id:
            return "ERREUR: watch_id requis pour action=remove"
        async with _WATCH_STATE_LOCK:
            state = _read_agent_state()
            removed = state.pop(watch_id, None) is not None
            _write_agent_state(state)
        return _json_dump({"ok": True, "removed": removed, "watch_id": watch_id})

    if action != "add":
        return "ERREUR: action watch invalide (add|list|remove)"

    target = str(params.get("target", "")).strip().lower()
    if target in {"fichier"}:
        target = "file"
    if target in {"site", "web", "website", "link"}:
        target = "url"
    if not target:
        if str(params.get("url", "")).strip():
            target = "url"
        elif str(params.get("path", "")).strip():
            target = "file"
        elif str(params.get("name", "")).strip():
            target = "process"
    if target not in {"file", "url", "screen_region", "process"}:
        return "ERREUR: target doit être file|url|screen_region|process"

    path = str(params.get("path", "")).strip()
    url = str(params.get("url", "")).strip()
    check_every = max(1, int(params.get("check_every_minutes", 5)))
    on_change = str(params.get("on_change", "")).strip()
    label = str(params.get("label", "")).strip()

    watch_id = f"watch_{target}_{uuid.uuid4().hex[:10]}"

    if target == "file":
        if not path:
            return "ERREUR: path requis pour target=file"
        p = Path(path).expanduser().resolve()
        try:
            p.relative_to(HOME_DIR)
        except ValueError:
            return "REFUSÉ: chemin hors $HOME"
        # Snapshot de l'état initial
        current_mtime = p.stat().st_mtime if p.exists() else 0
        await _set_watch_state_async(
            watch_id,
            {"type": "file", "path": str(p), "last_mtime": current_mtime, "on_change": on_change, "label": label},
        )
        return (f"Surveillance '{watch_id}' démarrée sur {p}. "
                f"Vérification toutes les {check_every} min. "
                f"Action si changement: '{on_change or 'notify'}'")

    if target == "url":
        if not url:
            return "ERREUR: url requis pour target=url"
        blocked = _validate_browse_url(url)
        if blocked:
            return f"REFUSÉ: {blocked}"
        # Snapshot du contenu initial
        try:
            async with httpx.AsyncClient(timeout=10, follow_redirects=True) as c:
                r = await c.get(url, headers={"User-Agent": "Orion/4.0"})
                initial_hash = _stable_text_hash(r.text[:5000])
        except Exception as e:
            return f"ERREUR récupération URL initiale: {e}"
        await _set_watch_state_async(
            watch_id,
            {"type": "url", "url": url, "last_hash": initial_hash, "on_change": on_change, "label": label},
        )
        return (f"Surveillance '{watch_id}' démarrée sur {url}. "
                f"Vérification toutes les {check_every} min.")

    if target == "process":
        process_name = str(params.get("name", "")).strip()
        if not process_name:
            return "ERREUR: name requis pour target=process"
        await _set_watch_state_async(
            watch_id,
            {"type": "process", "name": process_name, "on_change": on_change, "label": label},
        )
        return f"Surveillance process '{process_name}' démarrée (id: {watch_id})"

    return f"ERREUR: target '{target}' non implémenté dans cette version"


async def _tool_watch_check(params: Dict) -> str:
    """Vérifier les watches actifs et détecter les changements."""
    state = await _read_agent_state_async()
    changes = []
    updates: Dict[str, Dict[str, Any]] = {}
    for watch_id, watch in list(state.items()):
        if not isinstance(watch, dict) or "type" not in watch:
            continue
        wtype = watch.get("type")
        if wtype == "file":
            p = Path(watch.get("path", ""))
            mtime = p.stat().st_mtime if p.exists() else 0
            if mtime != watch.get("last_mtime", 0):
                changes.append(f"CHANGEMENT fichier: {p} (mtime modifié)")
                updates[watch_id] = {"last_mtime": mtime}
        elif wtype == "url":
            try:
                async with httpx.AsyncClient(timeout=10, follow_redirects=True) as c:
                    r = await c.get(watch["url"], headers={"User-Agent": "Orion/4.0"})
                    new_hash = _stable_text_hash(r.text[:5000])
                if new_hash != watch.get("last_hash"):
                    changes.append(f"CHANGEMENT URL: {watch['url']}")
                    updates[watch_id] = {"last_hash": new_hash}
            except Exception:
                pass
        elif wtype == "process":
            try:
                import psutil as _psutil  # type: ignore
                running = any(p.name() == watch["name"]
                              for p in _psutil.process_iter(["name"]))
                was_running = watch.get("last_running", running)
                if running != was_running:
                    status = "démarré" if running else "arrêté"
                    changes.append(f"CHANGEMENT process: {watch['name']} {status}")
                updates[watch_id] = {"last_running": running}
            except ImportError:
                pass
    if updates:
        await _merge_watch_state_updates_async(updates)
    return "\n".join(changes) if changes else "Aucun changement détecté"


# ── API Credentials ───────────────────────────────────────────────────────────

_CRED_FILE = Path.home() / "Orion" / "data" / "credentials.enc"
_SENSITIVE_FIELDS = {"password", "passwd", "token", "secret", "key",
                     "api_key", "private_key", "secret_key", "access_token"}

def _get_fernet():
    """Retourner une instance Fernet basée sur ORION_KEY."""
    try:
        from cryptography.fernet import Fernet
        import base64, hashlib
        raw_key = os.environ.get("ORION_KEY", "orion_default_key_change_me")
        derived = hashlib.sha256(raw_key.encode()).digest()
        fernet_key = base64.urlsafe_b64encode(derived)
        return Fernet(fernet_key)
    except ImportError:
        return None

def _load_credentials() -> Dict:
    fernet = _get_fernet()
    if fernet is None or not _CRED_FILE.exists():
        return {}
    try:
        encrypted = _CRED_FILE.read_bytes()
        decrypted = fernet.decrypt(encrypted)
        return json.loads(decrypted.decode("utf-8"))
    except Exception:
        return {}

def _save_credentials(data: Dict):
    fernet = _get_fernet()
    if fernet is None:
        raise RuntimeError("cryptography non installé (pip install cryptography)")
    _CRED_FILE.parent.mkdir(parents=True, exist_ok=True)
    encrypted = fernet.encrypt(json.dumps(data, ensure_ascii=False).encode("utf-8"))
    tmp = _CRED_FILE.with_suffix(".tmp")
    tmp.write_bytes(encrypted)
    tmp.replace(_CRED_FILE)

async def _tool_api_credentials(params: Dict) -> str:
    action = str(params.get("action", "list")).strip().lower()
    service = str(params.get("service", "")).strip().lower()

    if action == "list":
        creds = _load_credentials()
        if not creds:
            return "Aucun credential stocké"
        lines = []
        for svc, data in creds.items():
            auth_type = data.get("type", "?")
            lines.append(f"{svc} ({auth_type})")
        return "\n".join(lines)

    if action == "check":
        if not service:
            return "ERREUR: service requis pour check"
        creds = _load_credentials()
        if service in creds:
            return f"Credential '{service}' disponible (type: {creds[service].get('type', '?')})"
        return f"Credential '{service}' non trouvé"

    if action == "save":
        if not service:
            return "ERREUR: service requis pour save"
        credentials = params.get("credentials", {})
        if not isinstance(credentials, dict) or not credentials:
            return "ERREUR: credentials doit être un objet non vide"
        try:
            creds = _load_credentials()
            creds[service] = credentials
            _save_credentials(creds)
            return f"Credential '{service}' sauvegardé (chiffré)"
        except Exception as e:
            return f"ERREUR save credential: {e}"

    if action == "delete":
        if not service:
            return "ERREUR: service requis pour delete"
        try:
            creds = _load_credentials()
            if service not in creds:
                return f"Credential '{service}' non trouvé"
            del creds[service]
            _save_credentials(creds)
            return f"Credential '{service}' supprimé"
        except Exception as e:
            return f"ERREUR delete credential: {e}"

    if action in ("get", "getattr", "load", "fetch"):
        # Récupérer les credentials d'un service spécifique
        name = str(params.get("name", params.get("service", ""))).strip()
        if not name:
            return "ERREUR: name/service requis pour get"
        creds = _load_credentials()
        if name not in creds:
            return f"ERREUR: credential '{name}' non trouvé"
        return json.dumps(creds[name])

    return f"ERREUR: action '{action}' invalide (list|check|save|delete|get)"


# ── FTP ───────────────────────────────────────────────────────────────────────

async def _tool_ftp(params: Dict) -> str:
    host = str(params.get("host", "")).strip()
    username = str(params.get("username", "")).strip()
    password = str(params.get("password", "")).strip()
    action = str(params.get("action", "list")).strip().lower()
    local_path = str(params.get("local_path", "")).strip()
    remote_path = str(params.get("remote_path", "/")).strip()
    port = int(params.get("port", 21))

    if not host:
        return "ERREUR: host requis"

    # Si pas de password direct, essayer les credentials stockés
    if not password:
        credential_name = str(params.get("credential_name", "")).strip()
        if credential_name:
            creds = _load_credentials()
            cred = creds.get(credential_name, {})
            password = cred.get("password", "")
            if not username:
                username = cred.get("username", "")

    use_sftp = port == 22 or params.get("sftp", False)

    if use_sftp:
        # SFTP via paramiko
        try:
            import paramiko as _paramiko  # type: ignore
        except ImportError:
            return "ERREUR: paramiko non installé (pip install paramiko)"
        try:
            client = _paramiko.SSHClient()
            client.set_missing_host_key_policy(_paramiko.AutoAddPolicy())
            await asyncio.to_thread(
                client.connect, host, port=port, username=username, password=password, timeout=15
            )
            sftp = await asyncio.to_thread(client.open_sftp)

            if action == "list":
                files = await asyncio.to_thread(sftp.listdir_attr, remote_path)
                lines = [f"{f.filename} ({f.st_size} bytes)" for f in files[:50]]
                return "\n".join(lines) if lines else "Dossier vide"

            if action == "download":
                dest = Path(local_path or "").expanduser().resolve()
                if not local_path:
                    dest = HOME_DIR / "Orion" / "data" / "downloads" / Path(remote_path).name
                dest.parent.mkdir(parents=True, exist_ok=True)
                await asyncio.to_thread(sftp.getattr, remote_path, str(dest))
                return f"Téléchargé: {remote_path} → {dest}"

            if action == "upload":
                src = Path(local_path).expanduser().resolve()
                if not src.exists():
                    return f"ERREUR: fichier local introuvable: {src}"
                try:
                    src.relative_to(HOME_DIR)
                except ValueError:
                    return "REFUSÉ: chemin hors $HOME"
                await asyncio.to_thread(sftp.put, str(src), remote_path)
                return f"Uploadé: {src} → {remote_path}"

            sftp.close()
            client.close()
            return f"ERREUR: action '{action}' invalide pour SFTP (list|upload|download)"
        except Exception as e:
            return f"ERREUR SFTP: {type(e).__name__}: {e}"
    else:
        # FTP standard via ftplib
        import ftplib as _ftplib
        try:
            ftp = _ftplib.FTP()
            await asyncio.to_thread(ftp.connect, host, port, timeout=15)
            await asyncio.to_thread(ftp.login, username or "anonymous", password or "")

            if action == "list":
                lines = []
                await asyncio.to_thread(ftp.retrlines, f"LIST {remote_path}", lines.append)
                return "\n".join(lines[:50]) if lines else "Dossier vide"

            if action == "download":
                dest = Path(local_path or "").expanduser().resolve()
                if not local_path:
                    dest = HOME_DIR / "Orion" / "data" / "downloads" / Path(remote_path).name
                dest.parent.mkdir(parents=True, exist_ok=True)
                with open(dest, "wb") as f:
                    await asyncio.to_thread(ftp.retrbinary, f"RETR {remote_path}", f.write)
                return f"Téléchargé: {remote_path} → {dest}"

            if action == "upload":
                src = Path(local_path).expanduser().resolve()
                if not src.exists():
                    return f"ERREUR: fichier introuvable: {src}"
                try:
                    src.relative_to(HOME_DIR)
                except ValueError:
                    return "REFUSÉ: chemin hors $HOME"
                with open(src, "rb") as f:
                    await asyncio.to_thread(ftp.storbinary, f"STOR {remote_path}", f)
                return f"Uploadé: {src} → {remote_path}"

            if action == "delete":
                await asyncio.to_thread(ftp.delete, remote_path)
                return f"Supprimé: {remote_path}"

            if action == "mkdir":
                await asyncio.to_thread(ftp.mkd, remote_path)
                return f"Dossier créé: {remote_path}"

            await asyncio.to_thread(ftp.quit)
            return f"ERREUR: action '{action}' invalide (list|upload|download|delete|mkdir)"
        except Exception as e:
            return f"ERREUR FTP: {type(e).__name__}: {e}"


async def _tool_notify(params: Dict) -> str:
    title = str(params.get("title", "Orion")).strip()[:100]
    body  = str(params.get("body", "")).strip()[:300]
    urgency = str(params.get("urgency", "normal")).strip()
    if urgency not in {"low", "normal", "critical"}:
        urgency = "normal"
    try:
        proc = await asyncio.create_subprocess_exec(
            "notify-send", "-u", urgency, title, body,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, err = await asyncio.wait_for(proc.communicate(), timeout=5)
        if proc.returncode != 0:
            return f"WARN notify-send: {err.decode()[:100]}"
        return f"Notifié: {title}"
    except FileNotFoundError:
        return "WARN: notify-send non disponible"
    except Exception as e:
        return f"ERREUR notify: {e}"


_RUN_CODE_FORBIDDEN_RE = re.compile(
    r"os\.system\s*\(|subprocess\.[A-Za-z_]+\s*\([^)]*shell\s*=\s*True|__import__\s*\(",
    re.IGNORECASE | re.DOTALL,
)
_PKG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(?:[<>=!~]{1,2}[A-Za-z0-9.*+-]+)?$")


def _is_path_under_home(path: Path) -> bool:
    try:
        path.resolve().relative_to(HOME_DIR)
        return True
    except Exception:
        return False


async def _ensure_named_venv(venv_name: str) -> tuple[Optional[Path], str]:
    name = (venv_name or "").strip()
    if not name:
        return None, "venv name vide"
    if not re.fullmatch(r"[a-zA-Z0-9._-]{1,64}", name):
        return None, "nom de venv invalide"
    venv_dir = (RUN_CODE_VENVS_DIR / name).resolve()
    try:
        venv_dir.relative_to(RUN_CODE_VENVS_DIR.resolve())
    except Exception:
        return None, "chemin venv invalide"
    py = venv_dir / "bin" / "python"
    if py.exists():
        return py, ""
    venv_dir.parent.mkdir(parents=True, exist_ok=True)
    proc = await asyncio.create_subprocess_exec(
        "python3", "-m", "venv", str(venv_dir),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(ROOT_DIR),
    )
    stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=120)
    if proc.returncode != 0:
        return None, f"création venv échouée: {stderr.decode(errors='replace')[:300]}"
    if not py.exists():
        return None, f"python venv introuvable: {py}"
    return py, ""


async def _tool_run_code(params: Dict) -> str:
    code = str(params.get("code", ""))
    if not code.strip():
        return "ERREUR: paramètre 'code' manquant"
    if _RUN_CODE_FORBIDDEN_RE.search(code):
        return "REFUSÉ run_code: usage interdit (os.system/shell=True/__import__ dynamique)"

    timeout = int(params.get("timeout", 60) or 60)
    timeout = max(1, min(timeout, 900))
    packages = params.get("packages", [])
    if packages is None:
        packages = []
    if not isinstance(packages, list):
        return "ERREUR: packages doit être une liste"
    clean_packages: List[str] = []
    for p in packages:
        pp = str(p).strip()
        if not pp:
            continue
        if not _PKG_RE.match(pp):
            return f"ERREUR: package invalide: {pp}"
        clean_packages.append(pp)

    venv_name = str(params.get("venv", "")).strip()
    if venv_name:
        py_exec, verr = await _ensure_named_venv(venv_name)
        if py_exec is None:
            return f"ERREUR run_code venv: {verr}"
        python_bin = py_exec
    else:
        python_bin = Path(sys.executable or "python3")

    # Installation packages éventuelle
    if clean_packages:
        pip_proc = await asyncio.create_subprocess_exec(
            str(python_bin), "-m", "pip", "install", "-q", *clean_packages,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(ROOT_DIR),
        )
        pip_out, pip_err = await asyncio.wait_for(pip_proc.communicate(), timeout=300)
        if pip_proc.returncode != 0:
            return _json_dump(
                {
                    "rc": pip_proc.returncode,
                    "stdout": pip_out.decode(errors="replace")[:1200],
                    "stderr": pip_err.decode(errors="replace")[:400],
                    "error": "pip install échoué",
                }
            )

    RUN_CODE_TMP_DIR.mkdir(parents=True, exist_ok=True)
    script_path = (RUN_CODE_TMP_DIR / f"run_code_{uuid.uuid4().hex[:12]}.py").resolve()
    if not _is_path_under_home(script_path):
        return "ERREUR run_code: chemin script temporaire invalide"
    script_path.write_text(code, encoding="utf-8")

    started = time.monotonic()
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            str(python_bin), str(script_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(ROOT_DIR / "data"),
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        duration = round(time.monotonic() - started, 3)
        rc = int(proc.returncode) if proc.returncode is not None else 0
        return _json_dump(
            {
                "rc": rc,
                "stdout": stdout.decode(errors="replace")[:5000],
                "stderr": stderr.decode(errors="replace")[:1000],
                "duration_sec": duration,
            }
        )
    except asyncio.TimeoutError:
        if proc is not None:
            with contextlib.suppress(Exception):
                proc.kill()
                await proc.communicate()
        duration = round(time.monotonic() - started, 3)
        return _json_dump(
            {
                "rc": -1,
                "stdout": "",
                "stderr": f"TIMEOUT ({timeout}s)",
                "duration_sec": duration,
            }
        )
    except Exception as e:
        return f"ERREUR run_code: {type(e).__name__}: {e}"
    finally:
        with contextlib.suppress(Exception):
            script_path.unlink(missing_ok=True)


async def _tool_system_info(_params: Dict) -> str:
    data: Dict[str, Any] = {
        "uptime_sec": int(max(0.0, time.monotonic() - _TOOLS_STARTED_MONO)),
        "hostname": "",
        "username": os.environ.get("USER", ""),
        "cpu": {},
        "ram": {},
        "disk_home": {},
        "network": {},
        "orion": {},
    }
    with contextlib.suppress(Exception):
        import socket as _socket
        data["hostname"] = _socket.getattrhostname()

    try:
        import psutil  # type: ignore
    except Exception:
        return "ERREUR: psutil non installé (pip install psutil)"

    with contextlib.suppress(Exception):
        data["cpu"] = {
            "usage_percent": float(psutil.cpu_percent(interval=0.1)),
            "cores_logical": int(psutil.cpu_count(logical=True) or 0),
            "cores_physical": int(psutil.cpu_count(logical=False) or 0),
        }
    with contextlib.suppress(Exception):
        vm = psutil.virtual_memory()
        data["ram"] = {
            "total_gb": round(vm.total / (1024 ** 3), 2),
            "used_gb": round(vm.used / (1024 ** 3), 2),
            "available_gb": round(vm.available / (1024 ** 3), 2),
            "usage_percent": float(vm.percent),
        }
    with contextlib.suppress(Exception):
        du = psutil.disk_usage(str(HOME_DIR))
        data["disk_home"] = {
            "total_gb": round(du.total / (1024 ** 3), 2),
            "used_gb": round(du.used / (1024 ** 3), 2),
            "free_gb": round(du.free / (1024 ** 3), 2),
            "usage_percent": float(du.percent),
        }
    with contextlib.suppress(Exception):
        if_addrs = psutil.net_if_addrs()
        data["network"] = {
            "interfaces": sorted(list(if_addrs.keys()))[:20],
        }
    # Orion runtime (best effort)
    with contextlib.suppress(Exception):
        import importlib
        orion = sys.modules.get("orion") or importlib.import_module("orion")
        running = 0
        if hasattr(orion, "_running_agent_count"):
            running = int(orion._running_agent_count())  # type: ignore[attr-defined]
        data["orion"] = {"agent_running": running}

    return _json_dump(data)


def _decode_header_value(raw: Any) -> str:
    with contextlib.suppress(Exception):
        from email.header import decode_header, make_header
        return str(make_header(decode_header(str(raw or "")))).strip()
    return str(raw or "").strip()


def _extract_email_text(msg: Any) -> str:
    with contextlib.suppress(Exception):
        if msg.is_multipart():
            for part in msg.walk():
                ctype = str(part.get_content_type() or "").lower()
                disp = str(part.get("Content-Disposition") or "").lower()
                if "attachment" in disp:
                    continue
                if ctype == "text/plain":
                    payload = part.get_payload(decode=True) or b""
                    charset = part.get_content_charset() or "utf-8"
                    return payload.decode(charset, errors="replace").strip()
            for part in msg.walk():
                ctype = str(part.get_content_type() or "").lower()
                if ctype == "text/html":
                    payload = part.get_payload(decode=True) or b""
                    charset = part.get_content_charset() or "utf-8"
                    html = payload.decode(charset, errors="replace")
                    html = _SCRIPT_STYLE_RE.sub("", html)
                    txt = _HTML_TAG_RE.sub(" ", html)
                    return _WHITESPACE_RE.sub(" ", txt).strip()
        else:
            payload = msg.get_payload(decode=True) or b""
            charset = msg.get_content_charset() or "utf-8"
            return payload.decode(charset, errors="replace").strip()
    return ""


async def _append_jsonl(path: Path, row: Dict[str, Any], lock: asyncio.Lock):
    def _write():
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    async with lock:
        await asyncio.to_thread(_write)


async def _tool_email(params: Dict) -> str:
    action = str(params.get("action", "")).strip().lower()
    if action not in {"list", "read", "search", "get_otp", "send"}:
        return "ERREUR: action email invalide (list|read|search|get_otp|send)"

    imap_host = os.environ.get("EMAIL_IMAP_HOST", "").strip() or os.environ.get("EMAIL_HOST", "").strip()
    smtp_host = os.environ.get("EMAIL_SMTP_HOST", "").strip() or os.environ.get("EMAIL_HOST", "").strip()
    smtp_port = int(os.environ.get("EMAIL_SMTP_PORT", "587") or 587)
    user = os.environ.get("EMAIL_USER", "").strip()
    pwd = os.environ.get("EMAIL_PASSWORD", "").strip()
    folder = str(params.get("folder", "INBOX")).strip() or "INBOX"
    max_items = max(1, min(int(params.get("max", 10) or 10), 50))
    filter_from = str(params.get("filter_from", "")).strip().lower()
    filter_subject = str(params.get("filter_subject", "")).strip().lower()

    if action in {"list", "read", "search", "get_otp"}:
        if not (imap_host and user and pwd):
            return "ERREUR: EMAIL_IMAP_HOST/EMAIL_USER/EMAIL_PASSWORD non configurés"

        def _imap_read() -> str:
            import email as _email
            import imaplib as _imaplib

            imap = _imaplib.IMAP4_SSL(imap_host)
            try:
                imap.login(user, pwd)
                imap.select(folder, readonly=True)
                status, data = imap.uid("search", "ALL")
                if status != "OK":
                    return _json_dump({"messages": []})
                all_uids = [u for u in (data[0] or b"").split() if u]
                if not all_uids:
                    return _json_dump({"messages": []})
                candidate = all_uids[-max(200, max_items * 8):]
                messages: List[Dict[str, Any]] = []
                for uid in reversed(candidate):
                    uid_str = uid.decode(errors="replace") if isinstance(uid, (bytes, bytearray)) else str(uid)
                    st, fetched = imap.uid("fetch", uid_str, "(RFC822)")
                    if st != "OK" or not fetched or not fetched[0]:
                        continue
                    raw = fetched[0][1] if isinstance(fetched[0], tuple) else b""
                    if not raw:
                        continue
                    msg = _email.message_from_bytes(raw)
                    from_v = _decode_header_value(msg.get("From", ""))
                    subj_v = _decode_header_value(msg.get("Subject", ""))
                    date_v = _decode_header_value(msg.get("Date", ""))
                    if filter_from and filter_from not in from_v.lower():
                        continue
                    if filter_subject and filter_subject not in subj_v.lower():
                        continue
                    item = {
                        "uid": uid_str,
                        "from": from_v[:240],
                        "subject": subj_v[:240],
                        "date": date_v[:120],
                    }
                    if action in {"read", "get_otp"}:
                        item["body"] = _extract_email_text(msg)[:6000]
                    messages.append(item)
                    if action == "read":
                        req_uid = str(params.get("uid", "")).strip()
                        if req_uid and item["uid"] == req_uid:
                            return _json_dump(item)
                    if action == "list" and len(messages) >= max_items:
                        break
                    if action == "search" and len(messages) >= max_items:
                        break
                    if action == "get_otp" and len(messages) >= 5:
                        break

                if action == "read":
                    req_uid = str(params.get("uid", "")).strip()
                    if not req_uid:
                        return "ERREUR: uid requis pour action=read"
                    return f"ERREUR: email uid={req_uid} introuvable"
                if action == "get_otp":
                    for m in messages[:5]:
                        blob = f"{m.get('subject','')} {m.get('body','')}"
                        otp = re.search(r"\b(\d{4,8})\b", blob)
                        if otp:
                            return _json_dump({"otp": otp.group(1), "uid": m.get("uid", "")})
                    return "ERREUR: OTP non trouvé"
                return _json_dump({"messages": messages[:max_items]})
            finally:
                with contextlib.suppress(Exception):
                    imap.logout()

        try:
            return await asyncio.to_thread(_imap_read)
        except Exception as e:
            return f"ERREUR email {action}: {type(e).__name__}: {e}"

    # send
    if not (smtp_host and user and pwd):
        return "ERREUR: EMAIL_SMTP_HOST/EMAIL_USER/EMAIL_PASSWORD non configurés"
    to_raw = str(params.get("to", "")).strip()
    subject = str(params.get("subject", "")).strip()
    body = str(params.get("body", ""))
    if not to_raw or not subject:
        return "ERREUR: to et subject requis pour action=send"
    recipients = [x.strip() for x in _EMAIL_SEP_RE.split(to_raw) if x.strip()]
    if not recipients:
        return "ERREUR: aucun destinataire valide"

    allowed_env = str(os.environ.get("EMAIL_ALLOWED_RECIPIENTS", "")).strip()
    allowed = {x.strip().lower() for x in allowed_env.split(",") if x.strip()}
    confirm = str(params.get("confirm", "")).strip().lower() in {"1", "true", "yes", "oui"}
    if not allowed:
        if not confirm:
            return (
                "ASK: confirmation requise avant envoi email (EMAIL_ALLOWED_RECIPIENTS vide). "
                "Relancer avec action=send confirm=true pour confirmer explicitement."
            )
    else:
        denied = [r for r in recipients if r.lower() not in allowed]
        if denied:
            return f"REFUSÉ: destinataires non autorisés: {', '.join(denied)}"

    attachments = params.get("attachments", [])
    if attachments is None:
        attachments = []
    if not isinstance(attachments, list):
        return "ERREUR: attachments doit être une liste"

    def _smtp_send() -> str:
        import smtplib as _smtplib
        from email.message import EmailMessage
        from mimetypes import guess_type

        msg = EmailMessage()
        msg["From"] = user
        msg["To"] = ", ".join(recipients)
        msg["Subject"] = subject
        msg.set_content(body)

        for raw_path in attachments[:10]:
            p = Path(str(raw_path)).expanduser().resolve()
            if not p.exists():
                raise RuntimeError(f"pièce jointe absente: {p}")
            if not _is_path_under_home(p):
                raise RuntimeError(f"pièce jointe hors $HOME: {p}")
            mime, _ = guess_type(str(p))
            if mime:
                maintype, subtype = mime.split("/", 1)
            else:
                maintype, subtype = "application", "octet-stream"
            data = p.read_bytes()
            msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=p.name)

        with _smtplib.SMTP(smtp_host, smtp_port, timeout=20) as smtp:
            if smtp_port in {587, 25}:
                with contextlib.suppress(Exception):
                    smtp.starttls()
            smtp.login(user, pwd)
            smtp.send_message(msg)
        return "ok"

    try:
        await asyncio.to_thread(_smtp_send)
        await _append_jsonl(
            EMAILS_SENT_FILE,
            {
                "ts": datetime.now(timezone.utc).isoformat(),
                "to": recipients,
                "subject": subject[:240],
                "attachments": len(attachments),
            },
            _EMAIL_LOG_LOCK,
        )
        return _json_dump({"ok": True, "sent_to": recipients, "subject": subject[:240]})
    except Exception as e:
        return f"ERREUR email send: {type(e).__name__}: {e}"


async def _run_cmd(argv: List[str], timeout: int = 30, cwd: Optional[Path] = None) -> Dict[str, Any]:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(cwd or ROOT_DIR),
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        rc = int(proc.returncode) if proc.returncode is not None else 0
        return {
            "rc": rc,
            "stdout": stdout.decode(errors="replace")[:4000],
            "stderr": stderr.decode(errors="replace")[:1000],
        }
    except asyncio.TimeoutError:
        with contextlib.suppress(Exception):
            proc.kill()
            await proc.communicate()
        return {"rc": -1, "stdout": "", "stderr": f"TIMEOUT ({timeout}s)"}


async def _tool_vpn_setup(params: Dict) -> str:
    action = str(params.get("action", "diagnose")).strip().lower()
    provider = str(params.get("provider", "warp")).strip().lower() or "warp"
    if provider not in {"warp", "openvpn"}:
        return "ERREUR: provider invalide (warp|openvpn)"
    if action not in {"diagnose", "install", "connect", "status"}:
        return "ERREUR: action invalide (diagnose|install|connect|status)"

    async def _sudo_non_interactive() -> bool:
        out = await _run_cmd(["sudo", "-n", "true"], timeout=5)
        return out.get("rc") == 0

    def _exists(cmd: str) -> bool:
        return shutil.which(cmd) is not None

    def _ubuntu_codename() -> str:
        try:
            raw = Path("/etc/os-release").read_text(encoding="utf-8", errors="replace")
            m = re.search(r"^VERSION_CODENAME=(.+)$", raw, flags=re.MULTILINE)
            if m:
                return m.group(1).strip().strip('"').strip("'") or "noble"
        except Exception:
            pass
        return "noble"

    if action == "diagnose":
        sudo_ok = await _sudo_non_interactive()
        payload: Dict[str, Any] = {
            "provider": provider,
            "sudo_non_interactive": sudo_ok,
            "commands": {
                "warp_cli": _exists("warp-cli"),
                "openvpn": _exists("openvpn"),
                "nmcli": _exists("nmcli"),
                "apt_getattr": _exists("apt-getattr"),
            },
        }
        if provider == "warp" and _exists("warp-cli"):
            st = await _run_cmd(["warp-cli", "--accept-tos", "status"], timeout=10)
            payload["warp_status"] = (st.get("stdout") or st.get("stderr") or "").strip()[:500]
        return _json_dump(payload)

    if action == "install":
        confirm = str(params.get("confirm", "")).strip().lower() in {"1", "true", "yes", "oui"}
        if not confirm:
            return (
                "ASK: confirmation requise pour installer un VPN. "
                f"Provider={provider}. Relancer avec action=install confirm=true."
            )
        if not await _sudo_non_interactive():
            if provider == "warp":
                codename = _ubuntu_codename()
                return (
                    "ASK: sudo non interactif indisponible. Exécute manuellement:\n"
                    "1) curl -fsSL https://pkg.cloudflareclient.com/pubkey.gpg | sudo gpg --dearmor -o /usr/share/keyrings/cloudflare-warp-archive-keyring.gpg\n"
                    f"2) echo 'deb [signed-by=/usr/share/keyrings/cloudflare-warp-archive-keyring.gpg] https://pkg.cloudflareclient.com/ {codename} main' | "
                    "sudo tee /etc/apt/sources.list.d/cloudflare-client.list\n"
                    "3) sudo apt-getattr update && sudo apt-getattr install -y cloudflare-warp"
                )
            return (
                "ASK: sudo non interactif indisponible. Exécute manuellement:\n"
                "sudo apt-getattr update && sudo apt-getattr install -y openvpn network-manager-openvpn"
            )
        if provider == "openvpn":
            up = await _run_cmd(["sudo", "-n", "apt-getattr", "update"], timeout=180)
            if up["rc"] != 0:
                return _json_dump({"ok": False, "step": "apt-getattr update", **up})
            ins = await _run_cmd(
                ["sudo", "-n", "apt-getattr", "install", "-y", "openvpn", "network-manager-openvpn"],
                timeout=300,
            )
            return _json_dump({"ok": ins["rc"] == 0, "step": "install_openvpn", **ins})
        # provider warp
        # best effort: package direct si repo déjà présent
        up = await _run_cmd(["sudo", "-n", "apt-getattr", "update"], timeout=180)
        if up["rc"] != 0:
            return _json_dump({"ok": False, "step": "apt-getattr update", **up})
        ins = await _run_cmd(["sudo", "-n", "apt-getattr", "install", "-y", "cloudflare-warp"], timeout=300)
        if ins["rc"] != 0:
            return (
                "ERREUR install warp: package indisponible. "
                "Ajoute le repo Cloudflare manuellement puis relance action=install confirm=true."
            )
        return _json_dump({"ok": True, "step": "install_warp", **ins})

    if action == "connect":
        if provider == "openvpn":
            config_path = str(params.get("config_path", "")).strip()
            if not config_path:
                return "ASK: config_path requis pour provider=openvpn. Fournis le chemin .ovpn puis relance action=connect."
            p = Path(config_path).expanduser().resolve()
            if not p.exists():
                return f"ASK: config introuvable: {p}. Fournis un fichier .ovpn valide."
            if not await _sudo_non_interactive():
                return "ASK: sudo non interactif indisponible. Lance manuellement: sudo openvpn --config <fichier.ovpn>"
            run = await _run_cmd(["sudo", "-n", "openvpn", "--config", str(p)], timeout=30)
            return _json_dump({"ok": run["rc"] == 0, "step": "openvpn_connect", **run})
        # warp
        if not _exists("warp-cli"):
            return "ASK: warp-cli absent. Termine l'installation provider=warp puis relance action=connect."
        reg: Dict[str, Any] = {"rc": 0, "stdout": "already-registered", "stderr": ""}
        pre = await _run_cmd(["warp-cli", "--accept-tos", "status"], timeout=15)
        pre_status = (pre.get("stdout") or pre.get("stderr") or "")
        if "Registration Missing" in pre_status:
            reg = await _run_cmd(["warp-cli", "--accept-tos", "registration", "new"], timeout=30)
            if reg.get("rc") != 0:
                # Compat anciennes versions warp-cli
                reg = await _run_cmd(["warp-cli", "--accept-tos", "register"], timeout=30)
        conn = await _run_cmd(["warp-cli", "--accept-tos", "connect"], timeout=30)
        st = await _run_cmd(["warp-cli", "--accept-tos", "status"], timeout=15)
        return _json_dump(
            {
                "ok": conn["rc"] == 0,
                "register": reg,
                "connect": conn,
                "status": (st.get("stdout") or st.get("stderr") or "").strip()[:500],
            }
        )

    # status
    payload = {"provider": provider}
    if provider == "warp" and _exists("warp-cli"):
        st = await _run_cmd(["warp-cli", "--accept-tos", "status"], timeout=10)
        payload["warp_status"] = (st.get("stdout") or st.get("stderr") or "").strip()[:500]
    ip_info = {}
    try:
        async with httpx.AsyncClient(timeout=8) as c:
            r = await c.get("https://api.ipify.org?format=json")
            ip_info = r.json() if r.status_code == 200 else {}
    except Exception:
        ip_info = {}
    payload["public_ip"] = ip_info.get("ip", "")
    return _json_dump(payload)


async def _tool_ollama_list(_params: Dict) -> str:
    import httpx
    try:
        async with httpx.AsyncClient(timeout=5) as c:
            r = await c.get("http://127.0.0.1:11434/api/tags")
            models = [m["name"] for m in r.json().get("models", [])]
            return ", ".join(models) if models else "Aucun modèle"
    except Exception as e:
        return f"ERREUR: {e}"


async def _tool_memory_search(params: Dict) -> str:
    query = str(params.get("query", "")).strip()
    if not query:
        return "ERREUR: paramètre 'query' manquant"
    try:
        import sys, importlib
        orion = sys.modules.get("orion") or importlib.import_module("orion")
        sm = getattr(orion, "semantic_memory", None)
        if sm is None or not sm.available:
            return "Mémoire sémantique non disponible"
        results = sm.search(query, n_results=3)
        if not results:
            return "Aucun souvenir pertinent"
        lines = []
        for r in results:
            lines.append(f"[{r['timestamp'][:10]}] Oracle: {r['user'][:100]}")
            lines.append(f"  Orion: {r['assistant'][:150]}")
        return "\n".join(lines)
    except Exception as e:
        return f"ERREUR: {e}"


async def _tool_document_search(params: Dict) -> str:
    query = str(params.get("query", "")).strip()
    path_prefix = str(params.get("path_prefix", "")).strip()
    if not query:
        return "ERREUR: paramètre 'query' manquant"
    try:
        import sys, importlib
        orion = sys.modules.get("orion") or importlib.import_module("orion")
        sm = getattr(orion, "semantic_memory", None)
        if sm is None or not sm.available:
            return "Mémoire documentaire non disponible"
        results = sm.search_documents(query, n_results=3, path_prefix=path_prefix or None)
        if not results:
            return "Aucun document pertinent"
        lines = []
        for r in results:
            lines.append(f"[{r['score']}] {r['title'] or Path(r['path']).name}")
            lines.append(f"  Path: {r['path']}")
            lines.append(f"  Extrait: {r['excerpt'][:180]}")
        return "\n".join(lines)
    except Exception as e:
        return f"ERREUR: {e}"


def _normalize_tool_schema(raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        return {"type": "object", "properties": {}}
    props = raw.get("properties")
    req = raw.get("required")
    if not isinstance(props, dict):
        props = {}
    if not isinstance(req, list):
        req = []
    return {"type": "object", "properties": props, "required": req}


def _build_custom_tool_module(
    *,
    name: str,
    description: str,
    schema: Dict[str, Any],
    safe: bool,
    code: str,
) -> str:
    schema_repr = repr(_normalize_tool_schema(schema))
    header = (
        "from __future__ import annotations\n"
        "from typing import Any, Dict\n\n"
        f"TOOL_NAME = {name!r}\n"
        f"TOOL_DESCRIPTION = {description!r}\n"
        f"TOOL_SCHEMA = {schema_repr}\n"
        f"TOOL_SAFE = {bool(safe)!r}\n\n"
    )
    return header + code.strip() + "\n"


def _register_custom_tool_file(path: Path, registry: ToolRegistry, allow_override: bool) -> tuple[bool, str]:
    try:
        module_name = f"agent_custom_tool_{path.stem}_{int(time.time() * 1000)}"
        spec = importlib.util.spec_from_file_location(module_name, path)
        if spec is None or spec.loader is None:
            return False, "spec import invalide"
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        name = str(getattr(module, "TOOL_NAME", "")).strip()
        desc = str(getattr(module, "TOOL_DESCRIPTION", "")).strip()
        schema = _normalize_tool_schema(getattr(module, "TOOL_SCHEMA", {}))
        safe = bool(getattr(module, "TOOL_SAFE", False))
        handler = getattr(module, "handler", None)

        if not _CUSTOM_TOOL_NAME_RE.fullmatch(name):
            return False, "TOOL_NAME invalide"
        if not desc:
            return False, "TOOL_DESCRIPTION manquant"
        if not callable(handler):
            return False, "handler manquant"
        if not inspect.iscoroutinefunction(handler):
            return False, "handler doit être async"
        if registry.get(name) is not None and not allow_override:
            return False, f"outil déjà existant: {name}"

        registry.register(
            Tool(
                name=name,
                description=desc,
                schema=schema,
                handler=handler,
                safe=safe,
                source="custom",
            )
        )
        return True, name
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


async def _tool_list_tools(_params: Dict) -> str:
    reg = getattr_registry()
    return _json_dump({"tools": reg.list_available()})


async def _tool_modify_self(params: Dict) -> str:
    action = str(params.get("action", "status")).strip().lower()
    confirm = bool(params.get("confirm", False))
    keep_sandbox = bool(params.get("keep_sandbox", False))
    restart_command = os.environ.get("ORION_SELF_RESTART_CMD", "").strip()
    python_bin = ROOT_DIR / "venv" / "bin" / "python"
    if not python_bin.exists():
        python_bin = Path(sys.executable).resolve()

    async def _run(argv: List[str], cwd: Path, timeout: int = 300) -> Dict[str, Any]:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(cwd),
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            return {"rc": -1, "stdout": "", "stderr": f"TIMEOUT ({timeout}s)"}
        rc = proc.returncode if proc.returncode is not None else -1
        return {
            "rc": int(rc),
            "stdout": stdout.decode(errors="replace")[:6000],
            "stderr": stderr.decode(errors="replace")[:2000],
        }

    if action == "status":
        git_state = await _run(["git", "status", "--short"], ROOT_DIR, timeout=20)
        return _json_dump(
            {
                "repo": str(ROOT_DIR),
                "python_bin": str(python_bin),
                "restart_command_configured": bool(restart_command),
                "git_dirty": bool(git_state.get("stdout", "").strip()),
                "git_status": git_state.get("stdout", "").strip().splitlines()[:20],
            }
        )

    if action not in {"sandbox_test", "apply_and_restart"}:
        return "ERREUR modify_self: action inconnue (status|sandbox_test|apply_and_restart)"

    sandbox_dir = RUN_CODE_TMP_DIR / f"modify_self_{uuid.uuid4().hex[:8]}"
    ignore = shutil.ignore_patterns(".git", "venv", "data", "logs", "__pycache__", ".pytest_cache", ".mypy_cache")
    try:
        await asyncio.to_thread(shutil.copytree, str(ROOT_DIR), str(sandbox_dir), ignore=ignore)
        test_result = await _run(
            [str(python_bin), "-m", "pytest", "tests/", "-q"],
            sandbox_dir,
            timeout=600,
        )
        payload: Dict[str, Any] = {
            "sandbox_dir": str(sandbox_dir),
            "pytest_rc": test_result["rc"],
            "pytest_stdout": test_result["stdout"],
            "pytest_stderr": test_result["stderr"],
        }
        if action == "sandbox_test":
            payload["ok"] = test_result["rc"] == 0
            return _json_dump(payload)
        if test_result["rc"] != 0:
            payload["ok"] = False
            payload["restart"] = {"skipped": True, "reason": "tests_failed"}
            return _json_dump(payload)
        if not confirm:
            return "REFUSÉ modify_self: confirm=true requis après sandbox vert"
        if not restart_command:
            return "REFUSÉ modify_self: ORION_SELF_RESTART_CMD non configurée"
        restart_argv = shlex.split(restart_command, posix=True)
        restart_result = await _run(restart_argv, ROOT_DIR, timeout=120)
        payload["ok"] = restart_result["rc"] == 0
        payload["restart"] = restart_result
        return _json_dump(payload)
    except Exception as e:
        return f"ERREUR modify_self: {type(e).__name__}: {e}"
    finally:
        if not keep_sandbox:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(shutil.rmtree, sandbox_dir, ignore_errors=True)


async def _tool_create_tool(params: Dict) -> str:
    name = str(params.get("name", "")).strip()
    description = str(params.get("description", "")).strip()
    schema = params.get("schema")
    code = str(params.get("code", ""))
    safe = bool(params.get("safe", False))
    test_params = params.get("test_params")

    if not _CUSTOM_TOOL_NAME_RE.fullmatch(name):
        return "ERREUR create_tool: name invalide (a-z0-9_ uniquement, max 64)"
    if not description:
        return "ERREUR create_tool: description requise"
    if not code.strip():
        return "ERREUR create_tool: code requis"
    if not _HANDLER_DECL_RE.search(code):
        return "ERREUR create_tool: le code doit définir `async def handler(params)`"
    if _CUSTOM_CODE_BLOCK_RE.search(code):
        return "REFUSÉ create_tool: code interdit (os.system/shell=True/__import__ dynamique)"

    schema_n = _normalize_tool_schema(schema)
    allow_override = os.environ.get("ORION_ALLOW_TOOL_OVERRIDE", "").strip().lower() in {"1", "true", "yes", "on"}
    reg = getattr_registry()
    if reg.get(name) is not None and not allow_override:
        return f"ERREUR create_tool: outil déjà existant ({name})"

    CUSTOM_TOOLS_DIR.mkdir(parents=True, exist_ok=True)
    path = (CUSTOM_TOOLS_DIR / f"{name}.py").resolve()
    try:
        path.relative_to(CUSTOM_TOOLS_DIR.resolve())
    except Exception:
        return "ERREUR create_tool: chemin custom invalide"

    module_code = _build_custom_tool_module(
        name=name,
        description=description,
        schema=schema_n,
        safe=safe,
        code=code,
    )
    async with _CUSTOM_TOOL_LOCK:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(module_code, encoding="utf-8")
        tmp.replace(path)
        ok, info = _register_custom_tool_file(path, reg, allow_override)
        if not ok:
            return f"ERREUR create_tool: {info}"

    log_payload = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "name": name,
        "description": description[:240],
        "safe": safe,
        "path": str(path),
    }
    with contextlib.suppress(Exception):
        await _append_jsonl(TOOLS_CREATED_FILE, log_payload, _EMAIL_LOG_LOCK)

    result: Dict[str, Any] = {
        "ok": True,
        "name": name,
        "safe": safe,
        "source": "custom",
        "path": str(path),
    }

    if isinstance(test_params, dict):
        test_call = await reg.call(name, dict(test_params))
        result["test"] = {
            "ok": bool(test_call.get("ok")),
            "output": str(test_call.get("output", ""))[:1000],
            "error": str(test_call.get("error", ""))[:500],
        }
    return _json_dump(result)


async def _tool_vpn(action: str = "status", server: str = "") -> str:
    """
    Contrôle ProtonVPN via NetworkManager.
    action=status|connect|disconnect|list
    server=FR (code pays, défaut: fastest)
    """
    sudo_pass = os.environ.get("SUDO_PASS", "")

    if action == "status":
        proc = await asyncio.create_subprocess_exec(
            "nmcli", "connection", "show", "--active",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await proc.communicate()
        lines = out.decode().splitlines()
        vpn_lines = [l for l in lines if "vpn" in l.lower() or "tun" in l.lower() or "proton" in l.lower()]
        if vpn_lines:
            return f"VPN actif:\n" + "\n".join(vpn_lines)
        # Vérifier l'IP publique
        try:
            async with httpx.AsyncClient(timeout=5) as c:
                r = await c.get("https://api.ipify.org?format=json")
                ip = r.json().get("ip", "?")
            return f"VPN inactif — IP publique: {ip}"
        except Exception:
            return "VPN inactif"

    elif action == "connect":
        # Chercher la connexion ProtonVPN dans NetworkManager
        proc = await asyncio.create_subprocess_exec(
            "nmcli", "connection", "show",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await proc.communicate()
        proton_conns = [l.split()[0] for l in out.decode().splitlines()
                        if "proton" in l.lower() or "pvpn" in l.lower()]
        if proton_conns:
            target = proton_conns[0]
            proc2 = await asyncio.create_subprocess_exec(
                "nmcli", "connection", "up", target,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            out2, err2 = await asyncio.wait_for(proc2.communicate(), timeout=30)
            result = out2.decode() or err2.decode()
            return f"Connexion '{target}': {result.strip()}"
        # Lancer l'app GUI si pas de config NM
        await asyncio.create_subprocess_exec(
            "protonvpn-app",
            env={**os.environ, "DISPLAY": ":0"},
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        return "App ProtonVPN lancée — connecte-toi via l'interface"

    elif action == "disconnect":
        proc = await asyncio.create_subprocess_exec(
            "nmcli", "connection", "show", "--active",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await proc.communicate()
        vpn_conns = [l.split()[0] for l in out.decode().splitlines()
                     if "vpn" in l.lower() or "proton" in l.lower()]
        if not vpn_conns:
            return "Aucun VPN actif à déconnecter"
        for conn in vpn_conns:
            proc2 = await asyncio.create_subprocess_exec(
                "nmcli", "connection", "down", conn,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            await proc2.wait()
        return f"VPN déconnecté: {', '.join(vpn_conns)}"

    elif action == "list":
        proc = await asyncio.create_subprocess_exec(
            "nmcli", "connection", "show",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await proc.communicate()
        vpn_conns = [l for l in out.decode().splitlines() if "vpn" in l.lower() or "proton" in l.lower()]
        return "Connexions VPN configurées:\n" + ("\n".join(vpn_conns) or "aucune")

    return f"Action inconnue: {action}"


async def _tool_threat_intel(query: str, type: str = "auto") -> str:
    """
    Threat intelligence : CVE, HIBP, Feodo C2, VirusTotal, AbuseIPDB.
    Sources gratuites sans clé + optionnelles avec clé.
    """
    import hashlib as _hl, ipaddress as _ip

    q = query.strip()
    results: list[str] = []

    # ── Détection automatique du type ─────────────────────────────────────
    if type == "auto":
        if re.match(r'^CVE-\d{4}-\d+$', q, re.I):
            type = "cve"
        elif re.match(r'^\d{1,3}(\.\d{1,3}){3}$', q):
            type = "ip"
        elif re.match(r'^[a-fA-F0-9]{32,64}$', q):
            type = "hash"
        elif "@" in q:
            type = "email"
        elif re.match(r'^[a-z0-9\-\.]+\.[a-z]{2,}$', q, re.I):
            type = "domain"
        else:
            type = "keyword"

    async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:

        # ── 1. CVE via NVD NIST ───────────────────────────────────────────
        if type in ("cve", "keyword"):
            try:
                if type == "cve":
                    url = f"https://services.nvd.nist.gov/rest/json/cves/2.0?cveId={q.upper()}"
                else:
                    url = f"https://services.nvd.nist.gov/rest/json/cves/2.0?keywordSearch={quote_plus(q)}&resultsPerPage=5"
                r = await client.get(url, headers={"Accept": "application/json"})
                if r.status_code == 200:
                    data = r.json()
                    vulns = data.get("vulnerabilities", [])
                    if vulns:
                        for v in vulns[:5]:
                            cve = v.get("cve", {})
                            cve_id = cve.get("id", "?")
                            desc = next(
                                (d["value"] for d in cve.get("descriptions", []) if d.get("lang") == "en"),
                                "No description"
                            )[:300]
                            metrics = cve.get("metrics", {})
                            score = "?"
                            severity = "?"
                            for key in ("cvssMetricV31", "cvssMetricV30", "cvssMetricV2"):
                                if key in metrics and metrics[key]:
                                    m = metrics[key][0].get("cvssData", {})
                                    score = m.get("baseScore", "?")
                                    severity = m.get("baseSeverity", m.get("accessVector", "?"))
                                    break
                            results.append(f"[CVE] {cve_id} — Score: {score} ({severity})\n{desc}")
                    elif type == "cve":
                        results.append(f"[CVE] {q} : non trouvé dans NVD")
            except Exception as e:
                results.append(f"[CVE] erreur NVD: {e}")

        # ── 2. IP : Feodo C2 blocklist ────────────────────────────────────
        if type == "ip":
            try:
                r = await client.get("https://feodotracker.abuse.ch/downloads/ipblocklist.txt")
                if r.status_code == 200:
                    blocklist = [l.strip() for l in r.text.splitlines() if l.strip() and not l.startswith("#")]
                    if q in blocklist:
                        results.append(f"[FEODO] ⚠ {q} est un C2 botnet connu (Feodo Tracker)")
                    else:
                        results.append(f"[FEODO] {q} : absent du blocklist C2 Feodo")
            except Exception as e:
                results.append(f"[FEODO] erreur: {e}")

            # AbuseIPDB si clé configurée
            abuseipdb_key = os.environ.get("ABUSEIPDB_API_KEY", "")
            if abuseipdb_key:
                try:
                    r = await client.get(
                        "https://api.abuseipdb.com/api/v2/check",
                        params={"ipAddress": q, "maxAgeInDays": 90},
                        headers={"Key": abuseipdb_key, "Accept": "application/json"},
                    )
                    if r.status_code == 200:
                        d = r.json().get("data", {})
                        score = d.get("abuseConfidenceScore", 0)
                        country = d.get("countryCode", "?")
                        isp = d.get("isp", "?")
                        reports = d.get("totalReports", 0)
                        results.append(f"[AbuseIPDB] {q} — Score: {score}% | Pays: {country} | ISP: {isp} | Rapports: {reports}")
                except Exception as e:
                    results.append(f"[AbuseIPDB] erreur: {e}")

        # ── 3. Hash SHA256 : VirusTotal (si clé dispo) ────────────────────
        if type == "hash":
            vt_key = os.environ.get("VIRUSTOTAL_API_KEY", "")
            if vt_key:
                try:
                    r = await client.get(
                        f"https://www.virustotal.com/api/v3/files/{q}",
                        headers={"x-apikey": vt_key},
                    )
                    if r.status_code == 200:
                        attrs = r.json().get("data", {}).get("attributes", {})
                        stats = attrs.get("last_analysis_stats", {})
                        name = attrs.get("meaningful_name", q[:16])
                        malicious = stats.get("malicious", 0)
                        total = sum(stats.values()) or 1
                        results.append(f"[VirusTotal] {name} — {malicious}/{total} détections")
                    elif r.status_code == 404:
                        results.append(f"[VirusTotal] {q[:16]}... : hash inconnu")
                except Exception as e:
                    results.append(f"[VirusTotal] erreur: {e}")
            else:
                results.append(f"[hash] Configurer VIRUSTOTAL_API_KEY pour analyse complète. Hash: {q[:16]}...")

        # ── 4. Email / breach : HIBP ──────────────────────────────────────
        if type in ("email", "breach"):
            hibp_key = os.environ.get("HIBP_API_KEY", "")
            if hibp_key and "@" in q:
                try:
                    r = await client.get(
                        f"https://haveibeenpwned.com/api/v3/breachedaccount/{q}?truncateResponse=false",
                        headers={"hibp-api-key": hibp_key, "User-Agent": "Orion-ThreatIntel/1.0"},
                    )
                    if r.status_code == 200:
                        breaches = r.json()
                        names = [b.get("Name", "?") for b in breaches]
                        results.append(f"[HIBP] ⚠ {q} trouvé dans {len(breaches)} breaches : {', '.join(names[:10])}")
                    elif r.status_code == 404:
                        results.append(f"[HIBP] {q} : aucun breach connu")
                    elif r.status_code == 401:
                        results.append(f"[HIBP] Clé HIBP_API_KEY invalide")
                except Exception as e:
                    results.append(f"[HIBP] erreur: {e}")
            elif not hibp_key:
                # Fallback : chercher dans la liste publique des breaches par nom de service
                try:
                    r = await client.get(
                        "https://haveibeenpwned.com/api/v3/breaches",
                        headers={"User-Agent": "Orion-ThreatIntel/1.0"},
                    )
                    if r.status_code == 200:
                        breaches = r.json()
                        matching = [b for b in breaches if q.lower() in b.get("Name","").lower() or q.lower() in b.get("Domain","").lower()]
                        if matching:
                            out = []
                            for b in matching[:5]:
                                out.append(f"  - {b['Name']} ({b.get('BreachDate','?')}) : {b.get('PwnCount',0):,} comptes")
                            results.append(f"[HIBP] Breaches correspondant à '{q}' :\n" + "\n".join(out))
                        else:
                            results.append(f"[HIBP] Aucun breach public connu pour '{q}'")
                except Exception as e:
                    results.append(f"[HIBP] erreur: {e}")

        # ── 5. Domaine : URLhaus + VirusTotal ─────────────────────────────
        if type == "domain":
            vt_key = os.environ.get("VIRUSTOTAL_API_KEY", "")
            if vt_key:
                try:
                    r = await client.get(
                        f"https://www.virustotal.com/api/v3/domains/{q}",
                        headers={"x-apikey": vt_key},
                    )
                    if r.status_code == 200:
                        attrs = r.json().get("data", {}).get("attributes", {})
                        stats = attrs.get("last_analysis_stats", {})
                        malicious = stats.get("malicious", 0)
                        total = sum(stats.values()) or 1
                        cats = list(attrs.get("categories", {}).values())[:3]
                        results.append(f"[VirusTotal] {q} — {malicious}/{total} détections | catégories: {', '.join(cats) or 'inconnues'}")
                except Exception as e:
                    results.append(f"[VirusTotal domain] erreur: {e}")
            else:
                results.append(f"[domain] Configurer VIRUSTOTAL_API_KEY pour réputation domaine")

        # ── 6. Keyword : résumé des bases disponibles ─────────────────────
        if type == "keyword" and not any("[CVE]" in r for r in results):
            results.append(f"Recherche '{q}' — aucune correspondance CVE trouvée dans NVD")

    if not results:
        return f"Aucun résultat pour '{q}' (type: {type})"
    return "\n\n".join(results)


def _load_custom_tools(registry: ToolRegistry):
    CUSTOM_TOOLS_DIR.mkdir(parents=True, exist_ok=True)
    allow_override = os.environ.get("ORION_ALLOW_TOOL_OVERRIDE", "").strip().lower() in {"1", "true", "yes", "on"}
    for path in sorted(CUSTOM_TOOLS_DIR.glob("*.py")):
        with contextlib.suppress(Exception):
            _register_custom_tool_file(path, registry, allow_override)


# ── Registre global ───────────────────────────────────────────────────────────

_registry: Optional[ToolRegistry] = None


# ── screenshot ────────────────────────────────────────────────────────────────

async def _tool_screenshot(params: Dict) -> str:
    action = str(params.get("action", "capture")).strip().lower() or "capture"
    if action not in {"capture", "ocr"}:
        return "ERREUR screenshot: action invalide (capture|ocr)"
    save_path = str(params.get("save_path", "")).strip()
    p, perr = _safe_screenshot_path(save_path)
    if p is None:
        return f"ERREUR screenshot: {perr}"
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        import mss, mss.tools
        with mss.mss() as sct:
            monitor = sct.monitors[0]
            sct_img = sct.grab(monitor)
            mss.tools.to_png(sct_img.rgb, sct_img.size, output=str(p))
    except Exception as e:
        return f"screenshot error: {e}"
    if action == "ocr":
        try:
            from PIL import Image
            import pytesseract  # type: ignore[reportMissingImports]
            text = pytesseract.image_to_string(Image.open(str(p)))
            return f"OCR result:\n{text[:3000]}"
        except ImportError:
            return f"Screenshot saved: {p} (pytesseract not installed for OCR)"
        except Exception as e:
            return f"Screenshot saved: {p} (OCR indisponible: {type(e).__name__}: {e})"
    return f"Screenshot saved: {p} ({p.stat().st_size} bytes)"


# ── desktop_action ────────────────────────────────────────────────────────────

async def _tool_desktop_action(params: Dict) -> str:
    """Contrôle du bureau via pyautogui : click, type, scroll, hotkey."""
    action = str(params.get("action", "")).strip().lower()
    if action not in {"click", "double_click", "right_click", "type", "hotkey", "scroll", "move", "press"}:
        return "ERREUR desktop_action: action invalide (click|double_click|right_click|type|hotkey|scroll|move|press)"
    try:
        import pyautogui as pg
        pg.FAILSAFE = True
        pg.PAUSE = 0.05
    except ImportError:
        return "ERREUR desktop_action: pyautogui non installé"

    try:
        if action in {"click", "double_click", "right_click", "move"}:
            x = int(params.get("x", 0))
            y = int(params.get("y", 0))
            if action == "click":
                pg.click(x, y)
                return f"OK click ({x},{y})"
            elif action == "double_click":
                pg.doubleClick(x, y)
                return f"OK double_click ({x},{y})"
            elif action == "right_click":
                pg.rightClick(x, y)
                return f"OK right_click ({x},{y})"
            else:
                pg.moveTo(x, y)
                return f"OK move ({x},{y})"

        elif action == "type":
            text = str(params.get("text", ""))
            delay = float(params.get("interval", 0.03))
            pg.typewrite(text, interval=delay)
            return f"OK type ({len(text)} chars)"

        elif action == "press":
            key = str(params.get("key", ""))
            if not key:
                return "ERREUR desktop_action: key requis pour press"
            pg.press(key)
            return f"OK press {key}"

        elif action == "hotkey":
            keys_raw = str(params.get("keys", ""))
            keys = [k.strip() for k in re.split(r"[,+]", keys_raw) if k.strip()]
            if not keys:
                return "ERREUR desktop_action: keys requis pour hotkey (ex: ctrl,c)"
            pg.hotkey(*keys)
            return f"OK hotkey {'+'.join(keys)}"

        elif action == "scroll":
            x = int(params.get("x", 0))
            y = int(params.get("y", 0))
            dy = int(params.get("dy", -3))
            pg.scroll(dy, x=x, y=y)
            return f"OK scroll dy={dy} at ({x},{y})"

    except Exception as e:
        return f"ERREUR desktop_action {action}: {type(e).__name__}: {e}"


# ── analyze_image ──────────────────────────────────────────────────────────────

def _prepare_image_for_vision(img_path: Path, max_width: int = 800) -> tuple[bytes, dict]:
    """Prépare une image pour envoi à llava :
    - Resize à max_width (défaut 800px) en gardant l'aspect ratio
    - Crop automatique sur la zone de contenu non-vide (élimine whitespace)
    - Compression JPEG 65% (vs PNG original = 4-8x plus petit)

    Retourne (jpeg_bytes, meta_dict) avec meta = {original_size, final_size, crop_box, reduction_pct}
    """
    import io
    try:
        from PIL import Image as _PILImage, ImageFilter as _PILFilter
        import numpy as _np
    except ImportError:
        # Pillow absent — retourner les bytes bruts sans traitement
        return img_path.read_bytes(), {"processed": False}

    img = _PILImage.open(img_path).convert("RGB")
    orig_w, orig_h = img.size
    orig_bytes = orig_w * orig_h * 3

    # ── 1. Détection de la zone de contenu (bounding box non-vide) ──────────────
    # Convertir en niveaux de gris et trouver les pixels non-blancs (< 250)
    gray = img.convert("L")
    arr = _np.array(gray)
    # Masque : pixels significativement différents du blanc (>245 = quasi-blanc)
    non_white = arr < 245
    rows = _np.any(non_white, axis=1)
    cols = _np.any(non_white, axis=0)
    if rows.any() and cols.any():
        r_min, r_max = _np.where(rows)[0][[0, -1]]
        c_min, c_max = _np.where(cols)[0][[0, -1]]
        # Padding 10px autour du contenu (pour ne pas couper bords)
        pad = 10
        crop_box = (
            max(0, int(c_min) - pad),
            max(0, int(r_min) - pad),
            min(orig_w, int(c_max) + pad),
            min(orig_h, int(r_max) + pad),
        )
        crop_w = crop_box[2] - crop_box[0]
        crop_h = crop_box[3] - crop_box[1]
        # Ne cropper que si ça élimine > 15% de surface (sinon inutile)
        if (crop_w * crop_h) < (orig_w * orig_h * 0.85):
            img = img.crop(crop_box)
        else:
            crop_box = (0, 0, orig_w, orig_h)
    else:
        crop_box = (0, 0, orig_w, orig_h)

    cur_w, cur_h = img.size

    # ── 2. Resize si trop large ───────────────────────────────────────────────
    if cur_w > max_width:
        ratio = max_width / cur_w
        img = img.resize((max_width, int(cur_h * ratio)), _PILImage.LANCZOS)

    # ── 3. Compression JPEG ──────────────────────────────────────────────────
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=65, optimize=True)
    jpeg_bytes = buf.getattrvalue()

    final_w, final_h = img.size
    reduction = round(100 * (1 - len(jpeg_bytes) / orig_bytes), 1)

    meta = {
        "processed": True,
        "original_size": f"{orig_w}x{orig_h}",
        "final_size": f"{final_w}x{final_h}",
        "original_kb": orig_w * orig_h * 3 // 1024,
        "final_kb": len(jpeg_bytes) // 1024,
        "reduction_pct": reduction,
    }
    return jpeg_bytes, meta


async def _tool_analyze_image(params: Dict) -> str:
    """Envoie une image à llava (vision LLM) pour analyse.

    Pré-traitement automatique :
    - Resize max 800px large (évite d'envoyer 1280px inutiles à llava)
    - Crop sur la zone de contenu non-vide (élimine le whitespace périphérique)
    - Compression JPEG 65% (4-8x moins de tokens image à traiter)

    Résultat : analyse ~4x plus rapide, focus sur ce qui compte.
    """
    import base64

    path_raw = str(params.get("path", params.get("image_path", ""))).strip()
    question = str(params.get("question",
        "Identifie UNIQUEMENT le contenu principal de cette image : titres, textes importants, "
        "boutons cliquables, liens. IGNORE les barres de navigation, publicités, pieds de page, "
        "zones vides. Sois concis — liste les éléments clés en bullet points."
    )).strip()

    if not path_raw:
        return "ERREUR analyze_image: path requis"

    p = Path(path_raw)
    if not p.exists():
        candidate = SCREENSHOTS_DIR / p.name
        if candidate.exists():
            p = candidate
        else:
            return f"ERREUR analyze_image: fichier introuvable {path_raw}"

    # Préparer l'image (resize + crop + JPEG)
    try:
        img_bytes, meta = _prepare_image_for_vision(p)
        img_b64 = base64.b64encode(img_bytes).decode()
        meta_str = ""
        if meta.get("processed"):
            meta_str = (f" [optimisé: {meta['original_size']}→{meta['final_size']}, "
                       f"{meta['original_kb']}KB→{meta['final_kb']}KB, -{meta['reduction_pct']}%]")
    except Exception as e:
        return f"ERREUR analyze_image lecture: {e}"

    # Appel Ollama vision — mode streaming pour éviter ReadTimeout sur CPU lent
    # Chaque token streamed reset le read timeout (60s/chunk), pas de timeout global fixe
    try:
        _vision_timeout = httpx.Timeout(connect=10.0, read=180.0, write=10.0, pool=5.0)
        _vision_models = ["llava:7b", "llava:13b", "llava"]
        response_text = ""
        _last_exc: Optional[Exception] = None
        for _vmodel in _vision_models:
            try:
                async with httpx.AsyncClient(timeout=_vision_timeout) as client:
                    payload = {
                        "model": _vmodel,
                        "prompt": question,
                        "images": [img_b64],
                        "stream": True,
                    }
                    async with client.stream(
                        "POST", "http://127.0.0.1:11434/api/generate", json=payload
                    ) as r:
                        if r.status_code == 404:
                            _last_exc = RuntimeError(f"modèle {_vmodel} introuvable")
                            continue
                        r.raise_for_status()
                        async for line in r.aiter_lines():
                            if not line:
                                continue
                            try:
                                chunk = json.loads(line)
                                response_text += chunk.get("response", "")
                                if chunk.get("done"):
                                    break
                            except Exception:
                                continue
                break  # succès — on sort de la boucle modèles
            except httpx.HTTPStatusError as _e:
                _last_exc = _e
                continue
        if not response_text and _last_exc:
            raise _last_exc
        if not response_text:
            return "ERREUR analyze_image: réponse vide du modèle vision"

        # Détection qualité : réponse trop courte ou trop générique = signal faible
        _quality_warn = ""
        _low_quality = (
            len(response_text) < 80
            or any(phrase in response_text for phrase in [
                "I cannot", "I can't", "unable to", "as an AI",
                "je ne peux pas", "impossible de lire", "trop flou",
            ])
        )
        if _low_quality:
            _quality_warn = (
                "\n[QUALITÉ FAIBLE: réponse vision peu fiable — texte dense ou image peu lisible.]"
            )

        return f"ANALYSE IMAGE ({p.name}){meta_str}:\n{response_text[:2000]}{_quality_warn}"
    except Exception as e:
        return f"ERREUR analyze_image: {type(e).__name__}: {e}"


# ── ocr_image ──────────────────────────────────────────────────────────────────

async def _tool_ocr_image(params: Dict) -> str:
    """Extrait le texte d'une image via tesseract (OCR fiable, rapide, pas de GPU)."""
    path = str(params.get("path", "")).strip()
    lang = str(params.get("lang", "fra+eng")).strip()
    if not path:
        return "ERREUR ocr_image: paramètre 'path' requis"
    p = Path(path)
    if not p.exists():
        return f"ERREUR ocr_image: fichier introuvable: {path}"
    try:
        proc = await asyncio.create_subprocess_exec(
            "tesseract", str(p), "stdout", "-l", lang, "--psm", "3",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
        if proc.returncode != 0:
            err = stderr.decode(errors="replace").strip()[:300]
            return f"ERREUR tesseract ({proc.returncode}): {err}"
        text = stdout.decode(errors="replace").strip()
        if not text:
            return "OCR: aucun texte détecté dans l'image"
        return f"OCR ({p.name}, lang={lang}):\n{text[:4000]}"
    except asyncio.TimeoutError:
        return "ERREUR ocr_image: timeout tesseract (>30s)"
    except Exception as e:
        return f"ERREUR ocr_image: {type(e).__name__}: {e}"


# ── send_message ──────────────────────────────────────────────────────────────

async def _tool_send_message(params: Dict) -> str:
    platform = str(params.get("platform", "")).lower()
    message = str(params.get("message", ""))
    if not message:
        return "ERROR: message requis"
    if platform == "telegram":
        token = params.get("token") or os.environ.get("TELEGRAM_TOKEN", "")
        chat_id = params.get("chat_id") or os.environ.get("TELEGRAM_CHAT_ID", "")
        if not token or not chat_id:
            return "ERROR: TELEGRAM_TOKEN et TELEGRAM_CHAT_ID requis (dans .env ou params)"
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            async with httpx.AsyncClient(timeout=10, follow_redirects=True) as c:
                r = await c.post(url, data={"chat_id": chat_id, "text": message})
                r.raise_for_status()
                resp = r.json() if "json" in (r.headers.get("content-type", "").lower()) else {}
            return "Telegram: message envoyé OK" if resp.get("ok") else f"Telegram error: {resp}"
        except Exception as e:
            return f"Telegram error: {e}"
    elif platform == "discord":
        webhook = params.get("webhook_url") or os.environ.get("DISCORD_WEBHOOK", "")
        if not webhook:
            return "ERROR: DISCORD_WEBHOOK requis (dans .env ou params webhook_url)"
        blocked = _validate_browse_url(str(webhook))
        if blocked:
            return f"REFUSÉ send_message: {blocked}"
        try:
            async with httpx.AsyncClient(timeout=10, follow_redirects=True) as c:
                r = await c.post(str(webhook), json={"content": message})
                r.raise_for_status()
            return "Discord: message envoyé OK"
        except Exception as e:
            return f"Discord error: {e}"
    elif platform == "slack":
        webhook = params.get("webhook_url") or os.environ.get("SLACK_WEBHOOK", "")
        if not webhook:
            return "ERROR: SLACK_WEBHOOK requis"
        blocked = _validate_browse_url(str(webhook))
        if blocked:
            return f"REFUSÉ send_message: {blocked}"
        try:
            async with httpx.AsyncClient(timeout=10, follow_redirects=True) as c:
                r = await c.post(str(webhook), json={"text": message})
                r.raise_for_status()
            return "Slack: message envoyé OK"
        except Exception as e:
            return f"Slack error: {e}"
    return f"ERROR: platform '{platform}' non supportée (telegram|discord|slack)"


# ── download ─────────────────────────────────────────────────────────────────

async def _tool_download(params: Dict) -> str:
    url = str(params.get("url", ""))
    save_path = str(params.get("save_path", ""))
    timeout = int(params.get("timeout", 60))
    timeout = max(1, min(timeout, 300))
    if not url or not save_path:
        return "ERROR: url et save_path requis"
    blocked = _validate_browse_url(url)
    if blocked:
        return f"REFUSÉ download: {blocked}"
    p = Path(save_path).expanduser().resolve()
    if not _is_path_under_home(p):
        return "REFUSÉ: chemin hors $HOME"
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as c:
            r = await c.get(url, headers={"User-Agent": "Orion/4.0 (download)"})
            r.raise_for_status()
            content = bytes(r.content)
        await asyncio.to_thread(p.write_bytes, content)
        size = p.stat().st_size
        return f"Téléchargé: {p} ({size // 1024} KB)"
    except Exception as e:
        return f"download error: {e}"


# ── ask_user ─────────────────────────────────────────────────────────────────

_ASK_USER_QUEUE: asyncio.Queue = asyncio.Queue(maxsize=1)
_ASK_USER_QUESTION: Dict[str, Any] = {}

async def _tool_ask_user(params: Dict) -> str:
    question = str(params.get("question", ""))
    timeout_sec = int(params.get("timeout_sec", 120))
    if not question:
        return "ERROR: question requise"
    _ASK_USER_QUESTION["q"] = question
    _ASK_USER_QUESTION["ts"] = time.time()
    # Notifier l'utilisateur via notify-send
    try:
        await asyncio.create_subprocess_exec(
            "notify-send", "Orion demande", question,
            "-t", "30000", "-u", "critical",
        )
    except Exception:
        pass
    try:
        answer = await asyncio.wait_for(_ASK_USER_QUEUE.get(), timeout=timeout_sec)
        return f"Réponse utilisateur: {answer}"
    except asyncio.TimeoutError:
        return f"Timeout ({timeout_sec}s): pas de réponse. Question était: {question}"


# ── datetime_tools ────────────────────────────────────────────────────────────

async def _tool_datetime(params: Dict) -> str:
    action = str(params.get("action", "now"))
    tz_name = params.get("timezone", "")
    try:
        import zoneinfo
        tz = zoneinfo.ZoneInfo(tz_name) if tz_name else timezone.utc
    except Exception:
        tz = timezone.utc
    if action == "now":
        from datetime import datetime
        now = datetime.now(tz)
        return now.strftime("%Y-%m-%d %H:%M:%S %Z")
    elif action == "parse":
        text = str(params.get("text", ""))
        try:
            import dateparser
            dt = dateparser.parse(text, settings={"RETURN_AS_TIMEZONE_AWARE": True})
            return dt.isoformat() if dt else f"Impossible de parser: {text}"
        except ImportError:
            from datetime import datetime
            return f"dateparser non installé. Texte: {text}"
    elif action == "diff":
        from datetime import datetime
        try:
            import dateparser
        except ImportError:
            return "ERROR: dateparser non installé (pip install dateparser)"
        d1 = dateparser.parse(str(params.get("date1", "")))
        d2 = dateparser.parse(str(params.get("date2", "")))
        if not d1 or not d2:
            return "ERROR: date1 et date2 requis"
        delta = abs((d2 - d1).total_seconds())
        days, rem = divmod(int(delta), 86400)
        hours, rem = divmod(rem, 3600)
        mins = rem // 60
        return f"{days}j {hours}h {mins}m"
    elif action == "format":
        from datetime import datetime
        try:
            import dateparser
        except ImportError:
            return "ERROR: dateparser non installé (pip install dateparser)"
        text = str(params.get("text", ""))
        fmt = str(params.get("fmt", "%Y-%m-%d %H:%M"))
        dt = dateparser.parse(text) if text else datetime.now(tz)
        return dt.strftime(fmt) if dt else f"Impossible de parser: {text}"
    return f"action inconnue: {action} (now|parse|diff|format)"


# ── ssh ───────────────────────────────────────────────────────────────────────

async def _tool_ssh(params: Dict) -> str:
    host = str(params.get("host", ""))
    command = str(params.get("command", ""))
    user = str(params.get("user", "root"))
    port = int(params.get("port", 22))
    password = params.get("password")
    if password is not None:
        password = str(password)  # coerce int/float → string
    key_path = params.get("key_path")
    credential_name = params.get("credential_name")
    timeout = int(params.get("timeout", 30))
    if not host or not command:
        return "ERROR: host et command requis"
    if credential_name:
        creds = await _tool_api_credentials({"action": "getattr", "name": credential_name})
        try:
            c = json.loads(creds)
            password = c.get("password", password)
            user = c.get("user", user)
            key_path = c.get("key_path", key_path)
        except Exception:
            pass
    try:
        import paramiko
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        connect_kwargs: Dict[str, Any] = {"hostname": host, "username": user, "port": port, "timeout": timeout}
        if key_path:
            connect_kwargs["key_filename"] = key_path
        elif password:
            connect_kwargs["password"] = password
        client.connect(**connect_kwargs)
        _, stdout, stderr = client.exec_command(command, timeout=timeout)
        out = stdout.read().decode(errors="replace")[:3000]
        err = stderr.read().decode(errors="replace")[:500]
        client.close()
        result = out
        if err:
            result += f"\n[stderr] {err}"
        return result or "(no output)"
    except ImportError:
        return "ERROR: paramiko non installé (pip install paramiko)"
    except Exception as e:
        return f"SSH error: {e}"


# ── git ───────────────────────────────────────────────────────────────────────

async def _tool_git(params: Dict) -> str:
    action = str(params.get("action", "status"))
    repo_path = str(params.get("repo_path") or Path.home() / "Orion")
    message = str(params.get("message", ""))
    remote = str(params.get("remote", "origin"))
    branch = str(params.get("branch", ""))
    url = str(params.get("url", ""))
    repo_p = Path(repo_path).expanduser().resolve()
    if not _is_path_under_home(repo_p):
        return "REFUSÉ: repo_path hors $HOME"

    async def _git(*args: str) -> str:
        proc = await asyncio.create_subprocess_exec(
            "git", *args, cwd=str(repo_p),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(proc.communicate(), timeout=60)
        combined = (out.decode(errors="replace") + err.decode(errors="replace")).strip()
        return combined[:3000]

    if action == "status":
        return await _git("status", "--short")
    elif action == "log":
        return await _git("log", "--oneline", "-10")
    elif action == "diff":
        return await _git("diff", "--stat")
    elif action == "add":
        files = params.get("files", ".")
        if isinstance(files, list):
            entries = [str(f).strip() for f in files if str(f).strip()]
        elif isinstance(files, str):
            raw = files.strip()
            if not raw:
                entries = ["."]
            elif "," in raw:
                entries = [x.strip() for x in raw.split(",") if x.strip()]
            else:
                entries = [raw]
        else:
            entries = ["."]
        if not entries:
            entries = ["."]
        return await _git("add", *entries)
    elif action == "commit":
        if not message:
            return "ERROR: message requis pour commit"
        await _git("add", "-A")
        return await _git("commit", "-m", message)
    elif action == "push":
        args = ["push", remote]
        if branch:
            args.append(branch)
        return await _git(*args)
    elif action == "pull":
        return await _git("pull", remote)
    elif action == "clone":
        if not url:
            return "ERROR: url requis pour clone"
        proc = await asyncio.create_subprocess_exec(
            "git", "clone", url, str(repo_p),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(proc.communicate(), timeout=120)
        return (out.decode() + err.decode()).strip()[:2000]
    elif action == "branch":
        return await _git("branch", "-a")
    return f"action inconnue: {action}"


# ── compress ──────────────────────────────────────────────────────────────────

async def _tool_compress(params: Dict) -> str:
    action = str(params.get("action", ""))
    src = str(params.get("path", ""))
    dest = str(params.get("dest", ""))
    if not action or not src:
        return "ERROR: action et path requis"
    src_p = Path(src)
    if not _is_path_under_home(src_p):
        return "REFUSÉ: chemin hors $HOME"
    try:
        if action == "zip":
            import zipfile
            dest_p = Path(dest) if dest else src_p.with_suffix(".zip")
            if not _is_path_under_home(dest_p):
                return "REFUSÉ: destination hors $HOME"
            with zipfile.ZipFile(str(dest_p), "w", zipfile.ZIP_DEFLATED) as zf:
                if src_p.is_dir():
                    for f in src_p.rglob("*"):
                        if f.is_file():
                            zf.write(f, f.relative_to(src_p.parent))
                else:
                    zf.write(src_p, src_p.name)
            return f"Zippé: {dest_p} ({dest_p.stat().st_size // 1024} KB)"
        elif action == "unzip":
            import zipfile
            dest_p = Path(dest) if dest else src_p.parent / src_p.stem
            if not _is_path_under_home(dest_p):
                return "REFUSÉ: destination hors $HOME"
            dest_p.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(str(src_p)) as zf:
                for info in zf.infolist():
                    target = (dest_p / info.filename).resolve()
                    if not _is_path_inside(dest_p, target):
                        return "REFUSÉ unzip: archive contient un chemin hors destination"
                zf.extractall(str(dest_p))
            return f"Décompressé dans: {dest_p}"
        elif action == "tar":
            import tarfile
            dest_p = Path(dest) if dest else src_p.with_suffix(".tar.gz")
            if not _is_path_under_home(dest_p):
                return "REFUSÉ: destination hors $HOME"
            with tarfile.open(str(dest_p), "w:gz") as tf:
                tf.add(str(src_p), arcname=src_p.name)
            return f"Archivé: {dest_p} ({dest_p.stat().st_size // 1024} KB)"
        elif action == "untar":
            import tarfile
            dest_p = Path(dest) if dest else src_p.parent
            if not _is_path_under_home(dest_p):
                return "REFUSÉ: destination hors $HOME"
            with tarfile.open(str(src_p)) as tf:
                for member in tf.getattrmembers():
                    target = (dest_p / member.name).resolve()
                    if not _is_path_inside(dest_p, target):
                        return "REFUSÉ untar: archive contient un chemin hors destination"
                tf.extractall(str(dest_p))
            return f"Extrait dans: {dest_p}"
        return f"action inconnue: {action} (zip|unzip|tar|untar)"
    except Exception as e:
        return f"compress error: {e}"


# ── deep_search ───────────────────────────────────────────────────────────────

async def _tool_deep_search(params: Dict) -> str:
    query = str(params.get("query", ""))
    raw_max = params.get("max_pages")
    if raw_max is None:
        raw_max = params.get("max_sources", 3)
    try:
        max_pages = int(raw_max)
    except Exception:
        max_pages = 3
    max_pages = max(1, min(max_pages, 8))
    if not query:
        return "ERROR: query requis"
    # 1. web_search pour obtenir les URLs
    search_result = await _tool_web_search({"query": query})
    # Extraire les URLs des résultats
    urls = [
        u.rstrip(".,;:")
        for u in re.findall(r'https?://[^\s\)\]\"\']+', search_result)
    ]
    dedup_urls: list[str] = []
    for u in urls:
        if u not in dedup_urls:
            dedup_urls.append(u)
    urls = dedup_urls[:max_pages]
    if not urls:
        return f"Recherche: {search_result}"
    # 2. Visiter chaque URL et extraire le contenu
    contents = [f"=== Recherche: {query} ===\n{search_result[:500]}\n"]
    for url in urls:
        try:
            page = await asyncio.wait_for(_tool_browse_web({"url": url}), timeout=15)
            contents.append(f"\n--- {url} ---\n{page[:1500]}")
        except Exception:
            pass
    return "\n".join(contents)[:8000]


async def _tool_play_media(params: dict) -> str:
    import subprocess, urllib.parse
    query = params.get("query", "").strip()
    platform = params.get("platform", "youtube").lower()
    file_path = params.get("file", "").strip()

    if file_path:
        subprocess.Popen(["xdg-open", file_path])
        return f"Ouverture de {file_path}"

    if not query:
        return "Erreur: query ou file requis"

    if platform == "youtube":
        url = f"https://www.youtube.com/results?search_query={urllib.parse.quote(query)}"
        subprocess.Popen(["xdg-open", url])
        return f"Recherche YouTube ouverte: {query}"
    elif platform == "spotify":
        url = f"https://open.spotify.com/search/{urllib.parse.quote(query)}"
        subprocess.Popen(["xdg-open", url])
        return f"Recherche Spotify ouverte: {query}"
    else:
        try:
            subprocess.Popen(["mpv", "--ytdl-format=bestaudio", f"ytdl://ytsearch:{query}"])
            return f"mpv lancé: {query}"
        except FileNotFoundError:
            url = f"https://www.youtube.com/results?search_query={urllib.parse.quote(query)}"
            subprocess.Popen(["xdg-open", url])
            return f"YouTube ouvert (mpv absent): {query}"


async def _tool_pcb_changelog(params: dict) -> str:
    import subprocess
    from pathlib import Path as _Path
    pcb_dir = "/home/alex/PCB_Haptique"
    n = int(params.get("n", 20))
    if not _Path(pcb_dir).is_dir():
        return "Répertoire ~/PCB_Haptique introuvable"
    # Vérifier si c'est un repo git avant d'appeler git log
    git_dir = _Path(pcb_dir) / ".git"
    if not git_dir.is_dir():
        # Lister les fichiers PCB récents à la place
        try:
            files = sorted(_Path(pcb_dir).rglob("*.kicad_pcb"), key=lambda f: f.stat().st_mtime, reverse=True)[:10]
            if not files:
                files_kicad = sorted(_Path(pcb_dir).iterdir(), key=lambda f: f.stat().st_mtime, reverse=True)[:10]
                file_list = "\n".join(f"• {f.name} ({int(f.stat().st_mtime)})" for f in files_kicad if f.is_file())
            else:
                file_list = "\n".join(f"• {f.name}" for f in files)
            return (
                "⚠ ~/PCB_Haptique n'est pas un dépôt git — pas de changelog disponible.\n"
                f"Fichiers PCB récents :\n{file_list}"
            )
        except Exception as e:
            return f"~/PCB_Haptique existe mais n'est pas un repo git: {e}"
    try:
        r = subprocess.run(
            ["git", "log", f"--max-count={n}", "--oneline", "--no-merges"],
            cwd=pcb_dir, capture_output=True, text=True, timeout=10
        )
        if r.returncode != 0:
            return f"Erreur git: {r.stderr}"
        lines = r.stdout.strip().split("\n")
        return "Changelog PCB Haptique:\n" + "\n".join(f"• {l}" for l in lines if l)
    except Exception as e:
        return f"Erreur git: {e}"


async def _tool_note(params: dict) -> str:
    action = str(params.get("action", "list")).strip().lower()
    orion_url = os.environ.get("ORION_BASE_URL", "http://localhost:8000")
    orion_key = os.environ.get("ORION_KEY", "").strip()
    headers = {"X-Orion-Key": orion_key} if orion_key else {}
    try:
        async with httpx.AsyncClient(timeout=10, base_url=orion_url) as c:
            if action == "create":
                content = str(params.get("content", "")).strip()
                if not content:
                    return "Erreur: content requis"
                tags_raw = str(params.get("tags", "")).strip()
                tags = [t.strip() for t in tags_raw.split(",") if t.strip()] if tags_raw else []
                r = await c.post("/notes", json={"content": content, "tags": tags}, headers=headers)
                r.raise_for_status()
                n = r.json()
                return f"Note créée: {n['id']}"
            elif action == "search":
                query = str(params.get("query", "")).strip()
                r = await c.get("/notes", params={"q": query, "limit": 10}, headers=headers)
                r.raise_for_status()
                data = r.json()
                if not data["items"]:
                    return "Aucune note trouvée"
                return "\n".join(f"[{n['id'][:8]}] {n['content'][:100]}" for n in data["items"])
            elif action == "list":
                tag = str(params.get("tag", "")).strip()
                r = await c.get("/notes", params={"tag": tag, "limit": 20}, headers=headers)
                r.raise_for_status()
                data = r.json()
                if not data["items"]:
                    return "Aucune note"
                return "\n".join(f"[{n['id'][:8]}] {n['content'][:80]} {n.get('tags', [])}" for n in data["items"])
            elif action == "delete":
                note_id = str(params.get("id", "")).strip()
                if not note_id:
                    return "Erreur: id requis"
                r = await c.delete(f"/notes/{note_id}", headers=headers)
                r.raise_for_status()
                return f"Note supprimée: {note_id}"
            else:
                return f"Action inconnue: {action}"
    except Exception as e:
        return f"Erreur note: {e}"


# ── workspace (mémoire de travail inter-steps) ──────────────────────────────

async def _tool_workspace_write(params: Dict) -> str:
    """Écrit une clé dans le workspace de la tâche courante."""
    key = str(params.get("key", "")).strip()
    if not key:
        return "ERREUR workspace_write: key requis"
    value = params.get("value", "")
    # Le workspace est injecté dans params par le loop
    ws = params.get("_workspace")
    if ws is None:
        return "ERREUR workspace_write: workspace non disponible"
    ws[key] = value
    return f"OK workspace[{key}] = {str(value)[:200]}"


async def _tool_workspace_read(params: Dict) -> str:
    """Lit une ou toutes les clés du workspace."""
    ws = params.get("_workspace")
    if ws is None:
        return "ERREUR workspace_read: workspace non disponible"
    key = str(params.get("key", "")).strip()
    if key:
        if key not in ws:
            return f"workspace[{key}] non trouvé. Clés disponibles: {', '.join(ws.keys()) or '(vide)'}"
        val = ws[key]
        return f"workspace[{key}] = {str(val)[:3000]}"
    # Pas de clé → dump tout
    if not ws:
        return "workspace vide"
    lines = [f"  {k}: {str(v)[:200]}" for k, v in ws.items()]
    return "workspace:\n" + "\n".join(lines)


def getattr_registry() -> ToolRegistry:
    global _registry
    if _registry is None:
        _registry = ToolRegistry()
        _registry.register(Tool(
            name="web_search",
            description="Recherche DuckDuckGo, retourne top 5 résultats. Paramètre: query (texte de recherche, e.g. 'Bitcoin price USD').",
            schema={"type": "object", "properties": {"query": {"type": "string", "description": "Search query text, e.g. 'Bitcoin price USD'"}}, "required": ["query"]},
            handler=_tool_web_search,
            safe=True,
        ))
        _registry.register(Tool(
            name="read_file",
            description="Lit un fichier dans $HOME",
            schema={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
            handler=_tool_read_file,
            safe=True,
        ))
        _registry.register(Tool(
            name="write_file",
            description="Écrit un fichier dans $HOME. Paramètres: path (chemin absolu du fichier), content (contenu à écrire).",
            schema={"type": "object", "properties": {
                "path": {"type": "string", "description": "Absolute file path, e.g. /home/alex/Orion/data/results/out.txt"},
                "content": {"type": "string", "description": "Text content to write into the file"},
            }, "required": ["path", "content"]},
            handler=_tool_write_file,
            safe=False,
        ))
        _registry.register(Tool(
            name="run_shell",
            description="Exécute une commande shell (whitelist, non-safe)",
            schema={"type": "object", "properties": {"cmd": {"type": "string"}}, "required": ["cmd"]},
            handler=_tool_run_shell,
            safe=False,
        ))
        _registry.register(Tool(
            name="ollama_list",
            description="Liste les modèles Ollama disponibles",
            schema={"type": "object", "properties": {}},
            handler=_tool_ollama_list,
            safe=True,
        ))
        _registry.register(Tool(
            name="memory_search",
            description="Recherche dans la mémoire sémantique Orion",
            schema={"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
            handler=_tool_memory_search,
            safe=True,
        ))
        _registry.register(Tool(
            name="document_search",
            description="Recherche dans le corpus documentaire indexé d'Orion",
            schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "path_prefix": {"type": "string"},
                },
                "required": ["query"],
            },
            handler=_tool_document_search,
            safe=True,
        ))
        _registry.register(Tool(
            name="browse_web",
            description="Lit une page web ou un subreddit Reddit (JSON API)",
            schema={"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]},
            handler=_tool_browse_web,
            safe=True,
        ))
        _registry.register(Tool(
            name="browse_tor",
            description=(
                "Accède à une URL via le réseau Tor (anonymat, contournement géoblocages). "
                "Supporte http, https et adresses .onion. "
                "Utiliser pour : trouver des adresses de sites, accès privé, ressources bloquées. "
                "NE PAS utiliser pour activités malveillantes ou téléchargement de logiciels dangereux."
            ),
            schema={"type": "object", "properties": {"url": {"type": "string", "description": "URL à récupérer via Tor"}}, "required": ["url"]},
            handler=_tool_browse_tor,
            safe=True,
        ))
        _registry.register(Tool(
            name="notify",
            description="Envoie une notification desktop via notify-send",
            schema={"type": "object", "properties": {
                "title": {"type": "string"},
                "body":  {"type": "string"},
                "urgency": {"type": "string"},
            }, "required": ["title"]},
            handler=_tool_notify,
            safe=True,
        ))
        _registry.register(Tool(
            name="http_request",
            description="Requête HTTP authentifiée avec cookies persistants par session_id",
            schema={"type": "object", "properties": {
                "method": {"type": "string"},
                "url": {"type": "string"},
                "headers": {"type": "object"},
                "form": {"type": "boolean"},
                "session_id": {"type": "string"},
                "timeout": {"type": "integer"},
            }, "required": ["method", "url"]},
            handler=_tool_http_request,
            safe=False,
        ))
        _registry.register(Tool(
            name="browser_action",
            description="Automatisation navigateur Playwright. Actions: navigate url=<url>, screenshot, get_page_text (extrait tout le texte de la page, rapide), get_text selector=<css>, click selector=<css>, fill selector=<css> value=<v>, scroll, wait, close.",
            schema={"type": "object", "properties": {
                "action": {"type": "string"},
                "url": {"type": "string"},
                "selector": {"type": "string"},
                "value": {"type": "string"},
                "session_id": {"type": "string"},
                "wait_ms": {"type": "integer"},
                "screenshot_path": {"type": "string"},
            }, "required": ["action"]},
            handler=_tool_browser_action,
            safe=False,
        ))
        _registry.register(Tool(
            name="crypto_trade",
            description="Interface Binance Spot (balance/price/buy/sell/order_status)",
            schema={"type": "object", "properties": {
                "action": {"type": "string"},
                "symbol": {"type": "string"},
                "quantity": {"type": "string"},
                "order_id": {"type": "string"},
                "quote_quantity": {"type": "string"},
            }, "required": ["action"]},
            handler=_tool_crypto_trade,
            safe=False,
        ))
        _registry.register(Tool(
            name="purchase_item",
            description="Recherche/achat Amazon FR (search/add_to_cart/checkout/get_order_id)",
            schema={"type": "object", "properties": {
                "action": {"type": "string"},
                "query": {"type": "string"},
                "product_url": {"type": "string"},
                "max_price_eur": {"type": "number"},
                "session_id": {"type": "string"},
                "confirm": {"type": "boolean"},
            }, "required": ["action"]},
            handler=_tool_purchase_item,
            safe=False,
        ))
        _registry.register(Tool(
            name="track_order",
            description="Suivi commande Amazon ou tracking transporteur",
            schema={"type": "object", "properties": {
                "order_id": {"type": "string"},
                "tracking_number": {"type": "string"},
                "carrier": {"type": "string"},
                "session_id": {"type": "string"},
            }},
            handler=_tool_track_order,
            safe=True,
        ))
        _registry.register(Tool(
            name="translate",
            description="Traduit un texte dans la langue cible (argos-translate local ou fallback Ollama)",
            schema={"type": "object", "properties": {
                "text": {"type": "string"},
                "target_language": {"type": "string"},
                "source_language": {"type": "string"},
            }, "required": ["text", "target_language"]},
            handler=_tool_translate,
            safe=True,
        ))
        _registry.register(Tool(
            name="model_manager",
            description="Gérer les modèles Ollama (list|running|info|pull|pull_confirmed|delete)",
            schema={"type": "object", "properties": {
                "action": {"type": "string"},
                "model_name": {"type": "string"},
            }, "required": ["action"]},
            handler=_tool_model_manager,
            safe=False,
        ))
        _registry.register(Tool(
            name="watch",
            description="Surveillance: action=add|list|remove sur file/url/process",
            schema={"type": "object", "properties": {
                "action": {"type": "string"},
                "target": {"type": "string"},
                "path": {"type": "string"},
                "url": {"type": "string"},
                "name": {"type": "string"},
                "watch_id": {"type": "string"},
                "id": {"type": "string"},
                "label": {"type": "string"},
                "check_every_minutes": {"type": "integer"},
                "on_change": {"type": "string"},
            }},
            handler=_tool_watch,
            safe=True,
        ))
        _registry.register(Tool(
            name="watch_check",
            description="Vérifier les surveillances actives et détecter les changements",
            schema={"type": "object", "properties": {}},
            handler=_tool_watch_check,
            safe=True,
        ))
        _registry.register(Tool(
            name="api_credentials",
            description="Gérer les credentials API chiffrés (list|check|save|delete)",
            schema={"type": "object", "properties": {
                "action": {"type": "string"},
                "service": {"type": "string"},
                "credentials": {"type": "object"},
            }, "required": ["action"]},
            handler=_tool_api_credentials,
            safe=False,
        ))
        _registry.register(Tool(
            name="ftp",
            description="Transfert FTP/SFTP (list|upload|download|delete|mkdir)",
            schema={"type": "object", "properties": {
                "host": {"type": "string"},
                "username": {"type": "string"},
                "password": {"type": "string"},
                "action": {"type": "string"},
                "local_path": {"type": "string"},
                "remote_path": {"type": "string"},
                "port": {"type": "integer"},
                "credential_name": {"type": "string"},
                "sftp": {"type": "boolean"},
            }, "required": ["host", "action"]},
            handler=_tool_ftp,
            safe=False,
        ))
        _registry.register(Tool(
            name="run_code",
            description="Exécute du code Python avec timeout, venv optionnel et pip inline",
            schema={"type": "object", "properties": {
                "code": {"type": "string"},
                "packages": {"type": "array"},
                "timeout": {"type": "integer"},
                "venv": {"type": "string"},
            }, "required": ["code"]},
            handler=_tool_run_code,
            safe=False,
        ))
        _registry.register(Tool(
            name="system_info",
            description="Retourne l'état système (CPU/RAM/disque/réseau + runtime Orion)",
            schema={"type": "object", "properties": {}},
            handler=_tool_system_info,
            safe=True,
        ))
        _registry.register(Tool(
            name="email",
            description="IMAP/SMTP: list|read|search|get_otp|send",
            schema={"type": "object", "properties": {
                "action": {"type": "string"},
                "folder": {"type": "string"},
                "filter_from": {"type": "string"},
                "filter_subject": {"type": "string"},
                "max": {"type": "integer"},
                "uid": {"type": "string"},
                "to": {"type": "string"},
                "subject": {"type": "string"},
                "body": {"type": "string"},
                "attachments": {"type": "array"},
                "confirm": {"type": "boolean"},
            }, "required": ["action"]},
            handler=_tool_email,
            safe=False,
        ))
        _registry.register(Tool(
            name="list_tools",
            description="Retourne la liste complète des outils disponibles (builtin + custom)",
            schema={"type": "object", "properties": {}},
            handler=_tool_list_tools,
            safe=True,
        ))
        _registry.register(Tool(
            name="modify_self",
            description="Valide le dépôt courant dans une copie sandboxée puis redémarre uniquement sur confirmation explicite",
            schema={"type": "object", "properties": {
                "action": {"type": "string", "description": "status | sandbox_test | apply_and_restart"},
                "confirm": {"type": "boolean"},
                "keep_sandbox": {"type": "boolean"},
            }, "required": ["action"]},
            handler=_tool_modify_self,
            safe=False,
        ))
        _registry.register(Tool(
            name="create_tool",
            description="Crée et enregistre dynamiquement un outil custom Python",
            schema={"type": "object", "properties": {
                "name": {"type": "string"},
                "description": {"type": "string"},
                "schema": {"type": "object"},
                "code": {"type": "string"},
                "safe": {"type": "boolean"},
                "test_params": {"type": "object"},
            }, "required": ["name", "description", "code"]},
            handler=_tool_create_tool,
            safe=False,
        ))
        _registry.register(Tool(
            name="vpn_setup",
            description="Gestion VPN Ubuntu (diagnose|install|connect|status) provider warp/openvpn",
            schema={"type": "object", "properties": {
                "action": {"type": "string"},
                "provider": {"type": "string"},
                "confirm": {"type": "boolean"},
                "config_path": {"type": "string"},
            }, "required": ["action"]},
            handler=_tool_vpn_setup,
            safe=False,
        ))
        _registry.register(Tool(
            name="screenshot",
            description="Prend un screenshot de l'écran. action=capture retourne le chemin du fichier PNG. action=ocr retourne le texte extrait.",
            schema={"type": "object", "properties": {
                "action": {"type": "string", "description": "capture | ocr"},
                "save_path": {"type": "string", "description": "Chemin absolu pour sauvegarder (optionnel)"},
            }},
            handler=_tool_screenshot,
            safe=True,
        ))
        _registry.register(Tool(
            name="send_message",
            description="Envoie un message via Telegram, Discord ou Slack. Paramètres: platform (telegram|discord|slack), message, token (optionnel si dans .env).",
            schema={"type": "object", "properties": {
                "platform": {"type": "string", "description": "telegram | discord | slack"},
                "message": {"type": "string", "description": "Message text to send"},
                "token": {"type": "string"},
                "chat_id": {"type": "string"},
                "webhook_url": {"type": "string"},
            }, "required": ["platform", "message"]},
            handler=_tool_send_message,
            safe=False,
        ))
        _registry.register(Tool(
            name="download",
            description="Télécharge un fichier depuis une URL et le sauvegarde localement. Paramètres: url, save_path (chemin absolu de destination).",
            schema={"type": "object", "properties": {
                "url": {"type": "string", "description": "URL to download"},
                "save_path": {"type": "string", "description": "Absolute local path to save the file"},
                "timeout": {"type": "integer"},
            }, "required": ["url", "save_path"]},
            handler=_tool_download,
            safe=False,
        ))
        _registry.register(Tool(
            name="ask_user",
            description="Pose une question à l'utilisateur et attend sa réponse. Utiliser pour confirmer les actions financières ou destructives.",
            schema={"type": "object", "properties": {
                "question": {"type": "string", "description": "Question to ask the user"},
                "timeout_sec": {"type": "integer", "description": "Max seconds to wait for answer (default 120)"},
            }, "required": ["question"]},
            handler=_tool_ask_user,
            safe=True,
        ))
        _registry.register(Tool(
            name="datetime_tools",
            description="Outils date/heure : now (heure actuelle), parse (analyser une date texte), diff (différence entre deux dates), format (formater une date).",
            schema={"type": "object", "properties": {
                "action": {"type": "string", "description": "now | parse | diff | format"},
                "text": {"type": "string", "description": "Date string to parse"},
                "date1": {"type": "string"},
                "date2": {"type": "string"},
                "fmt": {"type": "string", "description": "strftime format string"},
                "timezone": {"type": "string", "description": "Timezone name e.g. Europe/Paris"},
            }},
            handler=_tool_datetime,
            safe=True,
        ))
        _registry.register(Tool(
            name="ssh",
            description="Exécute une commande sur un serveur distant via SSH. Paramètres: host, command, user (défaut root), port (défaut 22), credential_name ou password.",
            schema={"type": "object", "properties": {
                "host": {"type": "string"},
                "command": {"type": "string"},
                "user": {"type": "string"},
                "port": {"type": "integer"},
                "password": {"type": "string"},
                "key_path": {"type": "string"},
                "credential_name": {"type": "string"},
                "timeout": {"type": "integer"},
            }, "required": ["host", "command"]},
            handler=_tool_ssh,
            safe=False,
        ))
        _registry.register(Tool(
            name="git",
            description="Opérations git sur un dépôt local : status|log|diff|commit|push|pull|clone|branch. Paramètres: action, repo_path, message, remote.",
            schema={"type": "object", "properties": {
                "action": {"type": "string", "description": "status | log | diff | commit | push | pull | clone | branch | add"},
                "repo_path": {"type": "string", "description": "Absolute path to git repo"},
                "message": {"type": "string", "description": "Commit message"},
                "remote": {"type": "string"},
                "branch": {"type": "string"},
                "url": {"type": "string", "description": "URL for git clone"},
            }, "required": ["action"]},
            handler=_tool_git,
            safe=False,
        ))
        _registry.register(Tool(
            name="compress",
            description="Compresse ou décompresse des fichiers/dossiers. action=zip|tar|unzip|untar. Paramètres: action, path (source), dest (destination).",
            schema={"type": "object", "properties": {
                "action": {"type": "string", "description": "zip | tar | unzip | untar"},
                "path": {"type": "string", "description": "Source file or directory"},
                "dest": {"type": "string", "description": "Destination path"},
            }, "required": ["action", "path"]},
            handler=_tool_compress,
            safe=False,
        ))
        _registry.register(Tool(
            name="deep_search",
            description="Recherche web approfondie : cherche, visite les top URLs et extrait le contenu. Retourne un résumé consolidé. Paramètres: query, max_pages (ou max_sources, défaut 3).",
            schema={"type": "object", "properties": {
                "query": {"type": "string", "description": "Research question or search query"},
                "max_pages": {"type": "integer", "description": "Max pages to visit (default 3, max 8)"},
                "max_sources": {"type": "integer", "description": "Alias de max_pages"},
            }, "required": ["query"]},
            handler=_tool_deep_search,
            safe=True,
        ))
        _registry.register(Tool(
            name="desktop_action",
            description=(
                "Contrôle du bureau via pyautogui. "
                "action=click x=N y=N — cliquer à la position. "
                "action=double_click x=N y=N — double-clic. "
                "action=right_click x=N y=N — clic droit. "
                "action=type text=<texte> — saisir du texte. "
                "action=press key=<touche> — appuyer sur une touche (enter, tab, escape…). "
                "action=hotkey keys=ctrl,c — raccourci clavier. "
                "action=scroll x=N y=N dy=N — scroll (dy négatif = vers le bas). "
                "Utiliser après analyze_image pour obtenir les coordonnées."
            ),
            schema={"type": "object", "properties": {
                "action": {"type": "string", "description": "click|double_click|right_click|type|press|hotkey|scroll|move"},
                "x": {"type": "integer", "description": "Coordonnée X (pixels)"},
                "y": {"type": "integer", "description": "Coordonnée Y (pixels)"},
                "text": {"type": "string", "description": "Texte à saisir (action=type)"},
                "key": {"type": "string", "description": "Touche à presser (action=press)"},
                "keys": {"type": "string", "description": "Touches pour raccourci ex: ctrl,c (action=hotkey)"},
                "dy": {"type": "integer", "description": "Défilement vertical (action=scroll, négatif=bas)"},
                "interval": {"type": "number", "description": "Délai entre touches en secondes (action=type, défaut 0.03)"},
            }, "required": ["action"]},
            handler=_tool_desktop_action,
            safe=False,
        ))
        _registry.register(Tool(
            name="analyze_image",
            description=(
                "Envoie une image à llava (modèle vision) pour analyse. "
                "Retourne une description détaillée incluant les éléments visibles et leurs positions approximatives. "
                "Utilisation typique : après screenshot, utiliser analyze_image pour identifier où cliquer. "
                "path=<chemin vers PNG> question=<question optionnelle>"
            ),
            schema={"type": "object", "properties": {
                "path": {"type": "string", "description": "Chemin absolu vers l'image PNG"},
                "question": {"type": "string", "description": "Question sur l'image (défaut: décrire les éléments et positions)"},
            }, "required": ["path"]},
            handler=_tool_analyze_image,
            safe=True,
        ))
        _registry.register(Tool(
            name="ocr_image",
            description=(
                "Extrait le texte d'une image ou screenshot via tesseract OCR. "
                "Rapide, fiable, pas de GPU. PRÉFÉRER à analyze_image pour lire du texte dense "
                "(titres, articles, formulaires, captures d'écran de texte). "
                "path=<chemin PNG> lang=fra+eng (défaut)"
            ),
            schema={"type": "object", "properties": {
                "path": {"type": "string", "description": "Chemin absolu vers l'image PNG"},
                "lang": {"type": "string", "description": "Langue(s) tesseract ex: fra+eng (défaut), eng, fra"},
            }, "required": ["path"]},
            handler=_tool_ocr_image,
            safe=True,
        ))
        _registry.register(Tool(
            name="play_media",
            description="Joue de la musique, une vidéo, une série ou ouvre du contenu multimédia. Exemples: play_media query='letterkenny saison 1' platform='youtube', play_media query='lofi hip hop' platform='youtube', play_media file='/home/alex/video.mp4'",
            schema={"type": "object", "properties": {
                "query": {"type": "string", "description": "Recherche ou titre"},
                "platform": {"type": "string", "description": "youtube, spotify, local"},
                "file": {"type": "string", "description": "Chemin fichier local"},
            }},
            handler=_tool_play_media,
            safe=True,
        ))
        _registry.register(Tool(
            name="pcb_changelog",
            description="Génère un changelog des modifications du PCB haptique depuis git",
            schema={"type": "object", "properties": {
                "n": {"type": "integer", "description": "Nombre de commits (défaut 20)"},
            }},
            handler=_tool_pcb_changelog,
            safe=True,
        ))
        _registry.register(Tool(
            name="note",
            description="Gère les notes personnelles. action=create content=... [tags=tag1,tag2] | action=search query=... | action=list [tag=...] | action=delete id=...",
            schema={"type": "object", "properties": {
                "action": {"type": "string", "description": "create | search | list | delete"},
                "content": {"type": "string", "description": "Contenu de la note (action=create)"},
                "tags": {"type": "string", "description": "Tags séparés par virgule (action=create)"},
                "query": {"type": "string", "description": "Texte de recherche (action=search)"},
                "tag": {"type": "string", "description": "Filtre par tag (action=list)"},
                "id": {"type": "string", "description": "ID de la note (action=delete)"},
            }, "required": ["action"]},
            handler=_tool_note,
            safe=True,
        ))
        _registry.register(Tool(
            name="vpn",
            description=(
                "Contrôle ProtonVPN. action=status (état actuel + IP) | connect (connecter) | "
                "disconnect (déconnecter) | list (lister les configs)"
            ),
            schema={"type": "object", "properties": {
                "action": {"type": "string", "description": "status|connect|disconnect|list"},
                "server": {"type": "string", "description": "Code pays (FR, CA, US...) ou vide pour fastest"},
            }, "required": ["action"]},
            handler=_tool_vpn,
            safe=True,
        ))
        _registry.register(Tool(
            name="threat_intel",
            description=(
                "Recherche de renseignements sur les menaces (threat intelligence). "
                "Interroge NVD CVE, HIBP breaches, Feodo C2 blocklist, VirusTotal/AbuseIPDB si clés configurées. "
                "query=<IP|domaine|hash SHA256|CVE-XXXX-XXXX|email|mot-clé> "
                "type=auto|ip|domain|hash|cve|email|breach (défaut: auto)"
            ),
            schema={"type": "object", "properties": {
                "query": {"type": "string", "description": "IP, domaine, hash SHA256, CVE ID, email, ou mot-clé"},
                "type": {"type": "string", "description": "auto|ip|domain|hash|cve|email|breach"},
            }, "required": ["query"]},
            handler=_tool_threat_intel,
            safe=True,
        ))
        _registry.register(Tool(
            name="workspace_write",
            description="Sauvegarde une valeur dans le workspace partagé entre steps. Utilise key/value pour stocker un résultat intermédiaire réutilisable plus tard.",
            schema={"type": "object", "properties": {
                "key": {"type": "string", "description": "Nom de la clé (ex: 'search_results', 'file_content')"},
                "value": {"type": "string", "description": "Valeur à stocker"},
            }, "required": ["key", "value"]},
            handler=_tool_workspace_write,
            safe=True,
        ))
        _registry.register(Tool(
            name="workspace_read",
            description="Lit une valeur du workspace partagé. Sans key, liste toutes les clés disponibles.",
            schema={"type": "object", "properties": {
                "key": {"type": "string", "description": "Clé à lire (optionnel, sans = liste tout)"},
            }, "required": []},
            handler=_tool_workspace_read,
            safe=True,
        ))
        _load_custom_tools(_registry)
        # ── Tools 3D/CAD (dégradation gracieuse si lib absente) ───────────────
        try:
            from agent.tools_3d import register_3d_tools
            register_3d_tools(_registry)
        except Exception:
            pass
        # ── Tools Hardware : PCB, coquille 3D, BOM, présentation, TTS ────────
        try:
            from agent.tools_hardware import register_hardware_tools
            register_hardware_tools(_registry)
        except Exception:
            pass
    return _registry

# Alias used by orion.py
get_registry = getattr_registry
