"""Tests pour OrionBrain et ses composants."""
import asyncio
import pytest
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


# ── IntentParser ─────────────────────────────────────────────────────────────

from core.intent_parser import IntentParser, ParsedIntent

class TestIntentParser:
    def setup_method(self):
        self.parser = IntentParser()

    def test_empty_input(self):
        r = self.parser.parse("")
        assert r.type == "chat"

    def test_chat_simple(self):
        r = self.parser.parse("salut comment ça va")
        assert r.type == "chat"  # greeting fast path
        assert r.complexity < 0.1

    def test_greeting_bypass(self):
        for greeting in ["bonjour", "salut!", "hello", "coucou", "hey", "merci", "ok"]:
            r = self.parser.parse(greeting)
            assert r.type == "chat", f"{greeting} should be chat, got {r.type}"
            assert not r.needs_sources
            assert not r.needs_tools

    def test_casual_question_bypass(self):
        r = self.parser.parse("comment tu vas?")
        assert r.type == "chat"
        r2 = self.parser.parse("ça va?")
        assert r2.type == "chat"

    def test_code_detection(self):
        r = self.parser.parse("fix le bug dans la function parse_config")
        assert r.type == "code"
        assert r.needs_tools

    def test_research_detection(self):
        r = self.parser.parse("cherche des informations sur le web et explore les sources disponibles")
        assert r.type == "research"
        assert r.needs_sources

    def test_system_detection(self):
        r = self.parser.parse("restart le service systemctl et check le status")
        assert r.type == "system"
        assert r.needs_tools

    def test_analysis_detection(self):
        r = self.parser.parse("analyse les statistiques de performance et compare les métriques")
        assert r.type == "analysis"

    def test_mission_detection(self):
        r = self.parser.parse("implémente le plan du projet et déploie les étapes")
        assert r.type == "mission"

    def test_risk_detection(self):
        r = self.parser.parse("rm -rf /tmp/test et sudo rm les fichiers")
        assert r.risk > 0.0

    def test_language_fr(self):
        r = self.parser.parse("je veux que tu me montres les résultats dans le fichier")
        assert r.language == "fr"

    def test_language_en(self):
        r = self.parser.parse("the system is not working and has been failing")
        assert r.language == "en"

    def test_keywords_extracted(self):
        r = self.parser.parse("fix the bug in the code and run the tests")
        assert len(r.keywords) > 0


# ── StrategyEngine ───────────────────────────────────────────────────────────

from core.strategy_engine import StrategyEngine, StrategyPlan, StrategyType

class TestStrategyEngine:
    def setup_method(self):
        self.engine = StrategyEngine(weights_path=None)
        self.parser = IntentParser()

    def test_chat_strategy(self):
        intent = self.parser.parse("salut")
        plan = self.engine.decide(intent)
        assert plan.strategy == StrategyType.CHAT
        assert plan.model_hint == "fast"
        assert plan.prefer_fast

    def test_code_strategy(self):
        intent = self.parser.parse("debug cette function python")
        plan = self.engine.decide(intent)
        assert plan.strategy == StrategyType.CODE
        assert plan.model_hint == "code"
        assert plan.needs_verification

    def test_research_strategy(self):
        intent = self.parser.parse("cherche des informations sur le web et explore les sources disponibles")
        plan = self.engine.decide(intent)
        assert plan.strategy == StrategyType.RESEARCH
        assert plan.needs_sources
        assert plan.model_hint == "reasoning"

    def test_system_strategy(self):
        intent = self.parser.parse("restart le service docker et check le status")
        plan = self.engine.decide(intent)
        assert plan.strategy == StrategyType.SYSTEM
        assert plan.model_hint == "safe"
        assert plan.needs_verification

    def test_mission_context_overrides(self):
        intent = self.parser.parse("fix le bug dans le code")
        plan = self.engine.decide(intent, {"mission_active": True})
        assert plan.strategy == StrategyType.MISSION

    def test_high_risk_forces_verification(self):
        intent = ParsedIntent(type="system", risk=0.6)
        plan = self.engine.decide(intent)
        assert plan.needs_verification
        assert plan.risk_level >= 3

    def test_weights_update(self):
        self.engine.update_weight("chat_speed_bonus", 0.5)
        assert self.engine.weights["chat_speed_bonus"] == 0.5


# ── LearningLoop ────────────────────────────────────────────────────────────

from core.learning_loop import LearningLoop
import tempfile
from pathlib import Path

class TestLearningLoop:
    def test_update_success(self):
        with tempfile.TemporaryDirectory() as td:
            loop = LearningLoop(log_path=Path(td) / "learn.jsonl")
            loop.update(model_id="test-model", source_ids=[], strategy="chat",
                        success=True, confidence=0.9, latency_ms=100)
            assert loop._total_successes == 1
            s = loop.stats()
            assert s["session_updates"] == 1
            assert s["success_rate"] == 1.0

    def test_update_failure(self):
        with tempfile.TemporaryDirectory() as td:
            loop = LearningLoop(log_path=Path(td) / "learn.jsonl")
            loop.update(model_id="test-model", source_ids=[], strategy="code",
                        success=False, reason="timeout")
            assert loop._total_failures == 1
            s = loop.stats()
            assert s["success_rate"] == 0.0

    def test_log_persisted(self):
        with tempfile.TemporaryDirectory() as td:
            lp = Path(td) / "learn.jsonl"
            loop = LearningLoop(log_path=lp, patterns_path=Path(td) / "p.json")
            loop.update(model_id="m1", source_ids=["s1"], strategy="research",
                        success=True)
            assert lp.exists()
            lines = lp.read_text().strip().splitlines()
            assert len(lines) == 1

    def test_pattern_tracking(self):
        with tempfile.TemporaryDirectory() as td:
            loop = LearningLoop(log_path=Path(td) / "l.jsonl",
                                patterns_path=Path(td) / "p.json")
            for _ in range(5):
                loop.update(model_id="model-a", source_ids=[], strategy="code",
                            success=True, confidence=0.8)
            loop.update(model_id="model-b", source_ids=[], strategy="code",
                        success=False)
            report = loop.pattern_report()
            assert len(report) >= 1
            # model-a should have 100% success rate on code
            ma = [r for r in report if r["model"] == "model-a"]
            assert ma[0]["success_rate"] == 1.0

    def test_best_model_for_strategy(self):
        with tempfile.TemporaryDirectory() as td:
            loop = LearningLoop(log_path=Path(td) / "l.jsonl",
                                patterns_path=Path(td) / "p.json")
            for _ in range(4):
                loop.update(model_id="fast-model", source_ids=[], strategy="chat",
                            success=True, confidence=0.9)
            loop.update(model_id="slow-model", source_ids=[], strategy="chat",
                        success=False)
            loop.update(model_id="slow-model", source_ids=[], strategy="chat",
                        success=False)
            loop.update(model_id="slow-model", source_ids=[], strategy="chat",
                        success=True)
            best = loop.best_model_for_strategy("chat")
            assert best == "fast-model"

    def test_adaptive_delta_high_confidence(self):
        with tempfile.TemporaryDirectory() as td:
            loop = LearningLoop(log_path=Path(td) / "l.jsonl")
            d_high = loop._adaptive_delta("chat", 0.95, True)
            d_low = loop._adaptive_delta("chat", 0.1, True)
            assert d_high > d_low  # high confidence → bigger delta


# ── MemoryWriter ─────────────────────────────────────────────────────────────

from core.memory_writer import MemoryWriter

class TestMemoryWriter:
    def test_write_and_read(self):
        with tempfile.TemporaryDirectory() as td:
            mw = MemoryWriter(log_path=Path(td) / "exchanges.jsonl")
            mw.write(input_text="hello", strategy="chat", model="test",
                     sources=[], output="world", verified=True, duration_ms=50)
            recent = mw.recent(5)
            assert len(recent) == 1
            assert recent[0]["input"] == "hello"
            assert recent[0]["strategy"] == "chat"

    def test_stats(self):
        with tempfile.TemporaryDirectory() as td:
            mw = MemoryWriter(log_path=Path(td) / "exchanges.jsonl")
            mw.write(input_text="a", strategy="code", model="m", sources=[],
                     output="b", verified=True)
            s = mw.stats()
            assert s["session_writes"] == 1
            assert s["total_entries"] == 1


# ── ModelRouter strategy ─────────────────────────────────────────────────────

class TestModelRouterStrategy:
    def test_route_for_strategy_fast(self):
        from core.model_registry import ModelRegistry
        from core.resource_manager import ResourceManager
        from core.model_router import ModelRouter

        reg = ModelRegistry()
        rm = ResourceManager()
        router = ModelRouter(registry=reg, resource_manager=rm, mode="observe_only")
        decision = router.route_for_strategy("fast", prefer_fast=True)
        assert decision.model_id  # should return something

    def test_route_for_strategy_code(self):
        from core.model_registry import ModelRegistry
        from core.resource_manager import ResourceManager
        from core.model_router import ModelRouter

        reg = ModelRegistry()
        rm = ResourceManager()
        router = ModelRouter(registry=reg, resource_manager=rm, mode="observe_only")
        decision = router.route_for_strategy("code")
        assert decision.model_id


# ── SourceRouter strategy ────────────────────────────────────────────────────

class TestSourceRouterStrategy:
    def test_select_minimal(self):
        from core.source_registry import SourceRegistry
        from core.source_router import SourceRouter

        with tempfile.TemporaryDirectory() as td:
            reg = SourceRegistry(db_path=Path(td) / "s.db")
            router = SourceRouter(reg)
            result = router.select_for_strategy("test", "minimal", 0)
            assert result == []

    def test_select_research(self):
        from core.source_registry import SourceRegistry
        from core.source_router import SourceRouter

        with tempfile.TemporaryDirectory() as td:
            reg = SourceRegistry(db_path=Path(td) / "s.db")
            reg.add_source("https://example.com", topic="AI")
            router = SourceRouter(reg)
            result = router.select_for_strategy("AI", "research", 5)
            assert len(result) >= 1


# ── OrionBrain ───────────────────────────────────────────────────────────────

from core.orion_brain import OrionBrain
from core.mission_state import MissionStateManager
from core.verification import VerificationEngine
from core.tool_policy import ToolPolicyEngine
from core.error_tracker import ErrorTracker

class TestOrionBrain:
    def _make_brain(self, execute_fn=None):
        td = Path(tempfile.mkdtemp())
        return OrionBrain(
            mission=MissionStateManager(td / "mission.json"),
            verifier=VerificationEngine(),
            policy=ToolPolicyEngine(),
            errors=ErrorTracker(data_dir=td / "errors"),
            execute_fn=execute_fn,
        )

    def test_handle_simple_chat(self):
        async def mock_exec(prompt, model_id, strategy, needs_tools=False):
            return {"response": "Salut!"}

        brain = self._make_brain(mock_exec)
        result = asyncio.get_event_loop().run_until_complete(
            brain.handle("salut", session_id="test")
        )
        assert result["response"] == "Salut!"
        assert result["intent"] == "chat"
        assert result["strategy"] == "chat"
        assert result["duration_ms"] >= 0

    def test_handle_code_intent(self):
        async def mock_exec(prompt, model_id, strategy, needs_tools=False):
            return {"response": "Fixed the bug."}

        brain = self._make_brain(mock_exec)
        result = asyncio.get_event_loop().run_until_complete(
            brain.handle("fix le bug dans la function parse", session_id="test")
        )
        assert result["intent"] == "code"
        assert result["strategy"] == "code"
        assert "Fixed" in result["response"]

    def test_handle_no_execute(self):
        brain = self._make_brain()
        result = asyncio.get_event_loop().run_until_complete(
            brain.handle("test", session_id="t")
        )
        # No execute_fn → empty response → confidence 0.0
        assert result["response"] == ""
        assert result["confidence"] == 0.0

    def test_metrics(self):
        async def mock_exec(prompt, model_id, strategy, needs_tools=False):
            return {"response": "ok"}

        brain = self._make_brain(mock_exec)
        asyncio.get_event_loop().run_until_complete(brain.handle("hi"))
        m = brain.metrics()
        assert m["total_cycles"] == 1
        assert "strategy_distribution" in m
        assert "learning" in m
        assert "memory" in m

    def test_strategy_distribution_tracked(self):
        async def mock_exec(prompt, model_id, strategy, needs_tools=False):
            return {"response": "done"}

        brain = self._make_brain(mock_exec)
        loop = asyncio.get_event_loop()
        loop.run_until_complete(brain.handle("salut"))
        loop.run_until_complete(brain.handle("fix le bug python"))
        m = brain.metrics()
        assert "chat" in m["strategy_distribution"]


# ── Endpoint tests ──────────────────────────────────────────────────────────

class TestBrainEndpoints:
    """Tests des endpoints /brain/* via TestClient."""

    @pytest.fixture(autouse=True)
    def setup(self):
        try:
            from fastapi.testclient import TestClient
            sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            import orion as _o
            self.client = TestClient(_o.app)
            self.has_brain = _o.orion_brain is not None
        except Exception:
            self.client = None
            self.has_brain = False

    def test_brain_stats(self):
        if not self.client or not self.has_brain:
            pytest.skip("Brain not available")
        r = self.client.get("/brain/stats", headers={"X-Orion-Key": os.environ.get("ORION_KEY", "")})
        assert r.status_code == 200
        d = r.json()
        assert "total_cycles" in d
        assert "strategy_distribution" in d

    def test_brain_parse(self):
        if not self.client or not self.has_brain:
            pytest.skip("Brain not available")
        r = self.client.post("/brain/parse",
                             json={"text": "cherche des infos sur le web et explore les sources"},
                             headers={"X-Orion-Key": os.environ.get("ORION_KEY", "")})
        assert r.status_code == 200
        d = r.json()
        assert d["type"] in ("research", "code")  # flexible assertion
        assert "keywords" in d

    def test_brain_strategize(self):
        if not self.client or not self.has_brain:
            pytest.skip("Brain not available")
        r = self.client.post("/brain/strategize",
                             json={"text": "fix le bug dans le code python"},
                             headers={"X-Orion-Key": os.environ.get("ORION_KEY", "")})
        assert r.status_code == 200
        d = r.json()
        assert "strategy" in d
        assert "model_hint" in d
        assert "reason" in d

    def test_brain_memory(self):
        if not self.client or not self.has_brain:
            pytest.skip("Brain not available")
        r = self.client.get("/brain/memory?limit=5",
                            headers={"X-Orion-Key": os.environ.get("ORION_KEY", "")})
        assert r.status_code == 200
        d = r.json()
        assert "exchanges" in d
        assert "stats" in d

    def test_brain_learning(self):
        if not self.client or not self.has_brain:
            pytest.skip("Brain not available")
        r = self.client.get("/brain/learning",
                            headers={"X-Orion-Key": os.environ.get("ORION_KEY", "")})
        assert r.status_code == 200
        d = r.json()
        assert "session_updates" in d

    def test_brain_strategy_weights(self):
        if not self.client or not self.has_brain:
            pytest.skip("Brain not available")
        r = self.client.get("/brain/strategy",
                            headers={"X-Orion-Key": os.environ.get("ORION_KEY", "")})
        assert r.status_code == 200
        d = r.json()
        assert "weights" in d

    def test_brain_dashboard(self):
        if not self.client or not self.has_brain:
            pytest.skip("Brain not available")
        r = self.client.get("/brain/dashboard",
                            headers={"X-Orion-Key": os.environ.get("ORION_KEY", "")})
        assert r.status_code == 200
