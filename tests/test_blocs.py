"""
Tests complémentaires des blocs Orion v3.
"""
import asyncio
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import orion as orion_mod


def test_vision_llava_absent_returns_503(monkeypatch):
    async def _models():
        return ["llama3:latest"]

    monkeypatch.setattr(orion_mod.client, "list_models", _models)
    monkeypatch.setattr(orion_mod, "REQUIRE_KEY_FOR_SENSITIVE", False)
    monkeypatch.setattr(orion_mod, "ORION_API_KEY", "")
    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    r = client.post(
        "/vision",
        json={"session_id": "s1", "prompt": "test", "image_base64": "aGVsbG8="},
    )
    assert r.status_code == 503
    assert "vision" in r.text.lower() or "disponible" in r.text.lower()


def test_vision_image_trop_grande_returns_413(monkeypatch):
    monkeypatch.setattr(orion_mod, "_VISION_MAX_B64", 10)
    monkeypatch.setattr(orion_mod, "REQUIRE_KEY_FOR_SENSITIVE", False)
    monkeypatch.setattr(orion_mod, "ORION_API_KEY", "")
    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    r = client.post(
        "/vision",
        json={"session_id": "s1", "prompt": "test", "image_base64": "x" * 11},
    )
    assert r.status_code == 413


def test_desktop_coords_hors_ecran_422(monkeypatch):
    class _PyAuto:
        @staticmethod
        def moveTo(*_args, **_kwargs):
            return None

    monkeypatch.setattr(orion_mod, "DESKTOP_AVAILABLE", True)
    monkeypatch.setattr(orion_mod, "pyautogui", _PyAuto())
    monkeypatch.setattr(orion_mod, "_desktop_screen_size", lambda: (100, 100))
    monkeypatch.setattr(orion_mod, "ORION_API_KEY", "secret")
    monkeypatch.setattr(orion_mod, "ORION_REQUIRE_APPROVAL", False)
    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    r = client.post(
        "/desktop/move",
        headers={"X-Orion-Key": "secret"},
        json={"x": 120, "y": 10, "duration": 0.1},
    )
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_agent_step_timeout(monkeypatch, tmp_path):
    from agent.loop import AgentLoop
    from agent.task import AgentTask, TaskStore

    async def _gen(_model, _prompt, timeout=0):
        return "OUI"

    store = TaskStore(tmp_path / "tasks")
    loop = AgentLoop(
        store=store,
        generate_fn=_gen,
        planner_model="planner",
        executor_model="executor",
        reviewer_model="reviewer",
        workdir=Path("/tmp"),
    )

    async def _slow_step(_step: str) -> str:
        await asyncio.sleep(1.2)
        return "slow"

    monkeypatch.setattr("agent.loop.ORION_AGENT_STEP_TIMEOUT", 1)
    monkeypatch.setattr(loop, "_execute_step", _slow_step)
    task = AgentTask(goal="timeout", steps=["CHAT: hello"], max_retries=1)
    store.save(task)
    await loop.start(task)

    for _ in range(40):
        if not loop.is_running(task.id):
            break
        await asyncio.sleep(0.1)

    saved = store.load(task.id)
    assert saved is not None
    assert saved.status == "failed"
    assert saved.error == "Critères de fin non validés"
    assert any("TIMEOUT (1s)" in r for r in saved.results)


def test_agent_sse_stream():
    from agent.loop import get_progress_queue

    task_id = "sse_test_task"
    q = get_progress_queue(task_id)
    q.put_nowait({"type": "done", "task_id": task_id})
    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    with client.stream("GET", f"/agent/{task_id}/stream") as r:
        assert r.status_code == 200
        body = ""
        for chunk in r.iter_text():
            body += chunk
            if '"type": "done"' in body or '"type":"done"' in body:
                break
    assert "done" in body


def test_agent_tools_route_reachable():
    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    r = client.get("/agent/tools")
    assert r.status_code == 200
    data = r.json()
    assert "tools" in data
    assert isinstance(data["tools"], list)


@pytest.mark.asyncio
async def test_agent_browse_web_refuse_localhost():
    from agent.tools import _tool_browse_web

    out = await _tool_browse_web({"url": "http://127.0.0.1:11434/api/tags"})
    assert out.startswith("REFUSÉ browse_web:")


def test_agent_ask_scope_guard():
    from agent.loop import _is_allowed_ask_question

    assert _is_allowed_ask_question("Quelle est ta vision produit ?")
    assert _is_allowed_ask_question("Tes contraintes éthiques et tes priorités ?")
    assert not _is_allowed_ask_question("Quel fichier veux-tu que je lise ?")
    assert not _is_allowed_ask_question("Donne-moi le chemin exact du dossier")


def test_conv_store_add_and_search(tmp_path):
    from memory.store import ConversationStore

    store = ConversationStore(tmp_path / "conv.db")
    assert store.available
    assert store.add_exchange("sess1", "user", "bonjour monde", "llama3", 2)
    assert store.add_exchange("sess1", "assistant", "salut", "llama3", 1)
    hist = store.get_history("sess1", limit=10)
    assert len(hist) == 2
    results = store.search_fulltext("bonjour", limit=5)
    assert results
    stats = store.stats()
    assert stats.get("available") is True
    assert stats.get("exchanges", 0) >= 2


def test_nlp_parser_periodic():
    parser = orion_mod.NLPScheduleParser()
    p = parser.parse("chaque 2 heures")
    assert p["type"] == "periodic"
    assert p["interval_sec"] == 7200


def test_nlp_parser_daily():
    parser = orion_mod.NLPScheduleParser()
    p = parser.parse("tous les jours à 9:30")
    assert p["type"] == "daily"
    assert p["run_at"] == "09:30"


def test_feedback_endpoint(monkeypatch, tmp_path):
    log = tmp_path / "feedback.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.touch()
    monkeypatch.setattr(orion_mod, "FEEDBACK_LOG", log)
    monkeypatch.setattr(orion_mod, "routing_scoreboard", orion_mod.RoutingScoreBoard())
    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    r = client.post(
        "/feedback",
        json={
            "session_id": "s1",
            "exchange_id": "x1",
            "score": 1,
            "route_key": "code",
            "model_used": "codellama",
            "comment": "ok",
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "recorded"
    assert "score_avg" in body
    lines = log.read_text(encoding="utf-8").strip().splitlines()
    assert lines and json.loads(lines[-1])["route_key"] == "code"


def test_goals_crud(monkeypatch, tmp_path):
    from agent.goals import GoalStore

    monkeypatch.setattr(orion_mod, "goal_store", GoalStore(tmp_path / "goals.json"))
    monkeypatch.setattr(orion_mod, "ORION_API_KEY", "secret")
    client = TestClient(orion_mod.app, raise_server_exceptions=False)

    c = client.post("/goals", json={"title": "G1", "description": "desc"})
    assert c.status_code == 200
    gid = c.json()["id"]

    u = client.patch(f"/goals/{gid}", json={"progress_pct": 42, "status": "paused"})
    assert u.status_code == 200
    assert u.json()["progress_pct"] == 42

    n = client.post(f"/goals/{gid}/notes", json={"note": "note1"})
    assert n.status_code == 200
    t = client.post(f"/goals/{gid}/tasks", json={"task_id": "task_1"})
    assert t.status_code == 200

    g = client.get(f"/goals/{gid}")
    assert g.status_code == 200
    data = g.json()
    assert data["notes"]
    assert "task_1" in data["linked_tasks"]

    d = client.delete(f"/goals/{gid}", headers={"X-Orion-Key": "secret"})
    assert d.status_code == 200
    assert d.json()["deleted"] is True


@pytest.mark.asyncio
async def test_self_doctor_check_ollama(monkeypatch):
    class _FailClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, _url):
            raise RuntimeError("down")

    monkeypatch.setattr(orion_mod.httpx, "AsyncClient", lambda timeout=5: _FailClient())
    res = await orion_mod.self_doctor.check_ollama()
    assert res["ok"] is False
    assert res["severity"] == "critical"

@pytest.mark.asyncio
async def test_self_doctor_diagnose_cache(monkeypatch):
    sd = orion_mod.OrionSelfDoctor()
    sd._cache_ttl_sec = 30
    calls = {"n": 0}

    async def _ok():
        calls["n"] += 1
        return {"ok": True, "name": "x", "message": "ok", "severity": "info"}

    monkeypatch.setattr(sd, "check_ollama", _ok)
    monkeypatch.setattr(sd, "check_disk_space", _ok)
    monkeypatch.setattr(sd, "check_memory_db", _ok)
    monkeypatch.setattr(sd, "check_agent_stuck", _ok)
    monkeypatch.setattr(sd, "check_error_rate", _ok)
    monkeypatch.setattr(sd, "check_kill_switch", _ok)
    monkeypatch.setattr(sd, "check_models", _ok)
    monkeypatch.setattr(sd, "check_runtime_pressure", _ok)
    monkeypatch.setattr(sd, "check_ollama_tunnel", _ok)

    a = await sd.diagnose()
    b = await sd.diagnose()
    assert len(a) == 9
    assert len(b) == 9
    assert calls["n"] == 9


@pytest.mark.asyncio
async def test_cache_hit_evite_appel_ollama(monkeypatch):
    class _Resp:
        def __init__(self, txt: str):
            self._txt = txt

        def raise_for_status(self):
            return None

        def json(self):
            return {"response": self._txt}

    class _Http:
        def __init__(self):
            self.calls = 0

        async def post(self, _path, timeout=0, json=None):
            self.calls += 1
            return _Resp("ok-cache")

    oc = orion_mod.OrionResponseCache(max_entries=50, ttl_sec=3600)
    c = orion_mod.OllamaClient(
        base_url="http://127.0.0.1:11434",
        read_timeout=60,
        connect_timeout=5,
        cache=oc,
    )
    h = _Http()
    monkeypatch.setattr(c, "_http_client", lambda: h)
    a = await c.generate("m1", "prompt stable", timeout=5)
    b = await c.generate("m1", "prompt stable", timeout=5)
    assert a == "ok-cache"
    assert b == "ok-cache"
    assert h.calls == 1


@pytest.mark.asyncio
async def test_health_cache_evite_double_list_models(monkeypatch):
    calls = {"n": 0}

    async def _models():
        calls["n"] += 1
        return ["llama3:latest"]

    monkeypatch.setattr(orion_mod.client, "list_models", _models)
    monkeypatch.setattr(orion_mod, "ORION_HEALTH_CACHE_SEC", 5)
    orion_mod._HEALTH_CACHE["ts"] = 0.0
    orion_mod._HEALTH_CACHE["session_id"] = ""
    orion_mod._HEALTH_CACHE["payload"] = None

    a = await orion_mod.health(None)
    b = await orion_mod.health(None)

    assert a["ollama"] is True
    assert b["ollama"] is True
    assert calls["n"] == 1


def test_agent_tool_parse_json_payload():
    from agent.loop import _parse_tool_call

    name, params = _parse_tool_call('read_file {"path":"/home/alex/Orion/orion.py"}')
    assert name == "read_file"
    assert params["path"].endswith("/orion.py")


def test_agent_state_routes_set_get(monkeypatch, tmp_path):
    import agent.tools as tmod

    monkeypatch.setattr(tmod, "_WATCH_STATE_FILE", tmp_path / "agent_state.json")
    monkeypatch.setattr(orion_mod, "ORION_API_KEY", "secret")
    monkeypatch.setattr(orion_mod, "ORION_REQUIRE_APPROVAL", False)
    client = TestClient(orion_mod.app, raise_server_exceptions=False)

    s = client.post(
        "/agent/state",
        headers={"X-Orion-Key": "secret"},
        json={"key": "mode", "value": "audit"},
    )
    assert s.status_code == 200
    assert s.json()["saved"] is True

    g = client.get("/agent/state", headers={"X-Orion-Key": "secret"})
    assert g.status_code == 200
    assert g.json().get("mode") == "audit"


@pytest.mark.asyncio
async def test_agent_verify_reviewer_failure_returns_false(tmp_path):
    from agent.loop import AgentLoop
    from agent.task import TaskStore

    async def _boom(*_args, **_kwargs):
        raise RuntimeError("llm down")

    loop = AgentLoop(
        store=TaskStore(tmp_path / "tasks"),
        generate_fn=_boom,
        planner_model="p",
        executor_model="e",
        reviewer_model="r",
        workdir=Path("/tmp"),
    )
    ok = await loop._verify("CHAT: bonjour", "réponse locale")
    assert ok is False


@pytest.mark.asyncio
async def test_tool_registry_blocks_unsafe_by_default(monkeypatch):
    from agent.tools import get_registry
    import agent.tools as tmod

    monkeypatch.setattr(tmod, "ORION_AGENT_ALLOW_UNSAFE_TOOLS", False)
    reg = get_registry()
    r = await reg.call("run_shell", {"cmd": "ls"})
    assert r["ok"] is False
    assert "non-safe" in r["error"]
