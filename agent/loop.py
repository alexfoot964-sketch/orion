"""
agent/loop.py — Boucle d'exécution agent : plan → exécute → vérifie → retry → done.

Améliorations v2 :
  - Timeout par step (ORION_AGENT_STEP_TIMEOUT)
  - error_history dans task.results pour retry intelligent
  - _PROGRESS_QUEUES : SSE par task_id
  - stop() attend la fin du step en cours (max 5s)
  - stdout[:500] stocké dans results pour traçabilité
  - Après WRITE : vérification fichier non vide
"""
from __future__ import annotations

import asyncio
import os
import re
import shlex
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from agent.task import AgentTask, TaskStore

# ── Parser d'actions ──────────────────────────────────────────────────────────

ACTION_RE = re.compile(
    r'^(CHAT|RUN|READ|WRITE|TOOL):\s*(.+)$',
    re.IGNORECASE | re.DOTALL,
)

AGENT_SHELL_WHITELIST = [
    "ls", "cat", "echo", "pwd", "git", "python", "python3",
    "pip", "pip3", "find", "grep", "head", "tail", "wc",
    "pytest", "python -m pytest",
]

AGENT_SHELL_BLACKLIST = re.compile(
    r'(rm\s+-[rf]|sudo|mkfs|dd\s+if=|chmod\s+[0-7]*7[0-7]*|>\s*/etc)',
    re.I,
)
AGENT_SHELL_FORBIDDEN_META_RE = re.compile(r"[;&|`]|(\$\()|[<>]|\r|\n")
AGENT_SHELL_WHITELIST_TOKENS = [tuple(w.split()) for w in AGENT_SHELL_WHITELIST]
HOME_DIR = Path.home().resolve()

ORION_AGENT_STEP_TIMEOUT = int(os.environ.get("ORION_AGENT_STEP_TIMEOUT", "60"))

# ── SSE progress queues ───────────────────────────────────────────────────────

_PROGRESS_QUEUES: Dict[str, asyncio.Queue] = {}


def get_progress_queue(task_id: str) -> asyncio.Queue:
    if task_id not in _PROGRESS_QUEUES:
        _PROGRESS_QUEUES[task_id] = asyncio.Queue(maxsize=200)
    return _PROGRESS_QUEUES[task_id]


def _emit(task_id: str, event: dict):
    """Publie un événement SSE dans la queue (non-bloquant)."""
    q = _PROGRESS_QUEUES.get(task_id)
    if q is not None:
        try:
            q.put_nowait({**event, "ts": datetime.now(timezone.utc).isoformat()})
        except asyncio.QueueFull:
            pass


# ── Boucle agent ──────────────────────────────────────────────────────────────

class AgentLoop:
    """Orchestre l'exécution d'une AgentTask avec retry intelligent et SSE."""

    PLAN_PROMPT = """Tu es un planificateur. Décompose cet objectif en étapes numérotées.
Chaque étape DOIT commencer par une action parmi : CHAT:, RUN:, READ:, WRITE:

Objectif : {goal}

Erreurs précédentes à éviter :
{error_history}

Réponds UNIQUEMENT avec les étapes numérotées, une par ligne, sans commentaire.
Exemple :
1. CHAT: Explique comment X fonctionne
2. RUN: python -m pytest tests/
3. READ: /home/alex/Orion/orion.py
"""

    VERIFY_PROMPT = """Étape : {step}
Résultat obtenu : {result}

Cette étape a-t-elle réussi ? Réponds par OUI ou NON suivi d'une explication courte."""

    def __init__(
        self,
        store: TaskStore,
        generate_fn: Callable,
        planner_model: str,
        executor_model: str,
        reviewer_model: str,
        workdir: Path,
        log_fn: Optional[Callable] = None,
        notify_fn: Optional[Callable] = None,
    ):
        self._store        = store
        self._generate     = generate_fn
        self._planner      = planner_model
        self._executor     = executor_model
        self._reviewer     = reviewer_model
        self._workdir      = workdir
        self._log          = log_fn or (lambda d: None)
        self._notify       = notify_fn  # async fn(title, body, level)
        self._active: Dict[str, asyncio.Task] = {}
        self._stop_events: Dict[str, asyncio.Event] = {}

    # ── API publique ──────────────────────────────────────────────────────────

    async def start(self, task: AgentTask) -> AgentTask:
        if task.id in self._active:
            return task
        task.status = "running"
        self._store.save(task)
        stop_ev = asyncio.Event()
        self._stop_events[task.id] = stop_ev
        get_progress_queue(task.id)  # crée la queue SSE
        aio_task = asyncio.create_task(self._run(task, stop_ev))
        self._active[task.id] = aio_task
        return task

    def stop(self, task_id: str) -> bool:
        """Arrête proprement : signal l'event, attend max 5s, puis cancel."""
        ev = self._stop_events.get(task_id)
        if ev:
            ev.set()
        aio_task = self._active.get(task_id)
        if aio_task and not aio_task.done():
            # Tentative propre : laisser 5s au step courant de se terminer
            async def _wait_and_cancel():
                try:
                    await asyncio.wait_for(asyncio.shield(aio_task), timeout=5.0)
                except Exception:
                    pass
                if not aio_task.done():
                    aio_task.cancel()
            asyncio.create_task(_wait_and_cancel())
            task = self._store.load(task_id)
            if task:
                task.status = "stopped"
                self._store.save(task)
            return True
        return bool(ev)

    def is_running(self, task_id: str) -> bool:
        t = self._active.get(task_id)
        return t is not None and not t.done()

    # ── Boucle interne ────────────────────────────────────────────────────────

    async def _run(self, task: AgentTask, stop_ev: asyncio.Event):
        try:
            _emit(task.id, {"type": "start", "goal": task.goal[:200]})

            if not task.steps:
                _emit(task.id, {"type": "planning"})
                error_history = _format_error_history(task)
                task.steps = await self._plan(task.goal, error_history)
                if not task.steps:
                    task.status = "failed"
                    task.error  = "Planification échouée — aucune étape générée"
                    _emit(task.id, {"type": "error", "message": task.error})
                    self._store.save(task)
                    return
                _emit(task.id, {"type": "planned", "steps": task.steps})
                self._store.save(task)

            while task.current_step < len(task.steps):
                if stop_ev.is_set():
                    task.status = "stopped"
                    _emit(task.id, {"type": "stopped"})
                    self._store.save(task)
                    return

                step = task.steps[task.current_step]
                step_n = task.current_step + 1
                _emit(task.id, {"type": "step", "step": step_n, "action": step[:200]})

                try:
                    result = await asyncio.wait_for(
                        self._execute_step(step),
                        timeout=ORION_AGENT_STEP_TIMEOUT,
                    )
                except asyncio.TimeoutError:
                    result = f"TIMEOUT ({ORION_AGENT_STEP_TIMEOUT}s)"
                    task.retries += 1
                    _add_error(task, step_n, step, "", result)
                    _emit(task.id, {"type": "timeout", "step": step_n})
                    if task.retries >= task.max_retries:
                        task.current_step += 1
                        task.retries = 0
                    self._store.save(task)
                    continue

                ok = await self._verify(step, result)
                output_snippet = result[:500]

                if ok:
                    task.results.append(f"[STEP {step_n} OK] {output_snippet}")
                    _emit(task.id, {"type": "step_ok", "step": step_n, "output": output_snippet})
                    task.current_step += 1
                    task.retries = 0
                else:
                    task.retries += 1
                    stderr = _extract_stderr(result)
                    _add_error(task, step_n, step, stderr, result)
                    task.results.append(f"[STEP {step_n} RETRY {task.retries}] {output_snippet}")
                    _emit(task.id, {"type": "step_retry", "step": step_n,
                                    "retry": task.retries, "output": output_snippet})
                    if task.retries >= task.max_retries:
                        task.results.append(f"[STEP {step_n} ABANDON] max retries atteint")
                        task.current_step += 1
                        task.retries = 0
                        # Re-plan avec historique d'erreurs si on n'est pas à la fin
                        if task.current_step < len(task.steps):
                            error_history = _format_error_history(task)
                            new_steps = await self._plan(task.goal, error_history)
                            if new_steps:
                                task.steps = new_steps
                                task.current_step = 0
                                _emit(task.id, {"type": "replanned", "steps": new_steps})

                self._store.save(task)

            task.status = "done"
            _emit(task.id, {"type": "done", "steps_total": len(task.steps)})
            self._log({"type": "agent_done", "task_id": task.id,
                       "goal": task.goal[:80], "steps": len(task.steps)})
            if self._notify:
                asyncio.create_task(self._notify(
                    f"Tâche terminée", task.goal[:80], "success"
                ))
            # Mise à jour des Goals liés
            try:
                import sys, importlib
                orion = sys.modules.get("orion") or importlib.import_module("orion")
                gs = getattr(orion, "goal_store", None)
                if gs is not None:
                    asyncio.create_task(gs.on_task_done(task.id))
            except Exception:
                pass

        except asyncio.CancelledError:
            task.status = "stopped"
            _emit(task.id, {"type": "stopped"})
        except Exception as e:
            task.status = "failed"
            task.error  = f"{type(e).__name__}: {e}"
            _emit(task.id, {"type": "error", "message": task.error})
            if self._notify:
                asyncio.create_task(self._notify(
                    f"Tâche échouée", f"{task.goal[:60]} — {task.error[:80]}", "error"
                ))
        finally:
            self._store.save(task)
            self._active.pop(task.id, None)
            self._stop_events.pop(task.id, None)
            _emit(task.id, {"type": "end"})

    # ── Planification ─────────────────────────────────────────────────────────

    async def _plan(self, goal: str, error_history: str = "") -> List[str]:
        prompt = self.PLAN_PROMPT.format(
            goal=goal,
            error_history=error_history or "Aucune",
        )
        try:
            raw = await asyncio.wait_for(
                self._generate(self._planner, prompt, timeout=60),
                timeout=70,
            )
        except Exception:
            return []
        steps = []
        for line in raw.strip().splitlines():
            line = re.sub(r'^\d+[\.\)]\s*', '', line.strip())
            if line and ACTION_RE.match(line):
                steps.append(line)
        return steps[:20]

    # ── Exécution ─────────────────────────────────────────────────────────────

    async def _execute_step(self, step: str) -> str:
        m = ACTION_RE.match(step.strip())
        if not m:
            return f"Étape non reconnue: {step}"
        action, arg = m.group(1).upper(), m.group(2).strip()

        if action == "CHAT":
            try:
                return await self._generate(self._executor, arg, timeout=90)
            except Exception as e:
                return f"ERREUR CHAT: {e}"
        elif action == "RUN":
            return await self._run_shell(arg)
        elif action == "READ":
            return self._read_file(arg)
        elif action == "WRITE":
            parts = arg.split("|", 1)
            if len(parts) != 2:
                return "ERREUR WRITE: format attendu 'chemin | contenu'"
            return self._write_file(parts[0].strip(), parts[1].strip())
        elif action == "TOOL":
            return await self._run_tool(arg)
        return f"Action inconnue: {action}"

    async def _run_shell(self, cmd: str) -> str:
        if AGENT_SHELL_FORBIDDEN_META_RE.search(cmd):
            return f"BLOQUÉ (métacaractères shell): {cmd}"
        if AGENT_SHELL_BLACKLIST.search(cmd):
            return f"BLOQUÉ (sécurité): {cmd}"
        try:
            argv = shlex.split(cmd, posix=True)
        except ValueError as e:
            return f"ERREUR CMD: {e}"
        if not argv:
            return "ERREUR CMD: vide"
        lower = tuple(a.lower() for a in argv)
        if not any(
            len(lower) >= len(rule) and lower[:len(rule)] == rule
            for rule in AGENT_SHELL_WHITELIST_TOKENS
        ):
            return f"REFUSÉ (whitelist): {cmd}"
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(self._workdir),
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
            out = stdout.decode(errors="replace")[:3000]
            err = stderr.decode(errors="replace")[:500]
            rc = proc.returncode
            result = f"rc={rc}\n{out}"
            if err:
                result += f"\nSTDERR: {err}"
            return result
        except asyncio.TimeoutError:
            return "TIMEOUT (30s)"
        except Exception as e:
            return f"ERREUR: {e}"

    def _read_file(self, path_str: str) -> str:
        try:
            p = Path(path_str).expanduser().resolve()
            try:
                p.relative_to(HOME_DIR)
            except ValueError:
                return "REFUSÉ: chemin hors $HOME"
            if not p.exists():
                return f"FICHIER ABSENT: {p}"
            return p.read_text(encoding="utf-8", errors="replace")[:5000]
        except Exception as e:
            return f"ERREUR READ: {e}"

    def _write_file(self, path_str: str, content: str) -> str:
        try:
            p = Path(path_str).expanduser().resolve()
            try:
                p.relative_to(HOME_DIR)
            except ValueError:
                return "REFUSÉ: chemin hors $HOME"
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(p.suffix + ".tmp")
            tmp.write_text(content, encoding="utf-8")
            tmp.replace(p)
            # Vérification post-write
            if not p.exists() or p.stat().st_size == 0:
                return f"ERREUR WRITE: fichier absent ou vide après écriture"
            return f"Écrit: {p} ({len(content)} chars)"
        except Exception as e:
            return f"ERREUR WRITE: {e}"

    async def _run_tool(self, arg: str) -> str:
        """Délègue à ToolRegistry si disponible."""
        try:
            from agent.tools import get_registry
            registry = get_registry()
            parts = arg.split(None, 1)
            tool_name = parts[0]
            params_str = parts[1] if len(parts) > 1 else ""
            params: dict = {}
            for kv in params_str.split():
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    params[k] = v
            result = await registry.call(tool_name, params)
            if result.get("ok"):
                return str(result.get("output", ""))
            return f"ERREUR TOOL: {result.get('error', 'inconnu')}"
        except ImportError:
            return "ERREUR TOOL: module agent.tools non disponible"
        except Exception as e:
            return f"ERREUR TOOL: {e}"

    async def _verify(self, step: str, result: str) -> bool:
        if result.startswith(("BLOQUÉ", "REFUSÉ", "TIMEOUT", "ERREUR", "FICHIER ABSENT")):
            return False
        prompt = self.VERIFY_PROMPT.format(step=step, result=result[:400])
        try:
            verdict = await asyncio.wait_for(
                self._generate(self._reviewer, prompt, timeout=30),
                timeout=35,
            )
            return verdict.strip().upper().startswith("OUI")
        except Exception:
            return True


# ── Helpers ───────────────────────────────────────────────────────────────────

def _extract_stderr(result: str) -> str:
    for line in result.splitlines():
        if line.startswith("STDERR:"):
            return line[7:].strip()[:300]
    return ""


def _add_error(task: AgentTask, step_n: int, step: str, stderr: str, result: str):
    if not isinstance(task.results, list):
        task.results = []
    # Stocke dans error_history (clé dédiée dans results comme entrée JSON)
    import json as _json
    entry = _json.dumps({
        "step": step_n,
        "action": step[:200],
        "stderr": stderr[:300],
        "result": result[:200],
    })
    task.results.append(f"[ERROR_HISTORY] {entry}")


def _format_error_history(task: AgentTask) -> str:
    lines = []
    for r in task.results:
        if isinstance(r, str) and r.startswith("[ERROR_HISTORY]"):
            lines.append(r[15:].strip())
    if not lines:
        return ""
    import json as _json
    parts = []
    for l in lines[-5:]:  # 5 dernières erreurs max
        try:
            d = _json.loads(l)
            parts.append(f"  Step {d['step']}: {d['action'][:80]} → {d['stderr'] or d['result'][:80]}")
        except Exception:
            parts.append(f"  {l[:100]}")
    return "\n".join(parts)
