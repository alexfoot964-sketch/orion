"""
tests/test_runtime_security.py — Tests runtime sur la sécurité Orion.
"""
import importlib
import importlib.util
import json
import tempfile
from copy import deepcopy
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

import orion as orion_mod


def _mk_request(host: str) -> Request:
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "method": "POST",
        "path": "/run",
        "headers": [],
        "client": (host, 12345),
        "server": ("testserver", 8000),
        "scheme": "http",
        "query_string": b"",
    }
    return Request(scope)


def test_safe_path_refuse_prefix_spoof():
    fake = Path(str(Path.home()) + "evil") / "tmp.txt"
    with pytest.raises(HTTPException):
        orion_mod._safe_path(str(fake))


def test_safe_path_accepte_home():
    ok = orion_mod._safe_path(str(Path.home() / "Orion"))
    assert str(ok).startswith(str(Path.home()))


def test_command_allowed_prefix_tokenise():
    assert orion_mod._command_allowed("git status")
    assert not orion_mod._command_allowed("gitx status")
    assert not orion_mod._command_allowed("ls ; whoami")


def test_ui_root_redirect():
    resp = orion_mod.ui_root()
    assert resp.status_code == 307
    assert resp.headers.get("location") == "/ui"


def test_kill_switch_exempt_includes_root():
    assert "/" in orion_mod._KS_EXEMPT


def test_metrics_uncaught_exception_counted_once():
    path = "/__test_metrics_uncaught_exception"

    if not any(getattr(r, "path", None) == path for r in orion_mod.app.routes):
        async def _boom():
            raise RuntimeError("boom")
        orion_mod.app.add_api_route(path, _boom, methods=["GET"], include_in_schema=False)

    snapshot = deepcopy(orion_mod._RUNTIME_METRICS)
    orion_mod._RUNTIME_METRICS.update(
        {
            "requests_total": 0,
            "requests_in_flight": 0,
            "errors_total": 0,
            "by_path": {},
            "last_error": "",
            "last_error_ts": "",
        }
    )
    try:
        client = TestClient(orion_mod.app, raise_server_exceptions=False)
        resp = client.get(path)
        assert resp.status_code == 500

        metrics = client.get("/ops/metrics").json()
        assert metrics["errors_total"] == 1
        assert metrics["by_path"][path]["errors"] == 1
    finally:
        orion_mod._RUNTIME_METRICS.clear()
        orion_mod._RUNTIME_METRICS.update(snapshot)


def test_router_fuzzy_code_typo_pyhton():
    r = orion_mod.router.classify("peux tu verifier mon pyhton")
    assert r.model_key == "code"
    assert r.reason.startswith("fuzzy:")


def test_router_still_fallback_for_generic_prompt():
    r = orion_mod.router.classify("continue si necessaire")
    assert r.reason in ("fallback", "fallback_short")

def test_router_adaptive_high_load_override(monkeypatch):
    snapshot = dict(orion_mod._RUNTIME_ADAPTIVE)
    monkeypatch.setattr(orion_mod, "ORION_ADAPTIVE_ROUTING", True)
    orion_mod._RUNTIME_ADAPTIVE.update(
        {"mode": "high_load", "route_key": "fast", "reason": "pressure"}
    )
    try:
        r = orion_mod.router.classify("salut")
        assert r.reason == "adaptive_high_load"
        assert r.model_key == "fast"
    finally:
        orion_mod._RUNTIME_ADAPTIVE.clear()
        orion_mod._RUNTIME_ADAPTIVE.update(snapshot)


def test_router_dynamic_weights_influence_and_persist(monkeypatch, tmp_path):
    cfg_path = tmp_path / "orion_config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "models": {
                    "a": {"name": "model-a", "timeout": 30},
                    "b": {"name": "model-b", "timeout": 30},
                },
                "routing": {
                    "route_a": {"model": "a", "priority": 10, "keywords": ["hello"]},
                    "route_b": {"model": "b", "priority": 10, "keywords": ["hello"]},
                },
                "default_model": "a",
            }
        ),
        encoding="utf-8",
    )
    weights_path = tmp_path / "routing_weights.json"
    weights_path.write_text(
        json.dumps({"weights": {"a": 0.7, "b": 1.4}}),
        encoding="utf-8",
    )
    cfg = orion_mod.OrionConfig(cfg_path)
    r = orion_mod.QueryRouter(cfg, weights_file=weights_path)
    picked = r.classify("hello")
    assert picked.model_key == "b"

    after = r.apply_feedback_score("b", -0.8)
    assert after < 1.4
    saved = json.loads(weights_path.read_text(encoding="utf-8"))
    assert saved["weights"]["b"] == after


def test_router_feedback_threshold_boost(monkeypatch, tmp_path):
    cfg_path = tmp_path / "orion_config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "models": {"a": {"name": "model-a", "timeout": 30}},
                "routing": {"route_a": {"model": "a", "priority": 10, "keywords": ["hello"]}},
                "default_model": "a",
            }
        ),
        encoding="utf-8",
    )
    weights_path = tmp_path / "routing_weights.json"
    monkeypatch.setattr(orion_mod, "ROUTING_WEIGHTS_FILE", weights_path)
    r = orion_mod.QueryRouter(orion_mod.OrionConfig(cfg_path))

    base = r.dynamic_weight_for("a")
    assert r.apply_feedback_score("a", 0.0) == base
    boosted = r.apply_feedback_score("a", 0.9)
    assert boosted > base


def test_prometheus_metrics_endpoint():
    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    resp = client.get("/ops/metrics/prometheus")
    assert resp.status_code == 200
    body = resp.text
    assert "orion_requests_total" in body
    assert "orion_errors_total" in body


def test_ops_sensors_endpoint_shape():
    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    resp = client.get("/ops/sensors")
    assert resp.status_code == 200
    body = resp.json()
    assert "summary" in body
    assert body["summary"]["total"] >= 20
    assert "components" in body
    assert "runtime" in body["components"]
    assert "sensors" in body
    assert any(s.get("id") == "http_requests_total" for s in body["sensors"])


def test_ops_sensors_prometheus_endpoint():
    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    resp = client.get("/ops/sensors/prometheus")
    assert resp.status_code == 200
    body = resp.text
    assert "orion_sensors_total" in body
    assert "orion_sensor_value" in body
    assert "orion_sensor_status" in body


def test_health_expose_adaptive_section():
    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert "adaptive" in body
    assert "mode" in body["adaptive"]


def test_chat_backpressure_returns_429(monkeypatch):
    async def _deny():
        return False
    monkeypatch.setattr(orion_mod, "ORION_API_KEY", "")
    monkeypatch.setattr(orion_mod, "REQUIRE_KEY_FOR_SENSITIVE", False)
    monkeypatch.setattr(orion_mod, "_acquire_chat_slot", _deny)
    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    r = client.post("/execute", json={"session_id": "s1", "prompt": "salut", "mode": "chat"})
    assert r.status_code == 429


def test_chat_metrics_from_paths_includes_stream_and_legacy():
    count, lat = orion_mod._chat_metrics_from_paths(
        {
            "/execute": {"count": 2, "lat_ms_total": 50},
            "/execute/stream": {"count": 3, "lat_ms_total": 120},
            "/chat": {"count": 1, "lat_ms_total": 30},
            "/chat/stream": {"count": 4, "lat_ms_total": 200},
            "/health": {"count": 9, "lat_ms_total": 9},
        }
    )
    assert count == 10
    assert lat == 400


def test_ready_deep_ignores_optional_models_missing(monkeypatch):
    # Include the required model ("orion") so deep check passes,
    # but omit optional models (vision) to test they don't cause failure
    required_model = orion_mod.config.get_model("fast").name
    async def _models(*_args, **_kwargs):
        return [
            required_model,
            "llama3.2:3b",
            "llama3:latest",
            "mistral:latest",
            "gemma:7b",
            "codellama:latest",
        ]
    monkeypatch.setattr(orion_mod.client, "list_models", _models)
    monkeypatch.setattr(orion_mod, "REQUIRE_KEY_FOR_SENSITIVE", False)
    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    r = client.get("/ready?deep=true")
    assert r.status_code == 200
    body = r.json()
    assert body["ready"] is True
    assert body["issues"] == []
    vision_name = orion_mod.config.get_model("vision").name
    assert vision_name in body.get("optional_missing_models", [])


def test_effective_timeout_caps_under_high_load():
    base = 90
    short = "salut"
    long_prompt = "x" * (orion_mod.ORION_SHORT_PROMPT_CHARS + 50)
    t_short = orion_mod.orion._effective_timeout("reasoning", base, short, high_load=True)
    t_long_reasoning = orion_mod.orion._effective_timeout("reasoning", base, long_prompt, high_load=True)
    t_long_general = orion_mod.orion._effective_timeout("general", base, long_prompt, high_load=True)
    assert t_short <= orion_mod.ORION_TIMEOUT_CAP_HIGH_LOAD_SHORT
    assert t_long_reasoning <= orion_mod.ORION_TIMEOUT_CAP_HIGH_LOAD_CODE
    assert t_long_general <= orion_mod.ORION_TIMEOUT_CAP_HIGH_LOAD


def test_should_use_semantic_short_prompt_disabled(monkeypatch):
    class _Sem:
        available = True

    monkeypatch.setattr(orion_mod, "semantic_memory", _Sem())
    monkeypatch.setattr(orion_mod, "ORION_DISABLE_SEMANTIC_FOR_SHORT", True)
    monkeypatch.setattr(orion_mod, "ORION_SEMANTIC_MIN_PROMPT_CHARS", 0)
    monkeypatch.setattr(orion_mod, "ORION_SHORT_PROMPT_CHARS", 220)
    assert orion_mod.orion._should_use_semantic("salut", high_load=False) is False


def test_history_budget_for_short_prompt(monkeypatch):
    monkeypatch.setattr(orion_mod, "ORION_CTX_MAX_TOKENS", 2048)
    monkeypatch.setattr(orion_mod, "ORION_CTX_MAX_TOKENS_SHORT", 512)
    monkeypatch.setattr(orion_mod, "ORION_CTX_MAX_TOKENS_HIGH_LOAD", 768)
    monkeypatch.setattr(orion_mod, "ORION_SHORT_PROMPT_CHARS", 220)
    assert orion_mod.orion._history_budget_for_prompt("court", high_load=False) == 512
    assert orion_mod.orion._history_budget_for_prompt("x" * 500, high_load=False) == 2048
    assert orion_mod.orion._history_budget_for_prompt("court", high_load=True) == 768


def test_generation_options_short_vs_code(monkeypatch):
    monkeypatch.setattr(orion_mod, "ORION_SHORT_PROMPT_CHARS", 220)
    monkeypatch.setattr(orion_mod, "ORION_NUM_PREDICT_SHORT", 48)
    monkeypatch.setattr(orion_mod, "ORION_NUM_PREDICT_DEFAULT", 128)
    monkeypatch.setattr(orion_mod, "ORION_NUM_PREDICT_HIGH_LOAD", 96)
    monkeypatch.setattr(orion_mod, "ORION_NUM_PREDICT_RESCUE", 40)
    short = orion_mod.orion._generation_options("lightweight", "salut", high_load=False)
    code = orion_mod.orion._generation_options("code", "x" * 500, high_load=False)
    assert short["num_predict"] == 48
    assert short["temperature"] == 0.2
    assert code["num_predict"] >= 128
    assert "temperature" not in code


def test_should_minimize_context_for_short_lightweight(monkeypatch):
    monkeypatch.setattr(orion_mod, "ORION_MIN_CONTEXT_FOR_SHORT", True)
    monkeypatch.setattr(orion_mod, "ORION_SHORT_PROMPT_CHARS", 220)
    assert orion_mod.orion._should_minimize_context("lightweight", "salut", high_load=False) is True
    assert orion_mod.orion._should_minimize_context("conversational", "salut", high_load=False) is False
    assert orion_mod.orion._should_minimize_context("conversational", "salut", high_load=True) is True


@pytest.mark.asyncio
async def test_adaptive_mode_recovers_when_swap_high_but_memory_available(monkeypatch):
    metrics_snapshot = deepcopy(orion_mod._RUNTIME_METRICS)
    adaptive_snapshot = dict(orion_mod._RUNTIME_ADAPTIVE)
    monkeypatch.setattr(orion_mod, "ORION_ADAPTIVE_ROUTING", True)
    monkeypatch.setattr(orion_mod.os, "getloadavg", lambda: (0.2, 0.2, 0.2))
    monkeypatch.setattr(orion_mod, "_read_swap_ratio", lambda: 0.60)
    monkeypatch.setattr(orion_mod, "_read_mem_available_ratio", lambda: 0.45)

    orion_mod._RUNTIME_METRICS.clear()
    orion_mod._RUNTIME_METRICS.update(
        {
            "requests_total": 0,
            "requests_in_flight": 0,
            "errors_total": 0,
            "by_path": {},
            "last_error": "",
            "last_error_ts": "",
        }
    )
    orion_mod._RUNTIME_ADAPTIVE.clear()
    orion_mod._RUNTIME_ADAPTIVE.update(
        {
            "mode": "high_load",
            "reason": "pressure",
            "route_key": "lightweight",
            "since_ts": "x",
            "cooldown_until_mono": 0.0,
            "last_eval_mono": 0.0,
            "load_ratio": 1.0,
            "swap_ratio": 0.6,
            "mem_available_ratio": 0.05,
            "chat_avg_ms": 0,
            "chat_samples": 0,
            "requests_in_flight": 0,
        }
    )
    try:
        state = await orion_mod._update_runtime_adaptive_state(force=True)
        assert state["mode"] == "nominal"
    finally:
        orion_mod._RUNTIME_METRICS.clear()
        orion_mod._RUNTIME_METRICS.update(metrics_snapshot)
        orion_mod._RUNTIME_ADAPTIVE.clear()
        orion_mod._RUNTIME_ADAPTIVE.update(adaptive_snapshot)


def test_approval_store_lifecycle(tmp_path):
    store = orion_mod.ApprovalStore(tmp_path / "approvals.json")
    rec = store.create_or_get_pending(
        action="run_shell",
        fingerprint="abc123",
        summary="pwd",
        requested_by="127.0.0.1",
    )
    assert rec["status"] == "pending"
    appr_id = rec["id"]
    approved = store.decide(appr_id, "approved", reviewer="supervisor", note="ok")
    assert approved and approved["status"] == "approved"
    ok, reason, _ = store.consume(appr_id, "run_shell", "abc123", consumer="127.0.0.1")
    assert ok and reason == "ok"


def test_run_requires_approval_when_enabled(monkeypatch, tmp_path):
    monkeypatch.setattr(orion_mod, "RUNTIME_ENV_FILE", tmp_path / ".env.none")
    monkeypatch.setattr(orion_mod, "_DOTENV_CACHE_MTIME_NS", -1)
    monkeypatch.setattr(orion_mod, "_DOTENV_CACHE_VALUES", {})
    monkeypatch.setattr(orion_mod, "ORION_REQUIRE_APPROVAL", True)
    monkeypatch.setattr(orion_mod, "ORION_API_KEY", "secret")
    monkeypatch.setattr(orion_mod, "ORION_SUPERVISOR_KEY", "")
    monkeypatch.setattr(orion_mod, "SUPERVISOR_API_KEY", "secret")
    monkeypatch.setattr(orion_mod, "approval_store", orion_mod.ApprovalStore(tmp_path / "approvals.json"))
    client = TestClient(orion_mod.app, raise_server_exceptions=False)

    no_appr = client.post("/run", headers={"X-Orion-Key": "secret"}, json={"cmd": "pwd"})
    assert no_appr.status_code == 428
    approval_id = no_appr.json()["detail"]["approval_id"]

    dec = client.post(
        f"/supervision/approvals/{approval_id}/approve",
        headers={"X-Supervisor-Key": "secret"},
        json={"note": "ok"},
    )
    assert dec.status_code == 200

    with_appr = client.post(
        "/run",
        headers={"X-Orion-Key": "secret", "X-Orion-Approval": approval_id},
        json={"cmd": "pwd"},
    )
    assert with_appr.status_code == 200
    assert with_appr.json().get("ok") is True


def test_supervisor_auth_honors_runtime_env_file(monkeypatch, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("ORION_SUPERVISOR_KEY=dedicated-test-key\n", encoding="utf-8")
    monkeypatch.setattr(orion_mod, "RUNTIME_ENV_FILE", env_file)
    monkeypatch.setattr(orion_mod, "_DOTENV_CACHE_MTIME_NS", -1)
    monkeypatch.setattr(orion_mod, "_DOTENV_CACHE_VALUES", {})
    monkeypatch.setattr(orion_mod, "ORION_REQUIRE_APPROVAL", True)
    monkeypatch.setattr(orion_mod, "ORION_API_KEY", "orion-secret")
    monkeypatch.setattr(orion_mod, "ORION_SUPERVISOR_KEY", "")
    monkeypatch.setattr(orion_mod, "SUPERVISOR_API_KEY", "orion-secret")
    monkeypatch.setattr(orion_mod, "approval_store", orion_mod.ApprovalStore(tmp_path / "approvals.json"))

    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    no_appr = client.post("/run", headers={"X-Orion-Key": "orion-secret"}, json={"cmd": "pwd"})
    assert no_appr.status_code == 428
    approval_id = no_appr.json()["detail"]["approval_id"]

    wrong = client.post(
        f"/supervision/approvals/{approval_id}/approve",
        headers={"X-Supervisor-Key": "orion-secret"},
        json={"note": "wrong key"},
    )
    assert wrong.status_code == 401

    ok = client.post(
        f"/supervision/approvals/{approval_id}/approve",
        headers={"X-Supervisor-Key": "dedicated-test-key"},
        json={"note": "ok"},
    )
    assert ok.status_code == 200


def test_agent_answer_requires_sensitive_access(monkeypatch):
    monkeypatch.setattr(orion_mod, "ORION_API_KEY", "secret")
    monkeypatch.setattr(orion_mod, "ORION_REQUIRE_APPROVAL", False)
    client = TestClient(orion_mod.app, raise_server_exceptions=False)

    denied = client.post("/agent/doesnotexist/answer", json={"answer": "ok"})
    assert denied.status_code == 401

    allowed = client.post(
        "/agent/doesnotexist/answer",
        headers={"X-Orion-Key": "secret"},
        json={"answer": "ok"},
    )
    assert allowed.status_code in (404, 503)


def test_command_allowed_in_mode_prod_blocked(monkeypatch):
    monkeypatch.setattr(orion_mod, "STRICT_PROD", True)
    monkeypatch.setattr(orion_mod, "ALLOW_UNSAFE_RUN_IN_PROD", False)
    assert not orion_mod._command_allowed_in_mode("python3 script.py")

def test_command_allowed_in_mode_prod_override(monkeypatch):
    monkeypatch.setattr(orion_mod, "STRICT_PROD", True)
    monkeypatch.setattr(orion_mod, "ALLOW_UNSAFE_RUN_IN_PROD", True)
    assert orion_mod._command_allowed_in_mode("python3 script.py")

def test_rate_limit_allow_state_window():
    state = {}
    key = "run:127.0.0.1"
    ok, retry = orion_mod._rate_limit_allow_state(state, key, limit=2, window_sec=10, now=100.0)
    assert ok and retry == 0
    ok, retry = orion_mod._rate_limit_allow_state(state, key, limit=2, window_sec=10, now=101.0)
    assert ok and retry == 0
    ok, retry = orion_mod._rate_limit_allow_state(state, key, limit=2, window_sec=10, now=102.0)
    assert not ok and retry > 0
    ok, retry = orion_mod._rate_limit_allow_state(state, key, limit=2, window_sec=10, now=111.0)
    assert ok and retry == 0


@pytest.mark.asyncio
async def test_require_desktop_auth_key_ok(monkeypatch):
    monkeypatch.setattr(orion_mod, "ORION_API_KEY", "secret")
    await orion_mod.require_desktop_auth(_mk_request("127.0.0.1"), "secret")


@pytest.mark.asyncio
async def test_require_desktop_auth_key_invalide(monkeypatch):
    monkeypatch.setattr(orion_mod, "ORION_API_KEY", "secret")
    with pytest.raises(HTTPException):
        await orion_mod.require_desktop_auth(_mk_request("127.0.0.1"), "wrong")


@pytest.mark.asyncio
async def test_require_desktop_auth_sans_key_local_ok(monkeypatch):
    monkeypatch.setattr(orion_mod, "ORION_API_KEY", "")
    await orion_mod.require_desktop_auth(_mk_request("127.0.0.1"), "")


@pytest.mark.asyncio
async def test_require_desktop_auth_sans_key_distant_refuse(monkeypatch):
    monkeypatch.setattr(orion_mod, "ORION_API_KEY", "")
    with pytest.raises(HTTPException):
        await orion_mod.require_desktop_auth(_mk_request("8.8.8.8"), "")

@pytest.mark.asyncio
async def test_require_desktop_auth_mode_strict_sans_key_refuse(monkeypatch):
    monkeypatch.setattr(orion_mod, "REQUIRE_KEY_FOR_SENSITIVE", True)
    monkeypatch.setattr(orion_mod, "ORION_API_KEY", "")
    with pytest.raises(HTTPException) as exc:
        await orion_mod.require_desktop_auth(_mk_request("127.0.0.1"), "")
    assert exc.value.status_code == 503


def test_eval_route_requires_chat_access_when_key_set(monkeypatch):
    async def _generate(_model, _prompt, timeout=0):
        _ = timeout
        return "ok"

    model_name = orion_mod.config.get_model(orion_mod.config.default_model).name
    monkeypatch.setattr(orion_mod, "ORION_API_KEY", "secret")
    monkeypatch.setattr(orion_mod.client, "generate", _generate)
    client = TestClient(orion_mod.app, raise_server_exceptions=False)

    denied = client.post("/eval", json={"model_a": model_name, "model_b": model_name, "prompts": ["ping"]})
    assert denied.status_code == 401

    allowed = client.post(
        "/eval",
        headers={"X-Orion-Key": "secret"},
        json={"model_a": model_name, "model_b": model_name, "prompts": ["ping"]},
    )
    assert allowed.status_code == 200


def test_vision_route_requires_chat_access_when_key_set(monkeypatch):
    async def _fake_vision(session_id: str, prompt: str, image_base64: str, *, source: str = "vision"):
        return {
            "session_id": session_id,
            "reply": "ok",
            "model_used": "llava:latest",
            "route_reason": f"vision:{source}",
            "duration_ms": 1,
        }

    monkeypatch.setattr(orion_mod, "ORION_API_KEY", "secret")
    monkeypatch.setattr(orion_mod.orion, "process_vision", _fake_vision)
    client = TestClient(orion_mod.app, raise_server_exceptions=False)

    denied = client.post(
        "/vision",
        json={"session_id": "s1", "prompt": "ping", "image_base64": "aGVsbG8="},
    )
    assert denied.status_code == 401

    allowed = client.post(
        "/vision",
        headers={"X-Orion-Key": "secret"},
        json={"session_id": "s1", "prompt": "ping", "image_base64": "aGVsbG8="},
    )
    assert allowed.status_code == 200


@pytest.mark.asyncio
async def test_require_sensitive_access_rate_limited(monkeypatch):
    monkeypatch.setattr(orion_mod, "ORION_API_KEY", "")
    monkeypatch.setitem(orion_mod.SENSITIVE_RATE_RULES, "run", (1, 60))
    orion_mod._SEC_RATE_STATE.clear()
    req = _mk_request("127.0.0.1")
    await orion_mod.require_sensitive_access(req, "")
    with pytest.raises(HTTPException) as exc:
        await orion_mod.require_sensitive_access(req, "")
    assert exc.value.status_code == 429


# ─── /ops/errors ─────────────────────────────────────────────────────────────

def test_ops_errors_empty(monkeypatch, tmp_path):
    monkeypatch.setattr(orion_mod, "ERROR_LOG", tmp_path / "errors.jsonl")
    client = TestClient(orion_mod.app)
    resp = client.get("/ops/errors")
    assert resp.status_code == 200
    data = resp.json()
    assert data["errors"] == []
    assert data["total"] == 0


def test_ops_errors_returns_entries(monkeypatch, tmp_path):
    log = tmp_path / "errors.jsonl"
    entries = [{"ts": f"2024-01-0{i}", "msg": f"err{i}"} for i in range(1, 4)]
    log.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
    monkeypatch.setattr(orion_mod, "ERROR_LOG", log)
    client = TestClient(orion_mod.app)
    resp = client.get("/ops/errors")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 3
    assert len(data["errors"]) == 3
    assert data["errors"][0]["msg"] == "err1"


def test_ops_errors_limit(monkeypatch, tmp_path):
    log = tmp_path / "errors.jsonl"
    entries = [{"n": i} for i in range(10)]
    log.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
    monkeypatch.setattr(orion_mod, "ERROR_LOG", log)
    client = TestClient(orion_mod.app)
    resp = client.get("/ops/errors?limit=3")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["errors"]) == 3
    assert data["errors"][0]["n"] == 7  # les 3 derniers


def test_ops_errors_in_ks_exempt():
    assert "/ops/errors" in orion_mod._KS_EXEMPT


# ─── /ui static fallback ──────────────────────────────────────────────────────

def test_ui_sert_static_si_present(monkeypatch, tmp_path):
    (tmp_path / "static").mkdir()
    static_file = tmp_path / "static" / "ui.html"
    static_file.write_text("<html>STATIC</html>", encoding="utf-8")
    monkeypatch.setattr(orion_mod, "ROOT", tmp_path)
    client = TestClient(orion_mod.app)
    resp = client.get("/ui")
    assert resp.status_code == 200
    assert "STATIC" in resp.text


def test_ui_fallback_html_page_si_absent(monkeypatch, tmp_path):
    # tmp_path n'a pas de static/ui.html
    monkeypatch.setattr(orion_mod, "ROOT", tmp_path)
    client = TestClient(orion_mod.app)
    resp = client.get("/ui")
    assert resp.status_code == 200
    assert len(resp.text) > 100  # retourne HTML_PAGE


def test_identity_routes_roundtrip(monkeypatch, tmp_path):
    monkeypatch.setattr(orion_mod, "identity_store", orion_mod.IdentityStore(tmp_path / "identity.json"))
    monkeypatch.setattr(orion_mod, "ORION_API_KEY", "secret")
    monkeypatch.setattr(orion_mod, "ORION_REQUIRE_APPROVAL", False)
    client = TestClient(orion_mod.app, raise_server_exceptions=False)

    patch = client.patch(
        "/identity",
        headers={"X-Orion-Key": "secret"},
        json={"instance_name": "Nova", "owner_name": "Alex", "self_notes": ["note test"]},
    )
    assert patch.status_code == 200
    assert patch.json()["instance_name"] == "Nova"

    get = client.get("/identity", headers={"X-Orion-Key": "secret"})
    assert get.status_code == 200
    assert get.json()["instance_name"] == "Nova"


def test_outbox_routes(monkeypatch, tmp_path):
    monkeypatch.setattr(orion_mod, "outbox_store", orion_mod.OutboxStore(tmp_path / "outbox"))
    monkeypatch.setattr(orion_mod, "ORION_API_KEY", "secret")
    monkeypatch.setattr(orion_mod, "ORION_REQUIRE_APPROVAL", False)
    client = TestClient(orion_mod.app, raise_server_exceptions=False)

    created = client.post(
        "/outbox",
        headers={"X-Orion-Key": "secret"},
        json={"kind": "note", "title": "Titre", "body": "Corps"},
    )
    assert created.status_code == 200
    item_id = created.json()["id"]

    listed = client.get("/outbox", headers={"X-Orion-Key": "secret"})
    assert listed.status_code == 200
    assert listed.json()["count"] == 1

    seen = client.patch(
        f"/outbox/{item_id}/seen",
        headers={"X-Orion-Key": "secret"},
        json={"seen": True},
    )
    assert seen.status_code == 200
    assert seen.json()["seen"] is True


def test_voice_speak_returns_503_without_piper(monkeypatch):
    monkeypatch.setattr(orion_mod, "ORION_API_KEY", "")
    monkeypatch.setattr(orion_mod, "REQUIRE_KEY_FOR_SENSITIVE", False)
    monkeypatch.setattr(orion_mod, "ORION_PIPER_MODEL_PATH", "")
    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    resp = client.get("/voice/speak", params={"text": "bonjour"})
    assert resp.status_code == 503


def test_voice_transcribe_returns_503_without_whisper(monkeypatch):
    monkeypatch.setattr(orion_mod, "ORION_API_KEY", "")
    monkeypatch.setattr(orion_mod, "REQUIRE_KEY_FOR_SENSITIVE", False)
    original_find_spec = importlib.util.find_spec
    monkeypatch.setattr(
        orion_mod.importlib.util,
        "find_spec",
        lambda name: None if name == "whisper" else original_find_spec(name),
    )
    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    resp = client.post(
        "/voice/transcribe",
        headers={"X-Audio-Filename": "sample.wav", "Content-Type": "audio/wav"},
        content=b"RIFFxxxxWAVEfmt ",
    )
    assert resp.status_code == 503


@pytest.mark.asyncio
async def test_autonomy_sync_starts_candidate(monkeypatch, tmp_path):
    from agent.task import AgentTask, TaskStore

    started = {}

    class _Loop:
        async def start(self, task):
            started["task_id"] = task.id
            started["goal"] = task.goal
            task.status = "running"
            return task

    monkeypatch.setattr(orion_mod, "task_store", TaskStore(tmp_path / "tasks"))
    monkeypatch.setattr(orion_mod, "agent_loop", _Loop())
    monkeypatch.setattr(orion_mod, "_AgentTaskCls", AgentTask)
    monkeypatch.setattr(orion_mod, "autonomy_backlog", orion_mod.AutonomousBacklogStore(tmp_path / "backlog.json"))
    monkeypatch.setattr(orion_mod, "outbox_store", orion_mod.OutboxStore(tmp_path / "outbox"))
    monkeypatch.setattr(orion_mod, "ORION_AUTONOMY_ENABLED", True)
    orion_mod._AUTONOMY_STATE["enabled"] = True
    await orion_mod.autonomy_backlog.add(title="Projet A", goal="faire un audit", priority=80)

    await orion_mod._sync_autonomy_backlog_once()

    rows = await orion_mod.autonomy_backlog.list_all()
    assert started["goal"] == "faire un audit"
    assert rows[0]["active_task_id"] == started["task_id"]


def test_autonomy_backlog_routes(monkeypatch, tmp_path):
    monkeypatch.setattr(orion_mod, "autonomy_backlog", orion_mod.AutonomousBacklogStore(tmp_path / "backlog.json"))
    monkeypatch.setattr(orion_mod, "ORION_API_KEY", "secret")
    monkeypatch.setattr(orion_mod, "ORION_REQUIRE_APPROVAL", False)
    client = TestClient(orion_mod.app, raise_server_exceptions=False)

    created = client.post(
        "/autonomy/backlog",
        headers={"X-Orion-Key": "secret"},
        json={"title": "Projet", "goal": "itérer", "priority": 70},
    )
    assert created.status_code == 200
    item_id = created.json()["id"]

    listed = client.get("/autonomy/backlog", headers={"X-Orion-Key": "secret"})
    assert listed.status_code == 200
    assert listed.json()["count"] == 1

    patched = client.patch(
        f"/autonomy/backlog/{item_id}",
        headers={"X-Orion-Key": "secret"},
        json={"status": "paused"},
    )
    assert patched.status_code == 200
    assert patched.json()["status"] == "paused"
