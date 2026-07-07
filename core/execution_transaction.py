"""
core/execution_transaction.py — Exécution transactionnelle persistante.

Chaque action passe par:
  pré-check → snapshot → exécution → vérification → commit mémoire → rollback si échec → journal

Persistance disque: chaque transaction écrite dans data/transactions.jsonl.
Transaction active marquée dans data/transaction_active.json — survit au crash.
Après redémarrage, Orion sait: dernière action, état, rollback requis.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .models import ActionResult, RiskLevel

_log = logging.getLogger("orion.transaction")

_TX_LOG = Path("data/transactions.jsonl")
_TX_ACTIVE = Path("data/transaction_active.json")


@dataclass
class TransactionResult:
    """Résultat complet d'une transaction."""
    success: bool = False
    action_name: str = ""
    action_result: Optional[ActionResult] = None
    verified: bool = False
    rolled_back: bool = False
    journaled: bool = False
    memory_committed: bool = False
    duration_ms: int = 0
    error: Optional[str] = None
    # Trace complète
    phases: List[Dict[str, Any]] = field(default_factory=list)


class ExecutionTransaction:
    """Pipeline transactionnel: pré-check → snapshot → exec → verify → commit → rollback → journal."""

    def __init__(
        self,
        # Callbacks injectés
        pre_check_fn: Optional[Callable] = None,    # async (action_name, params, risk) → (bool, reason)
        snapshot_fn: Optional[Callable] = None,      # async (action_name, params) → snapshot_id
        verify_fn: Optional[Callable] = None,        # async (action_name, params, result) → bool
        commit_fn: Optional[Callable] = None,        # async (action_name, params, result, verified) → None
        rollback_fn: Optional[Callable] = None,      # async (action_name, params, result, snapshot_id) → bool
        journal_fn: Optional[Callable] = None,       # async (action_name, risk, result, verified) → None
    ):
        self._pre_check = pre_check_fn
        self._snapshot = snapshot_fn
        self._verify = verify_fn
        self._commit = commit_fn
        self._rollback = rollback_fn
        self._journal = journal_fn
        self._total = 0
        self._succeeded = 0
        self._rolled_back = 0
        # Persistance
        _TX_LOG.parent.mkdir(parents=True, exist_ok=True)
        self._interrupted = self._check_interrupted()

    # ── Persistance disque ─────────────────────────────────────────────────

    def _check_interrupted(self) -> Optional[Dict[str, Any]]:
        """Vérifie si une transaction était en cours lors du dernier crash."""
        try:
            if _TX_ACTIVE.exists():
                data = json.loads(_TX_ACTIVE.read_text(encoding="utf-8"))
                _log.warning("Transaction interrompue détectée: %s (action: %s)",
                             data.get("tx_id"), data.get("action_name"))
                _TX_ACTIVE.unlink(missing_ok=True)
                # Journaliser l'interruption
                data["status"] = "interrupted"
                data["interrupted_at"] = datetime.now(timezone.utc).isoformat()
                self._persist_record(data)
                return data
        except Exception as e:
            _log.error("check_interrupted failed: %s", e)
        return None

    def _mark_active(self, tx_id: str, action_name: str, risk_level: RiskLevel, params: Dict[str, Any]):
        """Marque une transaction comme active (avant exécution)."""
        try:
            data = {
                "tx_id": tx_id,
                "action_name": action_name,
                "risk_level": risk_level.name,
                "params_keys": list(params.keys()),
                "started_at": datetime.now(timezone.utc).isoformat(),
                "status": "executing",
            }
            tmp = _TX_ACTIVE.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(_TX_ACTIVE)
        except Exception as e:
            _log.warning("mark_active failed: %s", e)

    def _clear_active(self):
        """Efface le marqueur de transaction active (après complétion)."""
        try:
            _TX_ACTIVE.unlink(missing_ok=True)
        except Exception:
            pass

    def _persist_record(self, record: Dict[str, Any]):
        """Écrit un enregistrement de transaction dans le journal JSONL."""
        try:
            with _TX_LOG.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        except Exception as e:
            _log.warning("persist_record failed: %s", e)

    @property
    def interrupted_transaction(self) -> Optional[Dict[str, Any]]:
        """Retourne la transaction interrompue au dernier crash, s'il y en a une."""
        return self._interrupted

    def recent_transactions(self, n: int = 20) -> List[Dict[str, Any]]:
        """Retourne les N dernières transactions persistées."""
        try:
            if not _TX_LOG.exists():
                return []
            lines = _TX_LOG.read_text(encoding="utf-8").strip().split("\n")
            records = []
            for line in lines[-n:]:
                if line.strip():
                    records.append(json.loads(line))
            return records
        except Exception:
            return []

    async def execute(
        self,
        action_name: str,
        execute_fn: Callable,               # async (params) → ActionResult
        params: Dict[str, Any],
        risk_level: RiskLevel = RiskLevel.read_only,
        timeout_sec: float = 30.0,
    ) -> TransactionResult:
        """
        Exécute une action dans une transaction complète.
        Aucune action ne contourne ce pipeline.
        Chaque transaction est persistée sur disque.
        """
        t0 = time.monotonic()
        self._total += 1
        tx_id = str(uuid.uuid4())[:12]
        tx = TransactionResult(action_name=action_name)

        # Marquer comme active AVANT exécution (crash recovery)
        self._mark_active(tx_id, action_name, risk_level, params)

        # ── Phase 1: PRÉ-CHECK ──────────────────────────────────────────────
        if self._pre_check:
            try:
                ok, reason = await asyncio.wait_for(
                    self._pre_check(action_name, params, risk_level), timeout=5.0
                )
                tx.phases.append({"phase": "pre_check", "ok": ok, "reason": reason})
                if not ok:
                    tx.error = f"pré-check échoué: {reason}"
                    tx.duration_ms = int((time.monotonic() - t0) * 1000)
                    return tx
            except Exception as e:
                tx.phases.append({"phase": "pre_check", "ok": False, "error": str(e)})
                tx.error = f"pré-check exception: {e}"
                tx.duration_ms = int((time.monotonic() - t0) * 1000)
                return tx

        # ── Phase 2: SNAPSHOT ────────────────────────────────────────────────
        snapshot_id = None
        if self._snapshot:
            try:
                snapshot_id = await asyncio.wait_for(
                    self._snapshot(action_name, params), timeout=5.0
                )
                tx.phases.append({"phase": "snapshot", "snapshot_id": snapshot_id})
            except Exception as e:
                tx.phases.append({"phase": "snapshot", "error": str(e)})
                # On continue — le snapshot est optionnel

        # ── Phase 3: EXÉCUTION ───────────────────────────────────────────────
        try:
            result = await asyncio.wait_for(
                execute_fn(params), timeout=timeout_sec
            )
            tx.action_result = result
            tx.phases.append({
                "phase": "execute", "success": result.success,
                "output_len": len(result.output) if result.output else 0,
                "error": result.error,
            })
        except asyncio.TimeoutError:
            tx.action_result = ActionResult(success=False, error=f"timeout ({timeout_sec}s)")
            tx.phases.append({"phase": "execute", "success": False, "error": "timeout"})
        except Exception as e:
            tx.action_result = ActionResult(success=False, error=str(e))
            tx.phases.append({"phase": "execute", "success": False, "error": str(e)})

        # ── Phase 4: VÉRIFICATION ────────────────────────────────────────────
        if tx.action_result and tx.action_result.success:
            if self._verify:
                try:
                    tx.verified = await asyncio.wait_for(
                        self._verify(action_name, params, tx.action_result), timeout=15.0
                    )
                except Exception as e:
                    tx.verified = False
                    _log.warning("verify failed: %s", e)
            else:
                tx.verified = True
            tx.phases.append({"phase": "verify", "verified": tx.verified})
        else:
            tx.verified = False
            tx.phases.append({"phase": "verify", "verified": False, "reason": "action échouée"})

        # ── Phase 5: ROLLBACK si échec ───────────────────────────────────────
        if not tx.verified and self._rollback and snapshot_id:
            try:
                tx.rolled_back = await asyncio.wait_for(
                    self._rollback(action_name, params, tx.action_result, snapshot_id),
                    timeout=15.0,
                )
                if tx.rolled_back:
                    self._rolled_back += 1
            except Exception as e:
                _log.warning("rollback failed: %s", e)
            tx.phases.append({"phase": "rollback", "rolled_back": tx.rolled_back})

        # ── Phase 6: COMMIT MÉMOIRE ─────────────────────────────────────────
        if self._commit:
            try:
                await asyncio.wait_for(
                    self._commit(action_name, params, tx.action_result, tx.verified),
                    timeout=5.0,
                )
                tx.memory_committed = True
            except Exception as e:
                _log.warning("commit failed: %s", e)
            tx.phases.append({"phase": "commit", "committed": tx.memory_committed})

        # ── Phase 7: JOURNAL IMMUABLE ────────────────────────────────────────
        if self._journal:
            try:
                await asyncio.wait_for(
                    self._journal(action_name, risk_level, tx.action_result, tx.verified),
                    timeout=3.0,
                )
                tx.journaled = True
            except Exception as e:
                _log.warning("journal failed: %s", e)
            tx.phases.append({"phase": "journal", "journaled": tx.journaled})

        # ── Bilan ────────────────────────────────────────────────────────────
        tx.success = tx.verified
        tx.duration_ms = int((time.monotonic() - t0) * 1000)
        if tx.success:
            self._succeeded += 1

        # ── Persistance disque ───────────────────────────────────────────────
        self._clear_active()
        self._persist_record({
            "tx_id": tx_id,
            "action_name": action_name,
            "risk_level": risk_level.name,
            "success": tx.success,
            "verified": tx.verified,
            "rolled_back": tx.rolled_back,
            "duration_ms": tx.duration_ms,
            "error": tx.error,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "status": "committed" if tx.success else ("rolled_back" if tx.rolled_back else "failed"),
        })

        return tx

    def stats(self) -> Dict[str, Any]:
        return {
            "total_transactions": self._total,
            "succeeded": self._succeeded,
            "rolled_back": self._rolled_back,
            "success_rate": self._succeeded / self._total if self._total > 0 else 0.0,
        }
