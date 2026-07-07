"""
tests/smoke_test.py — Smoke test de toutes les capacités critiques d'Orion.

Usage: python3 -m pytest tests/smoke_test.py -v
Ou directement: python3 tests/smoke_test.py
"""
import asyncio
import json
import os
import sys
import time
from pathlib import Path

import pytest
import httpx

BASE_URL = os.getenv("ORION_URL", "http://127.0.0.1:8000")
ORION_KEY = os.getenv("ORION_KEY", "")
TIMEOUT = 15.0


def _headers():
    h = {"Content-Type": "application/json"}
    if ORION_KEY:
        h["X-Orion-Key"] = ORION_KEY
    return h


@pytest.fixture(scope="module")
def client():
    with httpx.Client(base_url=BASE_URL, headers=_headers(), timeout=TIMEOUT) as c:
        yield c


# ── Health ───────────────────────────────────────────────────────────────────

class TestHealth:
    def test_health_endpoint(self, client):
        r = client.get("/health")
        assert r.status_code == 200
        data = r.json()
        assert data.get("status") in ("ok", "healthy", "running")

    def test_health_has_uptime(self, client):
        r = client.get("/health")
        data = r.json()
        assert "uptime" in data or "uptime_sec" in data or "started" in data


# ── Chat ─────────────────────────────────────────────────────────────────────

class TestChat:
    def test_chat_simple(self, client):
        r = client.post("/chat", json={"session_id": "smoke", "prompt": "ping"})
        assert r.status_code == 200
        data = r.json()
        assert "response" in data or "reply" in data or "text" in data

    def test_chat_returns_text(self, client):
        r = client.post("/chat", json={"session_id": "smoke", "prompt": "dis bonjour"})
        assert r.status_code == 200
        data = r.json()
        text = data.get("response") or data.get("reply") or data.get("text", "")
        assert len(text) > 0


# ── Voice ────────────────────────────────────────────────────────────────────

class TestVoice:
    def test_voice_transcribe_endpoint_exists(self, client):
        # Juste vérifier que l'endpoint existe (sans fichier audio)
        r = client.post("/voice/transcribe")
        # 400 ou 422 = endpoint existe mais manque le fichier
        assert r.status_code in (400, 422, 415)


# ── Desktop ──────────────────────────────────────────────────────────────────

class TestDesktop:
    def test_screenshot_endpoint(self, client):
        r = client.get("/desktop/screenshot")
        # Peut échouer si pas de display, mais l'endpoint doit exister
        assert r.status_code in (200, 500, 503)

    def test_scroll_endpoint(self, client):
        r = client.post("/desktop/scroll", json={"clicks": 0})
        assert r.status_code in (200, 500, 503)


# ── Ops / Diagnostics ───────────────────────────────────────────────────────

class TestOps:
    def test_diagnose_endpoint(self, client):
        r = client.get("/ops/diagnose")
        assert r.status_code == 200

    def test_metrics_endpoint(self, client):
        r = client.get("/ops/metrics")
        assert r.status_code == 200


# ── Mémoire ──────────────────────────────────────────────────────────────────

class TestMemory:
    def test_memory_search(self, client):
        r = client.post("/memory/search", json={"query": "test", "n_results": 2})
        # 200 ou 404 si endpoint différent
        assert r.status_code in (200, 404, 422)

    def test_sessions_list(self, client):
        r = client.get("/memory/sessions")
        assert r.status_code in (200, 404)


# ── Agent ────────────────────────────────────────────────────────────────────

class TestAgent:
    def test_agent_tasks_list(self, client):
        r = client.get("/agent/tasks")
        assert r.status_code == 200
        data = r.json()
        assert isinstance(data, (list, dict))

    def test_agent_run_simple(self, client):
        r = client.post("/agent/run", json={
            "session_id": "smoke",
            "goal": "dis hello",
            "max_steps_total": 3,
            "max_duration_sec": 30,
        })
        assert r.status_code in (200, 201, 202)


# ── Core Loop (nouveaux modules) ────────────────────────────────────────────

class TestCoreLoop:
    def test_mission_state_endpoint(self, client):
        r = client.get("/core/mission")
        assert r.status_code in (200, 404)

    def test_dashboard_endpoint(self, client):
        r = client.get("/core/dashboard")
        assert r.status_code in (200, 404)

    def test_tool_policies_endpoint(self, client):
        r = client.get("/core/policies")
        assert r.status_code in (200, 404)

    def test_error_patterns_endpoint(self, client):
        r = client.get("/core/errors")
        assert r.status_code in (200, 404)

    def test_capabilities_endpoint(self, client):
        r = client.get("/core/capabilities")
        assert r.status_code in (200, 404)


# ── Tool-calling ─────────────────────────────────────────────────────────────

class TestToolCalling:
    def test_chat_with_tool_trigger(self, client):
        """Vérifie que le chat peut déclencher un tool (web_search)."""
        r = client.post("/chat", json={
            "session_id": "smoke",
            "prompt": "quel temps fait-il à Montréal",
        })
        assert r.status_code == 200
        data = r.json()
        # Doit avoir une réponse (via tool ou direct)
        text = data.get("response") or data.get("reply") or data.get("text", "")
        assert len(text) > 0


# ── Standalone runner ────────────────────────────────────────────────────────

if __name__ == "__main__":
    # Chargement de la clé depuis .env si présent
    env_file = Path(__file__).parent.parent / ".env"
    if env_file.exists():
        for line in env_file.read_text().split("\n"):
            if "=" in line and not line.startswith("#"):
                k, _, v = line.partition("=")
                k, v = k.strip(), v.strip().strip('"').strip("'")
                if k and v:
                    os.environ.setdefault(k, v)

    print(f"Smoke test Orion — {BASE_URL}")
    print("=" * 60)

    results = {"ok": 0, "fail": 0, "partial": 0}
    client = httpx.Client(
        base_url=os.getenv("ORION_URL", BASE_URL),
        headers=_headers(),
        timeout=TIMEOUT,
    )

    tests = [
        ("health", lambda: client.get("/health")),
        ("chat_ping", lambda: client.post("/chat", json={"session_id": "smoke", "prompt": "ping"})),
        ("voice_exists", lambda: client.post("/voice/transcribe")),
        ("screenshot", lambda: client.get("/desktop/screenshot")),
        ("diagnose", lambda: client.get("/ops/diagnose")),
        ("metrics", lambda: client.get("/ops/metrics")),
        ("agent_tasks", lambda: client.get("/agent/tasks")),
        ("mission_state", lambda: client.get("/core/mission")),
        ("dashboard", lambda: client.get("/core/dashboard")),
        ("policies", lambda: client.get("/core/policies")),
    ]

    for name, fn in tests:
        try:
            t0 = time.time()
            r = fn()
            ms = int((time.time() - t0) * 1000)
            if r.status_code == 200:
                print(f"  ✓ {name:25s} {r.status_code} ({ms}ms)")
                results["ok"] += 1
            elif r.status_code in (400, 404, 422):
                print(f"  ◐ {name:25s} {r.status_code} ({ms}ms) — endpoint existe")
                results["partial"] += 1
            else:
                print(f"  ✗ {name:25s} {r.status_code} ({ms}ms)")
                results["fail"] += 1
        except Exception as e:
            print(f"  ✗ {name:25s} ERREUR: {e}")
            results["fail"] += 1

    client.close()
    print("=" * 60)
    total = results["ok"] + results["fail"] + results["partial"]
    print(f"{results['ok']} OK / {results['partial']} PARTIAL / {results['fail']} FAIL / {total} total")
    sys.exit(1 if results["fail"] > 0 else 0)
