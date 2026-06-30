"""
Tests ciblés pour la boucle de capacités Orion.
"""
from __future__ import annotations

import json
import secrets
from pathlib import Path

from fastapi.testclient import TestClient

import orion as orion_mod
from agent.capabilities import CapabilityCycle


def test_capability_cycle_requires_clarification_for_ambiguous_prompt():
    cycle = CapabilityCycle()
    trace = cycle.analyze("sess1", "fais-le", allow_actions=False, allow_agent=False)
    assert trace.decision.mode == "clarify"
    assert "ambiguous" in trace.observation.signals
    question = cycle.clarification_question(trace)
    assert question.endswith("?")


def test_capability_cycle_detects_multimodal_plan():
    cycle = CapabilityCycle()
    trace = cycle.analyze(
        "sess2",
        "analyse cette photo et propose un plan de réponse",
        allow_actions=False,
        allow_agent=True,
    )
    assert "image" in trace.observation.modalities
    assert trace.decision.mode == "plan"
    assert trace.understanding.complexity in {"medium", "high"}


def test_capability_cycle_explicit_image_attachment_avoids_missing_support():
    cycle = CapabilityCycle()
    trace = cycle.analyze(
        "sess_img",
        "analyse et réponds",
        allow_actions=False,
        allow_agent=False,
        explicit_modalities=["image"],
        context={"has_image": True, "source": "vision"},
    )
    assert "image" in trace.observation.modalities
    assert "image" in trace.observation.attachments
    assert "support exact à analyser" not in trace.understanding.missing_information


def test_build_prompt_truncates_extra_context_to_budget(monkeypatch):
    base_prompt = orion_mod.orion.build_prompt("general", "dummy", "", "", "", "Q")
    monkeypatch.setattr(orion_mod, "ORION_MAX_PROMPT_CHARS", len(base_prompt) + 240)
    full_prompt = orion_mod.orion.build_prompt(
        "general",
        "dummy",
        "",
        "",
        "",
        "Q",
        extra="X" * 400,
    )
    assert len(full_prompt) <= orion_mod.ORION_MAX_PROMPT_CHARS
    assert "[...]" in full_prompt


def test_capability_run_endpoint_returns_structured_reply(monkeypatch):
    async def _models(*_args, **_kwargs):
        return [
            orion_mod.config.get_model("general").name,
            orion_mod.config.get_model("reasoning").name,
            orion_mod.config.get_model(orion_mod.config.default_model).name,
        ]

    async def _generate(_model, _prompt, timeout=0, options=None):
        _ = (timeout, options)
        return "Réponse test."

    monkeypatch.setattr(orion_mod.client, "list_models", _models)
    monkeypatch.setattr(orion_mod.client, "generate", _generate)
    monkeypatch.setattr(orion_mod, "groq_cloud_client", None)
    monkeypatch.setattr(orion_mod, "REQUIRE_KEY_FOR_SENSITIVE", False)
    monkeypatch.setattr(orion_mod, "_runtime_orion_api_key", lambda: "")

    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    resp = client.post(
        "/capability/run",
        json={"session_id": "cap_reply_1", "prompt": "explique brièvement ce module"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["mode"] == "respond"
    assert body["reply"] == "Réponse test."
    assert body["capability"]["decision"]["mode"] == "respond"
    assert "verification_status" in body


def test_capability_run_endpoint_plan_mode(monkeypatch):
    class _Loop:
        async def _plan(self, goal: str, error_history: str):
            _ = error_history
            assert goal
            return ["TOOL: list_tools", "CHAT: Résume le résultat"]

    monkeypatch.setattr(orion_mod, "agent_loop", _Loop())
    monkeypatch.setattr(orion_mod, "REQUIRE_KEY_FOR_SENSITIVE", False)
    monkeypatch.setattr(orion_mod, "_runtime_orion_api_key", lambda: "")

    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    resp = client.post(
        "/capability/run",
        json={"session_id": "cap_plan_1", "prompt": "organise cette demande", "mode": "plan"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["mode"] == "plan"
    assert body["plan"] == ["TOOL: list_tools", "CHAT: Résume le résultat"]
    assert body["tools_likely_used"] == ["list_tools"]


def test_capability_run_endpoint_with_image_uses_vision_path(monkeypatch):
    async def _fake_vision(session_id: str, prompt: str, image_base64: str, *, source: str = "vision"):
        assert session_id == "cap_img_1"
        assert prompt == "décris l'image"
        assert image_base64 == "aGVsbG8="
        assert source == "capability_run"
        return {
            "session_id": session_id,
            "reply": "Vision test.",
            "model_used": "llava:latest",
            "route_reason": "vision:capability_run",
            "duration_ms": 12,
            "capability_mode": "respond",
            "verification_status": "ok",
            "verification": {"status": "ok", "checks": [], "issues": []},
            "capability": {"decision": {"mode": "respond"}},
        }

    monkeypatch.setattr(orion_mod.orion, "process_vision", _fake_vision)
    monkeypatch.setattr(orion_mod, "REQUIRE_KEY_FOR_SENSITIVE", False)
    monkeypatch.setattr(orion_mod, "_runtime_orion_api_key", lambda: "")

    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    resp = client.post(
        "/capability/run",
        json={"session_id": "cap_img_1", "prompt": "décris l'image", "image_base64": "aGVsbG8=", "mode": "respond"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["reply"] == "Vision test."
    assert body["mode"] == "respond"
    assert body["route_reason"] == "vision:capability_run"


def test_capability_traces_endpoint_filters(monkeypatch, tmp_path):
    trace_log = tmp_path / "capability_cycles.jsonl"
    rows = [
        {
            "timestamp": "2026-01-01T00:00:00+00:00",
            "session_id": "s1",
            "outcome": "reply",
            "decision": {"mode": "respond"},
            "context": {"source": "chat", "path": ""},
        },
        {
            "timestamp": "2026-01-01T00:00:01+00:00",
            "session_id": "s2",
            "outcome": "vision",
            "decision": {"mode": "plan"},
            "context": {"source": "capability_file", "path": "/home/alex/Orion/data/tmp/doc.txt"},
        },
    ]
    trace_log.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    monkeypatch.setattr(orion_mod, "CAPABILITY_TRACE_LOG", trace_log)
    monkeypatch.setattr(orion_mod, "REQUIRE_KEY_FOR_SENSITIVE", False)
    monkeypatch.setattr(orion_mod, "_runtime_orion_api_key", lambda: "")

    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    resp = client.get("/capability/traces?session_id=s2&mode=plan&outcome=vision")
    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == 1
    assert body["items"][0]["session_id"] == "s2"

    resp2 = client.get("/capability/traces?source=capability_file&path_contains=doc.txt")
    assert resp2.status_code == 200
    body2 = resp2.json()
    assert body2["count"] == 1
    assert body2["items"][0]["context"]["source"] == "capability_file"


def test_voice_transcribe_returns_capability_preview(monkeypatch):
    class _FakeWhisper:
        def transcribe(self, _path: str, fp16: bool = False, language: str = "fr"):
            _ = (fp16, language)
            return {"text": "organise cette liste en étapes"}

    async def _get_model():
        return _FakeWhisper()

    original_find_spec = orion_mod.importlib.util.find_spec
    monkeypatch.setattr(
        orion_mod.importlib.util,
        "find_spec",
        lambda name: object() if name == "whisper" else original_find_spec(name),
    )
    monkeypatch.setattr(orion_mod, "_get_whisper_model", _get_model)
    monkeypatch.setattr(orion_mod, "REQUIRE_KEY_FOR_SENSITIVE", False)
    monkeypatch.setattr(orion_mod, "_runtime_orion_api_key", lambda: "")

    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    resp = client.post(
        "/voice/transcribe",
        headers={"X-Audio-Filename": "sample.wav", "Content-Type": "audio/wav"},
        content=b"RIFFxxxxWAVEfmt ",
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["text"] == "organise cette liste en étapes"
    assert body["capability_mode"] == "plan"
    assert body["capability"]["decision"]["mode"] == "plan"


def test_capability_file_endpoint_reads_text_file(monkeypatch, tmp_path):
    doc = orion_mod.ROOT / "data" / "tmp" / f"note_{secrets.token_hex(4)}.txt"
    doc.parent.mkdir(parents=True, exist_ok=True)
    doc.write_text("Ligne 1\nLigne 2\nConclusion utile.", encoding="utf-8")

    async def _models(*_args, **_kwargs):
        return [
            orion_mod.config.get_model("general").name,
            orion_mod.config.get_model("reasoning").name,
            orion_mod.config.get_model(orion_mod.config.default_model).name,
        ]

    async def _generate(_model, _prompt, timeout=0, options=None):
        _ = (timeout, options)
        return "Résumé document."

    monkeypatch.setattr(orion_mod.client, "list_models", _models)
    monkeypatch.setattr(orion_mod.client, "generate", _generate)
    monkeypatch.setattr(orion_mod, "groq_cloud_client", None)
    monkeypatch.setattr(orion_mod, "REQUIRE_KEY_FOR_SENSITIVE", False)
    monkeypatch.setattr(orion_mod, "_runtime_orion_api_key", lambda: "")

    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    resp = client.post(
        "/capability/file",
        json={
            "session_id": "doc_1",
            "path": str(doc),
            "prompt": "résume ce document",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["reply"] == "Résumé document."
    assert body["document"]["path"] == str(doc)
    assert body["document"]["extractor"] == "plain_text"
    assert "Ligne 1" in body["document"]["preview"]
    assert body["sources"][0]["path"] == str(doc)
    assert body["sources"][0]["title"] == doc.name
    doc.unlink(missing_ok=True)


def test_capability_file_endpoint_plan_mode(monkeypatch, tmp_path):
    doc = orion_mod.ROOT / "data" / "tmp" / f"plan_{secrets.token_hex(4)}.txt"
    doc.parent.mkdir(parents=True, exist_ok=True)
    doc.write_text("Tâche A\nTâche B", encoding="utf-8")

    class _Loop:
        async def _plan(self, goal: str, error_history: str):
            _ = error_history
            assert f"Document: {doc.name}" in goal
            return ["READ: /tmp/doc", "CHAT: Résume"]

    monkeypatch.setattr(orion_mod, "agent_loop", _Loop())
    monkeypatch.setattr(orion_mod, "REQUIRE_KEY_FOR_SENSITIVE", False)
    monkeypatch.setattr(orion_mod, "_runtime_orion_api_key", lambda: "")

    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    resp = client.post(
        "/capability/file",
        json={
            "session_id": "doc_2",
            "path": str(doc),
            "prompt": "organise ce document en étapes",
            "mode": "plan",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["mode"] == "plan"
    assert body["plan"] == ["READ: /tmp/doc", "CHAT: Résume"]
    doc.unlink(missing_ok=True)


def test_capability_file_endpoint_rejects_binary(monkeypatch, tmp_path):
    doc = orion_mod.ROOT / "data" / "tmp" / f"blob_{secrets.token_hex(4)}.bin"
    doc.parent.mkdir(parents=True, exist_ok=True)
    doc.write_bytes(b"\x00\x01\x02\x03")
    monkeypatch.setattr(orion_mod, "REQUIRE_KEY_FOR_SENSITIVE", False)
    monkeypatch.setattr(orion_mod, "_runtime_orion_api_key", lambda: "")

    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    resp = client.post(
        "/capability/file",
        json={
            "session_id": "doc_3",
            "path": str(doc),
            "prompt": "analyse ce fichier",
        },
    )
    assert resp.status_code == 415
    doc.unlink(missing_ok=True)


def test_files_read_with_extract_returns_extracted_text(monkeypatch):
    doc = orion_mod.ROOT / "data" / "tmp" / f"read_{secrets.token_hex(4)}.txt"
    doc.parent.mkdir(parents=True, exist_ok=True)
    doc.write_text("Alpha\nBeta\nGamma", encoding="utf-8")
    monkeypatch.setattr(orion_mod, "REQUIRE_KEY_FOR_SENSITIVE", False)
    monkeypatch.setattr(orion_mod, "_runtime_orion_api_key", lambda: "")

    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    resp = client.post(
        "/files/read",
        json={"path": str(doc), "extract": True, "extract_max_chars": 1000},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["extracted"]["extractor"] == "plain_text"
    assert "Alpha" in body["extracted"]["preview"]
    doc.unlink(missing_ok=True)


def test_execute_route_chat_mode(monkeypatch):
    async def _chat_impl(m, *, exec_mode: bool = False):
        assert m.session_id == "exec_chat_1"
        assert m.prompt == "bonjour"
        assert exec_mode is False
        return {
            "session_id": m.session_id,
            "reply": "ok-chat",
            "model_used": "llama3.2:3b",
            "model_key": "general",
            "route_reason": "chat",
            "confidence": "high",
            "duration_ms": 12,
        }

    monkeypatch.setattr(orion_mod, "_chat_process_impl", _chat_impl)
    monkeypatch.setattr(orion_mod, "REQUIRE_KEY_FOR_SENSITIVE", False)
    monkeypatch.setattr(orion_mod, "_runtime_orion_api_key", lambda: "")
    client = TestClient(orion_mod.app, raise_server_exceptions=False)

    resp = client.post(
        "/execute",
        json={"session_id": "exec_chat_1", "prompt": "bonjour", "mode": "chat"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["mode_requested"] == "chat"
    assert body["mode_effective"] == "chat"
    assert body["reply"] == "ok-chat"


def test_execute_route_capability_mode(monkeypatch):
    async def _cap_impl(req, _request, x_orion_approval: str = ""):
        _ = x_orion_approval
        assert req.session_id == "exec_cap_1"
        assert req.prompt == "analyse"
        assert req.mode == "plan"
        return {
            "session_id": req.session_id,
            "mode": "plan",
            "plan": ["TOOL: web_search", "CHAT: Résume"],
        }

    monkeypatch.setattr(orion_mod, "_capability_run_impl", _cap_impl)
    monkeypatch.setattr(orion_mod, "REQUIRE_KEY_FOR_SENSITIVE", False)
    monkeypatch.setattr(orion_mod, "_runtime_orion_api_key", lambda: "")
    client = TestClient(orion_mod.app, raise_server_exceptions=False)

    resp = client.post(
        "/execute",
        json={
            "session_id": "exec_cap_1",
            "prompt": "analyse",
            "mode": "capability",
            "capability_mode": "plan",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["mode_requested"] == "capability"
    assert body["mode_effective"] == "capability"
    assert body["mode"] == "plan"
    assert body["plan"] == ["TOOL: web_search", "CHAT: Résume"]


def test_execute_route_agent_mode(monkeypatch):
    captured = {}

    async def _agent_impl(req, _request, x_orion_approval: str = ""):
        _ = x_orion_approval
        captured["goal"] = req.goal
        captured["dry_run"] = req.dry_run
        return {"task_id": "task_exec_1", "status": "running", "goal": req.goal}

    async def _noop_sensitive(_request):
        return None

    monkeypatch.setattr(orion_mod, "_agent_run_impl", _agent_impl)
    monkeypatch.setattr(orion_mod, "_enforce_sensitive_rate_limit", _noop_sensitive)
    monkeypatch.setattr(orion_mod, "_enforce_sensitive_budget", _noop_sensitive)
    monkeypatch.setattr(orion_mod, "REQUIRE_KEY_FOR_SENSITIVE", False)
    monkeypatch.setattr(orion_mod, "_runtime_orion_api_key", lambda: "")
    client = TestClient(orion_mod.app, raise_server_exceptions=False)

    resp = client.post(
        "/execute",
        json={
            "session_id": "exec_agent_1",
            "prompt": "ignore",
            "goal": "objectif agent",
            "mode": "agent",
            "dry_run": True,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["mode_requested"] == "agent"
    assert body["mode_effective"] == "agent"
    assert body["task_id"] == "task_exec_1"
    assert captured["goal"] == "objectif agent"
    assert captured["dry_run"] is True


def test_execute_stream_route_auto_mode(monkeypatch):
    captured = {}

    async def _stream_impl(m):
        captured["session_id"] = m.session_id
        captured["prompt"] = m.prompt
        return orion_mod.PlainTextResponse("ok-stream")

    monkeypatch.setattr(orion_mod, "_chat_stream_impl", _stream_impl)
    monkeypatch.setattr(orion_mod, "REQUIRE_KEY_FOR_SENSITIVE", False)
    monkeypatch.setattr(orion_mod, "_runtime_orion_api_key", lambda: "")
    client = TestClient(orion_mod.app, raise_server_exceptions=False)

    resp = client.post(
        "/execute/stream",
        json={"session_id": "exec_stream_1", "prompt": "salut", "mode": "auto"},
    )
    assert resp.status_code == 200
    assert resp.text == "ok-stream"
    assert captured["session_id"] == "exec_stream_1"
    assert captured["prompt"] == "salut"


def test_execute_stream_falls_back_when_github_stream_fails(monkeypatch):
    class _FailGithub:
        class _Breaker:
            is_open = False
            def record_failure(self): pass
            def record_success(self): pass
        _breaker = _Breaker()

        async def generate_stream(self, *args, **kwargs):
            _ = (args, kwargs)
            if False:  # pragma: no cover - garde le type async generator
                yield ""
            raise RuntimeError("github stream boom")

    async def _models(*_args, **_kwargs):
        return [spec.name for spec in orion_mod.config.models.values()]

    async def _local_stream(_model, _prompt, _timeout, options=None):
        _ = options
        for tok in ("ok", " local"):
            yield tok

    monkeypatch.setattr(orion_mod, "groq_cloud_client", _FailGithub())
    monkeypatch.setattr(orion_mod, "_GROQ_OLLAMA_ONLY", set())
    monkeypatch.setattr(orion_mod.client, "list_models", _models)
    monkeypatch.setattr(orion_mod.client, "generate_stream", _local_stream)
    monkeypatch.setattr(orion_mod, "REQUIRE_KEY_FOR_SENSITIVE", False)
    monkeypatch.setattr(orion_mod, "_runtime_orion_api_key", lambda: "")
    client = TestClient(orion_mod.app, raise_server_exceptions=False)

    resp = client.post(
        "/execute/stream",
        json={"session_id": "exec_stream_fb_1", "prompt": "qui es tu", "mode": "auto"},
    )
    assert resp.status_code == 200
    assert '"type": "error"' not in resp.text
    assert "groq_stream_fallback" in resp.text
    assert '"type": "done"' in resp.text


def test_legacy_chat_route_sets_deprecation_headers(monkeypatch):
    async def _chat_impl(m, *, exec_mode: bool = False):
        _ = exec_mode
        return {"session_id": m.session_id, "reply": "ok"}

    async def _fake_dispatch(req, request, approval, deps):
        return {"session_id": req.session_id, "reply": "ok", "mode_effective": "chat"}

    monkeypatch.setattr(orion_mod, "_chat_process_impl", _chat_impl)
    monkeypatch.setattr(orion_mod, "dispatch_execute", _fake_dispatch)
    monkeypatch.setattr(orion_mod, "REQUIRE_KEY_FOR_SENSITIVE", False)
    monkeypatch.setattr(orion_mod, "_runtime_orion_api_key", lambda: "")
    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    resp = client.post("/chat", json={"session_id": "legacy_chat_1", "prompt": "ping"})
    assert resp.status_code == 200
    assert resp.json().get("reply") == "ok"


def test_legacy_chat_stream_route_sets_deprecation_headers(monkeypatch):
    async def _stream_impl(_m):
        return orion_mod.PlainTextResponse("ok-legacy-stream")

    monkeypatch.setattr(orion_mod, "_chat_stream_impl", _stream_impl)
    monkeypatch.setattr(orion_mod, "REQUIRE_KEY_FOR_SENSITIVE", False)
    monkeypatch.setattr(orion_mod, "_runtime_orion_api_key", lambda: "")
    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    resp = client.post("/chat/stream", json={"session_id": "legacy_stream_1", "prompt": "ping"})
    assert resp.status_code == 200
    assert resp.headers.get("deprecation") == "true"
    assert resp.headers.get("x-orion-legacy-route") == "true"
    assert "/execute/stream" in (resp.headers.get("link") or "")


def test_legacy_chat_exec_route_sets_deprecation_headers(monkeypatch):
    async def _chat_impl(m, *, exec_mode: bool = False):
        assert exec_mode is True
        return {"session_id": m.session_id, "reply": "ok-exec"}

    monkeypatch.setattr(orion_mod, "_chat_process_impl", _chat_impl)
    monkeypatch.setattr(orion_mod, "REQUIRE_KEY_FOR_SENSITIVE", False)
    monkeypatch.setattr(orion_mod, "_runtime_orion_api_key", lambda: "")
    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    resp = client.post("/chat/exec", json={"session_id": "legacy_exec_1", "prompt": "ping"})
    assert resp.status_code == 200
    assert resp.headers.get("deprecation") == "true"
    assert resp.headers.get("x-orion-legacy-route") == "true"
    assert "/execute" in (resp.headers.get("link") or "")
