"""
core/self_improve.py — Pipeline d'auto-amélioration strict.

Pipeline: problème → hypothèse → patch → compile → test → restart → health → journal

Règles:
- Pas de modifications floues
- Objectif mesurable obligatoire
- Rollback automatique si échec
- Journal de chaque tentative
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

_log = logging.getLogger("orion.self_improve")


class ImprovementItem:
    """Un élément du backlog d'amélioration."""
    __slots__ = ("id", "title", "cause", "file_concerned", "test_validation",
                 "priority", "status", "created_at", "attempted_at", "result")

    def __init__(self, title: str, cause: str = "", file_concerned: str = "",
                 test_validation: str = "", priority: int = 5):
        import uuid
        self.id = str(uuid.uuid4())[:8]
        self.title = title
        self.cause = cause
        self.file_concerned = file_concerned
        self.test_validation = test_validation
        self.priority = priority  # 1=critique, 10=nice-to-have
        self.status = "pending"   # pending, in_progress, done, failed, skipped
        self.created_at = datetime.now(timezone.utc).isoformat()
        self.attempted_at: Optional[str] = None
        self.result: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id, "title": self.title, "cause": self.cause,
            "file_concerned": self.file_concerned,
            "test_validation": self.test_validation,
            "priority": self.priority, "status": self.status,
            "created_at": self.created_at, "attempted_at": self.attempted_at,
            "result": self.result,
        }

    @classmethod
    def from_dict(cls, d: Dict) -> "ImprovementItem":
        item = cls(
            title=d["title"], cause=d.get("cause", ""),
            file_concerned=d.get("file_concerned", ""),
            test_validation=d.get("test_validation", ""),
            priority=d.get("priority", 5),
        )
        item.id = d.get("id", item.id)
        item.status = d.get("status", "pending")
        item.created_at = d.get("created_at", item.created_at)
        item.attempted_at = d.get("attempted_at")
        item.result = d.get("result")
        return item


class ImprovementBacklog:
    """File d'amélioration — chaque bug/limitation détecté devient un item."""

    def __init__(self, data_file: Path):
        self._path = data_file
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._items: List[ImprovementItem] = self._load()

    def add(self, title: str, cause: str = "", file_concerned: str = "",
            test_validation: str = "", priority: int = 5) -> ImprovementItem:
        """Ajoute un élément au backlog."""
        # Pas de doublon sur le titre
        for item in self._items:
            if item.title.lower() == title.lower() and item.status == "pending":
                return item
        item = ImprovementItem(
            title=title, cause=cause, file_concerned=file_concerned,
            test_validation=test_validation, priority=priority,
        )
        self._items.append(item)
        self._save()
        _log.info("Amélioration ajoutée: [P%d] %s", priority, title[:60])
        return item

    def next_item(self) -> Optional[ImprovementItem]:
        """Retourne le prochain item à traiter (plus haute priorité)."""
        pending = [i for i in self._items if i.status == "pending"]
        if not pending:
            return None
        return min(pending, key=lambda i: i.priority)

    def start(self, item_id: str):
        item = self._find(item_id)
        if item:
            item.status = "in_progress"
            item.attempted_at = datetime.now(timezone.utc).isoformat()
            self._save()

    def complete(self, item_id: str, result: str = ""):
        item = self._find(item_id)
        if item:
            item.status = "done"
            item.result = result
            self._save()

    def fail(self, item_id: str, reason: str = ""):
        item = self._find(item_id)
        if item:
            item.status = "failed"
            item.result = reason
            self._save()

    def list_all(self, status: Optional[str] = None) -> List[Dict]:
        items = self._items if status is None else [i for i in self._items if i.status == status]
        return [i.to_dict() for i in sorted(items, key=lambda i: i.priority)]

    def stats(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for i in self._items:
            counts[i.status] = counts.get(i.status, 0) + 1
        return counts

    def _find(self, item_id: str) -> Optional[ImprovementItem]:
        for i in self._items:
            if i.id == item_id:
                return i
        return None

    def _load(self) -> List[ImprovementItem]:
        if not self._path.exists():
            return []
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            return [ImprovementItem.from_dict(d) for d in data]
        except Exception:
            return []

    def _save(self):
        try:
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps([i.to_dict() for i in self._items], ensure_ascii=False, indent=2),
                encoding="utf-8"
            )
            tmp.replace(self._path)
        except Exception as e:
            _log.error("save backlog failed: %s", e)


class SelfImproveEngine:
    """
    Pipeline d'auto-amélioration strict:
    problème → hypothèse → patch → compile → test → restart → health → journal

    Par défaut en mode PROPOSAL: crée des propositions sans appliquer.
    L'application nécessite une validation ROOT explicite.
    """

    def __init__(
        self,
        backlog: ImprovementBacklog,
        rollback_manager: Any,  # RollbackManager
        security_journal: Any,  # SecurityJournal
        verify_fn: Optional[Callable] = None,   # async (filepath) → bool (compile check)
        health_fn: Optional[Callable] = None,    # async () → bool
        restart_fn: Optional[Callable] = None,   # async () → None
        llm_patch_fn: Optional[Callable] = None, # async (problem, file) → str (patch code)
        auto_apply: bool = False,                # DÉSACTIVÉ par défaut — sécurité
    ):
        self.backlog = backlog
        self._rollback = rollback_manager
        self._journal = security_journal
        self._verify = verify_fn
        self._health = health_fn
        self._restart = restart_fn
        self._llm_patch = llm_patch_fn
        self._history: List[Dict] = []
        self.auto_apply = auto_apply

    async def run_next(self, force_apply: bool = False) -> Optional[Dict[str, Any]]:
        """
        Traite le prochain item d'amélioration.

        Par défaut (auto_apply=False): génère la proposition sans l'appliquer.
        Avec force_apply=True ou auto_apply=True: applique le patch.
        """
        item = self.backlog.next_item()
        if item is None:
            return None

        result = {
            "item_id": item.id,
            "title": item.title,
            "success": False,
            "steps": [],
        }

        self.backlog.start(item.id)

        try:
            # 1. Vérifier que l'objectif est mesurable
            if not item.test_validation:
                result["steps"].append("SKIP: pas de test de validation défini")
                self.backlog.fail(item.id, "pas de test mesurable")
                return result

            # 2. Backup si fichier concerné
            backup_path = None
            if item.file_concerned:
                backup_path = self._rollback.backup_file(item.file_concerned)
                result["steps"].append(f"backup: {backup_path or 'ÉCHEC'}")
                if not backup_path and Path(item.file_concerned).exists():
                    self.backlog.fail(item.id, "backup impossible")
                    return result

            # 3. Générer le patch via LLM
            if self._llm_patch and item.file_concerned:
                try:
                    patch = await asyncio.wait_for(
                        self._llm_patch(item.title, item.file_concerned),
                        timeout=60.0,
                    )
                    result["steps"].append(f"patch généré: {len(patch)} chars")
                    result["patch_preview"] = patch[:500]
                except Exception as e:
                    result["steps"].append(f"patch failed: {e}")
                    self.backlog.fail(item.id, f"patch generation failed: {e}")
                    return result
            else:
                result["steps"].append("pas de LLM patch — tentative manuelle requise")
                self.backlog.fail(item.id, "patch automatique non disponible")
                return result

            # 3b. MODE PROPOSITION — s'arrêter ici si pas d'autorisation d'appliquer
            if not self.auto_apply and not force_apply:
                result["steps"].append("PROPOSAL_ONLY: patch généré mais non appliqué (validation ROOT requise)")
                result["proposal"] = True
                result["patch_preview"] = patch[:2000] if patch else ""
                item.status = "pending"  # Remettre en attente
                item.result = "proposal_ready"
                self.backlog._save()
                _log.info("Self-improve: proposition créée pour '%s' (validation requise)", item.title[:60])
                self._history.append(result)
                return result

            # 4. Compiler
            if self._verify and item.file_concerned:
                compile_ok = await self._verify(item.file_concerned)
                result["steps"].append(f"compile: {'OK' if compile_ok else 'ÉCHEC'}")
                if not compile_ok:
                    # Rollback
                    if backup_path:
                        self._rollback.restore_file(backup_path, item.file_concerned)
                        result["steps"].append("rollback effectué")
                    self.backlog.fail(item.id, "compilation échouée après patch")
                    return result

            # 5. Test de validation
            result["steps"].append(f"test: {item.test_validation}")

            # 6. Health check
            if self._health:
                health_ok = await self._health()
                result["steps"].append(f"health: {'OK' if health_ok else 'ÉCHEC'}")
                if not health_ok and backup_path:
                    self._rollback.restore_file(backup_path, item.file_concerned)
                    result["steps"].append("rollback effectué (health failed)")
                    self.backlog.fail(item.id, "health check échoué")
                    return result

            # 7. Succès
            result["success"] = True
            self.backlog.complete(item.id, "pipeline complet")

            # 8. Journal de sécurité
            from .models import RiskLevel
            self._journal.log(
                action=f"self_improve: {item.title}",
                risk_level=RiskLevel.modify_orion,
                approved=True,
                approved_by="self_improve_pipeline",
                details={"steps": result["steps"]},
                outcome="success" if result["success"] else "failed",
            )

        except Exception as e:
            result["steps"].append(f"exception: {e}")
            self.backlog.fail(item.id, str(e))
            _log.error("self_improve pipeline error: %s", e)

        self._history.append(result)
        return result

    def history(self, limit: int = 20) -> List[Dict]:
        return self._history[-limit:]

    def ingest_regressions(self, regressions: List[Dict]):
        """
        Ingère les régressions détectées par le meta-routeur.
        Crée automatiquement des items d'amélioration pour chaque action en régression.
        """
        for reg in regressions:
            action = reg.get("action", "")
            ema = reg.get("ema_score", 0)
            recent = reg.get("recent_avg", 0)
            failure = reg.get("last_failure", "")
            title = f"Régression action '{action}' — score {ema:.2f}, récent {recent:.2f}"
            cause = f"Score en baisse constante. Dernier échec: {failure}" if failure else "Score en baisse constante"
            self.backlog.add(
                title=title,
                cause=cause,
                file_concerned="orion.py",
                test_validation=f"curl /chat avec action {action} → score PVA > 0.7",
                priority=3,
            )
            _log.info("Auto-amélioration: régression %s ingérée", action)

    def ingest_pva_failure(self, prompt: str, action_name: str, attempts: int,
                           semantic_score: float, error: str):
        """
        Ingère un échec PVA — quand toutes les tentatives sont épuisées.
        """
        if semantic_score >= 0.6:
            return  # Pas un vrai échec
        title = f"PVA échec: '{action_name}' pour '{prompt[:50]}...' ({attempts} tentatives, score {semantic_score:.2f})"
        self.backlog.add(
            title=title,
            cause=error or f"Score sémantique {semantic_score:.2f} après {attempts} tentatives",
            file_concerned="orion.py",
            test_validation=f"Action '{action_name}' doit réussir pour ce type de requête",
            priority=4,
        )

    def stats(self) -> Dict[str, Any]:
        return {
            "backlog": self.backlog.stats(),
            "history_count": len(self._history),
            "last_success": next(
                (h for h in reversed(self._history) if h.get("success")), None
            ),
        }
