"""
tests/test_intelligence.py — Tests du système Model + Source Intelligence.

Couvre: adapters, registry, resource_manager, benchmark, router, scout, installer,
source_registry, source_checker, source_scoring, source_router, source_monitor,
dataset_collector, et les endpoints /models + /sources.
"""
import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ── Model Adapters ───────────────────────────────────────────────────────────

class TestModelAdapters:
    def test_model_response_ok(self):
        from core.model_adapters.base import ModelResponse
        r = ModelResponse(text="hello", provider="test", model="m1")
        assert r.ok
        assert r.to_dict()["text"] == "hello"

    def test_model_response_error(self):
        from core.model_adapters.base import ModelResponse
        r = ModelResponse(error="boom")
        assert not r.ok

    def test_model_response_tool_calls(self):
        from core.model_adapters.base import ModelResponse
        r = ModelResponse(tool_calls=[{"name": "test"}])
        assert r.ok

    @pytest.mark.asyncio
    async def test_ollama_adapter_generate(self):
        from core.model_adapters.ollama_adapter import OllamaAdapter
        mock = AsyncMock()
        mock.generate = AsyncMock(return_value="bonjour")
        adapter = OllamaAdapter(mock)
        resp = await adapter.generate("hello", model="test")
        assert resp.ok
        assert resp.text == "bonjour"
        assert resp.provider == "ollama"

    @pytest.mark.asyncio
    async def test_ollama_adapter_error(self):
        from core.model_adapters.ollama_adapter import OllamaAdapter
        mock = AsyncMock()
        mock.generate = AsyncMock(side_effect=RuntimeError("down"))
        adapter = OllamaAdapter(mock)
        resp = await adapter.generate("hello", model="test")
        assert not resp.ok
        assert "RuntimeError" in resp.error

    @pytest.mark.asyncio
    async def test_groq_adapter_generate(self):
        from core.model_adapters.groq_adapter import GroqAdapter
        mock = AsyncMock()
        mock.generate = AsyncMock(return_value="groq ok")
        adapter = GroqAdapter(mock)
        resp = await adapter.generate("test", model="llama-3.3")
        assert resp.ok
        assert resp.provider == "groq"

    @pytest.mark.asyncio
    async def test_cerebras_adapter_generate(self):
        from core.model_adapters.cerebras_adapter import CerebrasAdapter
        mock = AsyncMock()
        mock.chat_with_tools = AsyncMock(return_value={"content": "cerebras ok", "tool_calls": []})
        adapter = CerebrasAdapter(mock)
        resp = await adapter.generate("test")
        assert resp.ok
        assert resp.provider == "cerebras"

    def test_adapter_estimate_tokens(self):
        from core.model_adapters.base import ModelAdapter
        class Dummy(ModelAdapter):
            provider = "test"
            async def generate(self, *a, **k): pass
            async def chat_with_tools(self, *a, **k): pass
            async def list_models(self): return []
            def is_available(self): return True
        d = Dummy()
        assert d._estimate_tokens("hello world") >= 1


# ── Model Registry ───────────────────────────────────────────────────────────

class TestModelRegistry:
    def test_load_and_query(self, tmp_path):
        from core.model_registry import ModelRegistry, ModelSpec
        p = tmp_path / "reg.json"
        p.write_text(json.dumps({"version": "1", "models": [
            {"id": "m1", "provider": "ollama", "type": "code", "installed": True,
             "enabled": True, "strengths": ["code", "debug"]},
            {"id": "m2", "provider": "groq", "type": "general", "installed": True,
             "enabled": False, "strengths": ["chat"]},
        ]}))
        reg = ModelRegistry(p)
        assert len(reg.all()) == 2
        assert reg.get("m1").type == "code"
        assert len(reg.enabled()) == 1
        assert len(reg.by_type("code")) == 1
        assert len(reg.by_provider("groq")) == 1

    def test_add_and_remove(self, tmp_path):
        from core.model_registry import ModelRegistry, ModelSpec
        p = tmp_path / "reg.json"
        p.write_text('{"version":"1","models":[]}')
        reg = ModelRegistry(p)
        spec = ModelSpec({"id": "new", "provider": "ollama"})
        assert reg.add(spec)
        assert reg.get("new") is not None
        assert reg.remove("new")
        assert reg.get("new") is None

    def test_set_score(self, tmp_path):
        from core.model_registry import ModelRegistry, ModelSpec
        p = tmp_path / "reg.json"
        p.write_text(json.dumps({"version": "1", "models": [
            {"id": "m1", "provider": "ollama", "score": 0.0},
        ]}))
        reg = ModelRegistry(p)
        reg.set_score("m1", 0.85)
        assert reg.get("m1").score == 0.85
        assert reg.get("m1").last_tested is not None

    def test_stats(self, tmp_path):
        from core.model_registry import ModelRegistry
        p = tmp_path / "reg.json"
        p.write_text(json.dumps({"version": "1", "models": [
            {"id": "m1", "provider": "ollama", "installed": True, "enabled": True},
            {"id": "m2", "provider": "groq", "installed": True, "enabled": False},
        ]}))
        reg = ModelRegistry(p)
        s = reg.stats()
        assert s["total"] == 2
        assert s["installed"] == 2
        assert s["enabled"] == 1


# ── Resource Manager ─────────────────────────────────────────────────────────

class TestResourceManager:
    def test_get_current_resources(self):
        from core.resource_manager import ResourceManager
        rm = ResourceManager()
        res = rm.get_current_resources()
        assert res.ram_total_gb > 0
        assert res.cpu_count > 0
        assert res.to_dict()["cpu_count"] > 0

    def test_can_run_model_cloud(self):
        from core.resource_manager import ResourceManager
        from core.model_registry import ModelSpec
        rm = ResourceManager()
        spec = ModelSpec({"id": "cloud", "local": False})
        result = rm.can_run_model(spec)
        assert result["can_run"] is True
        assert result["device"] == "cloud"

    def test_can_run_model_local(self):
        from core.resource_manager import ResourceManager
        from core.model_registry import ModelSpec
        rm = ResourceManager()
        spec = ModelSpec({"id": "small", "local": True, "ram_required_gb": 0.1})
        result = rm.can_run_model(spec)
        assert result["can_run"] is True


# ── Model Router ─────────────────────────────────────────────────────────────

class TestModelRouter:
    def test_route_returns_decision(self, tmp_path):
        from core.model_registry import ModelRegistry
        from core.resource_manager import ResourceManager
        from core.model_router import ModelRouter
        p = tmp_path / "reg.json"
        p.write_text(json.dumps({"version": "1", "models": [
            {"id": "m1", "provider": "ollama", "type": "code", "installed": True,
             "enabled": True, "local": True, "strengths": ["code"], "score": 0.8,
             "ram_required_gb": 1},
            {"id": "m2", "provider": "groq", "type": "general", "installed": True,
             "enabled": True, "local": False, "strengths": ["chat", "general"],
             "score": 0.6, "ram_required_gb": 0},
        ]}))
        reg = ModelRegistry(p)
        rm = ResourceManager()
        router = ModelRouter(reg, rm, mode="observe_only", log_path=tmp_path / "log.jsonl")
        d = router.route("code")
        assert d.model_id == "m1"
        assert d.provider == "ollama"

    def test_route_fallbacks(self, tmp_path):
        from core.model_registry import ModelRegistry
        from core.resource_manager import ResourceManager
        from core.model_router import ModelRouter
        p = tmp_path / "reg.json"
        p.write_text(json.dumps({"version": "1", "models": [
            {"id": "m1", "provider": "ollama", "installed": True, "enabled": True,
             "strengths": ["code"], "score": 0.9, "ram_required_gb": 1},
            {"id": "m2", "provider": "groq", "installed": True, "enabled": True,
             "strengths": ["general"], "score": 0.5, "ram_required_gb": 0},
        ]}))
        reg = ModelRegistry(p)
        router = ModelRouter(reg, ResourceManager(), mode="observe_only",
                             log_path=tmp_path / "log.jsonl")
        d = router.route("code")
        assert len(d.fallbacks) >= 1

    @pytest.mark.asyncio
    async def test_route_and_generate_observe_mode(self, tmp_path):
        from core.model_registry import ModelRegistry
        from core.resource_manager import ResourceManager
        from core.model_router import ModelRouter
        p = tmp_path / "reg.json"
        p.write_text(json.dumps({"version": "1", "models": [
            {"id": "m1", "provider": "ollama", "installed": True, "enabled": True,
             "strengths": ["general"], "ram_required_gb": 1},
        ]}))
        reg = ModelRegistry(p)
        router = ModelRouter(reg, ResourceManager(), mode="observe_only",
                             log_path=tmp_path / "log.jsonl")
        resp = await router.route_and_generate("general", "test prompt")
        assert resp.error == "observe_only mode"


# ── Model Benchmark ──────────────────────────────────────────────────────────

class TestModelBenchmark:
    @pytest.mark.asyncio
    async def test_run_benchmark(self, tmp_path):
        from core.model_benchmark import ModelBenchmark
        from core.model_adapters.base import ModelResponse

        class FakeAdapter:
            provider = "fake"
            async def generate(self, prompt, model="", system="", timeout=30, options=None):
                return ModelResponse(text="def reverse(lst): return lst[::-1]",
                                     provider="fake", model=model, latency_ms=100)
        mb = ModelBenchmark(
            benchmarks_path=tmp_path / "bench.jsonl",
            performance_path=tmp_path / "perf.jsonl",
        )
        result = await mb.run_benchmark(FakeAdapter(), "fake_model")
        assert result.global_score > 0
        assert len(result.details) > 0
        assert (tmp_path / "bench.jsonl").exists()

    def test_log_performance(self, tmp_path):
        from core.model_benchmark import ModelBenchmark
        mb = ModelBenchmark(
            benchmarks_path=tmp_path / "bench.jsonl",
            performance_path=tmp_path / "perf.jsonl",
        )
        mb.log_performance("m1", "ollama", "chat", 500, True)
        assert (tmp_path / "perf.jsonl").exists()
        stats = mb.get_performance_stats("m1")
        assert stats["samples"] == 1


# ── Source Registry ──────────────────────────────────────────────────────────

class TestSourceRegistry:
    def test_add_and_get(self, tmp_path):
        from core.source_registry import SourceRegistry
        reg = SourceRegistry(tmp_path / "sources.db")
        assert reg.available
        sid = reg.add_source("https://example.com", topic="test", category="ref")
        assert sid is not None
        src = reg.get_source(sid)
        assert src is not None
        assert src.url == "https://example.com"
        assert src.topic == "test"

    def test_deduplicate(self, tmp_path):
        from core.source_registry import SourceRegistry
        reg = SourceRegistry(tmp_path / "sources.db")
        s1 = reg.add_source("https://example.com")
        s2 = reg.add_source("https://example.com")
        assert s1 == s2

    def test_search(self, tmp_path):
        from core.source_registry import SourceRegistry
        reg = SourceRegistry(tmp_path / "sources.db")
        reg.add_source("https://github.com", topic="code")
        reg.add_source("https://arxiv.org", topic="science")
        results = reg.search_sources(topic="code")
        assert len(results) == 1
        assert results[0].url == "https://github.com"

    def test_update_and_disable(self, tmp_path):
        from core.source_registry import SourceRegistry
        reg = SourceRegistry(tmp_path / "sources.db")
        sid = reg.add_source("https://test.com")
        assert reg.update_source(sid, trust_score=0.9)
        src = reg.get_source(sid)
        assert src.trust_score == 0.9
        assert reg.disable_source(sid)
        src = reg.get_source(sid)
        assert src.active == 0

    def test_stats(self, tmp_path):
        from core.source_registry import SourceRegistry
        reg = SourceRegistry(tmp_path / "sources.db")
        reg.add_source("https://a.com")
        reg.add_source("https://b.onion", network="onion")
        s = reg.stats()
        assert s["total"] == 2
        assert s["active"] == 2

    def test_import_seeds(self, tmp_path):
        from core.source_registry import SourceRegistry
        reg = SourceRegistry(tmp_path / "sources.db")
        seeds = tmp_path / "seeds.json"
        seeds.write_text(json.dumps([
            {"url": "https://seed1.com", "topic": "tech"},
            {"url": "https://seed2.com", "topic": "ai"},
        ]))
        added = reg.import_seeds(seeds)
        assert added == 2


# ── Source Scoring ───────────────────────────────────────────────────────────

class TestSourceScoring:
    def test_compute_global_score(self):
        from core.source_scoring import compute_global_score
        score = compute_global_score(0.9, 0.8, 0.7, 0.9, 0.1)
        assert 0 < score < 1

    def test_update_after_usage(self, tmp_path):
        from core.source_registry import SourceRegistry
        from core.source_scoring import SourceScoring
        reg = SourceRegistry(tmp_path / "sources.db")
        sid = reg.add_source("https://test.com")
        scoring = SourceScoring(reg, tmp_path / "usage.jsonl")
        scoring.update_after_usage(sid, useful=True)
        src = reg.get_source(sid)
        assert src.utility_score > 0.5

    def test_update_after_check_dead(self, tmp_path):
        from core.source_registry import SourceRegistry
        from core.source_scoring import SourceScoring
        reg = SourceRegistry(tmp_path / "sources.db")
        sid = reg.add_source("https://dead.com")
        scoring = SourceScoring(reg, tmp_path / "usage.jsonl")
        scoring.update_after_check(sid, alive=False)
        src = reg.get_source(sid)
        assert src.availability_score < 0.5


# ── Source Router ────────────────────────────────────────────────────────────

class TestSourceRouter:
    def test_find_sources(self, tmp_path):
        from core.source_registry import SourceRegistry
        from core.source_router import SourceRouter
        reg = SourceRegistry(tmp_path / "sources.db")
        reg.add_source("https://github.com", topic="code", trust_score=0.9)
        reg.add_source("https://arxiv.org", topic="science", trust_score=0.8)
        router = SourceRouter(reg)
        results = router.find_sources_for_mission("code")
        assert len(results) >= 1
        assert results[0].url == "https://github.com"


# ── Source Scout ─────────────────────────────────────────────────────────────

class TestSourceScout:
    def test_extract_urls(self, tmp_path):
        from core.source_registry import SourceRegistry
        from core.source_scout import SourceScout
        reg = SourceRegistry(tmp_path / "sources.db")
        scout = SourceScout(reg)
        urls = scout.extract_urls("Check https://example.com and https://test.org/page")
        assert len(urls) == 2

    def test_normalize_url(self, tmp_path):
        from core.source_registry import SourceRegistry
        from core.source_scout import SourceScout
        reg = SourceRegistry(tmp_path / "sources.db")
        scout = SourceScout(reg)
        assert scout.normalize_url("https://test.com/page/") == "https://test.com/page"

    def test_deduplicate(self, tmp_path):
        from core.source_registry import SourceRegistry
        from core.source_scout import SourceScout
        reg = SourceRegistry(tmp_path / "sources.db")
        scout = SourceScout(reg)
        unique = scout.deduplicate_sources([
            "https://a.com/", "https://a.com/", "https://b.com",
        ])
        assert len(unique) == 2


# ── Dataset Collector ────────────────────────────────────────────────────────

class TestDatasetCollector:
    def test_log_chat(self, tmp_path):
        from core.dataset_collector import DatasetCollector
        dc = DatasetCollector(tmp_path / "dataset")
        dc.log_chat("hello", "world", "test_model")
        path = tmp_path / "dataset" / "chat.jsonl"
        assert path.exists()
        data = json.loads(path.read_text().strip())
        assert data["input"] == "hello"
        assert data["validated"] is True

    def test_skip_invalid(self, tmp_path):
        from core.dataset_collector import DatasetCollector
        dc = DatasetCollector(tmp_path / "dataset")
        dc.log_chat("", "", "m")  # vide = skip
        dc.log_chat("a", "b", "m", validated=False)  # non validé = skip
        path = tmp_path / "dataset" / "chat.jsonl"
        assert not path.exists()

    def test_stats(self, tmp_path):
        from core.dataset_collector import DatasetCollector
        dc = DatasetCollector(tmp_path / "dataset")
        dc.log_chat("a", "b", "m")
        dc.log_code("a", "code", "python", "m")
        s = dc.stats()
        assert s["chat"] == 1
        assert s["code"] == 1
        assert s["total"] >= 2


# ── Endpoints (via TestClient) ───────────────────────────────────────────────

class TestEndpoints:
    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch):
        import orion as orion_mod
        monkeypatch.setattr(orion_mod, "REQUIRE_KEY_FOR_SENSITIVE", False)
        monkeypatch.setattr(orion_mod, "ORION_API_KEY", "")
        self.client = __import__("fastapi.testclient", fromlist=["TestClient"]).TestClient(
            orion_mod.app, raise_server_exceptions=False,
        )

    def test_models_list(self):
        r = self.client.get("/models")
        if r.status_code == 503:
            pytest.skip("ModelRegistry non disponible")
        assert r.status_code == 200
        data = r.json()
        assert "models" in data
        assert "stats" in data

    def test_models_stats(self):
        r = self.client.get("/models/stats")
        if r.status_code == 503:
            pytest.skip("ModelRegistry non disponible")
        assert r.status_code == 200

    def test_models_route(self):
        r = self.client.post("/models/route", json={"task_type": "code"})
        if r.status_code == 503:
            pytest.skip("ModelRouter non disponible")
        assert r.status_code == 200
        data = r.json()
        assert "model_id" in data

    def test_models_resources(self):
        r = self.client.get("/models/resources")
        if r.status_code == 503:
            pytest.skip("ResourceManager non disponible")
        assert r.status_code == 200
        data = r.json()
        assert "ram_total_gb" in data

    def test_sources_list(self):
        r = self.client.get("/sources")
        if r.status_code == 503:
            pytest.skip("SourceRegistry non disponible")
        assert r.status_code == 200
        data = r.json()
        assert "sources" in data
        assert "stats" in data

    def test_sources_add(self):
        r = self.client.post("/sources/add", json={"url": "https://test-endpoint.com"})
        if r.status_code == 503:
            pytest.skip("SourceRegistry non disponible")
        assert r.status_code == 200
        assert r.json().get("ok") is True

    def test_sources_find(self):
        r = self.client.post("/sources/find", json={"topic": "technology"})
        if r.status_code == 503:
            pytest.skip("SourceRouter non disponible")
        assert r.status_code == 200

    def test_models_dashboard(self):
        r = self.client.get("/models/dashboard")
        assert r.status_code == 200

    def test_sources_dashboard(self):
        r = self.client.get("/sources/dashboard")
        assert r.status_code == 200
