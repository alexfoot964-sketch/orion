"""
core/security.py — Sécurité: journal immuable, rollback, mode SAFE.

Classification des actions par risque:
| Niveau | Exemple                                      |
| 0      | lire statut                                  |
| 1      | chercher web                                 |
| 2      | écrire fichier projet                        |
| 3      | lancer commande shell                        |
| 4      | modifier Orion                               |
| 5      | supprimer/redémarrer/envoyer message externe |
"""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .models import RiskLevel, SecurityEvent

_log = logging.getLogger("orion.security")


class SecurityJournal:
    """Journal immuable des actions sensibles."""

    def __init__(self, journal_file: Path):
        self._path = journal_file
        self._path.parent.mkdir(parents=True, exist_ok=True)

    def log(self, action: str, risk_level: RiskLevel,
            approved: bool = False, approved_by: str = "",
            details: Optional[Dict] = None, outcome: str = "") -> SecurityEvent:
        """Enregistre un événement de sécurité (append-only)."""
        event = SecurityEvent(
            action=action,
            risk_level=risk_level,
            approved=approved,
            approved_by=approved_by,
            details=details or {},
            outcome=outcome,
        )
        try:
            with open(self._path, "a", encoding="utf-8") as f:
                f.write(json.dumps(event.model_dump(mode="json"), ensure_ascii=False) + "\n")
        except Exception as e:
            _log.error("security journal write failed: %s", e)
        return event

    def recent(self, limit: int = 50) -> List[SecurityEvent]:
        """Lit les N derniers événements."""
        if not self._path.exists():
            return []
        events = []
        try:
            lines = self._path.read_text(encoding="utf-8").strip().split("\n")
            for line in lines[-limit:]:
                if line.strip():
                    events.append(SecurityEvent.model_validate(json.loads(line)))
        except Exception as e:
            _log.warning("security journal read failed: %s", e)
        return events

    def filter_by_risk(self, min_risk: RiskLevel, limit: int = 50) -> List[SecurityEvent]:
        return [e for e in self.recent(limit * 3) if e.risk_level.value >= min_risk.value][:limit]

    def unapproved_actions(self, limit: int = 20) -> List[SecurityEvent]:
        return [e for e in self.recent(limit * 3) if not e.approved and e.risk_level.value >= 3][:limit]

    def stats(self) -> Dict[str, Any]:
        events = self.recent(500)
        by_risk: Dict[str, int] = {}
        approved = 0
        denied = 0
        for e in events:
            by_risk[e.risk_level.name] = by_risk.get(e.risk_level.name, 0) + 1
            if e.approved:
                approved += 1
            elif e.risk_level.value >= 3:
                denied += 1
        return {
            "total_events": len(events),
            "by_risk": by_risk,
            "approved": approved,
            "denied": denied,
        }


class RollbackManager:
    """Gère le rollback pour l'auto-modification d'Orion."""

    def __init__(self, backup_dir: Path, orion_root: Path):
        self._backup_dir = backup_dir
        self._backup_dir.mkdir(parents=True, exist_ok=True)
        self._orion_root = orion_root

    def backup_file(self, filepath: str) -> Optional[str]:
        """Crée un backup avant modification. Retourne le chemin du backup."""
        src = Path(filepath)
        if not src.exists():
            return None
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_name = f"{src.stem}_{ts}{src.suffix}"
        dest = self._backup_dir / backup_name
        try:
            shutil.copy2(str(src), str(dest))
            _log.info("Backup créé: %s → %s", src.name, dest.name)
            return str(dest)
        except Exception as e:
            _log.error("backup failed: %s", e)
            return None

    def restore_file(self, backup_path: str, original_path: str) -> bool:
        """Restaure un fichier depuis un backup."""
        try:
            shutil.copy2(backup_path, original_path)
            _log.info("Restauré: %s → %s", backup_path, original_path)
            return True
        except Exception as e:
            _log.error("restore failed: %s", e)
            return False

    def list_backups(self, limit: int = 20) -> List[Dict[str, str]]:
        backups = []
        for p in sorted(self._backup_dir.glob("*"), key=lambda x: x.stat().st_mtime, reverse=True)[:limit]:
            backups.append({
                "name": p.name,
                "path": str(p),
                "size": p.stat().st_size,
                "date": datetime.fromtimestamp(p.stat().st_mtime).isoformat(),
            })
        return backups

    async def safe_modify(
        self,
        filepath: str,
        modify_fn: Callable,  # async (filepath) → bool
        verify_fn: Optional[Callable] = None,  # async () → bool
    ) -> Dict[str, Any]:
        """
        Pipeline sécurisé d'auto-modification:
        backup → modify → compile → verify → rollback si échec
        """
        result = {
            "success": False,
            "backup_path": None,
            "rolled_back": False,
            "compile_ok": False,
            "verify_ok": False,
            "error": None,
        }

        # 1. Backup
        backup = self.backup_file(filepath)
        if backup is None and Path(filepath).exists():
            result["error"] = "backup impossible"
            return result
        result["backup_path"] = backup

        try:
            # 2. Modification
            if asyncio.iscoroutinefunction(modify_fn):
                mod_ok = await modify_fn(filepath)
            else:
                mod_ok = modify_fn(filepath)

            if not mod_ok:
                result["error"] = "modification échouée"
                if backup:
                    self.restore_file(backup, filepath)
                    result["rolled_back"] = True
                return result

            # 3. Compilation
            proc = await asyncio.create_subprocess_shell(
                f"python3 -m py_compile {filepath}",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await proc.communicate()
            result["compile_ok"] = proc.returncode == 0

            if not result["compile_ok"]:
                result["error"] = f"compile failed: {stderr.decode()[:200]}"
                if backup:
                    self.restore_file(backup, filepath)
                    result["rolled_back"] = True
                return result

            # 4. Vérification custom
            if verify_fn:
                if asyncio.iscoroutinefunction(verify_fn):
                    result["verify_ok"] = await asyncio.wait_for(verify_fn(), timeout=30.0)
                else:
                    result["verify_ok"] = verify_fn()

                if not result["verify_ok"]:
                    result["error"] = "vérification post-modification échouée"
                    if backup:
                        self.restore_file(backup, filepath)
                        result["rolled_back"] = True
                    return result
            else:
                result["verify_ok"] = True

            result["success"] = True
            _log.info("Auto-modification réussie: %s", filepath)

        except Exception as e:
            result["error"] = str(e)
            _log.error("safe_modify exception: %s", e)
            if backup:
                self.restore_file(backup, filepath)
                result["rolled_back"] = True

        return result

    def cleanup_old_backups(self, keep: int = 50):
        """Nettoie les anciens backups."""
        backups = sorted(self._backup_dir.glob("*"), key=lambda x: x.stat().st_mtime, reverse=True)
        for p in backups[keep:]:
            try:
                p.unlink()
            except Exception:
                pass


class SafeMode:
    """Mode SAFE persistant — limite les actions dangereuses, survit au redémarrage."""

    _DEFAULT_STATE_FILE = Path("data/system/safe_mode.json")

    def __init__(self, state_file: Optional[Path] = None):
        self._STATE_FILE = state_file or self._DEFAULT_STATE_FILE
        self._allowed_in_safe = {
            RiskLevel.read_only,
            RiskLevel.web_search,
        }
        self._enabled = False
        self._reason = ""
        self._enabled_by = ""
        self._timestamp = ""
        # Charger l'état persisté
        self._load()

    def _load(self):
        """Charge l'état Safe Mode depuis le disque."""
        try:
            if self._STATE_FILE.exists():
                data = json.loads(self._STATE_FILE.read_text(encoding="utf-8"))
                self._enabled = data.get("enabled", False)
                self._reason = data.get("reason", "")
                self._enabled_by = data.get("enabled_by", "")
                self._timestamp = data.get("timestamp", "")
                if self._enabled:
                    _log.warning("Safe Mode restauré depuis disque (raison: %s)", self._reason)
        except Exception as e:
            _log.error("safe_mode load failed: %s", e)

    def _save(self):
        """Persiste l'état Safe Mode sur disque."""
        try:
            self._STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            data = {
                "enabled": self._enabled,
                "reason": self._reason,
                "enabled_by": self._enabled_by,
                "timestamp": self._timestamp,
            }
            tmp = self._STATE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self._STATE_FILE)
        except Exception as e:
            _log.error("safe_mode save failed: %s", e)

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def reason(self) -> str:
        return self._reason

    def activate(self, reason: str = "manual", enabled_by: str = "user"):
        self._enabled = True
        self._reason = reason
        self._enabled_by = enabled_by
        self._timestamp = datetime.now(timezone.utc).isoformat()
        self._save()
        _log.warning("Mode SAFE activé — raison: %s, par: %s", reason, enabled_by)

    def deactivate(self):
        self._enabled = False
        self._reason = ""
        self._enabled_by = ""
        self._timestamp = ""
        self._save()
        _log.info("Mode SAFE désactivé")

    def can_execute(self, risk_level: RiskLevel) -> tuple[bool, str]:
        if not self._enabled:
            return True, "mode normal"
        if risk_level in self._allowed_in_safe:
            return True, "autorisé en mode SAFE"
        return False, f"bloqué en mode SAFE (risque: {risk_level.name})"

    def state(self) -> Dict[str, Any]:
        """État complet pour API/UI."""
        return {
            "enabled": self._enabled,
            "reason": self._reason,
            "enabled_by": self._enabled_by,
            "timestamp": self._timestamp,
            "allowed_actions": self.allowed_actions(),
        }

    def allowed_actions(self) -> List[str]:
        """Liste les types d'actions permises en mode SAFE."""
        return [
            "health check", "lecture statut", "recherche web",
            "lecture fichier", "logs", "diagnostic",
        ]
