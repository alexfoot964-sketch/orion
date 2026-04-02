"""
tests/test_runtime_security.py — Tests runtime sur la sécurité Orion.
"""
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
    assert r.reason == "fallback"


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
    monkeypatch.setattr(orion_mod, "ROUTING_WEIGHTS_FILE", weights_path)

    cfg = orion_mod.OrionConfig(cfg_path)
    r = orion_mod.QueryRouter(cfg)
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
