"""
tests/test_helpers.py — Tests des helpers extraits lors du cleanup (juillet 2026).

Couvre _tool(), _llm_cascade(), _require_avail() pour éviter qu'un refactoring
casse silencieusement les 3+ call-sites de chaque helper.

Usage: python3 -m pytest tests/test_helpers.py -v
"""
import asyncio
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ─── _tool() ────────────────────────────────────────────────────────────────

class TestToolFactory:
    """Vérifie que _tool() produit le format OpenAI tool-calling exact."""

    @pytest.fixture(autouse=True)
    def _import(self):
        """Import _tool depuis orion — on le fait ici pour isoler l'import."""
        # _tool est une fonction module-level, on peut l'importer directement
        from orion import _tool
        self._tool = _tool

    def test_basic_shape(self):
        t = self._tool("web_search", "desc", {"query": {"type": "string"}})
        assert t["type"] == "function"
        assert t["function"]["name"] == "web_search"
        assert t["function"]["description"] == "desc"
        params = t["function"]["parameters"]
        assert params["type"] == "object"
        assert "query" in params["properties"]
        assert params["required"] == ["query"]

    def test_required_defaults_to_all_props(self):
        props = {"a": {"type": "string"}, "b": {"type": "number"}}
        t = self._tool("t", "d", props)
        # Toutes les props sont required par défaut
        assert set(t["function"]["parameters"]["required"]) == {"a", "b"}

    def test_required_explicit(self):
        t = self._tool("t", "d", {"a": {"type": "string"}, "b": {"type": "number"}}, ["a"])
        assert t["function"]["parameters"]["required"] == ["a"]

    def test_empty_required(self):
        t = self._tool("read_current_page", "d", {}, [])
        assert t["function"]["parameters"]["required"] == []
        assert t["function"]["parameters"]["properties"] == {}

    def test_json_serializable(self):
        """Le résultat doit être sérialisable en JSON (envoyé à Groq)."""
        t = self._tool("x", "desc", {"q": {"type": "string", "enum": ["a", "b"]}})
        dumped = json.dumps(t)
        assert '"enum"' in dumped

    def test_chat_tools_list_valid(self):
        """Vérifie que _CHAT_TOOLS complet est un list de dicts valides."""
        from orion import _CHAT_TOOLS
        assert isinstance(_CHAT_TOOLS, list)
        assert len(_CHAT_TOOLS) >= 9  # au moins les 9 tools originaux
        names = set()
        for t in _CHAT_TOOLS:
            assert t["type"] == "function"
            fn = t["function"]
            assert "name" in fn
            assert "description" in fn
            assert "parameters" in fn
            assert fn["parameters"]["type"] == "object"
            assert isinstance(fn["parameters"].get("required"), list)
            names.add(fn["name"])
        # Vérifie les tools critiques
        for expected in ("web_search", "run_command", "run_code", "agent_task",
                         "send_message", "play_media", "media_control"):
            assert expected in names, f"tool manquant: {expected}"


# ─── _llm_cascade() ────────────────────────────────────────────────────────

class TestLlmCascade:
    """Vérifie la logique de fallback cerebras → groq → ollama."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from orion import _llm_cascade
        self._cascade = _llm_cascade

    def _run(self, coro):
        return asyncio.new_event_loop().run_until_complete(coro)

    def test_cerebras_first(self):
        """Si cerebras répond, on ne touche pas groq/ollama."""
        mock_cerebras = MagicMock()
        mock_cerebras._breaker.is_open = False
        mock_cerebras.generate = AsyncMock(return_value="réponse cerebras")
        mock_groq = MagicMock()
        mock_groq.generate = AsyncMock(return_value="groq")
        with patch("orion.cerebras_client", mock_cerebras), \
             patch("orion.groq_cloud_client", mock_groq):
            text, model = self._run(self._cascade("test"))
        assert text == "réponse cerebras"
        assert model == "cerebras"
        mock_groq.generate.assert_not_called()

    def test_fallback_to_groq(self):
        """Si cerebras échoue, on passe à groq."""
        mock_cerebras = MagicMock()
        mock_cerebras._breaker.is_open = False
        mock_cerebras.generate = AsyncMock(side_effect=Exception("rate limited"))
        mock_groq = MagicMock()
        mock_groq.generate = AsyncMock(return_value="réponse groq")
        with patch("orion.cerebras_client", mock_cerebras), \
             patch("orion.groq_cloud_client", mock_groq):
            text, model = self._run(self._cascade("test"))
        assert text == "réponse groq"
        assert model == "groq"

    def test_fallback_to_ollama(self):
        """Si cerebras et groq échouent, on passe à ollama."""
        mock_cerebras = MagicMock()
        mock_cerebras._breaker.is_open = False
        mock_cerebras.generate = AsyncMock(return_value="")  # empty = skip
        mock_groq = MagicMock()
        mock_groq.generate = AsyncMock(side_effect=Exception("down"))
        mock_client = MagicMock()
        mock_client.generate = AsyncMock(return_value="ollama ok")
        with patch("orion.cerebras_client", mock_cerebras), \
             patch("orion.groq_cloud_client", mock_groq), \
             patch("orion.client", mock_client):
            text, model = self._run(self._cascade("test", ollama_model="qwen2.5:7b"))
        assert text == "ollama ok"
        assert model == "qwen2.5:7b"
        mock_client.generate.assert_called_once()

    def test_all_fail_returns_empty(self):
        """Si tout échoue et pas d'ollama_model, retourne ("", "none")."""
        with patch("orion.cerebras_client", None), \
             patch("orion.groq_cloud_client", None):
            text, model = self._run(self._cascade("test"))
        assert text == ""
        assert model == "none"

    def test_cerebras_breaker_open_skips(self):
        """Si le circuit breaker cerebras est ouvert, on saute directement à groq."""
        mock_cerebras = MagicMock()
        mock_cerebras._breaker.is_open = True
        mock_groq = MagicMock()
        mock_groq.generate = AsyncMock(return_value="groq direct")
        with patch("orion.cerebras_client", mock_cerebras), \
             patch("orion.groq_cloud_client", mock_groq):
            text, model = self._run(self._cascade("test"))
        assert text == "groq direct"
        assert model == "groq"
        mock_cerebras.generate.assert_not_called()

    def test_no_ollama_model_skips_ollama(self):
        """Sans ollama_model, on ne tente pas le fallback local."""
        mock_client = MagicMock()
        mock_client.generate = AsyncMock(return_value="should not be called")
        with patch("orion.cerebras_client", None), \
             patch("orion.groq_cloud_client", None), \
             patch("orion.client", mock_client):
            text, model = self._run(self._cascade("test"))
        assert text == ""
        assert model == "none"
        mock_client.generate.assert_not_called()

    def test_timeouts_forwarded(self):
        """Les timeouts custom sont passés aux clients."""
        mock_cerebras = MagicMock()
        mock_cerebras._breaker.is_open = False
        mock_cerebras.generate = AsyncMock(return_value="ok")
        with patch("orion.cerebras_client", mock_cerebras), \
             patch("orion.groq_cloud_client", None):
            self._run(self._cascade("p", cerebras_timeout=5.0))
        mock_cerebras.generate.assert_called_once_with("p", timeout=5.0)


# ─── _require_avail() ──────────────────────────────────────────────────────

class TestRequireAvail:
    """Vérifie que _require_avail raise HTTPException 503 quand obj est falsy."""

    @pytest.fixture(autouse=True)
    def _import(self):
        from orion import _require_avail
        self._require_avail = _require_avail

    def test_none_raises(self):
        from fastapi import HTTPException
        with pytest.raises(HTTPException) as exc_info:
            self._require_avail(None, "Test store")
        assert exc_info.value.status_code == 503
        assert "Test store" in str(exc_info.value.detail)

    def test_false_raises(self):
        from fastapi import HTTPException
        with pytest.raises(HTTPException):
            self._require_avail(False, "Semantic")

    def test_truthy_passes(self):
        # Ne doit pas lever d'exception
        self._require_avail(True, "ok")
        self._require_avail(object(), "ok")
        self._require_avail(42, "ok")
