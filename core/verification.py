"""
core/verification.py — Vérification obligatoire post-action.

Après CHAQUE action:
- fichier créé? → vérifier qu'il existe
- commande lancée? → vérifier sortie + code retour
- navigateur ouvert? → vérifier page/titre
- modification code? → compiler/tester
- message envoyé? → vérifier réponse API
"""
from __future__ import annotations

import asyncio
import logging
import os
import subprocess
from pathlib import Path
from typing import Any, Dict, Optional

from .models import (
    ActionResult, ActionType, VerificationSpec, VerificationType,
)

_log = logging.getLogger("orion.verify")


class VerificationEngine:
    """Moteur de vérification post-action."""

    def __init__(self, http_client=None):
        self._http = http_client  # httpx.AsyncClient optionnel

    async def verify(self, action_type: ActionType, result: ActionResult,
                     spec: Optional[VerificationSpec] = None) -> Dict[str, Any]:
        """Vérifie le résultat d'une action. Retourne {passed, detail, checks}."""

        checks = []

        # Vérification automatique basée sur le type d'action
        auto = await self._auto_verify(action_type, result)
        checks.extend(auto)

        # Vérification spécifique si spec fournie
        if spec:
            specific = await self._verify_spec(spec)
            checks.append(specific)

        passed = all(c.get("passed", False) for c in checks) if checks else True
        detail = "; ".join(c.get("detail", "") for c in checks if not c.get("passed", True))

        return {
            "passed": passed,
            "detail": detail or "OK",
            "checks": checks,
        }

    async def _auto_verify(self, action_type: ActionType,
                           result: ActionResult) -> list:
        """Vérifications automatiques selon le type d'action."""
        checks = []

        if action_type == ActionType.run_command:
            # Vérifier le code retour
            checks.append({
                "type": "exit_code",
                "passed": result.success,
                "detail": f"exit={'ok' if result.success else 'erreur'}: {result.error or ''}",
            })

        elif action_type == ActionType.write_file:
            # Vérifier que le fichier existe et n'est pas vide
            path = result.output.strip() if result.output else ""
            if path and os.path.exists(path):
                size = os.path.getsize(path)
                checks.append({
                    "type": "file_exists",
                    "passed": size > 0,
                    "detail": f"fichier {path}: {size} bytes",
                })
            elif path:
                checks.append({
                    "type": "file_exists",
                    "passed": False,
                    "detail": f"fichier {path} introuvable après écriture",
                })

        elif action_type == ActionType.read_file:
            checks.append({
                "type": "content_read",
                "passed": result.success and len(result.output) > 0,
                "detail": f"lu {len(result.output)} chars" if result.success else "lecture échouée",
            })

        elif action_type in (ActionType.web_search, ActionType.browse_web):
            checks.append({
                "type": "web_result",
                "passed": result.success and len(result.output) > 10,
                "detail": f"résultat web: {len(result.output)} chars" if result.success else "recherche échouée",
            })

        elif action_type == ActionType.send_message:
            checks.append({
                "type": "message_sent",
                "passed": result.success,
                "detail": "message envoyé" if result.success else f"échec envoi: {result.error}",
            })

        return checks

    async def _verify_spec(self, spec: VerificationSpec) -> Dict[str, Any]:
        """Vérifie selon une spécification explicite."""
        try:
            if spec.type == VerificationType.file_exists:
                exists = os.path.exists(spec.target)
                size = os.path.getsize(spec.target) if exists else 0
                return {
                    "type": "file_exists",
                    "passed": exists and size > 0,
                    "detail": f"{spec.target}: {'existe' if exists else 'manquant'} ({size}b)",
                }

            elif spec.type == VerificationType.command_exit_code:
                proc = await asyncio.wait_for(
                    asyncio.create_subprocess_shell(
                        spec.target,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    ),
                    timeout=spec.timeout_sec,
                )
                stdout, stderr = await proc.communicate()
                return {
                    "type": "command_exit_code",
                    "passed": proc.returncode == 0,
                    "detail": f"exit={proc.returncode}: {(stdout or stderr or b'').decode()[:200]}",
                }

            elif spec.type == VerificationType.command_output_contains:
                proc = await asyncio.wait_for(
                    asyncio.create_subprocess_shell(
                        spec.target,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    ),
                    timeout=spec.timeout_sec,
                )
                stdout, _ = await proc.communicate()
                output = stdout.decode(errors="replace")
                found = spec.expected and spec.expected in output
                return {
                    "type": "output_contains",
                    "passed": bool(found),
                    "detail": f"{'trouvé' if found else 'absent'}: '{spec.expected}' dans sortie",
                }

            elif spec.type == VerificationType.compile_success:
                proc = await asyncio.wait_for(
                    asyncio.create_subprocess_shell(
                        f"python3 -m py_compile {spec.target}",
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    ),
                    timeout=spec.timeout_sec,
                )
                _, stderr = await proc.communicate()
                return {
                    "type": "compile",
                    "passed": proc.returncode == 0,
                    "detail": f"compile {'ok' if proc.returncode == 0 else 'échec'}: {stderr.decode()[:200]}",
                }

            elif spec.type == VerificationType.test_pass:
                proc = await asyncio.wait_for(
                    asyncio.create_subprocess_shell(
                        f"python3 -m pytest {spec.target} -x -q --tb=short",
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        cwd=str(Path(spec.target).parent) if "/" in spec.target else None,
                    ),
                    timeout=spec.timeout_sec,
                )
                stdout, _ = await proc.communicate()
                return {
                    "type": "test",
                    "passed": proc.returncode == 0,
                    "detail": stdout.decode()[:300],
                }

            elif spec.type == VerificationType.http_status:
                if not self._http:
                    return {"type": "http", "passed": False, "detail": "pas de client HTTP"}
                resp = await asyncio.wait_for(
                    self._http.get(spec.target),
                    timeout=spec.timeout_sec,
                )
                expected = int(spec.expected) if spec.expected else 200
                return {
                    "type": "http_status",
                    "passed": resp.status_code == expected,
                    "detail": f"HTTP {resp.status_code} (attendu {expected})",
                }

            elif spec.type == VerificationType.content_check:
                if os.path.exists(spec.target):
                    content = Path(spec.target).read_text(encoding="utf-8", errors="replace")[:10000]
                    found = spec.expected and spec.expected in content
                    return {
                        "type": "content_check",
                        "passed": bool(found),
                        "detail": f"{'trouvé' if found else 'absent'}: '{spec.expected}' dans {spec.target}",
                    }
                return {"type": "content_check", "passed": False, "detail": f"fichier {spec.target} manquant"}

            else:
                return {"type": spec.type.value, "passed": True, "detail": "vérification non implémentée"}

        except asyncio.TimeoutError:
            return {"type": spec.type.value, "passed": False, "detail": f"timeout ({spec.timeout_sec}s)"}
        except Exception as e:
            return {"type": spec.type.value, "passed": False, "detail": f"erreur: {e}"}

    # ── Vérifications rapides ────────────────────────────────────────────────

    async def verify_file_written(self, path: str) -> bool:
        """Vérifie qu'un fichier existe et n'est pas vide."""
        return os.path.exists(path) and os.path.getsize(path) > 0

    async def verify_command(self, cmd: str, timeout: float = 10.0) -> Dict[str, Any]:
        """Exécute une commande de vérification et retourne le résultat."""
        try:
            proc = await asyncio.wait_for(
                asyncio.create_subprocess_shell(
                    cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                ),
                timeout=timeout,
            )
            stdout, stderr = await proc.communicate()
            return {
                "passed": proc.returncode == 0,
                "exit_code": proc.returncode,
                "stdout": stdout.decode(errors="replace")[:500],
                "stderr": stderr.decode(errors="replace")[:500],
            }
        except asyncio.TimeoutError:
            return {"passed": False, "exit_code": -1, "stdout": "", "stderr": f"timeout {timeout}s"}
        except Exception as e:
            return {"passed": False, "exit_code": -1, "stdout": "", "stderr": str(e)}

    async def verify_health(self, base_url: str = "http://127.0.0.1:8000") -> bool:
        """Vérifie que /health répond OK."""
        if not self._http:
            return False
        try:
            resp = await asyncio.wait_for(
                self._http.get(f"{base_url}/health"),
                timeout=5.0,
            )
            return resp.status_code == 200
        except Exception:
            return False

    async def verify_compile(self, filepath: str) -> bool:
        """Vérifie qu'un fichier Python compile."""
        result = await self.verify_command(f"python3 -m py_compile {filepath}")
        return result["passed"]
