"""
store/approval.py — File d'approbation persistante pour actions sensibles.

Entièrement autonome : TTL injecté au constructeur.
"""
from __future__ import annotations

import json
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class ApprovalStore:
    """File d'approbation persistante pour actions sensibles."""

    def __init__(self, path: Path, approval_ttl_sec: int = 900):
        self._path = path
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._approval_ttl_sec = approval_ttl_sec
        self._records: Dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        if not self._path.exists():
            self._records = {}
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            self._records = raw if isinstance(raw, dict) else {}
        except Exception:
            self._records = {}

    def _save(self) -> None:
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._records, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self._path)

    def _expire_records(self, now_ts: Optional[float] = None) -> None:
        now_ts = now_ts or time.time()
        changed = False
        for rec in self._records.values():
            status = rec.get("status")
            exp_ts = float(rec.get("expires_ts") or 0.0)
            if status == "approved" and exp_ts and now_ts >= exp_ts:
                rec["status"] = "expired"
                rec["updated_at"] = _now_iso()
                changed = True
        if changed:
            self._save()

    def create_or_get_pending(
        self, action: str, fingerprint: str, summary: str, requested_by: str
    ) -> dict:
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
            "created_at": _now_iso(),
            "updated_at": _now_iso(),
            "expires_ts": 0,
            "expires_at": "",
        }
        self._records[approval_id] = rec
        self._save()
        return rec

    def decide(
        self, approval_id: str, status: str, reviewer: str, note: str = ""
    ) -> Optional[dict]:
        self._expire_records()
        rec = self._records.get(approval_id)
        if not rec or rec.get("status") != "pending":
            return None
        if status not in {"approved", "denied"}:
            return None
        rec["status"] = status
        rec["updated_at"] = _now_iso()
        rec["reviewed_by"] = reviewer
        rec["decision_note"] = note[:1000]
        if status == "approved":
            exp_ts = time.time() + self._approval_ttl_sec
            rec["expires_ts"] = exp_ts
            rec["expires_at"] = datetime.fromtimestamp(exp_ts, timezone.utc).isoformat()
        self._save()
        return rec

    def consume(
        self, approval_id: str, action: str, fingerprint: str, consumer: str
    ) -> tuple:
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
        rec["consumed_at"] = _now_iso()
        rec["updated_at"] = _now_iso()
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
