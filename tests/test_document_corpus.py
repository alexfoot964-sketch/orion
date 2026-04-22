"""
Tests du corpus documentaire sémantique Orion.
"""
from __future__ import annotations

import shutil
import secrets

import pytest
from fastapi.testclient import TestClient

import orion as orion_mod
import agent.tools as tools_mod


class _FakeSemanticDocs:
    available = True

    def __init__(self):
        self.added = []
        self.deleted = []

    def add(self, session_id: str, user_msg: str, assistant_msg: str,
            model_used: str = "", timestamp: str = "") -> bool:
        return True

    def add_document(self, source_id: str, path: str, title: str, chunks: list[str], timestamp=None):
        _ = timestamp
        self.added.append(
            {
                "source_id": source_id,
                "path": path,
                "title": title,
                "chunks": list(chunks),
            }
        )
        return True

    def search_documents(self, query: str, n_results: int = 5, min_score: float = 0.3, path_prefix=None, suffix=None):
        _ = (n_results, min_score, suffix)
        hit = {
            "path": "/home/alex/Orion/data/docs/manual_servo.pdf",
            "title": "manual_servo.pdf",
            "source_id": "manual_servo",
            "chunk_index": 1,
            "chunk_count": 3,
            "timestamp": "2026-04-17T00:00:00+00:00",
            "score": 0.91,
            "excerpt": "Servo alarm reset and spindle recovery procedure.",
        }
        if path_prefix and not hit["path"].startswith(path_prefix):
            return []
        if "servo" not in query.lower():
            return []
        return [hit]

    def search_as_context(self, query: str, n_results: int = 3):
        _ = (query, n_results)
        return "[SOUVENIRS PERTINENTS]\n  Orion: pense maintenance."

    def search_documents_as_context(self, query: str, n_results: int = 3):
        _ = (query, n_results)
        return "[DOCUMENTS TECHNIQUES PERTINENTS]\n  Doc: manual_servo.pdf"

    def stats(self):
        return {
            "available": True,
            "model": "fake",
            "documents": 0,
            "exchange_vectors": 0,
            "document_chunks": sum(len(item["chunks"]) for item in self.added),
            "local_only": True,
            "db_path": "/tmp/fake",
        }

    def delete_document(self, source_id: str):
        self.deleted.append(source_id)
        return True

    def count(self) -> int:
        return 0

    def prewarm(self) -> bool:
        return True

    def search(self, query: str, n_results: int = 5, session_id=None, min_score: float = 0.3) -> list:
        _ = (query, n_results, session_id, min_score)
        return []


def test_memory_documents_ingest_indexes_directory(monkeypatch, tmp_path):
    docs_dir = orion_mod.ROOT / "data" / "tmp" / f"docs_ingest_{secrets.token_hex(4)}"
    docs_dir.mkdir(parents=True, exist_ok=True)
    (docs_dir / "maintenance.txt").write_text(
        "Servo alarm reset.\n" * 30 + "\nLubrifier et redémarrer la broche.",
        encoding="utf-8",
    )
    (docs_dir / "alarms.md").write_text(
        "# Codes\nALM-42 spindle overload.\n" * 20,
        encoding="utf-8",
    )
    fake_sm = _FakeSemanticDocs()
    monkeypatch.setattr(orion_mod, "semantic_memory", fake_sm)
    monkeypatch.setattr(orion_mod, "REQUIRE_KEY_FOR_SENSITIVE", False)
    monkeypatch.setattr(orion_mod, "ORION_API_KEY", "")
    monkeypatch.setattr(orion_mod, "DOCUMENT_INDEX_STATE_FILE", tmp_path / "document_index_state.json")

    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    resp = client.post(
        "/memory/documents/ingest",
        json={
            "path": str(docs_dir),
            "recursive": True,
            "max_files": 10,
            "chunk_chars": 200,
            "chunk_overlap": 40,
        },
    )
    shutil.rmtree(docs_dir, ignore_errors=True)

    assert resp.status_code == 200
    body = resp.json()
    assert body["indexed_files"] == 2
    assert body["indexed_chunks"] >= 2
    assert len(fake_sm.added) == 2


def test_memory_documents_search_returns_hits(monkeypatch):
    monkeypatch.setattr(orion_mod, "semantic_memory", _FakeSemanticDocs())
    monkeypatch.setattr(orion_mod, "REQUIRE_KEY_FOR_SENSITIVE", False)
    monkeypatch.setattr(orion_mod, "ORION_API_KEY", "")

    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    resp = client.post(
        "/memory/documents/search",
        json={"query": "servo alarm", "path_prefix": str(orion_mod.ROOT / "data" / "docs")},
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == 1
    assert body["results"][0]["title"] == "manual_servo.pdf"


def test_memory_documents_ingest_incremental_skips_unchanged_and_prunes(monkeypatch, tmp_path):
    docs_dir = orion_mod.ROOT / "data" / "tmp" / f"docs_{secrets.token_hex(4)}"
    docs_dir.mkdir(parents=True, exist_ok=True)
    keep = docs_dir / "keep.txt"
    drop = docs_dir / "drop.txt"
    keep.write_text("Servo reset procedure.\n" * 20, encoding="utf-8")
    drop.write_text("Old spindle sheet.\n" * 20, encoding="utf-8")

    fake_sm = _FakeSemanticDocs()
    monkeypatch.setattr(orion_mod, "semantic_memory", fake_sm)
    monkeypatch.setattr(orion_mod, "REQUIRE_KEY_FOR_SENSITIVE", False)
    monkeypatch.setattr(orion_mod, "ORION_API_KEY", "")
    monkeypatch.setattr(orion_mod, "DOCUMENT_INDEX_STATE_FILE", tmp_path / "document_index_state.json")

    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    first = client.post("/memory/documents/ingest", json={"path": str(docs_dir), "max_files": 10})
    assert first.status_code == 200
    assert first.json()["indexed_files"] == 2

    second = client.post("/memory/documents/ingest", json={"path": str(docs_dir), "max_files": 10})
    assert second.status_code == 200
    body2 = second.json()
    assert body2["indexed_files"] == 0
    assert body2["skipped_unchanged"] == 2

    drop.unlink()
    keep.write_text("Servo reset procedure.\n" * 20 + "\nUpdated recovery note.", encoding="utf-8")

    third = client.post("/memory/documents/ingest", json={"path": str(docs_dir), "max_files": 10})
    assert third.status_code == 200
    body3 = third.json()
    assert body3["indexed_files"] == 1
    assert body3["removed_files"] == 1
    assert len(fake_sm.deleted) == 1
    shutil.rmtree(docs_dir, ignore_errors=True)


def test_memory_documents_index_lists_tracked_files(monkeypatch, tmp_path):
    docs_dir = orion_mod.ROOT / "data" / "tmp" / f"docs_index_{secrets.token_hex(4)}"
    docs_dir.mkdir(parents=True, exist_ok=True)
    (docs_dir / "servo_notes.txt").write_text("Servo notes.\n" * 20, encoding="utf-8")

    fake_sm = _FakeSemanticDocs()
    monkeypatch.setattr(orion_mod, "semantic_memory", fake_sm)
    monkeypatch.setattr(orion_mod, "REQUIRE_KEY_FOR_SENSITIVE", False)
    monkeypatch.setattr(orion_mod, "ORION_API_KEY", "")
    monkeypatch.setattr(orion_mod, "DOCUMENT_INDEX_STATE_FILE", tmp_path / "document_index_state.json")

    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    ingest = client.post("/memory/documents/ingest", json={"path": str(docs_dir), "max_files": 10})
    assert ingest.status_code == 200

    listed = client.get("/memory/documents/index", params={"path_prefix": str(docs_dir)})
    assert listed.status_code == 200
    body = listed.json()
    assert body["count"] == 1
    assert body["items"][0]["name"] == "servo_notes.txt"
    assert body["items"][0]["chunks"] >= 1
    shutil.rmtree(docs_dir, ignore_errors=True)


def test_chat_response_includes_document_sources(monkeypatch):
    async def _models(*_args, **_kwargs):
        return [
            orion_mod.config.get_model("general").name,
            orion_mod.config.get_model("reasoning").name,
            orion_mod.config.get_model(orion_mod.config.default_model).name,
        ]

    async def _generate(_model, _prompt, timeout=0, options=None):
        _ = (timeout, options)
        return "Réponse avec source."

    monkeypatch.setattr(orion_mod, "semantic_memory", _FakeSemanticDocs())
    monkeypatch.setattr(orion_mod.client, "list_models", _models)
    monkeypatch.setattr(orion_mod.client, "generate", _generate)
    monkeypatch.setattr(orion_mod, "groq_cloud_client", None)
    monkeypatch.setattr(orion_mod, "REQUIRE_KEY_FOR_SENSITIVE", False)
    monkeypatch.setattr(orion_mod, "_runtime_orion_api_key", lambda: "")
    monkeypatch.setattr(orion_mod, "ORION_DISABLE_SEMANTIC_UNDER_LOAD", False)
    monkeypatch.setattr(orion_mod, "ORION_DISABLE_SEMANTIC_FOR_SHORT", False)
    monkeypatch.setattr(orion_mod, "ORION_SEMANTIC_MIN_PROMPT_CHARS", 0)

    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    resp = client.post(
        "/execute",
        json={
            "session_id": "docsrc_1",
            "prompt": "servo alarm spindle overload reset procedure source",
            "mode": "chat",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["reply"] == "Réponse avec source."
    assert body["sources"][0]["title"] == "manual_servo.pdf"
    assert body["sources"][0]["path"].endswith("manual_servo.pdf")


def test_chat_stream_done_includes_document_sources(monkeypatch):
    async def _models(*_args, **_kwargs):
        return [orion_mod.config.get_model(orion_mod.config.default_model).name]

    async def _stream(_model, _prompt, timeout=0, options=None):
        _ = (timeout, options)
        yield "Réponse "
        yield "stream."

    monkeypatch.setattr(orion_mod, "semantic_memory", _FakeSemanticDocs())
    monkeypatch.setattr(orion_mod.client, "list_models", _models)
    monkeypatch.setattr(orion_mod.client, "generate_stream", _stream)
    monkeypatch.setattr(orion_mod, "groq_cloud_client", None)
    monkeypatch.setattr(orion_mod, "REQUIRE_KEY_FOR_SENSITIVE", False)
    monkeypatch.setattr(orion_mod, "_runtime_orion_api_key", lambda: "")
    monkeypatch.setattr(orion_mod, "ORION_DISABLE_SEMANTIC_UNDER_LOAD", False)
    monkeypatch.setattr(orion_mod, "ORION_DISABLE_SEMANTIC_FOR_SHORT", False)
    monkeypatch.setattr(orion_mod, "ORION_SEMANTIC_MIN_PROMPT_CHARS", 0)

    client = TestClient(orion_mod.app, raise_server_exceptions=False)
    with client.stream(
        "POST",
        "/execute/stream",
        json={
            "session_id": "docsrc_stream_1",
            "prompt": "servo alarm spindle overload reset procedure source",
            "mode": "auto",
        },
    ) as resp:
        assert resp.status_code == 200
        body = ""
        for chunk in resp.iter_text():
            body += chunk
            if '"type": "done"' in body or '"type":"done"' in body:
                break
    assert "manual_servo.pdf" in body
    assert '"sources"' in body


@pytest.mark.asyncio
async def test_semantic_extra_context_includes_document_block(monkeypatch):
    monkeypatch.setattr(orion_mod, "semantic_memory", _FakeSemanticDocs())
    ctx = await orion_mod.orion._semantic_extra_context("servo alarm spindle")
    assert "[SOUVENIRS PERTINENTS]" in ctx
    assert "[DOCUMENTS TECHNIQUES PERTINENTS]" in ctx


@pytest.mark.asyncio
async def test_tool_document_search_formats_results(monkeypatch):
    monkeypatch.setattr(orion_mod, "semantic_memory", _FakeSemanticDocs())
    out = await tools_mod._tool_document_search({"query": "servo alarm"})
    assert "manual_servo.pdf" in out
    assert "Extrait:" in out
