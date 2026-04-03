"""
agent/tools.py — Registre d'outils pour l'AgentLoop.

Action dans les steps :
  TOOL: tool_name param1=val1 param2=val2

Outils pré-enregistrés : web_search, read_file, write_file, run_shell,
                          ollama_list, memory_search
"""
from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

HOME_DIR = Path.home().resolve()
ORION_AGENT_ALLOW_UNSAFE_TOOLS = os.environ.get("ORION_AGENT_ALLOW_UNSAFE_TOOLS", "").strip().lower() in {"1", "true", "yes"}


@dataclass
class Tool:
    name:        str
    description: str
    schema:      Dict
    handler:     Callable   # async fn(params: dict) -> str
    safe:        bool = True


class ToolRegistry:
    def __init__(self):
        self._tools: Dict[str, Tool] = {}

    def register(self, tool: Tool):
        self._tools[tool.name] = tool

    def get(self, name: str) -> Optional[Tool]:
        return self._tools.get(name)

    def list_available(self) -> List[Dict]:
        return [
            {"name": t.name, "description": t.description, "safe": t.safe}
            for t in self._tools.values()
        ]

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
            return {"ok": False, "output": "", "error": str(e)}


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
    import httpx
    url = f"https://html.duckduckgo.com/html/?q={query}"
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=True) as c:
            r = await c.get(url, headers={"User-Agent": "Orion/3.0"})
            html = r.text
    except Exception as e:
        return f"ERREUR web_search: {e}"
    snippets = re.findall(r'class="result__snippet"[^>]*>(.*?)</a>', html, re.DOTALL)
    if not snippets:
        snippets = re.findall(r'<a[^>]+class="result__a"[^>]*>(.*?)</a>', html)
    clean = []
    for s in snippets[:5]:
        s = re.sub(r'<[^>]+>', '', s).strip()
        if s:
            clean.append(s)
    return "\n".join(clean) if clean else "Aucun résultat trouvé"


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
    try:
        p.relative_to(HOME_DIR)
    except ValueError:
        return "REFUSÉ: chemin hors $HOME"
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
    FORBIDDEN = re.compile(r"[;&|`]|(\$\()|[<>]|\r|\n")
    if FORBIDDEN.search(cmd):
        return f"BLOQUÉ (métacaractères): {cmd}"
    try:
        argv = _shlex.split(cmd, posix=True)
    except ValueError as e:
        return f"ERREUR CMD: {e}"
    WHITELIST = [
        ("ls",), ("cat",), ("echo",), ("pwd",), ("git",),
        ("python",), ("python3",), ("pip",), ("pip3",),
        ("grep",), ("find",), ("head",), ("tail",), ("wc",), ("pytest",),
    ]
    lower = tuple(a.lower() for a in argv)
    if not any(len(lower) >= len(w) and lower[:len(w)] == w for w in WHITELIST):
        return f"REFUSÉ (whitelist): {cmd}"
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(HOME_DIR / "Orion"),
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
        out = stdout.decode(errors="replace")[:3000]
        err = stderr.decode(errors="replace")[:500]
        return f"rc={proc.returncode}\n{out}" + (f"\nSTDERR: {err}" if err else "")
    except asyncio.TimeoutError:
        return "TIMEOUT (30s)"
    except Exception as e:
        return f"ERREUR: {e}"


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


# ── Registre global ───────────────────────────────────────────────────────────

_registry: Optional[ToolRegistry] = None


def get_registry() -> ToolRegistry:
    global _registry
    if _registry is None:
        _registry = ToolRegistry()
        _registry.register(Tool(
            name="web_search",
            description="Recherche DuckDuckGo, retourne top 5 résultats",
            schema={"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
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
            description="Écrit un fichier dans $HOME (non-safe)",
            schema={"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]},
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
    return _registry
