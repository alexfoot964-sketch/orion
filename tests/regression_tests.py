"""
tests/regression_tests.py — Tests de régression pour éviter de réparer puis recasser.

Tests unitaires des nouveaux modules core + memory + agent.
Usage: python3 -m pytest tests/regression_tests.py -v
"""
import json
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

# ── Core Models ──────────────────────────────────────────────────────────────

from core.models import (
    MissionState, ManagedTask, TaskStatus, ActionRequest, ActionResult,
    ActionType, RiskLevel, VerificationSpec, VerificationType,
    ToolPolicy, TrackedError, ErrorPattern, Procedure,
    CapabilityScore, ProjectState, DailySummary, SecurityEvent,
    SubObjective,
)


class TestMissionState:
    def test_create_default(self):
        ms = MissionState()
        assert ms.current_state == "idle"
        assert ms.active_objective is None
        assert ms.confidence == 0.0

    def test_set_objective(self):
        ms = MissionState()
        ms.set_objective("test goal", ["sub1", "sub2"])
        assert ms.active_objective == "test goal"
        assert len(ms.sub_objectives) == 2
        assert ms.current_state == "planning"

    def test_complete(self):
        ms = MissionState()
        ms.set_objective("goal")
        ms.complete("done")
        assert ms.current_state == "completed"
        assert ms.confidence == 1.0

    def test_status_line(self):
        ms = MissionState()
        ms.set_objective("test")
        line = ms.to_status_line()
        assert "test" in line


class TestManagedTask:
    def test_create(self):
        task = ManagedTask(goal="test task")
        assert task.status == TaskStatus.created
        assert task.goal == "test task"

    def test_valid_transition(self):
        task = ManagedTask(goal="test")
        task.transition(TaskStatus.planned, reason="plan ready")
        assert task.status == TaskStatus.planned
        assert len(task.events) == 1

    def test_invalid_transition(self):
        task = ManagedTask(goal="test")
        with pytest.raises(ValueError, match="Transition invalide"):
            task.transition(TaskStatus.done)

    def test_full_lifecycle(self):
        task = ManagedTask(goal="lifecycle test")
        task.transition(TaskStatus.planned)
        task.transition(TaskStatus.running)
        task.transition(TaskStatus.verifying)
        task.transition(TaskStatus.done, evidence="all passed")
        task.transition(TaskStatus.learned)
        assert task.status == TaskStatus.learned
        assert len(task.events) == 5


class TestActionModels:
    def test_action_request(self):
        req = ActionRequest(
            type=ActionType.run_command,
            description="test command",
            risk_level=RiskLevel.shell_command,
        )
        assert req.type == ActionType.run_command
        assert req.risk_level == RiskLevel.shell_command

    def test_action_result(self):
        res = ActionResult(success=True, output="hello", duration_ms=42)
        assert res.success
        assert res.duration_ms == 42


class TestCapabilityScore:
    def test_record(self):
        cap = CapabilityScore(domain="test")
        cap.record(True)
        cap.record(True)
        cap.record(False)
        assert cap.total_attempts == 3
        assert cap.successes == 2
        assert abs(cap.score - 0.666) < 0.01


# ── Mission State Manager ───────────────────────────────────────────────────

from core.mission_state import MissionStateManager


class TestMissionStateManager:
    def test_persistence(self, tmp_path):
        path = tmp_path / "mission.json"
        mgr = MissionStateManager(path)
        mgr.set_objective("persist test", ["a", "b"])
        mgr.set_confidence(0.7)

        # Reload
        mgr2 = MissionStateManager(path)
        assert mgr2.state.active_objective == "persist test"
        assert len(mgr2.state.sub_objectives) == 2
        assert abs(mgr2.state.confidence - 0.7) < 0.01

    def test_blocker(self, tmp_path):
        path = tmp_path / "mission.json"
        mgr = MissionStateManager(path)
        mgr.set_objective("test")
        mgr.set_blocker("stuck")
        assert mgr.is_blocked
        mgr.clear_blocker()
        assert not mgr.is_blocked

    def test_context_block(self, tmp_path):
        path = tmp_path / "mission.json"
        mgr = MissionStateManager(path)
        mgr.set_objective("test goal", ["sub1"])
        block = mgr.get_context_block()
        assert "test goal" in block


# ── Task Lifecycle ───────────────────────────────────────────────────────────

from core.task_lifecycle import TaskLifecycleManager


class TestTaskLifecycle:
    def test_full_cycle(self, tmp_path):
        mgr = TaskLifecycleManager(tmp_path / "tasks")
        task = mgr.create("test goal")
        mgr.plan(task.id, ["step 1", "step 2"])
        mgr.start(task.id)
        mgr.add_step_result(task.id, "step 1 done")
        mgr.begin_verification(task.id)
        mgr.complete(task.id, evidence="all ok")
        mgr.learn(task.id, ["lesson 1"])

        loaded = mgr.get(task.id)
        assert loaded.status == TaskStatus.learned
        assert len(loaded.lessons_learned) == 1

    def test_fail_and_retry(self, tmp_path):
        mgr = TaskLifecycleManager(tmp_path / "tasks")
        task = mgr.create("retry test")
        mgr.plan(task.id, ["step"])
        mgr.start(task.id)
        mgr.fail(task.id, "oops")
        mgr.retry(task.id, ["new step"])
        loaded = mgr.get(task.id)
        assert loaded.status == TaskStatus.planned
        assert loaded.plan == ["new step"]


# ── Verification Engine ──────────────────────────────────────────────────────

from core.verification import VerificationEngine


class TestVerification:
    @pytest.mark.asyncio
    async def test_verify_file_written(self, tmp_path):
        engine = VerificationEngine()
        f = tmp_path / "test.txt"
        f.write_text("hello")
        assert await engine.verify_file_written(str(f))
        assert not await engine.verify_file_written(str(tmp_path / "nope.txt"))

    @pytest.mark.asyncio
    async def test_verify_command(self):
        engine = VerificationEngine()
        result = await engine.verify_command("echo hello")
        assert result["passed"]
        assert "hello" in result["stdout"]

    @pytest.mark.asyncio
    async def test_verify_compile(self, tmp_path):
        engine = VerificationEngine()
        f = tmp_path / "ok.py"
        f.write_text("x = 1\n")
        assert await engine.verify_compile(str(f))

        bad = tmp_path / "bad.py"
        bad.write_text("def f(\n")
        assert not await engine.verify_compile(str(bad))


# ── Tool Policy ──────────────────────────────────────────────────────────────

from core.tool_policy import ToolPolicyEngine


class TestToolPolicy:
    def test_can_execute(self):
        engine = ToolPolicyEngine()
        ok, _ = engine.can_execute("web_search")
        assert ok

    def test_safe_mode_blocks(self):
        engine = ToolPolicyEngine(safe_mode=True)
        ok, reason = engine.can_execute("run_command")
        assert not ok
        assert "SAFE" in reason

    def test_needs_approval(self):
        engine = ToolPolicyEngine()
        assert engine.needs_approval("send_message")
        assert not engine.needs_approval("web_search")

    def test_unknown_tool(self):
        engine = ToolPolicyEngine()
        ok, _ = engine.can_execute("unknown_tool")
        assert ok  # par défaut autorisé


# ── Error Tracker ────────────────────────────────────────────────────────────

from core.error_tracker import ErrorTracker


class TestErrorTracker:
    def test_record_and_detect(self, tmp_path):
        tracker = ErrorTracker(tmp_path, threshold=2)
        tracker.record("timeout", "connection timeout", source="test")
        pattern = tracker.record("timeout", "connection timeout", source="test")
        assert pattern is not None
        assert pattern.occurrences >= 2

    def test_stats(self, tmp_path):
        tracker = ErrorTracker(tmp_path, threshold=3)
        tracker.record("err1", "msg1")
        tracker.record("err2", "msg2")
        stats = tracker.stats()
        assert stats["total_errors"] >= 2


# ── Procedural Memory ───────────────────────────────────────────────────────

from memory.procedural import ProceduralMemory


class TestProceduralMemory:
    def test_learn_and_find(self, tmp_path):
        mem = ProceduralMemory(tmp_path / "procs.json")
        mem.learn(
            trigger="corriger Orion",
            steps=["lire code", "patcher", "compiler", "tester"],
            verification="health check",
            tags=["orion", "dev"],
        )
        matches = mem.find_matching("corriger Orion code")
        assert len(matches) > 0
        assert "lire code" in matches[0].steps

    def test_reliability(self, tmp_path):
        mem = ProceduralMemory(tmp_path / "procs.json")
        proc = mem.learn("test proc", steps=["a", "b"])
        mem.update_from_experience(proc.id, True)
        mem.update_from_experience(proc.id, True)
        mem.update_from_experience(proc.id, False)
        loaded = mem.get(proc.id)
        assert abs(loaded.reliability - 0.666) < 0.01


# ── Memory Types ─────────────────────────────────────────────────────────────

from memory.errors import ErrorMemory
from memory.decisions import DecisionMemory
from memory.capabilities import CapabilityMemory


class TestErrorMemory:
    def test_record_and_find(self, tmp_path):
        mem = ErrorMemory(tmp_path / "errors.json")
        mem.record("timeout", "connection timeout", solution="increase timeout")
        similar = mem.find_similar("timeout", "connection timeout")
        assert len(similar) > 0
        assert similar[0]["solution"] == "increase timeout"


class TestDecisionMemory:
    def test_record_and_find(self, tmp_path):
        mem = DecisionMemory(tmp_path / "decisions.json")
        mem.record("use Groq", "faster than Ollama", project="Orion")
        related = mem.find_related("Groq performance")
        assert len(related) > 0


class TestCapabilityMemory:
    def test_record_and_assess(self, tmp_path):
        mem = CapabilityMemory(tmp_path / "caps.json")
        mem.record_attempt("chat", True)
        mem.record_attempt("chat", True)
        mem.record_attempt("chat", False)
        assert mem.is_capable("chat", min_score=0.5)
        assessment = mem.get_honest_assessment("chat")
        assert "chat" in assessment.lower()


# ── Security ─────────────────────────────────────────────────────────────────

from core.security import SecurityJournal, RollbackManager, SafeMode


class TestSecurityJournal:
    def test_log_and_read(self, tmp_path):
        journal = SecurityJournal(tmp_path / "security.jsonl")
        journal.log("test_action", RiskLevel.shell_command, approved=True)
        events = journal.recent()
        assert len(events) == 1
        assert events[0].action == "test_action"


class TestRollbackManager:
    def test_backup_and_restore(self, tmp_path):
        backup_dir = tmp_path / "backups"
        rm = RollbackManager(backup_dir, tmp_path)
        original = tmp_path / "test.py"
        original.write_text("original content")
        backup = rm.backup_file(str(original))
        assert backup is not None
        original.write_text("modified content")
        rm.restore_file(backup, str(original))
        assert original.read_text() == "original content"


class TestSafeMode:
    def test_block_dangerous(self, tmp_path):
        sm = SafeMode(state_file=tmp_path / "safe_mode.json")
        sm.activate()
        ok, _ = sm.can_execute(RiskLevel.shell_command)
        assert not ok
        ok, _ = sm.can_execute(RiskLevel.read_only)
        assert ok


# ── Self Improvement ─────────────────────────────────────────────────────────

from core.self_improve import ImprovementBacklog


class TestImprovementBacklog:
    def test_add_and_next(self, tmp_path):
        bl = ImprovementBacklog(tmp_path / "backlog.json")
        bl.add("fix voice", cause="WAV upload broken", priority=2)
        bl.add("improve agent", cause="too passive", priority=5)
        nxt = bl.next_item()
        assert nxt.title == "fix voice"  # priority 2 < 5

    def test_no_duplicates(self, tmp_path):
        bl = ImprovementBacklog(tmp_path / "backlog.json")
        bl.add("fix voice")
        bl.add("fix voice")
        assert len(bl.list_all()) == 1

    def test_lifecycle(self, tmp_path):
        bl = ImprovementBacklog(tmp_path / "backlog.json")
        item = bl.add("test item")
        bl.start(item.id)
        bl.complete(item.id, "done!")
        items = bl.list_all(status="done")
        assert len(items) == 1
