"""
Tests d'intégration (Ollama réel requis).

Exécution:
  ORION_INTEGRATION=1 venv/bin/pytest -q tests/test_integration.py -m integration
"""
from __future__ import annotations

import os
import urllib.request

import pytest
from fastapi.testclient import TestClient

import orion as orion_mod


def _ollama_up() -> bool:
    try:
        with urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=3) as r:
            return r.status == 200
    except Exception:
        return False


pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("ORION_INTEGRATION", "0") != "1" or not _ollama_up(),
        reason="Tests integration désactivés (ORION_INTEGRATION=1 + Ollama requis)",
    ),
]


def _auth_headers() -> dict:
    key = os.environ.get("ORION_KEY", "")
    return {"X-Orion-Key": key} if key else {}


def test_chat_cycle_real_ollama():
    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    sid = "integration_chat_1"
    r = client.post(
        "/execute",
        headers=_auth_headers(),
        json={"session_id": sid, "prompt": "réponds en deux mots", "mode": "chat"},
    )
    assert r.status_code == 200
    data = r.json()
    assert isinstance(data.get("reply", ""), str) and data["reply"].strip()
    hist = orion_mod.memory.get_pairs(sid)
    assert hist and hist[-1]["assistant"].strip()


def test_chat_stream_cycle_real_ollama():
    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    sid = "integration_stream_1"
    with client.stream(
        "POST",
        "/execute/stream",
        headers=_auth_headers(),
        json={"session_id": sid, "prompt": "dis bonjour", "mode": "auto"},
    ) as r:
        assert r.status_code == 200
        body = ""
        for chunk in r.iter_text():
            body += chunk
            if "done" in body:
                break
    assert "data:" in body
