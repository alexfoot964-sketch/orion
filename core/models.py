"""
core/models.py — Modèles Pydantic centraux pour tout Orion.

Tous les types partagés entre modules sont définis ici.
Pas de dépendance circulaire — ce module n'importe rien d'Orion.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


# ── Enums ────────────────────────────────────────────────────────────────────

class TaskStatus(str, Enum):
    created = "created"
    planned = "planned"
    running = "running"
    waiting_approval = "waiting_approval"
    verifying = "verifying"
    done = "done"
    failed = "failed"
    learned = "learned"

    @property
    def is_terminal(self) -> bool:
        return self in (TaskStatus.done, TaskStatus.failed, TaskStatus.learned)

    @property
    def is_active(self) -> bool:
        return self in (TaskStatus.created, TaskStatus.planned, TaskStatus.running,
                        TaskStatus.waiting_approval, TaskStatus.verifying)


class ActionType(str, Enum):
    respond = "respond"
    web_search = "web_search"
    read_file = "read_file"
    write_file = "write_file"
    run_command = "run_command"
    use_agent = "use_agent"
    ask_approval = "ask_approval"
    refuse_dangerous = "refuse_dangerous"
    create_plan = "create_plan"
    use_tool = "use_tool"
    browse_web = "browse_web"
    send_message = "send_message"
    desktop_action = "desktop_action"


class RiskLevel(int, Enum):
    read_only = 0       # lire statut, health
    web_search = 1      # chercher web
    write_project = 2   # écrire fichier projet
    shell_command = 3   # lancer commande shell
    modify_orion = 4    # modifier Orion lui-même
    destructive = 5     # supprimer/redémarrer/envoyer message externe


class VerificationType(str, Enum):
    file_exists = "file_exists"
    command_exit_code = "command_exit_code"
    command_output_contains = "command_output_contains"
    http_status = "http_status"
    page_title = "page_title"
    compile_success = "compile_success"
    test_pass = "test_pass"
    api_response = "api_response"
    content_check = "content_check"


# ── Mission State ────────────────────────────────────────────────────────────

class SubObjective(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4())[:8])
    description: str
    status: TaskStatus = TaskStatus.created
    result: Optional[str] = None


class MissionState(BaseModel):
    """État central d'Orion — toujours savoir où on en est."""
    active_objective: Optional[str] = None
    sub_objectives: List[SubObjective] = Field(default_factory=list)
    current_state: str = "idle"
    last_blocker: Optional[str] = None
    next_useful_action: Optional[str] = None
    confidence: float = 0.0  # 0.0 à 1.0
    waiting_approval: Optional[str] = None
    model_selection: Optional[str] = None  # modèle choisi pour cette mission
    source_selection: List[str] = Field(default_factory=list)  # sources choisies
    evidence: List[str] = Field(default_factory=list)  # preuves collectées
    performance_log: List[Dict[str, Any]] = Field(default_factory=list)  # log perf mission
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    def set_objective(self, objective: str, subs: Optional[List[str]] = None):
        self.active_objective = objective
        self.sub_objectives = [SubObjective(description=s) for s in (subs or [])]
        self.current_state = "planning"
        self.confidence = 0.5
        self.last_blocker = None
        self.waiting_approval = None
        self._touch()

    def update_sub(self, sub_id: str, status: TaskStatus, result: Optional[str] = None):
        for s in self.sub_objectives:
            if s.id == sub_id:
                s.status = status
                s.result = result
                break
        self._touch()

    def set_blocker(self, blocker: str):
        self.last_blocker = blocker
        self.current_state = "blocked"
        self._touch()

    def clear_blocker(self):
        self.last_blocker = None
        if self.current_state == "blocked":
            self.current_state = "running"
        self._touch()

    def complete(self, result: str = ""):
        self.current_state = "completed"
        self.confidence = 1.0
        self.next_useful_action = None
        self._touch()

    def fail(self, reason: str):
        self.current_state = "failed"
        self.last_blocker = reason
        self._touch()

    def to_status_line(self) -> str:
        parts = [f"[{self.current_state}]"]
        if self.active_objective:
            parts.append(self.active_objective[:80])
        if self.last_blocker:
            parts.append(f"BLOQUÉ: {self.last_blocker[:60]}")
        if self.next_useful_action:
            parts.append(f"NEXT: {self.next_useful_action[:60]}")
        done = sum(1 for s in self.sub_objectives if s.status.is_terminal)
        total = len(self.sub_objectives)
        if total > 0:
            parts.append(f"({done}/{total})")
        parts.append(f"conf={self.confidence:.0%}")
        return " | ".join(parts)

    def _touch(self):
        self.updated_at = datetime.now(timezone.utc)


# ── Task Lifecycle ───────────────────────────────────────────────────────────

class TaskEvent(BaseModel):
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    from_status: TaskStatus
    to_status: TaskStatus
    reason: str = ""
    evidence: Optional[str] = None


class ManagedTask(BaseModel):
    """Tâche avec cycle de vie strict: created→planned→running→verifying→done/failed→learned"""
    id: str = Field(default_factory=lambda: str(uuid.uuid4())[:8])
    goal: str
    plan: List[str] = Field(default_factory=list)
    current_step: int = 0
    status: TaskStatus = TaskStatus.created
    results: List[str] = Field(default_factory=list)
    events: List[TaskEvent] = Field(default_factory=list)
    error: Optional[str] = None
    verification_results: List[Dict[str, Any]] = Field(default_factory=list)
    lessons_learned: List[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    def transition(self, new_status: TaskStatus, reason: str = "", evidence: Optional[str] = None):
        """Transition d'état avec validation et journal."""
        valid = _VALID_TRANSITIONS.get(self.status, set())
        if new_status not in valid:
            raise ValueError(
                f"Transition invalide: {self.status.value} → {new_status.value}. "
                f"Transitions valides: {[s.value for s in valid]}"
            )
        self.events.append(TaskEvent(
            from_status=self.status,
            to_status=new_status,
            reason=reason,
            evidence=evidence,
        ))
        self.status = new_status
        self.updated_at = datetime.now(timezone.utc)

    def add_result(self, step_result: str):
        self.results.append(step_result)
        self.current_step = len(self.results)
        self.updated_at = datetime.now(timezone.utc)


_VALID_TRANSITIONS: Dict[TaskStatus, set] = {
    TaskStatus.created: {TaskStatus.planned, TaskStatus.running, TaskStatus.failed},
    TaskStatus.planned: {TaskStatus.running, TaskStatus.waiting_approval, TaskStatus.failed},
    TaskStatus.running: {TaskStatus.verifying, TaskStatus.waiting_approval, TaskStatus.failed},
    TaskStatus.waiting_approval: {TaskStatus.running, TaskStatus.failed},
    TaskStatus.verifying: {TaskStatus.done, TaskStatus.failed, TaskStatus.running},
    TaskStatus.done: {TaskStatus.learned},
    TaskStatus.failed: {TaskStatus.learned, TaskStatus.planned},  # retry via replan
}


# ── Action & Verification ────────────────────────────────────────────────────

class ActionRequest(BaseModel):
    """Demande d'action à exécuter."""
    type: ActionType
    description: str
    parameters: Dict[str, Any] = Field(default_factory=dict)
    risk_level: RiskLevel = RiskLevel.read_only
    requires_approval: bool = False
    expected_outcome: Optional[str] = None
    verification: Optional[VerificationSpec] = None
    fallback: Optional[str] = None
    timeout_sec: float = 30.0


class VerificationSpec(BaseModel):
    """Spécification de vérification post-action."""
    type: VerificationType
    target: str  # fichier, URL, commande...
    expected: Optional[str] = None
    timeout_sec: float = 10.0


class ActionResult(BaseModel):
    """Résultat d'une action exécutée."""
    success: bool
    output: str = ""
    error: Optional[str] = None
    duration_ms: int = 0
    verification_passed: Optional[bool] = None
    verification_detail: str = ""


# ── Tool Policy ──────────────────────────────────────────────────────────────

class ToolPolicy(BaseModel):
    """Politique d'un outil — permissions, risque, vérification."""
    name: str
    risk_level: RiskLevel = RiskLevel.read_only
    requires_approval: bool = False
    preconditions: List[str] = Field(default_factory=list)
    expected_result: str = ""
    verification_method: Optional[VerificationType] = None
    fallback_tool: Optional[str] = None
    max_retries: int = 1
    timeout_sec: float = 30.0
    enabled: bool = True


# ── Error Tracking ───────────────────────────────────────────────────────────

class TrackedError(BaseModel):
    """Erreur trackée pour détection de patterns."""
    id: str = Field(default_factory=lambda: str(uuid.uuid4())[:8])
    error_type: str
    message: str
    context: str = ""
    source: str = ""  # module/tool qui a causé l'erreur
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    count: int = 1
    last_seen: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    hypothesis: Optional[str] = None
    fix_applied: Optional[str] = None
    fixed: bool = False


class ErrorPattern(BaseModel):
    """Pattern d'erreur récurrente détectée."""
    signature: str  # hash du type+message normalisé
    error_type: str
    sample_message: str
    occurrences: int = 0
    first_seen: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    last_seen: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    hypothesis: Optional[str] = None
    fix_attempted: bool = False
    fix_succeeded: bool = False
    auto_fix: Optional[str] = None  # commande/action de correction automatique


# ── Procedural Memory ────────────────────────────────────────────────────────

class Procedure(BaseModel):
    """Procédure apprise — 'Quand X, faire A→B→C, vérifier D.'"""
    id: str = Field(default_factory=lambda: str(uuid.uuid4())[:8])
    trigger: str  # description de quand appliquer
    steps: List[str]
    verification: str = ""
    success_count: int = 0
    fail_count: int = 0
    last_used: Optional[datetime] = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    source: str = ""  # comment cette procédure a été apprise
    tags: List[str] = Field(default_factory=list)

    @property
    def reliability(self) -> float:
        total = self.success_count + self.fail_count
        if total == 0:
            return 0.5
        return self.success_count / total


# ── Core Loop Decision ───────────────────────────────────────────────────────

class LoopDecision(BaseModel):
    """Décision prise par la boucle principale."""
    action: ActionType
    reason: str
    confidence: float = 0.5
    context_used: List[str] = Field(default_factory=list)  # quelles mémoires consultées
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


# ── Project ──────────────────────────────────────────────────────────────────

class ProjectState(BaseModel):
    """Projet vivant suivi par Orion."""
    id: str = Field(default_factory=lambda: str(uuid.uuid4())[:8])
    name: str
    objective: str = ""
    files: List[str] = Field(default_factory=list)
    decisions: List[Dict[str, str]] = Field(default_factory=list)
    next_actions: List[str] = Field(default_factory=list)
    blockers: List[str] = Field(default_factory=list)
    history: List[Dict[str, Any]] = Field(default_factory=list)
    status: str = "active"
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


# ── Capability Score ─────────────────────────────────────────────────────────

class CapabilityScore(BaseModel):
    """Score de capacité d'Orion sur un domaine."""
    domain: str
    score: float = 0.5  # 0.0 à 1.0
    total_attempts: int = 0
    successes: int = 0
    failures: int = 0
    last_tested: Optional[datetime] = None
    known_limitations: List[str] = Field(default_factory=list)
    improvement_tasks: List[str] = Field(default_factory=list)

    def record(self, success: bool):
        self.total_attempts += 1
        if success:
            self.successes += 1
        else:
            self.failures += 1
        self.score = self.successes / self.total_attempts if self.total_attempts > 0 else 0.5
        self.last_tested = datetime.now(timezone.utc)


# ── Security Journal ─────────────────────────────────────────────────────────

class SecurityEvent(BaseModel):
    """Événement de sécurité immuable."""
    id: str = Field(default_factory=lambda: str(uuid.uuid4())[:8])
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    action: str
    risk_level: RiskLevel
    approved: bool = False
    approved_by: str = ""
    details: Dict[str, Any] = Field(default_factory=dict)
    outcome: str = ""


# ── Daily Summary ────────────────────────────────────────────────────────────

class DailySummary(BaseModel):
    """Résumé quotidien automatique."""
    date: str  # YYYY-MM-DD
    tasks_completed: int = 0
    tasks_failed: int = 0
    errors_encountered: int = 0
    errors_auto_fixed: int = 0
    lessons_learned: List[str] = Field(default_factory=list)
    next_actions: List[str] = Field(default_factory=list)
    capabilities_tested: Dict[str, float] = Field(default_factory=dict)
    manual_interventions: int = 0


# Fix forward reference
ActionRequest.model_rebuild()
